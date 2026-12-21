"""Fixed overlap presets, real FFmpeg rendering and fallback."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from music_assistant_models.enums import ContentType, CrossfadeMode
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams.audio_analysis import SMART_FADES_ANALYSIS_DOMAIN
from music_assistant.controllers.streams.smart_fades import fades
from music_assistant.controllers.streams.smart_fades.dj import (
    bass_handoff,
    build_dj_crossfade_filter,
    select_adaptive_transition,
)
from music_assistant.controllers.streams.smart_fades.fades import StandardCrossFade
from music_assistant.controllers.streams.smart_fades.mixer import SmartFadesMixer
from music_assistant.models.audio_analysis import AudioAnalysisData

PCM = AudioFormat(content_type=ContentType.PCM_F32LE, sample_rate=44100, bit_depth=32, channels=2)
PRESETS = ("standard", "club_bass_swap", "quick_cut", "echo_out")


def _tone(phase: float) -> bytes:
    """Two seconds with energy above and below the crossover."""
    t = np.arange(2 * PCM.sample_rate) / PCM.sample_rate
    signal = 0.2 * (np.sin(2 * np.pi * 100 * t + phase) + np.sin(2 * np.pi * 2000 * t + phase))
    return np.repeat(signal.astype("<f4"), 2).tobytes()


@pytest.mark.parametrize("preset", PRESETS)
def test_graph(preset: str) -> None:
    """Do not attenuate summing buses or boost the remaining voice."""
    graph = build_dj_crossfade_filter(2, preset)
    assert "dropout_transition=0:normalize=0" in graph
    if preset == "club_bass_swap":
        assert "amix=inputs=4" in graph
        assert graph.count("pass=f=250") == 4
        assert "afade=t=out:st=0.666666667:d=0.666666667:curve=hsin[bass_a]" in graph
        assert "afade=t=in:st=0.666666667:d=0.666666667:curve=hsin[bass_b]" in graph
        assert "afade=t=in:st=0:d=2:curve=tri[high_b]" in graph
        assert build_dj_crossfade_filter(0.49, preset) == build_dj_crossfade_filter(
            0.49, "standard"
        )
    elif preset == "quick_cut":
        assert "d=1.5:curve=exp" in graph
        assert "d=1.5:curve=log" in graph
    elif preset == "echo_out":
        assert "aecho=0.8:0.88:350:0.45" in graph
        assert "afade=t=in:st=0:d=0.3" in graph
    else:
        assert graph.count("curve=qsin") == 2


@pytest.mark.parametrize("preset", PRESETS)
async def test_real_render(preset: str, caplog: pytest.LogCaptureFixture) -> None:
    """Check that the planned and rendered timeline agree, including unblended audio."""
    a, b = _tone(0), _tone(1)
    fade = StandardCrossFade(logging.getLogger(__name__), 2, preset=preset)
    fade.build(len(a), len(b), PCM)
    output = b"".join([part async for part in fade.apply(a, b, PCM)])
    duration = 1.5 if preset == "quick_cut" else 2
    assert fade.timing_info.crossfade_duration == duration
    assert "dropout_transition=0:normalize=0" in ";".join(fade._get_ffmpeg_filters())
    assert len(output) == (4 - duration) * PCM.pcm_sample_size
    samples = np.frombuffer(output, dtype="<f4")
    assert np.isfinite(samples).all()
    assert np.max(np.abs(samples)) > 0.1
    assert all(record.levelno < logging.WARNING for record in caplog.records)
    if preset == "quick_cut":
        half = PCM.pcm_sample_size // 2
        assert output[:half] == a[:half]
        assert output[-half:] == b[-half:]


async def test_nonzero_exit_replays_overlap_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Feed a fragmented head and fail the DJ graph in the real process."""
    a, b = _tone(0), _tone(1)

    async def head() -> AsyncGenerator[bytes]:
        yield b[:8000]
        yield b[8000:]

    async def mix(preset: str) -> bytes:
        fade = StandardCrossFade(logging.getLogger(__name__), 1, preset=preset)
        fade.build(len(a), len(b), PCM)
        return b"".join([part async for part in fade.apply(a, head(), PCM)])

    original = await mix("standard")
    monkeypatch.setattr(fades, "build_dj_crossfade_filter", lambda *_: "unknown_dj_filter")
    assert await mix("echo_out") == original
    assert "using standard crossfade" in caplog.text


