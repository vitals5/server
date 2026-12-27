"""Tests for the isolated live transition pipeline (radio and realtime sources)."""

from __future__ import annotations

import asyncio
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Self, cast
from unittest.mock import AsyncMock

import pytest
from music_assistant_models.enums import CrossfadeMode, MediaType
from music_assistant_models.errors import QueueEmpty

from music_assistant.constants import CONF_DJ_LIVE_TRANSITIONS, CONF_DJ_MODE_ENABLED
from music_assistant.controllers.streams import StreamsController
from music_assistant.controllers.streams.constants import FLOW_MASTER_LIMITER
from music_assistant.controllers.streams.controller import plays_as_flow
from music_assistant.controllers.streams.flow_skip import FlowLog
from music_assistant.controllers.streams.live_transition import (
    LiveTransitionOptions,
    LiveTransitionOutcome,
    _build_live_crossfade_filter,
    buffered_tail_handover,
    dual_stream_live_transition,
    effective_live_duration,
    is_endless_live_stream,
    is_live_source,
    is_single_stream_only,
    live_transitions_enabled,
    mix_live_overlap,
    requires_single_stream_handover,
)
from tests.controllers.streams.transition_rig import (
    SAMPLE_SIZE,
    TEST_PCM_FORMAT,
    flow_queue_item,
    install_flow_item_streams,
    install_lossless_mixer,
    reported_crossfade_modes,
    two_track_flow_audio,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


def _radio_item(item_id: str, name: str) -> SimpleNamespace:
    """Build an infinite live radio queue item (`duration=None`, `is_realtime=True`)."""
    item = flow_queue_item(item_id, name, duration=0)
    item.media_type = MediaType.RADIO
    item.duration = None
    item.streamdetails.media_type = MediaType.RADIO
    item.streamdetails.duration = None
    item.streamdetails.is_realtime = True
    item.streamdetails.allow_seek = False
    item.streamdetails.provider = f"radiobrowser--{item_id}"
    item.streamdetails.buffer = None
    item.streamdetails.queue_id = None
    item.uri = f"radiobrowser://radio/{item_id}"
    return item


def _noop(*_args: Any, **_kwargs: Any) -> None:
    """Ignore callbacks not asserted by this test."""


def _no_provider(_prov: str, *, return_unavailable: bool = True) -> None:
    """Return no provider regardless of lookup flags."""
    _ = return_unavailable


def _dual_with_concat_mix(
    source_a_stream: AsyncGenerator[bytes],
    initial_a_buffer: bytes,
    open_source_b: Any,
    close_source_a: Any,
    pcm_format: Any,
    duration: float,
    outcome: LiveTransitionOutcome,
    options: LiveTransitionOptions | None = None,
) -> AsyncGenerator[bytes]:
    """Run `dual_stream_live_transition` with the deterministic `_concat_mix` fake mixer."""
    return dual_stream_live_transition(
        source_a_stream,
        initial_a_buffer,
        open_source_b,
        close_source_a,
        pcm_format,
        duration,
        outcome,
        options=LiveTransitionOptions(
            mix_fn=_concat_mix,
            logger=options.logger if options else None,
        ),
    )


def _configure_live(mass: Any, *, enabled: bool, dj_mode: bool = True) -> None:
    """Configure `CONF_DJ_MODE_ENABLED` and `CONF_DJ_LIVE_TRANSITIONS` on a mocked mass."""
    values = {
        CONF_DJ_MODE_ENABLED: dj_mode,
        CONF_DJ_LIVE_TRANSITIONS: enabled,
    }
    mass.config.get_raw_core_config_value.side_effect = lambda _, key, default=None: values.get(
        key, default
    )
    mass.streams.mass = mass
    mass.player_queues.restore_failed_live_transition = _noop
    mass.get_provider = _no_provider


async def _concat_mix(
    fade_out_pcm: bytes | AsyncGenerator[bytes],
    fade_in_pcm: bytes | AsyncGenerator[bytes],
    _pcm_format: Any,
    _duration: float,
    **_kwargs: Any,
) -> AsyncGenerator[bytes]:
    """Deterministic fake mixer that consumes both finite overlaps without FFmpeg."""
    if isinstance(fade_out_pcm, bytes):
        if fade_out_pcm:
            yield b"M" * min(len(fade_out_pcm), SAMPLE_SIZE // 2)
    else:
        a_buf = bytearray()
        async for chunk in fade_out_pcm:
            a_buf.extend(chunk)
        if a_buf:
            yield b"M" * min(len(a_buf), SAMPLE_SIZE // 2)
    if isinstance(fade_in_pcm, bytes):
        if fade_in_pcm:
            yield b"N" * min(len(fade_in_pcm), SAMPLE_SIZE // 2)
    else:
        b_buf = bytearray()
        async for chunk in fade_in_pcm:
            b_buf.extend(chunk)
        if b_buf:
            yield b"N" * min(len(b_buf), SAMPLE_SIZE // 2)


def test_classification_and_duration_helpers() -> None:
    """Classify radio/realtime/unknown-length items and cap live overlap durations."""
    radio = _radio_item("r1", "Radio 1")
    track = flow_queue_item("t1", "Track 1", duration=180)
    track.streamdetails.media_type = MediaType.TRACK
    assert is_live_source(radio.streamdetails, radio.media_type)
    assert is_endless_live_stream(radio.streamdetails, radio.media_type)
    assert not is_live_source(track.streamdetails, track.media_type)
    assert not is_endless_live_stream(track.streamdetails, track.media_type)
    realtime_track = flow_queue_item("rt1", "Realtime Track", duration=180)
    realtime_track.streamdetails.media_type = MediaType.TRACK
    realtime_track.streamdetails.is_realtime = True
    assert is_live_source(realtime_track.streamdetails, realtime_track.media_type)
    assert not is_endless_live_stream(realtime_track.streamdetails, realtime_track.media_type)
    realtime_endless = flow_queue_item("rt2", "Realtime Endless", duration=0)
    realtime_endless.streamdetails.media_type = MediaType.TRACK
    realtime_endless.streamdetails.is_realtime = True
    realtime_endless.streamdetails.duration = None
    assert is_live_source(realtime_endless.streamdetails, realtime_endless.media_type)
    assert is_endless_live_stream(realtime_endless.streamdetails, realtime_endless.media_type)
    for bad_duration in (None, 0):
        unknown_track = flow_queue_item("ut1", "Unknown Duration", duration=0)
        unknown_track.streamdetails.media_type = MediaType.TRACK
        unknown_track.streamdetails.is_realtime = False
        unknown_track.streamdetails.duration = bad_duration
        assert is_live_source(unknown_track.streamdetails, unknown_track.media_type)
        assert not is_endless_live_stream(unknown_track.streamdetails, unknown_track.media_type)
    assert effective_live_duration(12.0, "standard") == 6.0
    assert effective_live_duration(12.0, "quick_cut") == 1.5
    assert effective_live_duration(4.0, "club_bass_swap") == 4.0

    solo_a = SimpleNamespace(provider="spotify--solo", data={"single_stream_only": True})
    solo_b = SimpleNamespace(provider="spotify--solo", data={})
    other = SimpleNamespace(provider="tidal--1", data={})
    assert is_single_stream_only(None, cast("Any", solo_a))
    assert requires_single_stream_handover(None, cast("Any", solo_a), cast("Any", solo_b))
    assert not requires_single_stream_handover(None, cast("Any", solo_a), cast("Any", other))


async def test_radio_to_track_transition(monkeypatch: pytest.MonkeyPatch) -> None:
    """Infinite radio stream blends cleanly onto a regular track with optional cue."""
    radio_a = _radio_item("r1", "Radio A")
    track_b = flow_queue_item("t2", "Track B", duration=240)
    track_b.streamdetails.media_type = MediaType.TRACK
    track_b.streamdetails.allow_seek = True
    track_b.streamdetails.provider = "library--t2"
    track_b.uri = "library://track/t2"
    audio, queue, mass = two_track_flow_audio(monkeypatch, next_item=None, load_next=QueueEmpty)
    _configure_live(mass, enabled=True)
    mass.streams.audio = audio
    data = mass.player_queues.queue_data.return_value
    data.queue = queue
    mass.player_queues.queue_data_or_none.return_value = data

    monkeypatch.setattr(audio, "mark_new_playback", lambda _: None)
    monkeypatch.setattr(
        audio, "get_audio_buffer", AsyncMock(return_value=track_b.streamdetails.buffer)
    )
    monkeypatch.setattr(
        "music_assistant.controllers.streams.audio.dual_stream_live_transition",
        _dual_with_concat_mix,
    )

    events: list[str] = []

    async def items(item: SimpleNamespace, **kwargs: Any) -> AsyncGenerator[bytes]:
        events.append(f"open:{item.name}")
        try:
            if item is radio_a:
                for _ in range(100):
                    yield b"R" * (SAMPLE_SIZE // 2)
                    await asyncio.sleep(0)
            else:
                assert kwargs["seek_position"] == 48
                assert kwargs["exact_seek"] is True
                for _ in range(8):
                    yield b"B" * SAMPLE_SIZE
        finally:
            events.append(f"close:{item.name}")

    monkeypatch.setattr(audio, "get_queue_item_stream", items)
    stream = audio.get_queue_flow_stream(cast("Any", queue), cast("Any", radio_a), TEST_PCM_FORMAT)
    first_chunk = await anext(stream)
    assert first_chunk == b"R" * (SAMPLE_SIZE // 2)
    assert radio_a.streamdetails.queue_id == queue.queue_id

    log = data.flow_mode_stream_log
    assert isinstance(log, FlowLog)
    assert await StreamsController.trigger_flow_skip(
        mass.streams, queue.queue_id, cast("Any", track_b), seek_position=48, transition_only=True
    )
    assert log.live_transition is True

    output = bytearray()
    async for chunk in stream:
        output.extend(chunk)

    assert "close:Radio A" in events
    assert "open:Track B" in events
    assert b"M" in output
    assert b"N" in output
    assert b"B" in output
    assert log[1].queue_item_id == "t2"
    assert log[1].seek_position == 48
    assert not log.running


async def test_track_to_radio_prebuffers_before_cut() -> None:
    """Source A continues yielding PCM during Radio B's startup delay before cutting."""
    timeline: list[str] = []
    radio_ready = asyncio.Event()

    async def source_a() -> AsyncGenerator[bytes]:
        for idx in range(20):
            timeline.append(f"a_chunk_{idx}")
            yield b"A" * (SAMPLE_SIZE // 4)
            await asyncio.sleep(0.05)

    async def open_radio_b() -> tuple[AsyncGenerator[bytes], float]:
        await asyncio.sleep(0.25)
        radio_ready.set()
        timeline.append("b_first_ready")

        async def _radio_b() -> AsyncGenerator[bytes]:
            yield b"B" * SAMPLE_SIZE
            yield b"B" * SAMPLE_SIZE
            yield b"B" * SAMPLE_SIZE

        return _radio_b(), 0.0

    closed_a = False

    async def close_a() -> None:
        nonlocal closed_a
        closed_a = True
        timeline.append("a_closed")

    outcome = LiveTransitionOutcome()
    chunks: list[bytes] = []
    async for chunk in dual_stream_live_transition(
        source_a(),
        b"",
        open_radio_b,
        close_a,
        TEST_PCM_FORMAT,
        2.0,
        outcome,
        options=LiveTransitionOptions(open_timeout=2.0, mix_fn=_concat_mix),
    ):
        chunks.append(chunk)
        if not radio_ready.is_set():
            timeline.append("yielded_a_before_b_ready")

    assert outcome.switched is True
    assert closed_a is True
    assert "yielded_a_before_b_ready" in timeline
    assert timeline.index("yielded_a_before_b_ready") < timeline.index("b_first_ready")
    assert timeline.index("b_first_ready") < timeline.index("a_closed")
    assert any(c.startswith(b"M") for c in chunks)
    assert outcome.next_stream is not None
    tail = b"".join([c async for c in outcome.next_stream])
    assert b"B" in tail


async def test_radio_to_radio_transition(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two infinite radio streams crossfade without NoneType errors and close Radio A."""
    radio_a = _radio_item("r1", "Radio A")
    radio_b = _radio_item("r2", "Radio B")
    audio, queue, mass = two_track_flow_audio(monkeypatch, next_item=None, load_next=QueueEmpty)
    _configure_live(mass, enabled=True)
    mass.streams.audio = audio
    data = mass.player_queues.queue_data.return_value
    data.queue = queue
    mass.player_queues.queue_data_or_none.return_value = data

    monkeypatch.setattr(audio, "mark_new_playback", lambda _: None)
    monkeypatch.setattr(
        "music_assistant.controllers.streams.audio.dual_stream_live_transition",
        _dual_with_concat_mix,
    )

    events: list[str] = []

    async def items(item: SimpleNamespace, **_kwargs: Any) -> AsyncGenerator[bytes]:
        events.append(f"open:{item.name}")
        try:
            if item is radio_a:
                for _ in range(100):
                    yield b"1" * (SAMPLE_SIZE // 2)
                    await asyncio.sleep(0)
            else:
                for _ in range(8):
                    yield b"2" * SAMPLE_SIZE
        finally:
            events.append(f"close:{item.name}")

    monkeypatch.setattr(audio, "get_queue_item_stream", items)
    stream = audio.get_queue_flow_stream(cast("Any", queue), cast("Any", radio_a), TEST_PCM_FORMAT)
    assert await anext(stream) == b"1" * (SAMPLE_SIZE // 2)

    log = data.flow_mode_stream_log
    assert isinstance(log, FlowLog)
    assert await StreamsController.trigger_flow_skip(
        mass.streams, queue.queue_id, cast("Any", radio_b), transition_only=True
    )

    output = bytearray()
    async for chunk in stream:
        output.extend(chunk)

    assert "close:Radio A" in events
    assert "open:Radio B" in events
    assert "close:Radio B" in events
    assert b"M" in output
    assert b"2" in output
    assert radio_b.streamdetails.queue_id == queue.queue_id


async def test_radio_open_timeout_keeps_source_a_alive() -> None:
    """A hanging target radio cancels after timeout and leaves Source A streaming."""
    cancelled_b = False

    async def source_a() -> AsyncGenerator[bytes]:
        for _ in range(8):
            yield b"A" * (SAMPLE_SIZE // 4)
            await asyncio.sleep(0.04)

    async def hanging_b() -> tuple[AsyncGenerator[bytes], float]:
        nonlocal cancelled_b
        try:
            await asyncio.sleep(10.0)
        except asyncio.CancelledError:
            cancelled_b = True
            raise

        async def _never() -> AsyncGenerator[bytes]:
            yield b""

        return _never(), 0.0

    closed_a = False

    async def close_a() -> None:
        nonlocal closed_a
        closed_a = True

    outcome = LiveTransitionOutcome()
    emitted = bytearray()
    async for chunk in dual_stream_live_transition(
        source_a(),
        b"",
        hanging_b,
        close_a,
        TEST_PCM_FORMAT,
        2.0,
        outcome,
        options=LiveTransitionOptions(open_timeout=0.18, mix_fn=_concat_mix),
    ):
        emitted.extend(chunk)

    assert outcome.switched is False
    assert outcome.source_a_closed is False
    assert closed_a is False
    assert cancelled_b is True
    assert len(emitted) > 0
    if outcome.pending_a_task is not None:
        await outcome.pending_a_task


async def test_single_stream_buffered_tail_handover() -> None:
    """Single-stream sources strictly close A before opening B and blend the buffered tail."""
    events: list[str] = []
    a_is_closed = False

    async def source_a() -> AsyncGenerator[bytes]:
        for _ in range(8):
            yield b"A" * (SAMPLE_SIZE // 4)

    async def close_a() -> None:
        nonlocal a_is_closed
        a_is_closed = True
        events.append("a_closed")

    async def open_b() -> tuple[AsyncGenerator[bytes], float]:
        if not a_is_closed:
            raise RuntimeError("Single-stream violation: B opened before A closed!")
        events.append("b_opened")

        async def _stream_b() -> AsyncGenerator[bytes]:
            yield b"B" * (SAMPLE_SIZE * 3)

        return _stream_b(), 0.0

    outcome = LiveTransitionOutcome()
    output = bytearray()
    async for chunk in buffered_tail_handover(
        source_a(),
        b"",
        open_b,
        close_a,
        TEST_PCM_FORMAT,
        2.0,
        outcome,
        options=LiveTransitionOptions(open_timeout=2.0, mix_fn=_concat_mix),
    ):
        output.extend(chunk)

    assert events == ["a_closed", "b_opened"]
    assert outcome.switched is True
    assert outcome.source_a_closed is True
    assert b"M" in output
    assert b"N" in output
    assert outcome.next_stream is not None
    tail = b"".join([c async for c in outcome.next_stream])
    assert b"B" in tail


async def test_live_transitions_disabled_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """With `dj_live_transitions=False`, legacy radio exclusion behavior stays 100% intact."""
    radio = _radio_item("r1", "Radio 1")
    track = flow_queue_item("t1", "Track 1", duration=180)
    track.streamdetails.media_type = MediaType.TRACK
    realtime_track = flow_queue_item("rt1", "Soloist Track", duration=180)
    realtime_track.streamdetails.media_type = MediaType.TRACK
    realtime_track.streamdetails.is_realtime = True

    audio, queue, mass = two_track_flow_audio(monkeypatch, next_item=None, load_next=QueueEmpty)
    _configure_live(mass, enabled=False)
    mass.streams.audio = audio
    data = mass.player_queues.queue_data.return_value
    data.queue = queue
    log = FlowLog(data.session_id)
    log.current = cast("Any", track)
    data.flow_mode_stream_log = log
    mass.player_queues.queue_data_or_none.return_value = data
    mass.streams.get_crossfade_mode = lambda _q: CrossfadeMode.STANDARD_CROSSFADE

    assert not await StreamsController.trigger_flow_skip(
        mass.streams, queue.queue_id, cast("Any", radio), transition_only=True
    )
    assert not await StreamsController.trigger_flow_skip(
        mass.streams, queue.queue_id, cast("Any", realtime_track), transition_only=True
    )
    proto = SimpleNamespace(flow_mode=True)
    proto_with_mass = SimpleNamespace(flow_mode=True, mass=mass)
    assert not plays_as_flow(cast("Any", proto), MediaType.RADIO, allow_radio=False)
    assert plays_as_flow(cast("Any", proto), MediaType.RADIO, allow_radio=True)
    assert not plays_as_flow(cast("Any", proto_with_mass), MediaType.RADIO)
    _configure_live(mass, enabled=True, dj_mode=True)
    assert plays_as_flow(cast("Any", proto_with_mass), MediaType.RADIO)
    assert not plays_as_flow(cast("Any", proto_with_mass), MediaType.RADIO, allow_radio=False)
    _configure_live(mass, enabled=False, dj_mode=True)
    assert plays_as_flow(cast("Any", proto_with_mass), MediaType.RADIO, allow_radio=True)
    assert audio._flow_stream_needs_restart(cast("Any", radio)) is True

    _configure_live(mass, enabled=True, dj_mode=False)
    assert live_transitions_enabled(mass) is False


@pytest.mark.parametrize("preset", ["standard", "club_bass_swap", "quick_cut", "echo_out"])
async def test_mix_live_overlap_real_ffmpeg_presets_and_limiter(preset: str) -> None:
    """Render every DJ transition preset with `FLOW_MASTER_LIMITER` through real FFmpeg."""
    duration = 1.0
    byte_len = round(duration * TEST_PCM_FORMAT.pcm_sample_size)
    frame_size = TEST_PCM_FORMAT.channels * (TEST_PCM_FORMAT.bit_depth // 8)
    byte_len -= byte_len % frame_size
    # Non-silent deterministic 16-bit PCM signal
    pcm_a = (b"\x00\x20\x00\x20" * (byte_len // 4))[:byte_len]
    pcm_b = (b"\x00\xe0\x00\xe0" * (byte_len // 4))[:byte_len]

    chunks = [
        chunk
        async for chunk in mix_live_overlap(
            pcm_a,
            pcm_b,
            TEST_PCM_FORMAT,
            duration,
            preset=preset,
            master_limiter=True,
        )
    ]
    mixed = b"".join(chunks)
    assert mixed
    assert len(mixed) % frame_size == 0


@pytest.mark.parametrize("seek_position", [0, 48])
async def test_radio_to_track_intro_scan_integration(
    monkeypatch: pytest.MonkeyPatch,
    seek_position: int,
) -> None:
    """Radio -> Track runs `intro_scan_for` when `seek_position == 0` and skips it on cue."""
    track_b = flow_queue_item("t2", "Track B", duration=240)
    track_b.streamdetails.media_type = MediaType.TRACK
    track_b.streamdetails.allow_seek = True
    track_b.streamdetails.provider = "library--t2"
    track_b.uri = "library://track/t2"
    audio, _queue, mass = two_track_flow_audio(monkeypatch, next_item=None, load_next=QueueEmpty)
    _configure_live(mass, enabled=True)
    monkeypatch.setattr(audio, "mark_new_playback", _noop)
    monkeypatch.setattr(
        audio, "get_audio_buffer", AsyncMock(return_value=track_b.streamdetails.buffer)
    )

    async def _track_stream(*_args: Any, **_kwargs: Any) -> AsyncGenerator[bytes]:
        yield b"B" * SAMPLE_SIZE

    monkeypatch.setattr(audio, "get_queue_item_stream", _track_stream)
    called_with: list[int] = []

    class _FakeIntro:
        skipped_seconds = 3.5

        def trim_intro_pcm(self, stream: AsyncGenerator[bytes], _fmt: Any) -> AsyncGenerator[bytes]:
            return stream

    def _fake_intro_scan(*_args: Any) -> _FakeIntro:
        called_with.append(seek_position)
        return _FakeIntro()

    monkeypatch.setattr(
        "music_assistant.controllers.streams.audio.intro_scan_for", _fake_intro_scan
    )
    stream, extra_seek = await audio._open_live_transition_target(
        cast("Any", track_b),
        target_is_live=False,
        live_cue=seek_position,
        target_speed=1.0,
        pcm_format=TEST_PCM_FORMAT,
        flow_session_id="sess-1",
    )
    await stream.aclose()
    if seek_position == 0:
        assert called_with == [0]
        assert extra_seek == 3.5
    else:
        assert called_with == []
        assert extra_seek == 0.0


async def test_unknown_duration_track_keeps_natural_flow_crossfade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-realtime tracks missing duration still crossfade and record measured length."""
    first = flow_queue_item("t1", "Track 1", duration=40)
    second = flow_queue_item("t2", "Track 2", duration=40)
    for item in (first, second):
        item.duration = None
        item.streamdetails.media_type = MediaType.TRACK
        item.streamdetails.duration = None
        item.streamdetails.is_realtime = False
        item.streamdetails.buffer.eof = True

    audio, queue, mass = two_track_flow_audio(
        monkeypatch,
        next_item=second,
        load_next=[second, QueueEmpty],
    )
    _configure_live(mass, enabled=False)
    mixer = install_lossless_mixer(monkeypatch, audio)
    install_flow_item_streams(monkeypatch, audio, {"t1": 40, "t2": 40})

    async for _chunk in audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first), TEST_PCM_FORMAT
    ):
        pass

    assert len(mixer.mixes) == 1
    assert mixer.build.await_count == 1
    assert (
        first.queue_item_id,
        CrossfadeMode.STANDARD_CROSSFADE,
    ) in reported_crossfade_modes(mass)
    assert (
        second.queue_item_id,
        CrossfadeMode.STANDARD_CROSSFADE,
    ) in reported_crossfade_modes(mass)
    assert first.streamdetails.duration is not None
    assert first.streamdetails.duration > 0
    assert second.streamdetails.duration is not None
    assert second.streamdetails.duration > 0


def test_live_crossfade_filter_is_causal() -> None:
    """Live crossfade graphs must stay causal (no areverse) and support limiter chaining."""
    bass_swap = _build_live_crossfade_filter(6.0, "club_bass_swap")
    assert "areverse" not in bass_swap
    assert "lowpass=f=250:p=2,lowpass=f=250:p=2" in bass_swap
    assert "highpass=f=250:p=2,highpass=f=250:p=2" in bass_swap
    assert bass_swap.endswith("amix=inputs=4:duration=longest:dropout_transition=0:normalize=0")
    assert f"{bass_swap},{FLOW_MASTER_LIMITER}".endswith(FLOW_MASTER_LIMITER)

    for preset in ("standard", "quick_cut", "echo_out"):
        graph = _build_live_crossfade_filter(2.0, preset)
        assert "areverse" not in graph
        assert "amix=" in graph

    with pytest.raises(ValueError, match="positive"):
        _build_live_crossfade_filter(0.0, "club_bass_swap")


async def test_dual_overlap_cancels_unconsumed_pending_a_and_closes_after_eof() -> None:
    """Cancel in-flight pending_a before closing Source A when seed already fills overlap."""
    events: list[str] = []
    source_a_waiting = asyncio.Event()

    async def _source_a() -> AsyncGenerator[bytes]:
        source_a_waiting.set()
        try:
            await asyncio.sleep(10.0)
            yield b"A" * SAMPLE_SIZE
        finally:
            events.append("source_a_closed_gen")

    source_a_gen = _source_a()
    initial_a = b"A" * (SAMPLE_SIZE * 2)  # Exceeds quick_cut (1.5s) overlap_bytes.

    async def _open_b() -> tuple[AsyncGenerator[bytes], float]:
        await source_a_waiting.wait()

        async def _stream_b() -> AsyncGenerator[bytes]:
            yield b"B" * (SAMPLE_SIZE * 2)

        return _stream_b(), 0.0

    async def _close_a() -> None:
        events.append("close_a_called")
        await source_a_gen.aclose()

    async def _recording_mix(
        fade_out_pcm: bytes | AsyncGenerator[bytes],
        fade_in_pcm: bytes | AsyncGenerator[bytes],
        _pcm_format: Any,
        _duration: float,
        **_kwargs: Any,
    ) -> AsyncGenerator[bytes]:
        assert not isinstance(fade_out_pcm, bytes)
        async for _chunk in fade_out_pcm:
            pass
        events.append("a_gen_drained")
        assert not isinstance(fade_in_pcm, bytes)
        async for _chunk in fade_in_pcm:
            pass
        yield b"M" * (SAMPLE_SIZE // 2)

    outcome = LiveTransitionOutcome()
    output = [
        chunk
        async for chunk in dual_stream_live_transition(
            source_a_gen,
            initial_a,
            _open_b,
            _close_a,
            TEST_PCM_FORMAT,
            1.5,
            outcome,
            options=LiveTransitionOptions(preset="quick_cut", mix_fn=_recording_mix),
        )
    ]

    assert outcome.switched is True
    assert output
    assert "source_a_closed_gen" in events
    assert "a_gen_drained" in events
    assert "close_a_called" in events
    assert events.index("a_gen_drained") < events.index("close_a_called")
    # The unconsumed pending_a pull task settles before close_a calls aclose().
    assert events.index("source_a_closed_gen") < events.index("close_a_called")


async def test_mix_live_overlap_watchdog_timeout_kills_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stalled FFmpeg hits read watchdog timeout, is killed, and falls back to Target B."""
    fake_procs: list[_StalledProcess] = []

    class _StalledProcess:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            self.killed = False
            self.closed = False
            self.returncode: int | None = None
            fake_procs.append(self)

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            self.closed = True

        def attach_stderr_reader(self, _task: asyncio.Task[None]) -> None:
            pass

        async def iter_stderr(self) -> AsyncGenerator[str]:
            empty: tuple[str, ...] = ()
            for line in empty:
                yield line

        async def read(self, _size: int) -> bytes:
            await asyncio.sleep(10.0)
            return b""

        async def write(self, _data: bytes) -> None:
            await asyncio.sleep(0)

        async def write_eof(self) -> None:
            await asyncio.sleep(0)

        async def kill(self) -> None:
            self.killed = True
            self.returncode = -9

        async def close(self) -> None:
            self.closed = True
            self.returncode = 0

    monkeypatch.setattr(
        "music_assistant.controllers.streams.live_transition.AsyncProcess",
        _StalledProcess,
    )

    with pytest.raises(TimeoutError):
        async for _chunk in mix_live_overlap(
            b"A" * SAMPLE_SIZE,
            b"B" * SAMPLE_SIZE,
            TEST_PCM_FORMAT,
            1.0,
            preset="club_bass_swap",
            read_timeout=0.05,
        ):
            pass

    assert len(fake_procs) == 1
    assert fake_procs[0].killed is True

    async def _source_a() -> AsyncGenerator[bytes]:
        yield b"A" * SAMPLE_SIZE

    async def _open_b() -> tuple[AsyncGenerator[bytes], float]:
        async def _stream_b() -> AsyncGenerator[bytes]:
            yield b"B" * (SAMPLE_SIZE * 2)

        return _stream_b(), 0.0

    async def _close_a() -> None:
        await asyncio.sleep(0)

    outcome = LiveTransitionOutcome()
    mix_with_short_timeout = partial(mix_live_overlap, read_timeout=0.05)
    async for _chunk in dual_stream_live_transition(
        _source_a(),
        b"",
        _open_b,
        _close_a,
        TEST_PCM_FORMAT,
        1.0,
        outcome,
        options=LiveTransitionOptions(preset="club_bass_swap", mix_fn=mix_with_short_timeout),
    ):
        pass

    assert len(fake_procs) == 2
    assert fake_procs[1].killed is True
    assert outcome.switched is True
    assert outcome.next_stream is not None
    tail = b"".join([chunk async for chunk in outcome.next_stream])
    assert b"B" in tail


def _track_target(item_id: str, name: str) -> SimpleNamespace:
    """Build a seekable regular track item for Radio -> Track tests."""
    item = flow_queue_item(item_id, name, duration=240)
    item.streamdetails.media_type = MediaType.TRACK
    item.streamdetails.allow_seek = True
    item.streamdetails.provider = f"library--{item_id}"
    item.uri = f"library://track/{item_id}"
    return item


async def _radio_then_track_items(item: SimpleNamespace, **_kwargs: Any) -> AsyncGenerator[bytes]:
    """Yield finite PCM chunks for radio and track test items."""
    if item.media_type == MediaType.RADIO:
        for _ in range(10):
            yield b"R" * (SAMPLE_SIZE // 2)
            await asyncio.sleep(0)
    else:
        yield b"B" * SAMPLE_SIZE


async def test_live_transition_claims_target_and_resets_mixing_skip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Claim Track B while preparing Radio -> Track and clear mixing_skip after switch."""
    radio_a = _radio_item("r1", "Radio A")
    track_b = _track_target("t2", "Track B")
    audio, queue, mass = two_track_flow_audio(monkeypatch, next_item=None, load_next=QueueEmpty)
    _configure_live(mass, enabled=True)
    mass.streams.audio = audio
    data = mass.player_queues.queue_data.return_value
    data.queue = queue
    mass.player_queues.queue_data_or_none.return_value = data

    claimed_in_get_buffer: list[bool] = []

    async def _get_buffer(item: Any, **_kwargs: Any) -> Any:
        claimed_in_get_buffer.append(audio.item_claimed(item))
        return track_b.streamdetails.buffer

    monkeypatch.setattr(audio, "mark_new_playback", _noop)
    monkeypatch.setattr(audio, "get_audio_buffer", _get_buffer)
    monkeypatch.setattr(audio, "get_queue_item_stream", _radio_then_track_items)
    monkeypatch.setattr(
        "music_assistant.controllers.streams.audio.dual_stream_live_transition",
        _dual_with_concat_mix,
    )

    stream = audio.get_queue_flow_stream(cast("Any", queue), cast("Any", radio_a), TEST_PCM_FORMAT)
    assert await anext(stream) == b"R" * (SAMPLE_SIZE // 2)

    log = data.flow_mode_stream_log
    assert isinstance(log, FlowLog)
    assert await StreamsController.trigger_flow_skip(
        mass.streams, queue.queue_id, cast("Any", track_b), transition_only=True
    )
    async for _chunk in stream:
        pass

    assert claimed_in_get_buffer == [True]
    assert log.mixing_skip is False
    assert audio.item_claimed(cast("Any", track_b)) is False


async def test_live_transition_resets_mixing_skip_on_error_and_supersede(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clear mixing_skip and release target claim on exception or session supersede."""
    audio, queue, mass = two_track_flow_audio(monkeypatch, next_item=None, load_next=QueueEmpty)
    _configure_live(mass, enabled=True)
    mass.streams.audio = audio
    data = mass.player_queues.queue_data.return_value
    data.queue = queue
    mass.player_queues.queue_data_or_none.return_value = data
    monkeypatch.setattr(audio, "mark_new_playback", _noop)
    monkeypatch.setattr(audio, "get_queue_item_stream", _radio_then_track_items)

    # Unexpected exception mid-transition must still clear mixing_skip and release claim.
    radio_c = _radio_item("r3", "Radio C")
    track_d = _track_target("t4", "Track D")

    async def _exploding_transition(*_args: Any, **_kwargs: Any) -> AsyncGenerator[bytes]:
        if _args:
            raise RuntimeError("boom")
        yield b""

    monkeypatch.setattr(
        "music_assistant.controllers.streams.audio.dual_stream_live_transition",
        _exploding_transition,
    )
    err_stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", radio_c), TEST_PCM_FORMAT
    )
    assert await anext(err_stream) == b"R" * (SAMPLE_SIZE // 2)
    err_log = data.flow_mode_stream_log
    assert isinstance(err_log, FlowLog)
    assert await StreamsController.trigger_flow_skip(
        mass.streams, queue.queue_id, cast("Any", track_d), transition_only=True
    )
    with pytest.raises(RuntimeError, match="boom"):
        async for _chunk in err_stream:
            pass
    assert err_log.mixing_skip is False
    assert audio.item_claimed(cast("Any", track_d)) is False

    # Session superseded mid-transition must also clear mixing_skip and release claim.
    radio_e = _radio_item("r5", "Radio E")
    track_f = _track_target("t6", "Track F")

    async def _superseding_transition(*_args: Any, **_kwargs: Any) -> AsyncGenerator[bytes]:
        data.session_id = "new-session"
        yield b"X" * (SAMPLE_SIZE // 4)

    monkeypatch.setattr(
        "music_assistant.controllers.streams.audio.dual_stream_live_transition",
        _superseding_transition,
    )
    data.session_id = "sess-superseded"
    sup_stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", radio_e), TEST_PCM_FORMAT, session_id="sess-superseded"
    )
    assert await anext(sup_stream) == b"R" * (SAMPLE_SIZE // 2)
    sup_log = data.flow_mode_stream_log
    assert isinstance(sup_log, FlowLog)
    assert await StreamsController.trigger_flow_skip(
        mass.streams, queue.queue_id, cast("Any", track_f), transition_only=True
    )
    async for _chunk in sup_stream:
        pass
    assert sup_log.mixing_skip is False
    assert audio.item_claimed(cast("Any", track_f)) is False
