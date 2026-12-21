"""The cue command authorizes a track window independently of the guest sample."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.auth import Scope
from music_assistant_models.errors import InvalidDataError

from music_assistant.controllers.music.media.tracks import TracksController
from music_assistant.helpers.api import parse_arguments, run_api_command
from music_assistant.mass import MusicAssistant
from tests.controllers.music.helpers import create_track


async def test_preview_command_scopes(music_mass_module: MusicAssistant) -> None:
    """Only queue controllers may choose the cue offset."""
    handlers = music_mass_module.command_handlers
    assert handlers["music/tracks/cue_preview"].required_scope == Scope.QUEUES_CONTROL
    assert handlers["music/tracks/preview"].required_scope == Scope.LIBRARY_READ


@pytest.mark.parametrize(
    ("length", "start", "requested", "effective"),
    [
        (200, 78, 30, 30),
        (200, 0, 1, 5),
        (200, 10, 90, 45),
        (200, 197, 30, 3),
        (200.5, 200, 30, 1),
        (0, 78, 30, 30),
    ],
)
async def test_cue_window(
    monkeypatch: pytest.MonkeyPatch,
    length: float,
    start: int,
    requested: int,
    effective: int,
) -> None:
    """Even a track with a provider sample uses its actual audio at the chosen cue."""
    mock_mass = MagicMock()
    tracks = TracksController(mock_mass)
    track = create_track("source", "id", duration=length)
    track.metadata.preview = "https://example.com/sample"
    lookup = AsyncMock(return_value=track)
    monkeypatch.setattr(tracks, "get_provider_item", lookup)
    mint = mock_mass.webserver.create_preview_url
    mint.return_value = "/preview?token=opaque"
    result = await tracks.get_cue_preview_url("source", "id", start, requested)
    lookup.assert_awaited_once_with("id", "source")
    mint.assert_called_once_with("source", "id", start=start, duration=effective)
    assert result == {
        "url": mint.return_value,
        "start": start,
        "duration": effective,
        "track_duration": length,
    }


@pytest.mark.parametrize("start", [-1, 200, 201, 1.5, True, "48"])
async def test_invalid_cue_start(
    monkeypatch: pytest.MonkeyPatch,
    start: Any,
) -> None:
    """Invalid offsets must not mint a token."""
    mock_mass = MagicMock()
    tracks = TracksController(mock_mass)
    monkeypatch.setattr(
        tracks, "get_provider_item", AsyncMock(return_value=create_track("source", "id"))
    )
    with pytest.raises(InvalidDataError):
        await tracks.get_cue_preview_url("source", "id", start)
    mock_mass.webserver.create_preview_url.assert_not_called()


async def test_guest_sample_and_default_cue(monkeypatch: pytest.MonkeyPatch) -> None:
    """A guest still gets the provider sample first and the original hosted fallback."""
    mock_mass = MagicMock()
    tracks = TracksController(mock_mass)
    track = create_track("source", "id")
    track.metadata.preview = "https://example.com/sample"
    monkeypatch.setattr(tracks, "get_provider_item", AsyncMock(return_value=track))
    mint = mock_mass.webserver.create_preview_url
    mint.return_value = "/preview?token=opaque"
    assert await tracks.get_preview_url("source", "id") == track.metadata.preview
    mint.assert_not_called()
    track.metadata.preview = None
    assert await tracks.get_preview_url("source", "id") == mint.return_value
    mint.assert_called_once_with("source", "id")
    result = await tracks.get_cue_preview_url("source", "id")
    assert result["start"] == 0
    assert result["duration"] == 30


@pytest.mark.parametrize(("field", "value"), [("start", -0.5), ("start", "48"), ("duration", 2.5)])
async def test_cue_command_rejects_coerced_seconds(
    music_mass_module: MusicAssistant, field: str, value: str | float
) -> None:
    """The actual API parser must not silently move a cue or change its length."""
    handler = music_mass_module.command_handlers["music/tracks/cue_preview"]
    args = parse_arguments(
        handler.signature,
        handler.type_hints,
        {"provider_instance_id_or_domain": "source", "item_id": "id", field: value},
    )
    with pytest.raises(InvalidDataError):
        await run_api_command(music_mass_module, handler, args)
