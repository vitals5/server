"""Quiet endings in continuous playback."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import numpy as np
import pytest
from music_assistant_models.enums import ContentType, CrossfadeMode, MediaType
from music_assistant_models.errors import QueueEmpty
from music_assistant_models.media_items import AudioFormat

from music_assistant.constants import (
    CONF_CROSSFADE_DURATION,
    CONF_DJ_MODE_ENABLED,
    CONF_DJ_OUTRO_TRIM_MODE,
)
from music_assistant.controllers.streams.outro import OutroDetector, outro_detector
from tests.controllers.streams.transition_rig import (
    SAMPLE_SIZE,
    TEST_PCM_FORMAT,
    flow_queue_item,
    two_track_flow_audio,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


async def _run_flow(
    monkeypatch: pytest.MonkeyPatch, mode: str, duration: int, low: range, *, allowed: bool = True
) -> tuple[float, float]:
    first = flow_queue_item("a", "A", duration)
    second = flow_queue_item("b", "B", 30)
    audio, queue, mass = two_track_flow_audio(
        monkeypatch, next_item=second, load_next=[second, QueueEmpty], crossfade_allowed=allowed
    )
    settings = {
        CONF_DJ_MODE_ENABLED: True,
        CONF_DJ_OUTRO_TRIM_MODE: mode,
        CONF_CROSSFADE_DURATION: 5,
    }
    mass.config.get_raw_core_config_value.side_effect = lambda _core, key, default: settings.get(
        key, default
    )
    loud = np.full(SAMPLE_SIZE // 2, 16422, dtype="<i2").tobytes()
    quiet = np.full(SAMPLE_SIZE // 2, 583, dtype="<i2").tobytes()
    closed = False

    async def items(item: SimpleNamespace, **_kwargs: Any) -> AsyncGenerator[bytes]:
        nonlocal closed
        if item is first:
            try:
                pcm = b"".join(quiet if i in low else loud for i in range(duration))
                # Cross the trigger and the end of the tail inside chunks.
                for start in range(0, len(pcm), 38400):
                    yield pcm[start : start + 38400]
            finally:
                closed = True
        else:
            assert closed
            yield loud * 30

    monkeypatch.setattr(audio, "get_queue_item_stream", items)
    stream = audio.get_queue_flow_stream(cast("Any", queue), cast("Any", first), TEST_PCM_FORMAT)
    rendered = b"".join([part async for part in stream])
    # The lossless test mixer concatenates, so no overlap is counted twice.
    return len(rendered) / SAMPLE_SIZE - 30, first.streamdetails.duration


@pytest.mark.parametrize(("mode", "expected"), [("energy_drop", 22), ("off", 30), ("silence", 30)])
async def test_outro_triggers_early_on_fadeout(
    monkeypatch: pytest.MonkeyPatch, mode: str, expected: int
) -> None:
    """Two quiet seconds and the five-second tail end at 22, preserving duration."""
    assert await _run_flow(monkeypatch, mode, 30, range(15, 30)) == (expected, 30)


async def test_outro_ignores_quiet_middle_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    """A quiet bridge outside the safety window cannot end playback."""
    assert await _run_flow(monkeypatch, "energy_drop", 60, range(10, 15)) == (60, 60)


async def test_outro_needs_a_transition(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep playing when the next boundary cannot be blended."""
    assert await _run_flow(monkeypatch, "energy_drop", 30, range(15, 30), allowed=False) == (30, 30)


async def test_outro_respects_existing_tail(monkeypatch: pytest.MonkeyPatch) -> None:
    """An ending already inside the transition plays normally."""
    assert await _run_flow(monkeypatch, "energy_drop", 30, range(23, 30)) == (30, 30)


@pytest.mark.parametrize(
    ("media", "duration", "live", "mode"),
    [
        (MediaType.RADIO, 60, False, CrossfadeMode.STANDARD_CROSSFADE),
        (MediaType.TRACK, 60, True, CrossfadeMode.STANDARD_CROSSFADE),
        (MediaType.TRACK, 19, False, CrossfadeMode.STANDARD_CROSSFADE),
        (MediaType.TRACK, 0, False, CrossfadeMode.STANDARD_CROSSFADE),
        (MediaType.TRACK, 60, False, CrossfadeMode.VOICE_OVER),
        (MediaType.TRACK, 60, False, CrossfadeMode.DISABLED),
    ],
)
def test_outro_excludes_non_music_and_short_tracks(
    media: MediaType, duration: int, live: bool, mode: CrossfadeMode
) -> None:
    """Only finite music items with a regular fade are eligible."""
    mass = MagicMock()
    mass.config.get_raw_core_config_value.side_effect = lambda _, key, _default: (
        True if key == CONF_DJ_MODE_ENABLED else "silence"
    )
    item = flow_queue_item("a", "A", duration)
    item.media_type = media
    item.streamdetails.is_realtime = live
    assert outro_detector(mass, cast("Any", item), mode, TEST_PCM_FORMAT, 1) is None


@pytest.mark.parametrize(
    ("encoding", "depth"),
    [
        (ContentType.PCM_S16LE, 16),
        (ContentType.PCM_S24LE, 24),
        (ContentType.PCM_S32LE, 32),
        (ContentType.PCM_F32LE, 32),
    ],
)
async def test_silence_requires_eight_consecutive_windows(
    encoding: ContentType, depth: int
) -> None:
    """Loud samples reset the counter. Negative near-silence must sign-extend."""
    fmt = AudioFormat(content_type=encoding, sample_rate=44100, bit_depth=depth, channels=2)
    detector = OutroDetector(fmt, -40)
    floating = encoding == ContentType.PCM_F32LE
    quiet = (
        np.float32(-0.002).tobytes()
        if floating
        else (-1).to_bytes(depth // 8, "little", signed=True)
    )
    loud = (
        np.float32(-0.5).tobytes()
        if floating
        else (-(1 << (depth - 2))).to_bytes(depth // 8, "little", signed=True)
    )
    count = 44100 // 4 * 2
    assert (
        await asyncio.to_thread(
            detector.consume, quiet * (7 * count) + loud * count + quiet * (8 * count - 1)
        )
        is None
    )
    assert not detector.outro_detected
    assert await asyncio.to_thread(detector.consume, quiet * 10) == len(quiet)
    assert detector.outro_detected
