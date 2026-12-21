"""Manual changes inside the decoder and mixer of a continuous stream."""

from __future__ import annotations

import asyncio
from array import array
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import AudioError, QueueEmpty

from music_assistant.constants import CONF_DJ_MODE_ENABLED
from music_assistant.controllers.streams import StreamsController
from music_assistant.controllers.streams.flow_skip import FlowLog
from music_assistant.controllers.streams.smart_fades.models import CrossfadeTimingInfo
from tests.controllers.streams.transition_rig import (
    SAMPLE_SIZE,
    TEST_PCM_FORMAT,
    flow_queue_item,
    install_lossless_mixer,
    two_track_flow_audio,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant.controllers.streams.audio import StreamsAudio


async def _rapid_skip(
    audio: StreamsAudio, mass: Any, queue: SimpleNamespace, target: SimpleNamespace
) -> None:
    """Reject live input and supersede two pending targets before any further PCM."""
    mass.config.get_raw_core_config_value.side_effect = lambda _, key, default: (
        True if key == CONF_DJ_MODE_ENABLED else default
    )
    mass.streams.mass = mass
    mass.streams.audio = audio
    data = mass.player_queues.queue_data.return_value
    data.queue = queue
    mass.player_queues.queue_data_or_none.return_value = data
    radio = flow_queue_item("radio", "Radio")
    radio.media_type = MediaType.RADIO
    assert not await StreamsController.trigger_flow_skip(
        mass.streams, queue.queue_id, cast("Any", radio)
    )
    for item in (flow_queue_item("x", "X"), flow_queue_item("y", "Y"), target):
        assert await StreamsController.trigger_flow_skip(
            mass.streams, queue.queue_id, cast("Any", item)
        )


@pytest.mark.parametrize("seconds", [1.5, 15.0])
async def test_manual_skip_mid_track(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """Multiple requests consume one exact tail, closing A before B starts in the same format."""
    first = flow_queue_item("a", "A")
    first.streamdetails.buffer.eof = False
    first.streamdetails.buffer.has_readers = False
    target = flow_queue_item("b", "B")
    audio, queue, mass = two_track_flow_audio(monkeypatch, next_item=None, load_next=QueueEmpty)
    data = mass.player_queues.queue_data.return_value
    monkeypatch.setattr(audio, "mark_new_playback", lambda _: None)
    monkeypatch.setattr(
        audio, "get_audio_buffer", AsyncMock(return_value=target.streamdetails.buffer)
    )
    window = min(8.0, seconds)
    mixer = install_lossless_mixer(
        monkeypatch, audio, CrossfadeTimingInfo(crossfade_duration=window)
    )
    closed: list[str] = []
    opened: list[str] = []

    async def items(item: SimpleNamespace, **kwargs: Any) -> AsyncGenerator[bytes]:
        assert kwargs["pcm_format"] is TEST_PCM_FORMAT
        opened.append(item.name)
        try:
            if item is first:
                yield b"0" * SAMPLE_SIZE
                for _ in range(int(seconds * 2)):
                    yield b"A" * (SAMPLE_SIZE // 2)
            else:
                assert closed == ["A"]
                yield b"B" * (10 * SAMPLE_SIZE)
        finally:
            closed.append(item.name)

    monkeypatch.setattr(audio, "get_queue_item_stream", items)
    stream = audio.get_queue_flow_stream(cast("Any", queue), cast("Any", first), TEST_PCM_FORMAT)
    assert await anext(stream) == b"0" * SAMPLE_SIZE
    log = data.flow_mode_stream_log
    assert isinstance(log, FlowLog)
    await _rapid_skip(audio, mass, queue, target)
    assert log.skip_event.is_set()
    output = bytearray()
    async for chunk in stream:
        output.extend(chunk)
    assert opened == closed == ["A", "B"]
    assert not log.skip_event.is_set()
    assert not log.running
    first.streamdetails.buffer.clear.assert_awaited_once()
    assert first.streamdetails.duration == 300
    assert log[0].seconds_streamed == first.streamdetails.seconds_streamed == 1 + window
    assert log[1].seek_position == window
    mixer.build.assert_awaited_once()
    assert mixer.mixes == [None]
    assert mixer.build.await_args is not None
    assert mixer.build.await_args.kwargs["fade_out_data"] == b"A" * int(window * SAMPLE_SIZE)
    assert output == b"A" * int(window * SAMPLE_SIZE) + b"B" * (10 * SAMPLE_SIZE)
    assert not await StreamsController.trigger_flow_skip(
        mass.streams, queue.queue_id, cast("Any", target)
    )


@pytest.mark.parametrize("blocked", [False, True])
async def test_abort_manual_transition(blocked: bool) -> None:
    """A stop releases both an in-flight decoder read and one waiting for its consumer."""
    log = FlowLog("session")
    closed = asyncio.Event()
    started = asyncio.Event()

    async def decoder() -> AsyncGenerator[bytes]:
        try:
            yield b"audio"
            started.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    stream = log.read(decoder())
    assert await anext(stream) == b"audio"
    log.request(cast("Any", flow_queue_item("b", "B")), 5)
    if blocked:
        read = asyncio.ensure_future(anext(stream))
        await started.wait()
        assert await log.abort_skip()
        assert read.cancelled()
    else:
        assert await log.abort_skip()
    assert closed.is_set()
    await stream.aclose()


@pytest.mark.parametrize("cue", [0, 30])
async def test_failed_skip_target_ends_flow(monkeypatch: pytest.MonkeyPatch, cue: int) -> None:
    """A selected source which fails to open ends the stream without retrying forever."""
    first = flow_queue_item("a", "A")
    first.streamdetails.buffer.eof = False
    target = flow_queue_item("b", "B")
    audio, queue, mass = two_track_flow_audio(monkeypatch, next_item=None, load_next=QueueEmpty)
    prepare = AsyncMock(side_effect=AudioError("unavailable"))
    monkeypatch.setattr(audio, "mark_new_playback", lambda _: None)
    monkeypatch.setattr(audio, "get_audio_buffer", prepare)

    async def items(*_args: Any, **_kwargs: Any) -> AsyncGenerator[bytes]:
        yield b"A" * SAMPLE_SIZE
        yield b"B" * SAMPLE_SIZE

    monkeypatch.setattr(audio, "get_queue_item_stream", items)
    stream = audio.get_queue_flow_stream(cast("Any", queue), cast("Any", first), TEST_PCM_FORMAT)
    await anext(stream)
    log = mass.player_queues.queue_data.return_value.flow_mode_stream_log
    log.request(target, 5, cue)
    async for _ in stream:
        pass
    if cue:
        mass.player_queues.restart_failed_cue.assert_called_once_with(target, cue, log)
    else:
        mass.player_queues.restart_failed_cue.assert_not_called()
    prepare.assert_awaited_once()
    assert not log.running


async def test_manual_tail_reaches_the_real_mixer_in_full(monkeypatch: pytest.MonkeyPatch) -> None:
    """A short manual window must not lose 200 ms to the natural ending silence trim."""
    first = flow_queue_item("a", "A")
    first.streamdetails.buffer.eof = False
    target = flow_queue_item("b", "B")
    with monkeypatch.context() as rig:
        audio, queue, mass = two_track_flow_audio(rig, next_item=None, load_next=QueueEmpty)
    monkeypatch.setattr(audio, "mark_new_playback", lambda _: None)
    monkeypatch.setattr(
        audio, "get_audio_buffer", AsyncMock(return_value=target.streamdetails.buffer)
    )

    async def items(item: SimpleNamespace, **_kwargs: Any) -> AsyncGenerator[bytes]:
        if item is first:
            yield b"0" * SAMPLE_SIZE
            yield array("h", [12000, 12000, -12000, -12000] * 6000).tobytes()
        else:
            yield array("h", [-12000, -12000, 12000, 12000] * 40000).tobytes()

    monkeypatch.setattr(audio, "get_queue_item_stream", items)
    stream = audio.get_queue_flow_stream(cast("Any", queue), cast("Any", first), TEST_PCM_FORMAT)
    await anext(stream)
    log = mass.player_queues.queue_data.return_value.flow_mode_stream_log
    log.request(target, 5)
    samples = array("h")
    async for chunk in stream:
        samples.frombytes(chunk)
    assert len(samples) == 160000
    assert samples[0] > 10000
    assert abs(samples[12000]) < 500
    assert samples[23996] < -10000
    assert log[1].seek_position == 1.5


async def test_manual_skip_with_cue_point_keeps_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the final request opens, with the overlap clock starting on its first frame."""
    first = flow_queue_item("a", "A")
    first.streamdetails.buffer.eof = False
    first.streamdetails.buffer.has_readers = False
    target = flow_queue_item("b", "B", 40)
    target.streamdetails.allow_seek = True
    with monkeypatch.context() as rig:
        audio, queue, mass = two_track_flow_audio(rig, next_item=None, load_next=QueueEmpty)
    monkeypatch.setattr(audio, "mark_new_playback", lambda _: None)
    prepare = AsyncMock(return_value=target.streamdetails.buffer)
    monkeypatch.setattr(audio, "get_audio_buffer", prepare)
    mass.config.get_raw_core_config_value.side_effect = lambda _, key, default: (
        True if key == CONF_DJ_MODE_ENABLED else default
    )
    mass.streams.mass = mass
    mass.streams.audio = audio
    data = mass.player_queues.queue_data.return_value
    data.queue = queue
    mass.player_queues.queue_data_or_none.return_value = data

    async def items(item: SimpleNamespace, **kwargs: Any) -> AsyncGenerator[bytes]:
        if item is first:
            yield b"0" * SAMPLE_SIZE
            yield array("h", [12000, 12000, -12000, -12000] * 6000).tobytes()
        else:
            assert item is target
            assert kwargs["seek_position"] == 30
            assert kwargs["exact_seek"]
            yield array("h", [-12000, -12000, 12000, 12000] * 40000).tobytes()

    monkeypatch.setattr(audio, "get_queue_item_stream", items)
    stream = audio.get_queue_flow_stream(cast("Any", queue), cast("Any", first), TEST_PCM_FORMAT)
    await anext(stream)
    log = data.flow_mode_stream_log
    previous = flow_queue_item("c", "C")
    previous.streamdetails.allow_seek = True
    for item, cue in ((previous, 13), (target, 7), (target, 30)):
        assert await StreamsController.trigger_flow_skip(
            mass.streams, queue.queue_id, cast("Any", item), seek_position=cue
        )
    samples = array("h")
    async for chunk in stream:
        samples.frombytes(chunk)
    prepare.assert_awaited_once_with(target, seek_position_ms=30000, reason="manual_skip")
    assert len(samples) == 160000
    assert samples[0] > 10000
    assert abs(samples[12000]) < 500
    assert samples[23996] < -10000
    assert log[0].seconds_streamed == 1
    assert log[1].seek_position == target.streamdetails.seek_position == 30
    assert log[1].seconds_streamed == 10
    assert target.streamdetails.duration == 40
    assert log.target_seek_position == 0
    assert not log.skip_event.is_set()


@pytest.mark.parametrize(
    "reason", ["end", "short", "boundary", "unknown", "live", "radio", "denied"]
)
async def test_cue_point_past_duration_falls_back(
    monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """Invalid or unsupported seeks leave the active decoder and any pending cue alone."""
    audio, queue, mass = two_track_flow_audio(monkeypatch, next_item=None, load_next=QueueEmpty)
    data = mass.player_queues.queue_data.return_value
    data.queue = queue
    data.flow_mode_stream_log = log = FlowLog(data.session_id)
    log.current = cast("Any", flow_queue_item("a", "A"))
    mass.player_queues.queue_data_or_none.return_value = data
    mass.config.get_raw_core_config_value.side_effect = lambda _, key, default: (
        True if key == CONF_DJ_MODE_ENABLED else default
    )
    mass.streams.mass = mass
    mass.streams.audio = audio
    target = flow_queue_item("b", "B", 40)
    target.streamdetails.allow_seek = reason != "denied"
    target.streamdetails.is_realtime = reason == "live"
    if reason == "unknown":
        target.streamdetails.duration = None
    if reason == "radio":
        target.media_type = MediaType.RADIO
    position = {"end": 40, "short": 38, "boundary": 37}.get(reason, 10)
    log.request(cast("Any", target), 5, 5)
    assert not await StreamsController.trigger_flow_skip(
        mass.streams, queue.queue_id, cast("Any", target), seek_position=position
    )
    assert log.target_seek_position == 5
    await log.abort_skip()
    assert log.take_target() == (None, 0)