@pytest.mark.parametrize("seconds", [3, 8, 15])
async def test_bass_swap_follows_full_overlap(seconds: int) -> None:
    """Isolate each bass line in one channel and measure the real FFmpeg envelope."""
    fmt = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=8000, bit_depth=32, channels=2
    )
    frames = fmt.sample_rate * seconds
    tone = 0.3 * np.sin(2 * np.pi * 50 * np.arange(frames) / fmt.sample_rate)
    stereo = np.column_stack((tone, np.zeros_like(tone))).astype("<f4")
    a, b = stereo.tobytes(), stereo[:, ::-1].tobytes()
    fade = StandardCrossFade(logging.getLogger(__name__), seconds, preset="club_bass_swap")
    fade.build(len(a), len(b), fmt)
    output = b"".join([part async for part in fade.apply(a, b, fmt)])
    assert len(output) == len(a)
    samples = np.frombuffer(output, dtype="<f4").reshape(-1, 2)
    for position in (0.25, 0.5, 0.75):
        center = round(frames * position)
        # 80 ms contains four cycles of the 50 Hz tone.
        window = samples[center - 320 : center + 320]
        gain = np.sqrt(np.mean(window**2, axis=0))
        incoming = np.sin(np.pi * np.clip(3 * position - 1, 0, 1) / 2) ** 2
        assert gain.sum() == pytest.approx(0.3 / np.sqrt(2), rel=0.06)
        assert gain[1] / gain.sum() == pytest.approx(incoming, abs=0.025)
    assert fade.preset == "club_bass_swap"


async def test_bass_swap_keeps_the_crossover_frequency() -> None:
    """The bass and treble of a single tone must add back together at 250 Hz."""
    t = np.arange(PCM.sample_rate * 3) / PCM.sample_rate
    signal = np.repeat(0.3 * np.sin(2 * np.pi * 250 * t), 2).astype("<f4")
    pcm = signal.tobytes()
    fade = StandardCrossFade(logging.getLogger(__name__), 3, preset="club_bass_swap")
    fade.build(len(pcm), len(pcm), PCM)
    output = b"".join([part async for part in fade.apply(pcm, pcm, PCM)])
    samples = np.frombuffer(output, dtype="<f4")
    assert len(samples) == len(signal)
    assert np.std(samples) == pytest.approx(np.std(signal), rel=0.03)
    assert fade.preset == "club_bass_swap"


@pytest.mark.parametrize(
    ("a", "b", "sync", "expected", "ratio"),
    [
        (100, 94, True, "club_bass_swap", 1.06),
        (100, 106, True, "club_bass_swap", 100 / 106),
        (100, 105, False, "club_bass_swap", 1),
        (100, 106.1, True, "club_bass_swap", 1),
        (100, 112, True, "club_bass_swap", 1),
        (100, 112.1, True, "echo_out", 1),
        (100, 120, True, "echo_out", 1),
        (100, 120.1, True, "quick_cut", 1),
        (128, 64, True, "club_bass_swap", 1),
        (64, 128, True, "club_bass_swap", 1),
        (126, 60, True, "club_bass_swap", 1.05),
        (None, 128, True, "standard", 1),
        (128, None, True, "standard", 1),
        (0, 128, True, "standard", 1),
        (128, float("nan"), True, "standard", 1),
    ],
)
def test_adaptive_transition_matrix(
    a: float | None, b: float | None, sync: bool, expected: str, ratio: float
) -> None:
    """Compare normalized tempos, including exact threshold boundaries."""
    preset, actual = select_adaptive_transition(a, b, "standard", sync)
    assert preset == expected
    assert actual == pytest.approx(ratio)


@pytest.mark.parametrize(("ratio", "expected"), [(0.75, "0.9400"), (1.2, "1.0600")])
def test_sync_clamp(ratio: float, expected: str) -> None:
    """Direct filter calls cannot bypass either tempo limit."""
    graph = build_dj_crossfade_filter(2, "club_bass_swap", ratio)
    assert f"[1:a]atempo={expected}," in graph
    assert "atrim=duration=2,asplit" in graph
    assert "atempo" not in build_dj_crossfade_filter(2, "echo_out", ratio)


