"""AAC cue windows reuse the normal source slot and release it on every exit."""

import asyncio
from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.errors import InvalidDataError
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams import StreamsController
from music_assistant.helpers.ffmpeg import get_ffmpeg_stream
from tests.controllers.streams.stream_slot_rig import INSTANCE, PCM_FORMAT, SlotRig, seconds

if TYPE_CHECKING:
    from music_assistant_models.streamdetails import StreamDetails


@pytest.fixture
async def preview(monkeypatch: pytest.MonkeyPatch) -> tuple[SlotRig, StreamDetails]:
    """Use a provider with a single slot and an explicitly seekable track."""
    rig = SlotRig()
    item = rig.track("test", realtime=False)
    details = item.streamdetails
    assert details is not None
    rig.mass.streams.mass = rig.mass
    rig.mass.music.get_item = AsyncMock(return_value=item.media_item)
    monkeypatch.setattr(rig.provider, "get_stream_details", AsyncMock(return_value=details))
    return rig, details


@pytest.mark.parametrize(("start", "duration"), [(48, 30), (165, 12), (0, 30)])
async def test_cue_seek_and_encode(
    preview: tuple[SlotRig, StreamDetails],
    monkeypatch: pytest.MonkeyPatch,
    start: int,
    duration: int,
) -> None:
    """Seek once in the decoder and limit the encoder input to the requested clip."""
    rig, details = preview
    if start == 165:
        # Some custom providers seek natively and omit the duration.
        details.duration = None

    async def pcm() -> AsyncGenerator[bytes]:
        yield b"pcm"

    async def encode(**kwargs: Any) -> AsyncGenerator[bytes]:
        assert kwargs["output_format"].content_type == ContentType.AAC
        assert kwargs["extra_input_args"] == ["-t", str(duration)]
        assert await anext(kwargs["audio_input"]) == b"pcm"
        yield b"aac"

    media = MagicMock(return_value=pcm())
    monkeypatch.setattr(rig.audio, "get_media_stream", media)
    monkeypatch.setattr("music_assistant.controllers.streams.controller.get_ffmpeg_stream", encode)
    if start:
        stream = StreamsController.get_preview_stream(
            rig.mass.streams, INSTANCE, details.item_id, start=start, duration=duration
        )
    else:
        stream = StreamsController.get_preview_stream(rig.mass.streams, INSTANCE, details.item_id)
    assert [part async for part in stream] == [b"aac"]
    media.assert_called_once_with(streamdetails=details, pcm_format=PCM_FORMAT, seek_position=start)


@pytest.mark.parametrize("reason", ["disabled", "live", "end", "past", "unknown", "negative"])
async def test_unsupported_cue_never_plays_from_zero(
    preview: tuple[SlotRig, StreamDetails],
    reason: str,
) -> None:
    """Refuse an invalid cue before opening any provider audio."""
    rig, details = preview
    start = 48
    if reason == "disabled":
        details.allow_seek = False
    elif reason == "live":
        details.is_realtime = True
    elif reason == "end":
        details.duration = start
    elif reason == "past":
        details.duration = start - 1
    elif reason == "unknown":
        details.duration = None
        details.stream_type = StreamType.HTTP
    elif reason == "negative":
        start = -1
    stream = StreamsController.get_preview_stream(
        rig.mass.streams, INSTANCE, details.item_id, start=start
    )
    with pytest.raises(InvalidDataError):
        await anext(stream)
    assert not rig.opened
    assert rig.slot_free()


@pytest.mark.parametrize("interrupt", [False, True])
async def test_real_aac_preview_releases_single_provider_slot(
    preview: tuple[SlotRig, StreamDetails],
    *,
    interrupt: bool,
) -> None:
    """A bounded clip and a client abort each close an otherwise endless source."""
    rig, details = preview
    closed = asyncio.Event()
    supplied = 0

    async def audio() -> AsyncGenerator[bytes]:
        nonlocal supplied
        try:
            while True:
                assert not rig.slot_free()
                supplied += 1
                yield seconds(1)
        finally:
            closed.set()

    rig.sources["test"] = audio
    stream = StreamsController.get_preview_stream(
        rig.mass.streams, INSTANCE, details.item_id, start=48, duration=5
    )
    async with asyncio.timeout(10):
        first = await anext(stream)
        assert first
        if interrupt:
            await stream.aclose()
        else:
            clip = first + b"".join([part async for part in stream])
        assert closed.is_set()
        assert rig.slot_free()
        assert supplied < 198
        if interrupt:
            return

        async def encoded() -> AsyncGenerator[bytes]:
            yield clip

        decoded = get_ffmpeg_stream(
            encoded(), AudioFormat(content_type=ContentType.AAC), PCM_FORMAT
        )
        size = sum([len(chunk) async for chunk in decoded])
        # AAC can add encoder priming and partial frame padding.
        assert size / PCM_FORMAT.pcm_sample_size == pytest.approx(5, abs=0.1)


async def test_decoder_uses_track_length_for_seek(
    preview: tuple[SlotRig, StreamDetails],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing source length must not make the decoder silently ignore -ss."""
    rig, details = preview
    details.duration = None
    details.stream_type = StreamType.HTTP
    rig.mass.music.get_item.return_value.duration = 210
    media = MagicMock(wraps=rig.audio.get_media_stream)
    monkeypatch.setattr(rig.audio, "get_media_stream", media)
    rig.sources["test"] = _short_audio
    stream = StreamsController.get_preview_stream(
        rig.mass.streams, INSTANCE, details.item_id, start=78, duration=5
    )
    assert b"".join([part async for part in stream])
    assert media.call_args.kwargs["streamdetails"].duration == 210
    assert media.call_args.kwargs["seek_position"] == 78
    assert details.duration is None


async def _short_audio() -> AsyncGenerator[bytes]:
    yield seconds(5)


async def test_live_radio_preview_clamps_duration_and_rejects_seek(
    preview: tuple[SlotRig, StreamDetails],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Radio previews allow start=0 (capped at 600s) and reject any non-zero seek."""
    rig, details = preview
    details.duration = None
    details.is_realtime = True

    async def pcm() -> AsyncGenerator[bytes]:
        yield b"pcm"

    async def encode(**kwargs: Any) -> AsyncGenerator[bytes]:
        assert kwargs["extra_input_args"] == ["-t", "600"]
        assert await anext(kwargs["audio_input"]) == b"pcm"
        yield b"aac-live"

    monkeypatch.setattr(rig.audio, "get_media_stream", MagicMock(return_value=pcm()))
    monkeypatch.setattr("music_assistant.controllers.streams.controller.get_ffmpeg_stream", encode)

    with pytest.raises(InvalidDataError):
        await anext(
            StreamsController.get_preview_stream(
                rig.mass.streams,
                INSTANCE,
                details.item_id,
                media_type=MediaType.RADIO,
                start=10,
                duration=120,
            )
        )
    assert not rig.opened

    stream = StreamsController.get_preview_stream(
        rig.mass.streams,
        INSTANCE,
        details.item_id,
        media_type=MediaType.RADIO,
        start=0,
        duration=999,
    )
    assert [part async for part in stream] == [b"aac-live"]
