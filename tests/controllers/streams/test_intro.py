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

from music_assistant.constants import CONF_DJ_INTRO_SKIP_MODE, CONF_DJ_MODE_ENABLED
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


def _config(mode: str = "quiet_intro") -> Any:
    mass = MagicMock()
    mass.config.get_raw_core_config_value.side_effect = lambda _core, key, default: {
        CONF_DJ_MODE_ENABLED: True,
        CONF_DJ_INTRO_SKIP_MODE: mode,
    }.get(key, default)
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


def _drums(hits: list[float], *, snare: bool = False, sample_rate: int = 8000) -> bytes:
    """Loud continuous keys with decaying hits, interleaved as opposite-phase stereo."""
    t = np.arange(10 * sample_rate) / sample_rate
    signal = 0.18 * np.sin(2 * np.pi * 440 * t) + 0.11 * np.sin(2 * np.pi * 330 * t)
    dt = np.arange(sample_rate // 4) / sample_rate
    rng = np.random.default_rng(42)
    for position in hits:
        start = round(position * sample_rate)
        if snare:
            hit = 0.18 * rng.standard_normal(len(dt)) * np.exp(-36 * dt)
        else:
            phase = 58 * dt + 1.6 * (1 - np.exp(-50 * dt))
            hit = 0.6 * np.sin(2 * np.pi * phase) * np.exp(-16 * dt)
        signal[start : start + len(dt)] += hit
    return (np.column_stack((signal, -signal)) * 32767).astype("<i2").tobytes()


@pytest.mark.parametrize(
    ("bpm", "rate", "snare"),
    [(70, 8000, False), (128, 44100, False), (190, 48000, False), (120, 8000, True)],
)
async def test_drum_mode_skips_loud_melodic_intro(bpm: int, rate: int, *, snare: bool) -> None:
    """Ignore a stray hit, confirm the rhythm and retain the attack of its first beat."""
    fmt = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=rate, bit_depth=16, channels=2
    )
    item = flow_queue_item("b", "B", 40)
    scan = intro_scan_for(_config("drum_beat"), cast("Any", item), fmt, 1)
    assert scan is not None
    data = _drums([1.55, *(6.11 + n * 60 / bpm for n in range(4))], snare=snare, sample_rate=rate)
    output = b"".join([part async for part in scan.trim_intro_pcm(_parts(data), fmt)])
    assert scan.skipped_seconds == pytest.approx(5.91, abs=0.04)
    assert output == data[round(scan.skipped_seconds * fmt.pcm_sample_size) :]


@pytest.mark.parametrize("hits", [[], [2.0], [1.0, 1.4, 2.18], [0.05, 0.55, 1.05], [4.5, 5, 5.5]])
async def test_drum_mode_protects_the_start(hits: list[float]) -> None:
    """Keep music with no pulse, irregular hits, an immediate beat or a late beat."""
    data = _drums(hits)
    scan = intro_scan_for(_config("drum_beat"), cast("Any", flow_queue_item("b", "B", 20)), PCM, 1)
    assert scan is not None
    assert scan.max_seconds == 5
    output = b"".join([part async for part in scan.trim_intro_pcm(_parts(data), PCM)])
    assert scan.skipped_seconds == 0
    assert output == data


async def test_drum_mode_ignores_stationary_noise() -> None:
    """Chance fluctuations in steady noise must not act as a bass drum pattern."""
    fmt = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=8000, bit_depth=32, channels=1
    )
    data = np.random.default_rng(5).normal(0, 0.12, 20 * fmt.sample_rate).astype("<f4").tobytes()
    scan = intro_scan_for(_config("drum_beat"), cast("Any", flow_queue_item("b", "B", 100)), fmt, 1)
    assert scan is not None
    output = b"".join([part async for part in scan.trim_intro_pcm(_parts(data), fmt)])
    assert scan.skipped_seconds == 0
    assert output == data


def _rhythmic_intro(kind: str) -> bytes:
    """Regular note attacks and clicks that have a tempo but no drum track."""
    rate = PCM.sample_rate
    signal = np.zeros(10 * rate)
    phase = np.arange(rate // 3) / rate
    for i in range(10):
        if kind == "click":
            note = np.zeros_like(phase)
            note[:4] = 0.6
        elif kind == "bass":
            note = 0.5 * np.sin(2 * np.pi * 110 * phase) * np.exp(-14 * phase)
        else:
            fundamental = (220, 330, 440, 275)[i % 4]
            note = sum(
                0.25 * np.sin(2 * np.pi * fundamental * n * phase) / n for n in range(1, 13)
            ) * np.exp(-10 * phase)
        start = round((0.6 + i * 0.5) * rate)
        signal[start : start + len(note)] = note
    return (np.repeat(signal, 2) * 32767).astype("<i2").tobytes()


@pytest.mark.parametrize("kind", ["bass", "arpeggio", "click"])
@pytest.mark.parametrize("drums", ["kick", "snare", "none"])
async def test_drum_mode_rejects_regular_notes_before_the_drums(kind: str, drums: str) -> None:
    """Keep the first audible note on fallback, or skip all the way to a confirmed pattern."""
    data = _rhythmic_intro(kind)
    if drums != "none":
        hits = [6.11, 6.61, 7.11, 7.61]
        rhythm = _drums(hits, snare=drums == "snare")
        split = 6 * PCM.pcm_sample_size
        data = data[:split] + rhythm[split:]
    scan = IntroScan(None, 10)
    output = b"".join([part async for part in scan.trim_intro_pcm(_parts(data), PCM)])
    expected = 0.6 if drums == "none" else 5.91
    assert scan.skipped_seconds == pytest.approx(expected, abs=0.04)
    assert output == data[round(scan.skipped_seconds * PCM.pcm_sample_size) :]


@pytest.mark.parametrize("hits", [[1, 1.5, 2], [1, 1.5, 2, 2.8], [1, 1.5, 1.7, 2, 2.5]])
async def test_drum_mode_requires_a_continuous_pattern(hits: list[float]) -> None:
    """Three hits or a regular subset of an irregular fill do not confirm a drum groove."""
    data = _drums(hits)
    scan = IntroScan(None, 10)
    assert b"".join([part async for part in scan.trim_intro_pcm(_parts(data), PCM)]) == data
    assert scan.skipped_seconds == 0
