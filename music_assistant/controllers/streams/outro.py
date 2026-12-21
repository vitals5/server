"""Detect a sustained quiet ending without scanning the body of a song."""

from __future__ import annotations

import asyncio
import math
from typing import TYPE_CHECKING

from music_assistant_models.enums import ContentType, CrossfadeMode, MediaType

from music_assistant.constants import CONF_DJ_OUTRO_TRIM_MODE, CONF_PLAYER_QUEUES
from music_assistant.helpers.dj_mode import dj_mode_enabled

if TYPE_CHECKING:
    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.queue_item import QueueItem

    from music_assistant.mass import MusicAssistant

_LEVELS = {"silence": -40, "energy_drop": -20}
_DTYPES = {
    ContentType.PCM_S16LE: "<i2",
    ContentType.PCM_S32LE: "<i4",
    ContentType.PCM_F32LE: "<f4",
}


class OutroDetector:
    """Track complete 250 ms windows across arbitrary PCM chunk boundaries."""

    def __init__(self, pcm: AudioFormat, threshold_db: int) -> None:
        """Compare mean square to squared RMS threshold, avoiding a log of silence."""
        self.encoding = pcm.content_type
        self.window = (pcm.sample_rate // 4) * pcm.channels * (pcm.bit_depth // 8)
        self.threshold = 10 ** (threshold_db / 10)
        self.pending = bytearray()
        self.quiet_windows = 0

    @property
    def outro_detected(self) -> bool:
        """Return whether two uninterrupted seconds fell below the threshold."""
        return self.quiet_windows >= 8

    def consume(self, chunk: bytes) -> int | None:
        """Return the byte offset of the trigger in this chunk, on a worker thread."""
        import numpy as np  # noqa: PLC0415 - load only in the worker

        prior = len(self.pending)
        self.pending.extend(chunk)
        end = 0
        while len(self.pending) - end >= self.window:
            block = self.pending[end : end + self.window]
            end += self.window
            if self.encoding == ContentType.PCM_S24LE:
                raw = np.frombuffer(block, dtype=np.uint8).reshape(-1, 3)
                high = raw[:, 2].view(np.int8).astype(np.int32)
                values = (high << 16) | (raw[:, 1].astype(np.int32) << 8) | raw[:, 0]
                samples = values / 8388608.0
            else:
                samples = np.frombuffer(block, dtype=_DTYPES[self.encoding]).astype(np.float64)
                if self.encoding != ContentType.PCM_F32LE:
                    samples /= 32768 if self.encoding == ContentType.PCM_S16LE else 2147483648
            power = float(np.mean(samples * samples))
            self.quiet_windows = self.quiet_windows + 1 if power < self.threshold else 0
            if self.outro_detected:
                self.pending.clear()
                return end - prior
        del self.pending[:end]
        return None


async def outro_cut_position(
    detector: OutroDetector,
    chunk: bytes,
    position: int,
    remaining: float,
    speed: float,
    pcm: AudioFormat,
    duration: float,
) -> int | None:
    """Return a frame-aligned stream position after the remaining crossfade tail."""
    rate = pcm.pcm_sample_size
    if detector.outro_detected:
        return None
    if remaining <= duration or remaining - len(chunk) / rate >= 25 / speed:
        return None
    frame = pcm.channels * (pcm.bit_depth // 8)
    start = max(0, math.ceil((remaining - 25 / speed) * pcm.sample_rate)) * frame
    offset = await asyncio.to_thread(detector.consume, chunk[start:])
    if offset is None or remaining - (start + offset) / rate <= duration:
        return None
    return position + start + offset + round(duration * pcm.sample_rate) * frame


def outro_detector(
    mass: MusicAssistant, item: QueueItem, mode: CrossfadeMode, pcm: AudioFormat, speed: float
) -> OutroDetector | None:
    """Only finite music items in a blending flow can end early."""
    if not dj_mode_enabled(mass):
        return None
    value = mass.config.get_raw_core_config_value(
        CONF_PLAYER_QUEUES, CONF_DJ_OUTRO_TRIM_MODE, "off"
    )
    details = item.streamdetails
    if (
        not isinstance(value, str)
        or value not in _LEVELS
        or mode not in (CrossfadeMode.STANDARD_CROSSFADE, CrossfadeMode.SMART_CROSSFADE)
        or item.media_type != MediaType.TRACK
        or not details
        or details.is_realtime
        or not details.duration
        or not math.isfinite(details.duration)
        or details.duration < 20
        or speed <= 0
        or (pcm.content_type not in _DTYPES and pcm.content_type != ContentType.PCM_S24LE)
    ):
        return None
    return OutroDetector(pcm, _LEVELS[value])
