"""Bounded PCM lookahead for quiet music intros in a continuous stream."""

from __future__ import annotations

import asyncio
import importlib
import math
from collections.abc import AsyncGenerator
from contextlib import aclosing, suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

from music_assistant_models.enums import ContentType, MediaType

from music_assistant.constants import (
    CONF_DJ_INTRO_SKIP_MAX_SECONDS,
    CONF_DJ_INTRO_SKIP_MODE,
    CONF_PLAYER_QUEUES,
)

if TYPE_CHECKING:
    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.queue_item import QueueItem

    from music_assistant.mass import MusicAssistant

_THRESHOLDS = {"silence": -40, "quiet_intro": -22, "aggressive": -16}
_DTYPE = {
    ContentType.PCM_S16LE: "<i2",
    ContentType.PCM_S32LE: "<i4",
    ContentType.PCM_F32LE: "<f4",
}
_TIMEOUT = 2.5


def _dbfs(window: bytes, encoding: ContentType) -> float:
    """Compute full-scale RMS across all interleaved samples of one window."""
    import numpy as np  # noqa: PLC0415 - loaded off the event loop by trim_intro_pcm

    if encoding == ContentType.PCM_S24LE:
        # Sign-extend the high byte before combining the three little-endian bytes.
        data = np.frombuffer(window, dtype=np.uint8).reshape(-1, 3)
        high = data[:, 2].view(np.int8).astype(np.int32)
        values = (high << 16) | (data[:, 1].astype(np.int32) << 8) | data[:, 0]
        samples = values / 8388608.0
    else:
        samples = np.frombuffer(window, dtype=_DTYPE[encoding]).astype(np.float64)
        if encoding != ContentType.PCM_F32LE:
            samples /= 32768 if encoding == ContentType.PCM_S16LE else 2147483648
    power = float(np.mean(samples * samples))
    return 10 * math.log10(power) if power > 0 else -math.inf


@dataclass(slots=True)
class IntroScan:
    """A single incoming track's lookahead and its media-time offset."""

    threshold: int
    max_seconds: float
    speed: float = 1.0
    skipped_seconds: float = 0.0

    async def trim_intro_pcm(
        self, source: AsyncGenerator[bytes], pcm_format: AudioFormat
    ) -> AsyncGenerator[bytes]:
        """Replay the retained prefix, then continue reading the same decoder."""
        pending: asyncio.Task[bytes] | None = None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _TIMEOUT
        buffer = bytearray()
        scanner = _Windows(self.threshold, pcm_format)
        limit = int(self.max_seconds * 10)
        async with aclosing(source):
            try:
                # Import only on the opt-in path and include a cold import in the deadline.
                try:
                    async with asyncio.timeout_at(deadline):
                        await asyncio.to_thread(importlib.import_module, "numpy")
                except TimeoutError:
                    async for chunk in source:
                        yield chunk
                    return
                while scanner.count < limit and loop.time() < deadline:
                    # Cancelling anext on timeout would close a slow provider. Hand
                    # that exact read to playback after releasing the buffered prefix.
                    pending = asyncio.create_task(anext(source))
                    done, _ = await asyncio.wait({pending}, timeout=max(0, deadline - loop.time()))
                    if not done:
                        break
                    read, pending = pending, None
                    try:
                        buffer.extend(read.result())
                    except StopAsyncIteration:
                        break
                    if scanner.consume(buffer, limit, deadline):
                        break
                cut = scanner.cut_bytes
                self.skipped_seconds = cut / pcm_format.pcm_sample_size * self.speed
                # Avoid copying a whole quiet track intro into one large output chunk.
                chunk_size = pcm_format.pcm_sample_size
                for pos in range(cut, len(buffer), chunk_size):
                    yield bytes(memoryview(buffer)[pos : pos + chunk_size])
                buffer.clear()
                if pending is not None:
                    read, pending = pending, None
                    try:
                        yield await read
                    except StopAsyncIteration:
                        return
                async for chunk in source:
                    yield chunk
            finally:
                if pending is not None:
                    pending.cancel()
                    with suppress(asyncio.CancelledError, StopAsyncIteration):
                        await pending


@dataclass(slots=True)
class _Windows:
    """Track complete 100 ms windows without rounding a cut across a PCM frame."""

    threshold: int
    fmt: AudioFormat
    count: int = 0
    streak: int = 0
    audible: int | None = None

    @property
    def cut_bytes(self) -> int:
        """Keep two windows before the beginning of a sustained three-window hit."""
        if self.streak >= 3:
            return self._offset(max(0, self.count - 5))
        return self.audible or 0

    def consume(self, data: bytearray, limit: int, deadline: float) -> bool:
        """Return whether scanning can finish, retaining the first audible fallback."""
        loop = asyncio.get_running_loop()
        while self.count < limit and loop.time() < deadline:
            start, end = self._offset(self.count), self._offset(self.count + 1)
            if end > len(data):
                return False
            rms = _dbfs(bytes(data[start:end]), self.fmt.content_type)
            if rms > -45 and self.audible is None:
                self.audible = start
            self.count += 1
            self.streak = self.streak + 1 if rms > self.threshold else 0
            if self.streak == 3:
                return True
        return True

    def _offset(self, index: int) -> int:
        return (index * self.fmt.sample_rate // 10) * self.fmt.channels * (self.fmt.bit_depth // 8)


def intro_scan_for(
    mass: MusicAssistant, item: QueueItem, fmt: AudioFormat, speed: float
) -> IntroScan | None:
    """Only finite music tracks starting from zero can have their intro trimmed."""
    mode = mass.config.get_raw_core_config_value(CONF_PLAYER_QUEUES, CONF_DJ_INTRO_SKIP_MODE, "off")
    if not isinstance(mode, str) or mode not in _THRESHOLDS:
        return None
    details = item.streamdetails
    if (
        item.media_type != MediaType.TRACK
        or details is None
        or details.is_realtime
        or not details.duration
        or details.duration < 10
        or speed <= 0
        or (fmt.content_type not in _DTYPE and fmt.content_type != ContentType.PCM_S24LE)
    ):
        return None
    maximum = mass.config.get_raw_core_config_value(
        CONF_PLAYER_QUEUES, CONF_DJ_INTRO_SKIP_MAX_SECONDS, 20
    )
    return IntroScan(
        _THRESHOLDS[mode], min(max(5, min(maximum, 45)), details.duration * 0.25) / speed, speed
    )