@pytest.mark.parametrize("ratio", [1.05, 0.96])
async def test_atempo_real_render(ratio: float) -> None:
    """Render the overlap and check its exact media-time handoff to the body."""
    a = _tone(0)
    b = _tone(1) * 2
    fade = StandardCrossFade(
        logging.getLogger(__name__), 2, preset="club_bass_swap", tempo_ratio=ratio
    )
    fade.build(len(a), len(b), PCM)
    consumed = round(2 * PCM.sample_rate * ratio) * 8
    rendered = b"".join([part async for part in fade.apply(a, b, PCM)])
    assert fade.preset == "club_bass_swap"
    assert len(rendered) == len(a) + len(b) - consumed
    assert rendered[len(a) :] == b[consumed:]
    assert fade.timing_info.fadein_tempo_adjustment == pytest.approx(2 * (ratio - 1))
    samples = np.frombuffer(rendered[: len(a)], dtype="<f4")
    assert np.isfinite(samples).all()
    assert np.std(samples[-4410:]) > 0.05


@pytest.mark.parametrize("available", [True, False])
async def test_adaptive_mixer_uses_existing_rows(available: bool) -> None:
    """BPM alone is enough. An unavailable row uses the user's chosen preset."""
    streams = MagicMock()
    streams.logger = logging.getLogger(__name__)
    streams.mass.config.get_raw_core_config_value.return_value = True
    getter = AsyncMock(side_effect=[MagicMock(bpm=126), MagicMock(bpm=120) if available else None])
    streams.audio_analysis.get_audio_analysis = getter
    mixer = SmartFadesMixer(streams)
    fade = await mixer.build(
        MagicMock(item_id="b", provider="p"),
        MagicMock(item_id="a", provider="p"),
        PCM,
        2,
        CrossfadeMode.SMART_CROSSFADE,
        _tone(0),
        len(_tone(1)),
        preset="echo_out",
    )
    assert isinstance(fade, StandardCrossFade)
    assert fade.preset == ("club_bass_swap" if available else "echo_out")
    assert fade.tempo_ratio == (1.05 if available else 1)
    assert [call.args for call in getter.await_args_list] == [("a", "p"), ("b", "p")]
    assert all(
        call.kwargs["priority"] == (SMART_FADES_ANALYSIS_DOMAIN,) for call in getter.await_args_list
    )


@pytest.mark.parametrize("ratio", [0.94, 1.06])
async def test_tempo_failure_replays_standard_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, ratio: float
) -> None:
    """The retry must not stretch, duplicate, or drop the post-overlap audio."""
    monkeypatch.setattr(fades, "build_dj_crossfade_filter", lambda *_: "unknown_dj_filter")
    a, b = _tone(0), _tone(1) * 2
    fade = StandardCrossFade(
        logging.getLogger(__name__), 2, preset="club_bass_swap", tempo_ratio=ratio
    )
    fade.build(len(a), len(b), PCM)
    result = b"".join([part async for part in fade.apply(a, b, PCM)])
    assert caplog.text.count("using standard crossfade") == 1
    assert fade.tempo_ratio == 1
    assert result[len(a) :] == b[fade.incoming_size :]


async def test_bass_handoff_finishes_on_incoming_bar() -> None:
    """Keep A's kick early and let B take the chosen downbeat without a second kick."""
    row = AudioAnalysisData(downbeats=[0.1, 2.1, 4.1, 6.1, 8.1])
    assert bass_handoff(8, row) == 6.1
    assert bass_handoff(8, row, 2.0) == pytest.approx(6.1)
    assert bass_handoff(8, None) is None
    assert bass_handoff(8, row, 9.0) is None
    fmt = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=8000, bit_depth=32, channels=2
    )
    t = np.arange(64000) / 8000
    tone = 0.4 * np.sin(2 * np.pi * 70 * t)
    a = np.column_stack((tone, np.zeros_like(tone))).astype("<f4")
    fade = StandardCrossFade(logging.getLogger(__name__), 8, preset="club_bass_swap")
    fade.build(a.nbytes, a.nbytes, fmt)
    fade.bass_handoff = bass_handoff(8, row)
    data = b"".join([part async for part in fade.apply(a.tobytes(), a[:, ::-1].tobytes(), fmt)])
    samples = np.frombuffer(data, dtype="<f4").reshape(-1, 2)
    assert samples.shape == a.shape
    assert np.max(np.abs(samples[24000:24800, 1])) < 0.005
    assert np.max(np.abs(samples[48800:49600, 0])) < 0.005
    assert np.std(samples[48800:49600, 1]) == pytest.approx(0.4 / np.sqrt(2), rel=0.02)
    assert np.max(np.abs(samples.sum(axis=1) - tone)) < 0.001
