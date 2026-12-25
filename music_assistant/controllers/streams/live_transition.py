"""Isolated live transition pipeline for internet radio and realtime streams."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import sys
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing, suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

from music_assistant_models.enums import MediaType, StreamType

from music_assistant.constants import CONF_DJ_LIVE_TRANSITIONS, CONF_PLAYER_QUEUES
from music_assistant.controllers.streams.constants import FLOW_MASTER_LIMITER
from music_assistant.controllers.streams.smart_fades.dj import (
    QUICK_CUT_SECONDS,
    build_dj_crossfade_filter,
)
from music_assistant.helpers.dj_mode import dj_mode_enabled
from music_assistant.helpers.ffmpeg import get_ffmpeg_channel_args
from music_assistant.helpers.process import AsyncProcess

if TYPE_CHECKING:
    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.queue_item import QueueItem
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.mass import MusicAssistant

LOGGER = logging.getLogger(__name__)

LIVE_TRANSITION_MAX_DURATION: float = 6.0
LIVE_OPEN_TIMEOUT: float = 12.0
BUFFERED_TAIL_MAX_DURATION: float = 4.0
_MIN_OVERLAP_SECONDS: float = 0.25
_PIPE_WRITE_CHUNK_BYTES: int = 32 * 1024
_MIX_READ_CHUNK_BYTES: int = 64 * 1024
_MIX_READ_TIMEOUT_FLOOR: float = 8.0
_MIX_READ_TIMEOUT_HEADROOM: float = 4.0


@dataclass(slots=True, frozen=True)
class LiveTransitionOptions:
    """Configuration bundle for a live transition execution."""

    preset: str = "standard"
    master_limiter: bool = False
    open_timeout: float = LIVE_OPEN_TIMEOUT
    mix_fn: MixFn | None = None
    logger: logging.Logger | None = None


@dataclass(slots=True)
class PreRollResult:
    """Opened incoming stream paired with its first non-empty PCM chunk."""

    stream: AsyncGenerator[bytes]
    first_chunk: bytes
    extra_seek_seconds: float = 0.0


@dataclass(slots=True)
class LiveTransitionOutcome:
    """Mutable outcome populated by a live transition generator."""

    switched: bool = False
    next_stream: AsyncGenerator[bytes] | None = None
    a_credited_bytes: int = 0
    b_credited_bytes: int = 0
    b_seek_offset: float = 0.0
    remaining_a_chunk: bytes | None = None
    pending_a_task: asyncio.Task[bytes | None] | None = None
    source_a_eof: bool = False
    source_a_closed: bool = False


@dataclass(slots=True)
class _WaitState:
    """Mutable state carried out of the Source B pre-roll wait loop."""

    pre_roll: PreRollResult | None = None
    a_emitted: int = 0
    a_seed: bytes = b""
    pending_a_task: asyncio.Task[bytes | None] | None = None
    source_a_eof: bool = False


@dataclass(slots=True)
class _MixStats:
    """Mutable counters populated while draining a live overlap mix."""

    mixed_bytes: int = 0
    fallback_needed: bool = False


MixFn = Callable[..., AsyncGenerator[bytes]]
OpenSourceBFn = Callable[[], Awaitable[tuple[AsyncGenerator[bytes], float]]]
CloseSourceAFn = Callable[[], Awaitable[None]]


def live_transitions_enabled(mass: MusicAssistant) -> bool:
    """Return True when DJ mode and live transitions for radio/realtime sources are enabled."""
    return dj_mode_enabled(mass) and (
        mass.config.get_raw_core_config_value(CONF_PLAYER_QUEUES, CONF_DJ_LIVE_TRANSITIONS, False)
        is True
    )


def is_endless_live_stream(
    streamdetails: StreamDetails | None,
    media_type: MediaType | None = None,
) -> bool:
    """Return True for unbounded live streams (radio or realtime without duration)."""
    if media_type == MediaType.RADIO:
        return True
    if streamdetails is None:
        return False
    if getattr(streamdetails, "media_type", None) == MediaType.RADIO:
        return True
    if not getattr(streamdetails, "is_realtime", False):
        return False
    duration = getattr(streamdetails, "duration", None)
    return duration is None or not math.isfinite(duration) or duration <= 0


def is_live_source(
    streamdetails: StreamDetails | None,
    media_type: MediaType | None = None,
) -> bool:
    """Classify radio stations, realtime streams, and unknown-length streams as live."""
    if is_endless_live_stream(streamdetails, media_type):
        return True
    if streamdetails is None:
        return False
    if getattr(streamdetails, "is_realtime", False):
        return True
    effective_media_type = media_type or getattr(streamdetails, "media_type", None)
    if (
        effective_media_type == MediaType.TRACK
        and getattr(streamdetails, "stream_type", None) == StreamType.LOCAL_FILE
    ):
        # Local files on disk are finite even if duration metadata is missing (e.g. VBR MP3).
        return False
    duration = getattr(streamdetails, "duration", None)
    return duration is None or not math.isfinite(duration) or duration <= 0


def is_single_stream_only(
    mass: MusicAssistant | None,
    streamdetails: StreamDetails | None,
) -> bool:
    """Return True if the source's provider allows only one concurrent active stream."""
    if streamdetails is None:
        return False
    if getattr(streamdetails, "single_stream_only", False) is True:
        return True
    data = getattr(streamdetails, "data", None)
    if isinstance(data, dict) and data.get("single_stream_only") is True:
        return True
    provider_id = getattr(streamdetails, "provider", None)
    if mass is not None and provider_id:
        provider = mass.get_provider(provider_id, return_unavailable=True)
        if provider is not None and getattr(provider, "max_concurrent_streams", None) == 1:
            return True
    return False


