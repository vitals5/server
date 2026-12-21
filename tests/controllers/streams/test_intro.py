"""Quiet intro detection across arbitrary decoder chunk boundaries."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import numpy as np
import pytest
from music_assistant_models.enums import ContentType, CrossfadeMode, MediaType
from music_assistant_models.errors import QueueEmpty
from music_assistant_models.media_items import AudioFormat

from music_assistant.constants import CONF_DJ_INTRO_SKIP_MODE
from music_assistant.controllers.streams.intro import IntroScan, intro_scan_for
from tests.controllers.streams.transition_rig import TEST_PCM_FORMAT as PCM
from tests.controllers.streams.transition_rig import flow_queue_item, two_track_flow_audio


def _pcm(fmt: AudioFormat, seconds: float, db: float, *, noise: bool = False) -> bytes:
    """Generate interleaved little-endian PCM using the requested sample representation."""
    count = int(seconds * fmt.sample_rate)
    values = (
        np.random.default_rng(42).standard_normal(count)
        if noise
        else np.sin(2 * np.pi * 100 * np.arange(count) / fmt.sample_rate)
    )
    values = np.repeat(values * 10 ** (db / 20), fmt.channels)
    if fmt.content_type == ContentType.PCM_F32LE:
        return values.astype("<f4").tobytes()
    samples = values * (1 << (fmt.bit_depth - 1))
    if fmt.bit_depth == 24:
        return samples.astype("<i4").view(np.uint8).reshape(-1, 4)[:, :3].tobytes()
    return samples.astype(f"<i{fmt.bit_depth // 8}").tobytes()


async def _parts(data: bytes) -> AsyncGenerator[bytes]:
    for start in range(0, len(data), 7919):
        yield data[start : start + 7919]


@pytest.mark.parametrize(
    ("encoding", "depth"),
    [
        (ContentType.PCM_S16LE, 16),
        (ContentType.PCM_S24LE, 24),
        (ContentType.PCM_S32LE, 32),
        (ContentType.PCM_F32LE, 32),
    ],
)
async def test_intro_preserves_attack(encoding: ContentType, depth: int) -> None:
    """A 50 ms transient cannot trigger the cut before the sustained tone."""
    fmt = AudioFormat(content_type=encoding, sample_rate=8000, bit_depth=depth, channels=2)
    data = bytearray(_pcm(fmt, 8, -35, noise=True) + _pcm(fmt, 5, -6))
    peak = _pcm(fmt, 0.05, -3)
    start = 2 * fmt.pcm_sample_size
    data[start : start + len(peak)] = peak
    scan = IntroScan(-22, 10)
    out = b"".join([part async for part in scan.trim_intro_pcm(_parts(bytes(data)), fmt)])
    assert scan.skipped_seconds == pytest.approx(7.8)
    assert out == data[round(7.8 * fmt.pcm_sample_size) :]


def _config() -> Any:
    mass = MagicMock()
    mass.config.get_raw_core_config_value.side_effect = lambda _core, key, default: (
        "quiet_intro" if key == CONF_DJ_INTRO_SKIP_MODE else default
    )
    return mass


@pytest.mark.parametrize("duration", [13, 25, 100])
async def test_fallback_and_track_limit(duration: int) -> None:
    """A quiet song keeps every audible sample, even with a late loud section."""
    item = flow_queue_item("b", "B", duration)
    scan = intro_scan_for(_config(), cast("Any", item), PCM, 1)
    assert scan is not None
    assert scan.max_seconds == min(20, duration * 0.25)
    data = (
        _pcm(PCM, 8, -35, noise=True) + _pcm(PCM, 5, -6) if duration == 13 else _pcm(PCM, 25, -30)
    )
    assert b"".join([part async for part in scan.trim_intro_pcm(_parts(data), PCM)]) == data
    assert scan.skipped_seconds == 0


@pytest.mark.parametrize(
    "kind",
    [
        MediaType.RADIO,
        MediaType.PODCAST_EPISODE,
        MediaType.AUDIOBOOK,
        MediaType.ANNOUNCEMENT,
        MediaType.AUDIO_SOURCE,
    ],
)
def test_exclude_non_music_and_live(kind: MediaType) -> None:
    """Non-tracks, live sources, short tracks and disabled scans do no lookahead."""
    item = flow_queue_item("b", "B")
    mass = _config()
    item.media_type = kind
    assert intro_scan_for(mass, cast("Any", item), PCM, 1) is None
    item.media_type = MediaType.TRACK
    item.streamdetails.is_realtime = True
    assert intro_scan_for(mass, cast("Any", item), PCM, 1) is None
    item.streamdetails.is_realtime = False
    item.streamdetails.duration = 9
    assert intro_scan_for(mass, cast("Any", item), PCM, 1) is None
    item.streamdetails.duration = 40
    mass.config.get_raw_core_config_value.return_value = "off"
    mass.config.get_raw_core_config_value.side_effect = None
    assert intro_scan_for(mass, cast("Any", item), PCM, 1) is None


@pytest.mark.parametrize("abort", [True, False])
async def test_timeout_preserves_slow_read_or_closes_it(*, abort: bool) -> None:
    """An outstanding read survives timeout and is reaped on early stop."""
    start = asyncio.get_running_loop().time()
    release = asyncio.Event()
    closed = asyncio.Event()
    audible = _pcm(PCM, 0.5, -30)

    async def source() -> AsyncGenerator[bytes]:
        try:
            yield bytes(PCM.pcm_sample_size) + audible
            await release.wait()
            yield b"tail"
        finally:
            closed.set()

    scan = IntroScan(-22, 20)
    stream = scan.trim_intro_pcm(source(), PCM)
    assert await asyncio.wait_for(anext(stream), 5) == audible
    assert asyncio.get_running_loop().time() - start >= 2.5
    assert scan.skipped_seconds == 1
    assert not closed.is_set()
    if not abort:
        release.set()
        assert await anext(stream) == b"tail"
    await stream.aclose()
    assert closed.is_set()


async def test_flow_progress_keeps_media_offset(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip only the incoming intro. Keep the flow clock in emitted seconds."""
    first = flow_queue_item("a", "A", 40)
    target = flow_queue_item("b", "B", 40)
    audio, queue, mass = two_track_flow_audio(
        monkeypatch,
        next_item=target,
        load_next=[target, QueueEmpty],
        crossfade_mode=CrossfadeMode.DISABLED,
        crossfade_allowed=False,
    )
    mass.config.get_raw_core_config_value.side_effect = (
        _config().config.get_raw_core_config_value.side_effect
    )
    data = _pcm(PCM, 8, -35, noise=True) + _pcm(PCM, 32, -6)

    async def items(_item: SimpleNamespace, **_kwargs: Any) -> AsyncGenerator[bytes]:
        yield data

    monkeypatch.setattr(audio, "get_queue_item_stream", items)
    stream = audio.get_queue_flow_stream(cast("Any", queue), cast("Any", first), PCM)
    output = b"".join([part async for part in stream])
    assert output == data + data[round(7.8 * PCM.pcm_sample_size) :]
    log = mass.player_queues.queue_data.return_value.flow_mode_stream_log
    assert log[0].seek_position == 0
    assert log[1].seek_position == target.streamdetails.seek_position == pytest.approx(7.8)
    assert log[1].seconds_streamed == pytest.approx(32.2)
    assert target.streamdetails.duration == pytest.approx(40)


@pytest.mark.parametrize(("threshold", "cut"), [(-40, 0.8), (-22, 1.8), (-16, 2.8)])
async def test_mode_thresholds(threshold: int, cut: float) -> None:
    """Progressively louder steps trigger different cuts including two preroll windows."""
    data = bytes(PCM.pcm_sample_size) + b"".join(_pcm(PCM, 1, level) for level in (-30, -17, -6))
    scan = IntroScan(threshold, 5)
    output = b"".join([part async for part in scan.trim_intro_pcm(_parts(data), PCM)])
    assert scan.skipped_seconds == pytest.approx(cut)
    assert output == data[round(cut * PCM.pcm_sample_size) :]
