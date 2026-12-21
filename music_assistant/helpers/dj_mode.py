"""Global DJ Mode switch shared by playback protocols, queues and streams."""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant.constants import CONF_DJ_MODE_ENABLED, CONF_PLAYER_QUEUES

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant


def dj_mode_enabled(mass: MusicAssistant) -> bool:
    """Read the master switch without modifying stored feature or queue preferences."""
    return (
        mass.config.get_raw_core_config_value(CONF_PLAYER_QUEUES, CONF_DJ_MODE_ENABLED, False)
        is True
    )