def requires_single_stream_handover(
    mass: MusicAssistant | None,
    outgoing: StreamDetails | None,
    incoming: StreamDetails | None,
) -> bool:
    """Return True when A must be closed completely before opening B (same 1-stream provider)."""
    if outgoing is None or incoming is None:
        return False
    out_provider = getattr(outgoing, "provider", None)
    in_provider = getattr(incoming, "provider", None)
    if not out_provider or out_provider != in_provider:
        return False
    return is_single_stream_only(mass, outgoing) or is_single_stream_only(mass, incoming)


def effective_live_duration(crossfade_duration: float, preset: str = "standard") -> float:
    """Cap live transition overlap duration safely for radio and realtime sources."""
    dur = max(0.0, float(crossfade_duration))
    if preset == "quick_cut":
        return min(dur, QUICK_CUT_SECONDS)
    return min(dur, LIVE_TRANSITION_MAX_DURATION)


def live_transition_eligible(
    current: QueueItem,
    next_item: QueueItem,
    queue_id: str,
) -> bool:
    """Return True when a transition pair is eligible for the isolated live pipeline."""
    allowed_types = (MediaType.TRACK, MediaType.RADIO)
    items = (current, next_item)
    for item in items:
        details = item.streamdetails
        if (
            item.queue_id != queue_id
            or item.media_type not in allowed_types
            or details is None
            or details.tail_overlap is not None
            or details.stream_error
        ):
            return False
    return any(is_live_source(item.streamdetails, item.media_type) for item in items)


def _build_live_crossfade_filter(duration: float, preset: str) -> str:
    """Build a causal streaming crossfade graph without lookahead/areverse stalls."""
    if duration <= 0:
        raise ValueError("Live overlap duration must be positive")
    if preset == "club_bass_swap" and duration >= 0.5:
        d = f"{duration:.9f}".rstrip("0").rstrip(".")
        mix = "duration=longest:dropout_transition=0:normalize=0"
        end = 2 * duration / 3
        width = min(duration / 3, end * 0.65)
        start = f"{end - width:.9f}"
        ramp = f"{width:.9f}"
        return (
            "[0:a]asplit=2[al_in][ah_in];"
            f"[al_in]lowpass=f=250:p=2,lowpass=f=250:p=2,"
            f"afade=t=out:st={start}:d={ramp}:curve=hsin[bass_a];"
            f"[ah_in]highpass=f=250:p=2,highpass=f=250:p=2,"
            f"afade=t=out:st=0:d={d}:curve=tri[high_a];"
            "[1:a]asplit=2[bl_in][bh_in];"
            f"[bl_in]lowpass=f=250:p=2,lowpass=f=250:p=2,"
            f"afade=t=in:st={start}:d={ramp}:curve=hsin[bass_b];"
            f"[bh_in]highpass=f=250:p=2,highpass=f=250:p=2,"
            f"afade=t=in:st=0:d={d}:curve=tri[high_b];"
            f"[bass_a][high_a][bass_b][high_b]amix=inputs=4:{mix}"
        )
    return build_dj_crossfade_filter(duration, preset)


