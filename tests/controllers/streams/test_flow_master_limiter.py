"""The optional limiter protects the mix and the final continuous output."""

from __future__ import annotations

import logging
import math
from array import array
from typing import Any
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams import StreamsController
from music_assistant.controllers.streams.constants import FLOW_MASTER_LIMITER
from music_assistant.controllers.streams.smart_fades.fades import StandardCrossFade

PCM = AudioFormat(content_type=ContentType.PCM_F32LE, sample_rate=48000, bit_depth=32, channels=1)


def _tone(gain: float) -> bytes:
    """Return one second of floating point PCM, preserving peaks above full scale."""
    return array("f", (gain * math.sin(math.tau * i / 48) for i in range(48000))).tobytes()


@pytest.mark.parametrize(("enabled", "item_id"), [(True, None), (False, None), (True, "item")])
async def test_flow_output_limits_only_when_enabled(enabled: bool, item_id: str | None) -> None:
    """Two identical full-scale tones sum to twice full scale at the output."""
    ctrl: Any = StreamsController.__new__(StreamsController)
    ctrl.mass = MagicMock()
    ctrl.mass.config.get_raw_core_config_value.return_value = enabled
    ctrl.audio = MagicMock()
    ctrl.audio.get_player_output_plan.return_value.filter_params = []
    ctrl.audio.get_live_dsp_stream.side_effect = lambda audio_input, output_plan, *_args, **_kw: (
        audio_input,
        output_plan.filter_params,
    )
    pcm = _tone(2)

    async def source() -> Any:
        yield pcm

    stream = ctrl._player_encode(
        source(),
        MagicMock(),
        PCM,
        PCM,
        queue_id="q",
        session_id="s",
        queue_item_id=item_id,
        pacing_args=[],
    )
    output = b"".join([part async for part in stream])
    assert len(output) == len(pcm)
    assert ctrl.audio.get_player_output_plan.return_value.filter_params == []
    if enabled and item_id is None:
        peak = max(map(abs, array("f", output)))
        assert 0.94 < peak <= 0.950001
    else:
        assert output == pcm


async def test_limit_crossfade_before_pcm_conversion() -> None:
    """Preserve overlap length and contain the equal-power midpoint peak."""
    pcm = _tone(1)
    fade = StandardCrossFade(logging.getLogger(__name__), 1)
    fade.build(len(pcm), len(pcm), PCM)
    assert FLOW_MASTER_LIMITER not in ";".join(fade._mix_ffmpeg_args(PCM, 9))
    fade.master_limiter = True
    output = b"".join([part async for part in fade.apply(pcm, pcm, PCM)])
    assert len(output) == len(pcm)
    assert 0.94 < max(map(abs, array("f", output))) <= 0.950001


@pytest.mark.parametrize(("enabled", "item_id"), [(True, None), (False, None), (True, "item")])
def test_player_encode_appends_limiter_without_mutating_plan(
    enabled: bool, item_id: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Attach FLOW_MASTER_LIMITER only to flow encodes without mutating the DSP plan."""
    ctrl: Any = StreamsController.__new__(StreamsController)
    ctrl.mass = MagicMock()
    ctrl.mass.config.get_raw_core_config_value.return_value = enabled
    ctrl.audio = MagicMock()
    plan_filters: list[str] = []
    ctrl.audio.get_player_output_plan.return_value.filter_params = plan_filters
    ctrl.audio.get_live_dsp_stream.side_effect = lambda audio_input, output_plan, *_args, **_kw: (
        audio_input,
        output_plan.filter_params,
    )
    captured: dict[str, Any] = {}

    def _fake_ffmpeg(**kwargs: Any) -> str:
        captured.update(kwargs)
        return "stream"

    monkeypatch.setattr(
        "music_assistant.controllers.streams.controller.get_ffmpeg_stream", _fake_ffmpeg
    )

    async def source() -> Any:
        yield b""

    result = ctrl._player_encode(
        source(),
        MagicMock(),
        PCM,
        PCM,
        queue_id="q",
        session_id="s",
        queue_item_id=item_id,
        pacing_args=[],
    )
    assert result == "stream"
    assert plan_filters == []
    expected = [FLOW_MASTER_LIMITER] if enabled and item_id is None else []
    assert captured["filter_params"] == expected


def test_crossfade_ffmpeg_args_include_limiter_only_when_enabled() -> None:
    """Append FLOW_MASTER_LIMITER to the filter graph only when master_limiter is set."""
    pcm = _tone(1)
    fade = StandardCrossFade(logging.getLogger(__name__), 1)
    fade.build(len(pcm), len(pcm), PCM)
    assert FLOW_MASTER_LIMITER not in ";".join(fade._mix_ffmpeg_args(PCM, 9))
    fade.master_limiter = True
    assert f",{FLOW_MASTER_LIMITER}" in ";".join(fade._mix_ffmpeg_args(PCM, 9))
