"""Tests for player_queues/clear with keep_current_item=True."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, Mock

import pytest
from music_assistant_models.enums import PlaybackState
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem

from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.streams.flow_skip import FlowLog
from tests.common import bare_queue_controller


def _item(queue_id: str, item_id: str, sort_index: int = 0) -> QueueItem:
    """Create a minimal QueueItem for clear-upcoming tests."""
    return QueueItem(
        queue_id=queue_id,
        queue_item_id=item_id,
        name=f"Track {item_id}",
        duration=180,
        sort_index=sort_index,
    )


def _setup_controller(
    *,
    state: PlaybackState = PlaybackState.PLAYING,
    current_index: int | None = 1,
    index_in_buffer: int | None = 1,
    shuffle_enabled: bool = False,
    is_dynamic: bool = False,
) -> tuple[Any, PlayerQueueData, list[QueueItem]]:
    """Build a bare PlayerQueuesController with four queued items."""
    ctrl: Any = bare_queue_controller()
    ctrl.logger = Mock()
    ctrl.mass = MagicMock()
    ctrl.mass.players.get_player = Mock(return_value=None)
    ctrl.mass.players._drop_fake_pause = Mock()
    ctrl.mass.create_task = Mock()
    ctrl.signal_update = Mock()
    ctrl.update_next_item_on_player = Mock()
    ctrl.release_unneeded_audio = Mock()
    ctrl.stop = Mock()
    ctrl._resolve_queue_id = lambda queue_id: queue_id
    ctrl._check_player_permission = Mock()
    ctrl._cancel_content_work = Mock()
    ctrl._managed_pool = Mock()
    ctrl._smart_shuffle = Mock()
    ctrl._smart_shuffle.is_enabled = Mock(return_value=False)
    ctrl.is_smart_shuffle_active = Mock(return_value=False)

    items = [_item("q1", f"i{idx}", sort_index=idx) for idx in range(4)]
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=len(items),
        state=state,
        current_index=current_index,
        current_item=items[current_index] if current_index is not None else None,
        next_item=(
            items[current_index + 1]
            if current_index is not None and current_index + 1 < len(items)
            else None
        ),
        index_in_buffer=index_in_buffer,
        shuffle_enabled=shuffle_enabled,
        is_dynamic=is_dynamic,
    )
    data = PlayerQueueData(queue=queue, items=list(items))
    ctrl._queue_data = {"q1": data}
    return ctrl, data, items


async def test_clear_keep_current_item_preserves_playing_track_and_clears_upcoming() -> None:
    """Clearing while playing keeps only Deck A at index 0 and allows loading new items."""
    ctrl, data, items = _setup_controller(
        state=PlaybackState.PLAYING,
        current_index=1,
        index_in_buffer=1,
        shuffle_enabled=True,
        is_dynamic=False,
    )
    log = FlowLog("sess-1")
    log.request(items[2], 8.0, seek_position=0)
    data.flow_mode_stream_log = log
    data.next_item_id_enqueued = items[2].queue_item_id
    data.next_item_replaceable = True
    data.play_next_item_ids.add(items[2].queue_item_id)

    ctrl.clear("q1", keep_current_item=True)

    ctrl.stop.assert_not_called()
    ctrl._cancel_content_work.assert_called_once_with("q1")
    assert data.queue.state == PlaybackState.PLAYING
    assert data.queue.items == 1
    assert data.items == [items[1]]
    assert data.queue.current_index == 0
    assert data.queue.index_in_buffer == 0
    assert data.queue.current_item is items[1]
    assert data.queue.next_item is None
    assert data.queue.shuffle_enabled is True
    assert items[1].sort_index == 0

    def _upcoming_state() -> tuple[str | None, bool, set[str]]:
        return (
            data.next_item_id_enqueued,
            data.next_item_replaceable,
            data.play_next_item_ids,
        )

    assert _upcoming_state() == (None, False, set())
    assert not log.skip_event.is_set()

    new1 = _item("q1", "n1")
    new2 = _item("q1", "n2")
    await ctrl.load("q1", [new1, new2], insert_at_index=1)
    assert data.items == [items[1], new1, new2]
    assert data.queue.current_index == 0
    assert data.queue.current_item is items[1]
    assert data.queue.next_item is new1


def test_clear_keep_current_item_clears_dynamic_queue_sources() -> None:
    """Clearing a dynamic playing queue drops dynamic mode and its forced shuffle."""
    ctrl, data, items = _setup_controller(
        state=PlaybackState.PLAYING,
        current_index=1,
        index_in_buffer=1,
        shuffle_enabled=True,
        is_dynamic=True,
    )

    ctrl.clear("q1", keep_current_item=True)

    ctrl.stop.assert_not_called()
    assert data.queue.is_dynamic is False
    assert data.queue.shuffle_enabled is False
    assert data.queue.current_index == 0
    assert data.queue.current_item is items[1]
    assert data.items == [items[1]]


@pytest.mark.parametrize("state", [PlaybackState.IDLE, PlaybackState.PAUSED])
def test_clear_keep_current_item_falls_back_to_full_clear_when_idle_or_paused(
    state: PlaybackState,
) -> None:
    """Idle or paused queues perform a normal full clear even with keep_current_item=True."""
    ctrl, data, _items = _setup_controller(
        state=state,
        current_index=1,
        index_in_buffer=1,
        shuffle_enabled=True,
    )

    ctrl.clear("q1", keep_current_item=True)

    assert data.items == []
    assert data.queue.current_index is None
    assert data.queue.current_item is None
    assert data.queue.next_item is None
    assert data.queue.shuffle_enabled is False


def test_clear_default_still_clears_all_when_playing() -> None:
    """Default player_queues/clear keeps existing full-clear behavior when flag is omitted."""
    ctrl, data, _items = _setup_controller(
        state=PlaybackState.PLAYING,
        current_index=1,
        index_in_buffer=1,
        shuffle_enabled=True,
    )

    ctrl.clear("q1")

    assert data.items == []
    assert data.queue.current_index is None
    assert data.queue.current_item is None
    assert data.queue.next_item is None
    assert data.queue.shuffle_enabled is False