def _frame_align(byte_count: int, pcm_format: AudioFormat) -> int:
    """Round byte count down to a whole PCM frame boundary."""
    frame_size = pcm_format.channels * (pcm_format.bit_depth // 8)
    if frame_size <= 0:
        return max(0, byte_count)
    return max(0, byte_count - (byte_count % frame_size))


def _build_mix_ffmpeg_args(fadeout_read_fd: int, pcm_format: AudioFormat, graph: str) -> list[str]:
    """Build FFmpeg CLI arguments for dual-input PCM overlap mixing."""
    input_format = [
        "-probesize",
        "32",
        "-analyzeduration",
        "0",
        "-acodec",
        pcm_format.content_type.name.lower(),
        *get_ffmpeg_channel_args(pcm_format),
        "-ar",
        str(pcm_format.sample_rate),
        "-f",
        pcm_format.content_type.value,
    ]
    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        *input_format,
        "-i",
        f"pipe:{fadeout_read_fd}",
        *input_format,
        "-i",
        "-",
        "-filter_complex",
        graph,
        "-acodec",
        pcm_format.content_type.name.lower(),
        *get_ffmpeg_channel_args(pcm_format),
        "-ar",
        str(pcm_format.sample_rate),
        "-f",
        pcm_format.content_type.value,
        "-",
    ]


def _close_if_open(*fds: int) -> None:
    """Close file descriptors that have not been handed off (marked -1)."""
    for fd in fds:
        if fd != -1:
            with suppress(OSError):
                os.close(fd)


def _write_all_blocking(fd: int, data: bytes) -> None:
    """Write all bytes to a pipe fd in bounded slices, ignoring broken pipe."""
    view = memoryview(data)
    try:
        while view:
            written = os.write(fd, view[:_PIPE_WRITE_CHUNK_BYTES])
            view = view[written:]
    except BrokenPipeError:
        pass


async def _feed_pipe_async(
    write_fd: int,
    source: bytes | AsyncGenerator[bytes],
) -> None:
    """Stream outgoing PCM into an FFmpeg pipe fd without blocking the event loop."""
    try:
        if isinstance(source, bytes):
            if source:
                await asyncio.to_thread(_write_all_blocking, write_fd, source)
        else:
            async with aclosing(source):
                async for chunk in source:
                    if not chunk:
                        continue
                    await asyncio.to_thread(_write_all_blocking, write_fd, chunk)
    except BrokenPipeError:
        pass
    finally:
        with suppress(OSError):
            os.close(write_fd)


async def _feed_stdin_async(
    proc: AsyncProcess,
    source: bytes | AsyncGenerator[bytes],
) -> None:
    """Stream incoming PCM into FFmpeg stdin and send EOF on completion."""
    try:
        if isinstance(source, bytes):
            if source:
                await proc.write(source)
        else:
            async with aclosing(source):
                async for chunk in source:
                    if chunk:
                        await proc.write(chunk)
        await proc.write_eof()
    except BrokenPipeError, ConnectionResetError:
        pass


async def _finalize_mix_process(
    proc: AsyncProcess,
    tasks: tuple[asyncio.Task[None], ...],
    *,
    aborting: bool,
) -> None:
    """Cancel feeders and stop the FFmpeg overlap process cleanly."""
    any_running = any(not task.done() for task in tasks)
    for task in tasks:
        if not task.done():
            task.cancel()
    if aborting or any_running:
        await proc.kill()
    else:
        await proc.close()
    for task in tasks:
        with suppress(asyncio.CancelledError, BrokenPipeError, ConnectionResetError):
            await task


