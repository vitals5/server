"""Plan and render manual transitions using only cached Smart Fades data."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import CrossfadeMode

from music_assistant.controllers.streams.smart_fades.fades import SmartCrossFade, StandardCrossFade
from music_assistant.controllers.streams.smart_fades.mixer import SmartFadesMixer
from music_assistant.controllers.streams.smart_fades.window import analysis_window
from music_assistant.models.audio_analysis import AudioAnalysisData
from tests.controllers.streams.transition_rig import SAMPLE_SIZE, TEST_PCM_FORMAT


def track(offset: float = 0) -> AudioAnalysisData:
    """Return a steady grid followed by a silent outro far from our cut."""
    beats = [offset + i / 2 for i in range(360)]
    return AudioAnalysisData(
        duration=180,
        bpm=120,
        beats=beats,
        downbeats=beats[::4],
        beats_per_bar=4,
        key="C",
        mode="major",
        rms_energy=[0.6] * 1500 + [0.0] * 300,
        vocal_activity=[0.0] * 600 + [0.9] * 30 + [0.0] * 1170,
        band_rms_low=[0.5] * 1800,
    )


def test_analysis_window_keeps_original_timing() -> None:
    """Crop the full-track envelopes and retain the original cached row."""
    source = track()
    view = analysis_window(source, 59, 69)
    assert view.duration == 10
    assert view.downbeats == [1, 3, 5, 7, 9]
    assert view.vocal_activity == [0.0] * 180 + [0.9] * 540 + [0.0] * 1080
    assert view.rms_energy == [0.6] * 1800
    assert source.duration == 180
    assert source.vocal_activity
    assert source.vocal_activity[600] == 0.9
    assert source.rms_energy
    assert source.rms_energy[-1] == 0


@pytest.mark.parametrize("seconds", [8, 12])
@pytest.mark.parametrize("cue", [0, 31])
async def test_manual_skip_plans_against_current_beats(seconds: int, cue: int) -> None:
    """The native planner sees the live tail rather than the silent natural ending."""
    streams = MagicMock()
    streams.logger = logging.getLogger(__name__)
    a, b = track(), track(0.25)
    streams.audio_analysis.get_audio_analysis = AsyncMock(side_effect=[a, b])
    mixer = SmartFadesMixer(streams)
    pcm = b"\x00\x20\x00\xe0" * (8000 * seconds)
    fade = await mixer.build(
        MagicMock(),
        MagicMock(),
        TEST_PCM_FORMAT,
        seconds,
        CrossfadeMode.SMART_CROSSFADE,
        pcm,
        len(pcm),
        manual_skip=True,
        manual_end=75,
        cue_position=cue,
    )
    assert isinstance(fade, SmartCrossFade)
    assert fade.plan is not None
    if cue:
        assert fade.plan.fadein_trim_start is None
        assert fade.timing_info.fadein_trimmed_duration == 0
        assert fade.fade_in_analysis.duration == 149
        assert fade.fade_in_analysis.downbeats
        assert fade.fade_in_analysis.downbeats[0] == 1.25
        assert b.downbeats
        assert b.downbeats[0] == 0.25
    assert fade.fade_out_analysis.duration == 75
    assert fade.fade_out_beats[0] == 0
    assert fade.fade_out_beats[-1] <= seconds
    assert a.duration == 180
    rendered = b"".join([part async for part in mixer.mix(fade, pcm, pcm, TEST_PCM_FORMAT)])
    assert rendered
    assert any(rendered)
    timing = fade.timing_info
    assert len(rendered) / SAMPLE_SIZE == pytest.approx(
        timing.pre_crossfade_duration + seconds - timing.fadein_trimmed_duration, abs=0.001
    )


@pytest.mark.parametrize("seconds", [1, 8])
async def test_missing_grid_preserves_manual_tail(seconds: int) -> None:
    """Neither a short tail nor a missing analysis should lose the last 200 ms."""
    streams = MagicMock()
    streams.logger = logging.getLogger(__name__)
    lookup = streams.audio_analysis.get_audio_analysis = AsyncMock(return_value=None)
    mixer = SmartFadesMixer(streams)
    pcm = bytes(SAMPLE_SIZE * seconds)
    fade = await mixer.build(
        MagicMock(),
        MagicMock(),
        TEST_PCM_FORMAT,
        8,
        CrossfadeMode.SMART_CROSSFADE,
        pcm,
        len(pcm),
        manual_skip=True,
        manual_end=75,
    )
    assert isinstance(fade, StandardCrossFade)
    assert fade.crossfade_size == len(pcm)
    assert lookup.await_count == (2 if seconds == 8 else 0)
