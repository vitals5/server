"""Cross-feature checks for the combined continuous playback pipeline."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import numpy as np
import pytest
from music_assistant_models.errors import QueueEmpty

from music_assistant.constants import (
    CONF_CROSSFADE_DURATION,
    CONF_DJ_INTRO_SKIP_MODE,
    CONF_DJ_TRANSITION_PRESET,
    CONF_FLOW_MASTER_LIMITER,
)
from music_assistant.controllers.streams import StreamsController
from tests.controllers.streams.transition_rig import (
    SAMPLE_SIZE,
    TEST_PCM_FORMAT,
    flow_queue_item,
    two_track_flow_audio,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


@pytest.mark.parametrize("mode", ["quiet_intro", "drum_beat"])
@pytest.mark.parametrize(
    ("manual", "preset", "duration"),
    [
        (False, "quick_cut", 8),
        (True, "quick_cut", 8),
        (True, "club_bass_swap", 3),
        (True, "club_bass_swap", 12),
    ],
)
async def test_preset_skips_intro_and_limits_peaks(
    monkeypatch: pytest.MonkeyPatch, mode: str, preset: str, duration: int, *, manual: bool
) -> None:
    """The configured transition must keep the 200 ms preroll and media clock."""
    first = flow_queue_item("a", "A", 40)
    first.streamdetails.buffer.eof = not manual
    first.streamdetails.buffer.has_readers = False
    target = flow_queue_item("b", "B", 40)
    with monkeypatch.context() as rig:
        audio, queue, mass = two_track_flow_audio(
            rig,
            next_item=None if manual else target,
            load_next=[QueueEmpty] if manual else [target, QueueEmpty],
        )
    monkeypatch.setattr(audio, "mark_new_playback", lambda _: None)
    monkeypatch.setattr(
        audio, "get_audio_buffer", AsyncMock(return_value=target.streamdetails.buffer)
    )
    settings = {
        CONF_CROSSFADE_DURATION: duration,
        CONF_DJ_TRANSITION_PRESET: preset,
        CONF_DJ_INTRO_SKIP_MODE: mode,
        CONF_FLOW_MASTER_LIMITER: True,
    }
    mass.config.get_raw_core_config_value.side_effect = lambda _core, key, default: settings.get(
        key, default
    )
    mass.streams.mass = mass
    mass.streams.audio = audio
    data = mass.player_queues.queue_data.return_value
    data.queue = queue
    mass.player_queues.queue_data_or_none.return_value = data
    tone = np.repeat((32500 * np.sin(np.arange(8000) * np.pi / 8)).astype("<i2"), 2).tobytes()

    async def items(item: SimpleNamespace, **_kwargs: Any) -> AsyncGenerator[bytes]:
        if item is first:
            for _ in range(40):
                yield tone
        elif mode == "drum_beat":
            # A loud opening followed by 120 BPM kicks. The level-based
            # mode would keep the entire intro on this input.
            keys = np.frombuffer(tone, dtype="<i2") * 0.3
            for _ in range(8):
                yield keys.astype("<i2").tobytes()
            t = np.arange(4000) / 8000
            kicks = np.tile(np.repeat(18000 * np.sin(2 * np.pi * 65 * t) * np.exp(-18 * t), 2), 2)
            for _ in range(32):
                yield (keys + kicks).astype("<i2").tobytes()
        else:
            yield bytes(8 * SAMPLE_SIZE)
            for _ in range(32):
                yield tone

    monkeypatch.setattr(audio, "get_queue_item_stream", items)
    stream = audio.get_queue_flow_stream(cast("Any", queue), cast("Any", first), TEST_PCM_FORMAT)
    first_part = await anext(stream)
    if manual:
        assert await StreamsController.trigger_flow_skip(
            mass.streams, queue.queue_id, cast("Any", target)
        )
    output = b"".join([part async for part in stream])
    log = data.flow_mode_stream_log
    assert len(log) == 2
    # The synthetic kick peaks one 20 ms hop after the keys-only section.
    skipped = 7.82 if mode == "drum_beat" else 7.8
    overlap = 1.5 if preset == "quick_cut" else duration
    assert log[1].seek_position == pytest.approx(skipped + overlap)
    assert log[1].seconds_streamed == pytest.approx(40 - skipped - overlap)
    assert target.streamdetails.duration == pytest.approx(40)
    if manual:
        assert len(first_part) == SAMPLE_SIZE
        assert len(output) == round((40 - skipped) * SAMPLE_SIZE)
        mix = np.frombuffer(output[: round(overlap * SAMPLE_SIZE)], dtype="<i2")
        assert 30000 < np.max(np.abs(mix)) <= 31131