def _raise_if_mix_failed(
    returncode: int | None,
    got_output: bool,
    stderr_lines: list[str],
    log: logging.Logger,
) -> None:
    """Raise a descriptive error when FFmpeg exited non-zero or emitted no PCM."""
    if returncode != 0:
        stderr_msg = "; ".join(stderr_lines) if stderr_lines else "(no stderr)"
        log.warning("Live transition FFmpeg failed (rc=%s): %s", returncode, stderr_msg)
        raise RuntimeError(f"Live transition FFmpeg failed (rc={returncode}): {stderr_msg}")
    if not got_output:
        msg = "Live transition FFmpeg produced no output"
        if stderr_lines:
            msg += f": {'; '.join(stderr_lines)}"
        raise RuntimeError(msg)


async def mix_live_overlap(
    fade_out_pcm: bytes | AsyncGenerator[bytes],
    fade_in_pcm: bytes | AsyncGenerator[bytes],
    pcm_format: AudioFormat,
    duration: float,
    *,
    preset: str = "standard",
    master_limiter: bool = False,
    read_timeout: float | None = None,
    logger: logging.Logger | None = None,
) -> AsyncGenerator[bytes]:
    """Mix two finite PCM overlaps (bytes or live async streams) via FFmpeg."""
    log = logger or LOGGER
    eff_duration = effective_live_duration(duration, preset)
    if eff_duration <= 0:
        raise ValueError("Live overlap duration must be positive")
    chunk_timeout = (
        read_timeout
        if read_timeout is not None
        else max(_MIX_READ_TIMEOUT_FLOOR, eff_duration + _MIX_READ_TIMEOUT_HEADROOM)
    )
    graph = _build_live_crossfade_filter(eff_duration, preset)
    if master_limiter:
        graph += f",{FLOW_MASTER_LIMITER}"
    fadeout_read_fd, fadeout_write_fd = os.pipe()
    args = _build_mix_ffmpeg_args(fadeout_read_fd, pcm_format, graph)
    got_output = False
    stderr_lines: list[str] = []
    try:
        proc = AsyncProcess(
            args,
            stdin=True,
            stdout=True,
            stderr=True,
            name="live_transition",
            pass_fds=(fadeout_read_fd,),
        )
        async with proc:
            os.close(fadeout_read_fd)
            fadeout_read_fd = -1

            async def _drain_stderr() -> None:
                async for line in proc.iter_stderr():
                    stderr_lines.append(line)

            fadeout_task = asyncio.create_task(_feed_pipe_async(fadeout_write_fd, fade_out_pcm))
            fadeout_write_fd = -1
            fadein_task = asyncio.create_task(_feed_stdin_async(proc, fade_in_pcm))
            stderr_task = asyncio.create_task(_drain_stderr())
            proc.attach_stderr_reader(stderr_task)
            try:
                while True:
                    try:
                        chunk = await asyncio.wait_for(
                            proc.read(_MIX_READ_CHUNK_BYTES), timeout=chunk_timeout
                        )
                    except TimeoutError:
                        log.warning(
                            "Live transition FFmpeg stalled after %.1fs without output; "
                            "aborting mix",
                            chunk_timeout,
                        )
                        raise
                    if not chunk:
                        break
                    got_output = True
                    yield chunk
            finally:
                aborting = isinstance(
                    sys.exception(), (asyncio.CancelledError, GeneratorExit, TimeoutError)
                )
                await _finalize_mix_process(proc, (fadein_task, fadeout_task), aborting=aborting)

        _raise_if_mix_failed(proc.returncode, got_output, stderr_lines, log)
    finally:
        _close_if_open(fadeout_read_fd, fadeout_write_fd)


async def _open_and_pull_first(open_source_b: OpenSourceBFn) -> PreRollResult | None:
    """Open Source B and wait until it produces its first non-empty PCM chunk."""
    stream_b, extra_seek = await open_source_b()
    try:
        while True:
            chunk = await anext(stream_b, None)
            if chunk is None:
                await stream_b.aclose()
                return None
            if chunk:
                return PreRollResult(
                    stream=stream_b,
                    first_chunk=chunk,
                    extra_seek_seconds=extra_seek,
                )
    except BaseException:
        with suppress(Exception):
            await stream_b.aclose()
        raise


