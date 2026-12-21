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


@pytest.mark.parametrize("manual", [False, True])
async def test_quick_cut_skips_intro_and_limits_peaks(
    monkeypatch: pytest.MonkeyPatch, *, manual: bool
) -> None:
    """The actual mixer must keep a 1.5 s blend, 200 ms preroll and the media clock."""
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
        CONF_CROSSFADE_DURATION: 8,
        CONF_DJ_TRANSITION_PRESET: "quick_cut",
        CONF_DJ_INTRO_SKIP_MODE: "quiet_intro",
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
    assert log[1].seek_position == pytest.approx(9.3)
    assert log[1].seconds_streamed == pytest.approx(30.7)
    assert target.streamdetails.duration == pytest.approx(40)
    if manual:
        assert len(first_part) == SAMPLE_SIZE
        assert len(output) == round(32.2 * SAMPLE_SIZE)
        mix = np.frombuffer(output[: round(1.5 * SAMPLE_SIZE)], dtype="<i2")
        assert 30000 < np.max(np.abs(mix)) <= 31131
