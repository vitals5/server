"""FFmpeg graphs for fixed-length music transitions."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from music_assistant.constants import (
    CONF_DJ_ADAPTIVE_TRANSITIONS,
    CONF_DJ_TRANSITION_PRESET,
    CONF_PLAYER_QUEUES,
)
from music_assistant.helpers.dj_mode import dj_mode_enabled

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant
    from music_assistant.models.audio_analysis import AudioAnalysisData

DJ_PRESETS = ("club_bass_swap", "quick_cut", "echo_out")
QUICK_CUT_SECONDS = 1.5


def transition_preset(mass: MusicAssistant) -> str:
    """Resolve the global preset, treating unknown values as the original mode."""
    if not dj_mode_enabled(mass):
        return "standard"
    value = mass.config.get_raw_core_config_value(
        CONF_PLAYER_QUEUES, CONF_DJ_TRANSITION_PRESET, "standard"
    )
    return value if isinstance(value, str) and value in DJ_PRESETS else "standard"


def adaptive_enabled(mass: MusicAssistant) -> bool:
    """Check the adaptive setting independently of the fallback preset."""
    return dj_mode_enabled(mass) and (
        mass.config.get_raw_core_config_value(
            CONF_PLAYER_QUEUES, CONF_DJ_ADAPTIVE_TRANSITIONS, False
        )
        is True
    )


def clamp_tempo(ratio: float) -> float:
    """Constrain the atempo filter and its PCM input budget to the same ratio."""
    return max(0.94, min(1.06, ratio)) if math.isfinite(ratio) else 1.0


def select_adaptive_transition(
    bpm_a: float | None, bpm_b: float | None, fallback_preset: str, bpm_sync: bool
) -> tuple[str, float]:
    """Match half, normal or double time before comparing relative tempos."""
    if (
        bpm_a is None
        or bpm_b is None
        or not math.isfinite(bpm_a)
        or not math.isfinite(bpm_b)
        or bpm_a <= 0
        or bpm_b <= 0
    ):
        return fallback_preset, 1.0
    normalized = min((bpm_b, bpm_b * 2, bpm_b / 2), key=lambda bpm: abs(bpm_a - bpm))
    difference = abs(bpm_a - normalized) / bpm_a
    if difference <= 0.12:
        ratio = clamp_tempo(bpm_a / normalized) if bpm_sync and difference <= 0.06 else 1.0
        return "club_bass_swap", ratio
    if difference <= 0.20:
        return "echo_out", 1.0
    return "quick_cut", 1.0


def bass_handoff(
    duration: float, incoming: AudioAnalysisData | None, start: float = 0, ratio: float = 1.0
) -> float | None:
    """Finish the bass transfer on a real incoming downbeat near the middle of the mix."""
    if incoming is None or not incoming.downbeats:
        return None
    positions = ((beat - start) / ratio for beat in incoming.downbeats)
    return min(
        (
            pos
            for pos in positions
            if math.isfinite(pos) and 0.4 * duration <= pos <= 0.8 * duration
        ),
        key=lambda pos: abs(pos - 2 * duration / 3),
        default=None,
    )


def _split_bass(name: str) -> str:
    """Separate the low end and reconstruct the rest as the exact residual."""
    # The DJ overlap is already finite and replayable. Filter it both ways
    # to reject kick bleed without delaying the attack or rotating its phase.
    # Subtract that same signal to make the two bands sum to the original.
    return (
        f"asplit=2[{name}dry][{name}low];"
        f"[{name}low]lowpass=f=250:p=2,areverse,lowpass=f=250:p=2,areverse,"
        f"asplit=2[{name}l][{name}sub];"
        f"[{name}sub]volume=-1[{name}inv];"
        f"[{name}dry][{name}inv]amix=inputs=2:dropout_transition=0:normalize=0[{name}h];"
    )


def build_dj_crossfade_filter(
    duration: float, preset: str, tempo_ratio: float = 1.0, handoff: float | None = None
) -> str:
    """Mix two equal-length overlaps and leave the final output unlabeled."""
    if duration <= 0:
        raise ValueError("A transition needs a positive duration")
    if preset == "quick_cut":
        duration = min(duration, QUICK_CUT_SECONDS)
    d = f"{duration:.9f}".rstrip("0").rstrip(".")
    mix = "duration=longest:dropout_transition=0:normalize=0"
    if preset == "club_bass_swap" and duration >= 0.5:
        ratio = clamp_tempo(tempo_ratio)
        # atempo can round its final analysis window by a few samples.
        tempo = f"atempo={ratio:.4f},apad=whole_dur={d},atrim=duration={d}," if ratio != 1 else ""
        # Keep A's kick as B's mids arrive. Exchange the lows over a smooth,
        # duration-scaled window and give B the next downbeat at full gain.
        end = handoff if handoff is not None else 2 * duration / 3
        width = min(duration / 3, end * 0.65)
        start = f"{end - width:.9f}"
        ramp = f"{width:.9f}"
        return (
            f"[0:a]{_split_bass('a')}[1:a]{tempo}{_split_bass('b')}"
            f"[al]afade=t=out:st={start}:d={ramp}:curve=hsin[bass_a];"
            f"[ah]afade=t=out:st=0:d={d}:curve=tri[high_a];"
            f"[bl]afade=t=in:st={start}:d={ramp}:curve=hsin[bass_b];"
            f"[bh]afade=t=in:st=0:d={d}:curve=tri[high_b];"
            f"[bass_a][high_a][bass_b][high_b]amix=inputs=4:{mix}"
        )
    if preset == "echo_out":
        # aecho emits a delayed tail. Keep it inside the planned overlap.
        attack = f"{min(0.3, duration / 4):.9f}".rstrip("0").rstrip(".")
        return (
            "[0:a]aecho=0.8:0.88:350:0.45,lowpass=f=4000,"
            f"afade=t=out:st=0:d={d}:curve=exp,atrim=duration={d}[outgoing];"
            f"[1:a]afade=t=in:st=0:d={attack}[incoming];"
            f"[outgoing][incoming]amix=inputs=2:{mix}"
        )
    out_curve, in_curve = ("exp", "log") if preset == "quick_cut" else ("qsin", "qsin")
    return (
        f"[0:a]afade=t=out:st=0:d={d}:curve={out_curve}[outgoing];"
        f"[1:a]afade=t=in:st=0:d={d}:curve={in_curve}[incoming];"
        f"[outgoing][incoming]amix=inputs=2:{mix}"
    )