async def _pull_next_chunk(stream: AsyncGenerator[bytes]) -> bytes | None:
    """Pull the next PCM chunk or return None on EOF."""
    return await anext(stream, None)


async def _cancel_pull_task(task: asyncio.Task[bytes | None] | None) -> None:
    """Cancel an in-flight Source A pull task so the underlying generator can close safely."""
    if task is None:
        return
    if not task.done():
        task.cancel()
    with suppress(asyncio.CancelledError, Exception):
        await task


async def prepend_bytes(head: bytes, stream: AsyncGenerator[bytes]) -> AsyncGenerator[bytes]:
    """Yield `head` (if non-empty) followed by all chunks from `stream`."""
    try:
        if head:
            yield head
        async for chunk in stream:
            if chunk:
                yield chunk
    finally:
        await stream.aclose()


async def _bounded_overlap_stream(
    initial_bytes: bytes,
    pending_task: asyncio.Task[bytes | None] | None,
    stream: AsyncGenerator[bytes],
    limit_bytes: int,
    overshoot: bytearray | None = None,
    on_complete: Callable[[], Awaitable[None]] | None = None,
) -> AsyncGenerator[bytes]:
    """Yield up to `limit_bytes` from an active PCM source without closing past overshoot."""
    sent = 0
    pending_consumed = False
    try:
        if initial_bytes:
            take = min(len(initial_bytes), max(0, limit_bytes - sent))
            if take:
                yield initial_bytes[:take]
                sent += take
            if take < len(initial_bytes) and overshoot is not None:
                overshoot.extend(initial_bytes[take:])
            if sent >= limit_bytes:
                return

        if pending_task is not None:
            pending_consumed = True
            chunk = await pending_task
            if chunk is None:
                return
            if chunk:
                take = min(len(chunk), max(0, limit_bytes - sent))
                if take:
                    yield chunk[:take]
                    sent += take
                if take < len(chunk) and overshoot is not None:
                    overshoot.extend(chunk[take:])
                if sent >= limit_bytes:
                    return

        while sent < limit_bytes:
            chunk = await anext(stream, None)
            if chunk is None:
                break
            if not chunk:
                continue
            take = min(len(chunk), limit_bytes - sent)
            if take:
                yield chunk[:take]
                sent += take
            if take < len(chunk) and overshoot is not None:
                overshoot.extend(chunk[take:])
    finally:
        if pending_task is not None and (not pending_consumed or not pending_task.done()):
            await _cancel_pull_task(pending_task)
        if on_complete is not None:
            await on_complete()


async def _cancel_preopen(task: asyncio.Task[PreRollResult | None]) -> None:
    """Cancel an in-flight Source B pre-open task and close its stream if it had opened."""
    if not task.done():
        task.cancel()
    with suppress(asyncio.CancelledError, Exception):
        result = await task
        if result is not None:
            await result.stream.aclose()


async def _wait_for_pre_roll(
    source_a_stream: AsyncGenerator[bytes],
    preopen_task: asyncio.Task[PreRollResult | None],
    state: _WaitState,
    open_timeout: float,
    log: logging.Logger,
) -> AsyncGenerator[bytes]:
    """Keep forwarding Source A PCM until Source B delivers its first chunk or times out."""
    deadline = time.monotonic() + max(0.05, open_timeout)
    try:
        while not preopen_task.done():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                log.warning(
                    "Timed out opening live transition target after %.1fs; keeping source A alive",
                    open_timeout,
                )
                await _cancel_preopen(preopen_task)
                return

            wait_tasks: set[asyncio.Task[object]] = {preopen_task}
            if not state.source_a_eof and state.pending_a_task is None:
                state.pending_a_task = asyncio.create_task(_pull_next_chunk(source_a_stream))
            if state.pending_a_task is not None:
                wait_tasks.add(state.pending_a_task)

            done, _ = await asyncio.wait(
                wait_tasks,
                timeout=remaining,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done or state.pending_a_task is None or state.pending_a_task not in done:
                continue

            try:
                chunk_a = state.pending_a_task.result()
            except Exception as err:  # noqa: BLE001
                log.warning("Source A ended while waiting for live target: %s", err)
                chunk_a = None
            state.pending_a_task = None
            if chunk_a is None:
                state.source_a_eof = True
            elif chunk_a:
                if state.a_seed:
                    # Emit the oldest buffered A audio before appending fresh A data.
                    yield state.a_seed
                    state.a_emitted += len(state.a_seed)
                    state.a_seed = b""
                yield chunk_a
                state.a_emitted += len(chunk_a)

        try:
            state.pre_roll = preopen_task.result()
        except Exception as err:  # noqa: BLE001
            log.warning("Failed to open live transition target: %s; keeping source A", err)
            state.pre_roll = None
    except BaseException:
        await _cancel_pull_task(state.pending_a_task)
        state.pending_a_task = None
        raise


async def _stream_live_mix(
    a_source: bytes | AsyncGenerator[bytes],
    b_source: AsyncGenerator[bytes],
    pcm_format: AudioFormat,
    duration: float,
    opts: LiveTransitionOptions,
    stats: _MixStats,
    log: logging.Logger,
) -> AsyncGenerator[bytes]:
    """Yield mixed overlap PCM and signal fallback if the mixer fails before emitting audio."""
    mixer = opts.mix_fn or mix_live_overlap
    try:
        mix_stream = mixer(
            a_source,
            b_source,
            pcm_format,
            duration,
            preset=opts.preset,
            master_limiter=opts.master_limiter,
            logger=log,
        )
        async with aclosing(mix_stream):
            async for mix_chunk in mix_stream:
                if mix_chunk:
                    yield mix_chunk
                    stats.mixed_bytes += len(mix_chunk)
    except Exception as err:
        if stats.mixed_bytes > 0:
            raise
        log.warning("Live overlap mixer failed (%s); continuing straight into target", err)
        stats.fallback_needed = True


def _split_initial_buffer(
    initial_buffer: bytes,
    target_bytes: int,
    pcm_format: AudioFormat,
) -> tuple[bytes, bytes]:
    """Split a pre-buffered Source A tail into audio to emit now and audio to hold."""
    if len(initial_buffer) > target_bytes > 0:
        excess_len = _frame_align(len(initial_buffer) - target_bytes, pcm_format)
        if excess_len > 0:
            return initial_buffer[:excess_len], initial_buffer[excess_len:]
    return b"", initial_buffer


def _record_switched_outcome(
    outcome: LiveTransitionOutcome,
    pre_roll: PreRollResult,
    b_overshoot: bytes,
    a_emitted: int,
    mixed_bytes: int,
    overlap_bytes: int,
    pcm_format: AudioFormat,
) -> None:
    """Populate `outcome` after a successful overlap mix or fallback into Source B."""
    a_share = _frame_align(min(mixed_bytes, max(0, overlap_bytes // 2)), pcm_format)
    b_share = max(0, mixed_bytes - a_share)
    outcome.switched = True
    outcome.next_stream = prepend_bytes(b_overshoot, pre_roll.stream)
    outcome.a_credited_bytes = a_emitted + a_share
    outcome.b_credited_bytes = b_share
    outcome.b_seek_offset = pre_roll.extra_seek_seconds


async def _run_dual_overlap_mix(
    source_a_stream: AsyncGenerator[bytes],
    state: _WaitState,
    pre_roll: PreRollResult,
    ensure_a_closed: CloseSourceAFn,
    pcm_format: AudioFormat,
    eff_duration: float,
    overlap_bytes: int,
    outcome: LiveTransitionOutcome,
    opts: LiveTransitionOptions,
    log: logging.Logger,
) -> AsyncGenerator[bytes]:
    """Run the dual-stream overlap mix, close Source A, and record the switched outcome."""
    pending_a = state.pending_a_task
    state.pending_a_task = None
    b_overshoot = bytearray()
    stats = _MixStats()
    a_gen = _bounded_overlap_stream(state.a_seed, pending_a, source_a_stream, overlap_bytes)
    b_gen = _bounded_overlap_stream(
        pre_roll.first_chunk, None, pre_roll.stream, overlap_bytes, overshoot=b_overshoot
    )
    try:
        mix_gen = _stream_live_mix(a_gen, b_gen, pcm_format, eff_duration, opts, stats, log)
        async with aclosing(mix_gen):
            async for mix_chunk in mix_gen:
                yield mix_chunk
        if stats.fallback_needed and pre_roll.first_chunk and not b_overshoot:
            b_overshoot.extend(pre_roll.first_chunk)
    finally:
        with suppress(Exception):
            await a_gen.aclose()
        await _cancel_pull_task(pending_a)
        await ensure_a_closed()
    _record_switched_outcome(
        outcome,
        pre_roll,
        bytes(b_overshoot),
        state.a_emitted,
        stats.mixed_bytes,
        overlap_bytes,
        pcm_format,
    )


def _finish_no_target(state: _WaitState, outcome: LiveTransitionOutcome) -> None:
    """Populate `outcome` when Source B failed or timed out before yielding PCM."""
    outcome.a_credited_bytes = state.a_emitted
    outcome.pending_a_task = state.pending_a_task
    outcome.source_a_eof = state.source_a_eof


def _finish_eof_switch(
    pre_roll: PreRollResult,
    state: _WaitState,
    outcome: LiveTransitionOutcome,
) -> None:
    """Populate `outcome` when Source A ended cleanly before overlap mixing started."""
    outcome.switched = True
    outcome.next_stream = pre_roll.stream
    outcome.a_credited_bytes = state.a_emitted
    outcome.b_credited_bytes = len(pre_roll.first_chunk)
    outcome.b_seek_offset = pre_roll.extra_seek_seconds


async def dual_stream_live_transition(
    source_a_stream: AsyncGenerator[bytes],
    initial_a_buffer: bytes,
    open_source_b: OpenSourceBFn,
    close_source_a: CloseSourceAFn,
    pcm_format: AudioFormat,
    duration: float,
    outcome: LiveTransitionOutcome,
    options: LiveTransitionOptions | None = None,
) -> AsyncGenerator[bytes]:
    """Strategy A: pre-open Source B while A keeps playing, then dual-stream overlap mix."""
    opts = options or LiveTransitionOptions()
    log = opts.logger or LOGGER
    eff_duration = effective_live_duration(duration, opts.preset)
    overlap_bytes = _frame_align(round(eff_duration * pcm_format.pcm_sample_size), pcm_format)
    excess, a_seed = _split_initial_buffer(initial_a_buffer, overlap_bytes, pcm_format)
    state = _WaitState(a_emitted=len(excess), a_seed=a_seed)
    if excess:
        yield excess

    preopen_task = asyncio.create_task(_open_and_pull_first(open_source_b))
    closed_a = False
    a_task_handed_off = False

    async def _ensure_a_closed() -> None:
        nonlocal closed_a
        if not closed_a:
            closed_a = True
            outcome.source_a_closed = True
            await close_source_a()

    try:
        wait_gen = _wait_for_pre_roll(source_a_stream, preopen_task, state, opts.open_timeout, log)
        async with aclosing(wait_gen):
            async for chunk_a in wait_gen:
                yield chunk_a

        if state.pre_roll is None:
            if state.a_seed:
                yield state.a_seed
                state.a_emitted += len(state.a_seed)
            _finish_no_target(state, outcome)
            a_task_handed_off = True
            return

        pre_roll = state.pre_roll
        if state.source_a_eof and not state.a_seed and state.pending_a_task is None:
            await _ensure_a_closed()
            yield pre_roll.first_chunk
            _finish_eof_switch(pre_roll, state, outcome)
            return

        a_task_handed_off = True
        run_gen = _run_dual_overlap_mix(
            source_a_stream,
            state,
            pre_roll,
            _ensure_a_closed,
            pcm_format,
            eff_duration,
            overlap_bytes,
            outcome,
            opts,
            log,
        )
        async with aclosing(run_gen):
            async for mix_chunk in run_gen:
                yield mix_chunk
    except BaseException:
        await _cancel_preopen(preopen_task)
        if not a_task_handed_off:
            await _cancel_pull_task(state.pending_a_task)
            state.pending_a_task = None
        if state.pre_roll is not None and not outcome.switched:
            with suppress(Exception):
                await state.pre_roll.stream.aclose()
        if outcome.switched or closed_a:
            await _ensure_a_closed()
        raise


async def _collect_tail_buffer(
    source_a_stream: AsyncGenerator[bytes],
    tail_a: bytearray,
    tail_target: int,
) -> None:
    """Read up to `tail_target` bytes from Source A into `tail_a`."""
    while len(tail_a) < tail_target:
        chunk = await anext(source_a_stream, None)
        if chunk is None:
            break
        if not chunk:
            continue
        need = tail_target - len(tail_a)
        tail_a.extend(chunk[:need])


async def buffered_tail_handover(
    source_a_stream: AsyncGenerator[bytes],
    initial_a_buffer: bytes,
    open_source_b: OpenSourceBFn,
    close_source_a: CloseSourceAFn,
    pcm_format: AudioFormat,
    duration: float,
    outcome: LiveTransitionOutcome,
    options: LiveTransitionOptions | None = None,
) -> AsyncGenerator[bytes]:
    """Strategy B: buffer A's tail, close A to free 1-stream slot, open B, then mix."""
    opts = options or LiveTransitionOptions()
    log = opts.logger or LOGGER
    eff_duration = min(effective_live_duration(duration, opts.preset), BUFFERED_TAIL_MAX_DURATION)
    tail_target = _frame_align(round(eff_duration * pcm_format.pcm_sample_size), pcm_format)
    excess, seed = _split_initial_buffer(initial_a_buffer, tail_target, pcm_format)
    a_emitted = len(excess)
    if excess:
        yield excess

    tail_a = bytearray(seed)
    await _collect_tail_buffer(source_a_stream, tail_a, tail_target)

    # Strictly close Source A BEFORE opening Source B to release the single-stream slot.
    await close_source_a()
    outcome.source_a_closed = True

    pre_roll: PreRollResult | None = None
    try:
        pre_roll = await asyncio.wait_for(
            _open_and_pull_first(open_source_b),
            timeout=max(0.05, opts.open_timeout),
        )
    except Exception as err:  # noqa: BLE001
        log.warning("Single-stream handover failed to open target B: %s", err)

    if pre_roll is None:
        if tail_a:
            yield bytes(tail_a)
            a_emitted += len(tail_a)
        outcome.switched = False
        outcome.a_credited_bytes = a_emitted
        return

    actual_tail_len = _frame_align(len(tail_a), pcm_format)
    actual_tail = bytes(tail_a[:actual_tail_len])
    actual_duration = (
        actual_tail_len / pcm_format.pcm_sample_size if pcm_format.pcm_sample_size > 0 else 0.0
    )
    if actual_duration < _MIN_OVERLAP_SECONDS:
        if actual_tail:
            yield actual_tail
            a_emitted += len(actual_tail)
        yield pre_roll.first_chunk
        outcome.switched = True
        outcome.next_stream = pre_roll.stream
        outcome.a_credited_bytes = a_emitted
        outcome.b_credited_bytes = len(pre_roll.first_chunk)
        outcome.b_seek_offset = pre_roll.extra_seek_seconds
        return

    b_overshoot = bytearray()
    stats = _MixStats()
    b_gen = _bounded_overlap_stream(
        pre_roll.first_chunk, None, pre_roll.stream, actual_tail_len, overshoot=b_overshoot
    )
    mix_gen = _stream_live_mix(actual_tail, b_gen, pcm_format, actual_duration, opts, stats, log)
    async with aclosing(mix_gen):
        async for mix_chunk in mix_gen:
            yield mix_chunk
    if stats.fallback_needed:
        if actual_tail:
            yield actual_tail
            a_emitted += len(actual_tail)
        if pre_roll.first_chunk and not b_overshoot:
            b_overshoot.extend(pre_roll.first_chunk)

    _record_switched_outcome(
        outcome,
        pre_roll,
        bytes(b_overshoot),
        a_emitted,
        stats.mixed_bytes,
        actual_tail_len,
        pcm_format,
    )
