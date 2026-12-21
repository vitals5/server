"""Tests that ``play_index`` resets the queue's elapsed clock with the item switch."""

from __future__ import annotations

import time
from functools import partial
from typing import cast
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from music_assistant_models.enums import CrossfadeMode, PlaybackState, QueueOption, SleepTimerMode
from music_assistant_models.errors import InvalidCommand, MediaNotFoundError
from music_assistant_models.media_items import Track
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import CONF_CROSSFADE_DURATION, CONF_DJ_MODE_ENABLED
from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData, SleepTimerTarget
from music_assistant.controllers.streams import StreamsController
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.errors import RadioStreamRefusedError
from music_assistant.controllers.streams.flow_skip import FlowLog
from music_assistant.models.music_provider import MusicProvider, ProviderStreamLimitError
from tests.common import bare_queue_controller
from tests.controllers.streams.transition_rig import (
    PROVIDER_ALBUM,
    TEST_PCM_FORMAT,
    album_queue_item,
)

QUEUE_ID = "q1"
STALE_ELAPSED = 43_217.7


def _controller_with_stale_queue() -> tuple[
    PlayerQueuesController, PlayerQueue, list[tuple[str | None, float]]
]:
    """Build a bare controller mid-way through item "old", recording signal_update states."""
    ctrl = bare_queue_controller()
    queue = PlayerQueue(queue_id=QUEUE_ID, active=True, display_name="Q1", available=True, items=2)
    items = [
        QueueItem(queue_id=QUEUE_ID, queue_item_id="old", name="old", duration=50_000),
        QueueItem(queue_id=QUEUE_ID, queue_item_id="new", name="new", duration=279),
    ]
    queue.current_index = 0
    queue.current_item = items[0]
    queue.elapsed_time = STALE_ELAPSED
    queue.elapsed_time_last_updated = time.time() - 900
    queue_data = PlayerQueueData(queue=queue)
    queue_data.items = items
    ctrl._queue_data = {QUEUE_ID: queue_data}

    signals: list[tuple[str | None, float]] = []

    def _record_signal(_queue_id: str, items_changed: bool = False) -> None:  # noqa: ARG001
        item = queue.current_item
        signals.append((item.queue_item_id if item else None, queue.elapsed_time))

    ctrl.signal_update = Mock(side_effect=_record_signal)  # type: ignore[method-assign]
    ctrl._check_player_permission = Mock()  # type: ignore[method-assign]
    ctrl._set_transitioning = Mock()  # type: ignore[method-assign]
    ctrl._load_item = AsyncMock()  # type: ignore[method-assign]
    ctrl._get_next_index = Mock(return_value=None)  # type: ignore[method-assign]
    ctrl.player_media_from_queue_item = AsyncMock()  # type: ignore[method-assign]
    ctrl.mass = MagicMock()
    ctrl.mass.players.get_player.return_value.offline_by_power_control = False
    # the queue's player is not in a group
    ctrl.mass.players.get_playback_owner = Mock(side_effect=lambda player: player)
    ctrl.mass.players.play_media = AsyncMock()
    ctrl.logger = MagicMock()  # the retry-fallback path logs a warning
    return ctrl, queue, signals


async def test_play_index_resets_elapsed_with_item_switch() -> None:
    """Starting a new item zeroes elapsed_time, freshens its timestamp and takes its speed."""
    ctrl, queue, signals = _controller_with_stale_queue()
    queue.playback_speed = 2.0
    before = time.time()

    await ctrl.play_index(QUEUE_ID, 1)

    assert queue.current_item is not None
    assert queue.current_item.queue_item_id == "new"
    assert queue.elapsed_time == 0
    assert queue.elapsed_time_last_updated >= before
    assert queue.playback_speed == 1.0
    # no signaled state may pair the new item with the previous item's elapsed
    assert all(elapsed == 0 for item_id, elapsed in signals if item_id == "new"), signals


async def test_play_index_sets_elapsed_to_seek_position() -> None:
    """A seeked start (resume, audiobook resume point) anchors elapsed at the seek."""
    ctrl, queue, signals = _controller_with_stale_queue()

    await ctrl.play_index(QUEUE_ID, 1, seek_position=30)

    assert queue.elapsed_time == 30
    assert all(elapsed == 30 for item_id, elapsed in signals if item_id == "new"), signals


async def test_play_index_moves_the_sleep_timer_stop_to_the_new_item() -> None:
    """A user switch moves the point a sleep timer stops at to the end of the new item."""
    ctrl, _queue, _signals = _controller_with_stale_queue()
    queue_data = ctrl._queue_data[QUEUE_ID]
    queue_data.sleep_timer_target = SleepTimerTarget(SleepTimerMode.END_OF_ITEM, "old", 50_000)

    await ctrl.play_index(QUEUE_ID, 1)

    assert queue_data.sleep_timer_target == SleepTimerTarget(SleepTimerMode.END_OF_ITEM, "new", 279)


async def test_play_index_drops_a_step_that_has_not_played_yet() -> None:
    """An item that starts to play takes the place of a next or a previous that still waits."""
    ctrl, _queue, _signals = _controller_with_stale_queue()

    await ctrl._play_index(QUEUE_ID, 1, None, fade_in=False)

    # the second for which the step holds its item back, and its move once that waits
    step = f"queue_play_index_{QUEUE_ID}"
    ctrl.mass.cancel_timer.assert_any_call(step)  # type: ignore[attr-defined]
    ctrl.mass.cancel_task.assert_any_call(step)  # type: ignore[attr-defined]


async def test_seek_publishes_target_before_restarting_stream() -> None:
    """A seek publishes its target before play_index starts rebuilding the stream."""
    ctrl, queue, _signals = _controller_with_stale_queue()
    events: list[tuple[str, float]] = []
    before = time.time()

    def _record_signal(_queue_id: str, items_changed: bool = False) -> None:  # noqa: ARG001
        events.append(("signal", queue.elapsed_time))

    async def _record_restart(*_args: object, **_kwargs: object) -> None:
        events.append(("restart", queue.elapsed_time))

    ctrl.signal_update = Mock(side_effect=_record_signal)  # type: ignore[method-assign]
    play_index = AsyncMock(side_effect=_record_restart)
    ctrl._play_index = play_index  # type: ignore[method-assign]

    await ctrl.seek(QUEUE_ID, 30)

    play_index.assert_awaited_once_with(QUEUE_ID, 0, 30, fade_in=False, allow_flow_skip=False)
    # the play action's own bookkeeping updates around the seek carry whatever the queue
    # holds at that moment; the seek target itself must go out before the stream restarts
    assert events.index(("signal", 30)) < events.index(("restart", 30))
    assert queue.elapsed_time == 30
    assert queue.elapsed_time_last_updated >= before


@pytest.mark.parametrize(
    ("seek_to_start", "expected_position"),
    [(True, 0), (False, 1680)],
)
async def test_seek_to_start_skips_resume_point(
    seek_to_start: bool, expected_position: int
) -> None:
    """Seeking to 0 starts the item at 0, a plain start still picks up its resume point."""
    ctrl, queue, _signals = _controller_with_stale_queue()
    ctrl._get_resume_position = AsyncMock(return_value=1680)  # type: ignore[method-assign]

    if seek_to_start:
        await ctrl.seek(QUEUE_ID, 0)
    else:
        await ctrl.play_index(QUEUE_ID, 0)

    assert ctrl._load_item.await_args.kwargs["seek_position"] == expected_position  # type: ignore[attr-defined]
    assert queue.elapsed_time == expected_position


async def test_play_index_retry_fallback_discards_failed_items_seek_position() -> None:
    """Falling back to another item after a load failure zeroes elapsed_time, not seek_position."""
    ctrl, queue, signals = _controller_with_stale_queue()
    fallback_item = QueueItem(
        queue_id=QUEUE_ID, queue_item_id="fallback", name="fallback", duration=200
    )
    ctrl._queue_data[QUEUE_ID].items.append(fallback_item)
    ctrl._load_item = AsyncMock(side_effect=[MediaNotFoundError("unplayable"), None])  # type: ignore[method-assign]
    ctrl._get_next_index = Mock(return_value=2)  # type: ignore[method-assign]

    await ctrl.play_index(QUEUE_ID, 1, seek_position=45)

    assert queue.current_item is not None
    assert queue.current_item.queue_item_id == "fallback"
    assert queue.elapsed_time == 0
    assert all(elapsed == 0 for item_id, elapsed in signals if item_id == "fallback"), signals


async def test_seek_past_duration_still_raises() -> None:
    """The absolute seek keeps rejecting out-of-range positions (relative skip clamps instead)."""
    ctrl, _queue, _signals = _controller_with_stale_queue()
    ctrl.play_index = AsyncMock()  # type: ignore[method-assign]

    with pytest.raises(InvalidCommand, match="outside of duration range") as error:
        await ctrl.seek(QUEUE_ID, 50_001)
    assert error.value.translation_key == "seek_past_end"
    assert error.value.translation_args == ["old"]


async def test_play_index_stops_and_reports_a_source_capacity_failure() -> None:
    """Exhausted source capacity stops the queue instead of skipping to another item."""
    ctrl, _queue, _signals = _controller_with_stale_queue()
    queue_item = ctrl._queue_data[QUEUE_ID].items[1]
    provider = MagicMock(spec=MusicProvider)
    provider.max_concurrent_streams = 1
    provider.name = "Limited"
    provider.instance_id = "limited--1"
    ctrl._load_item = AsyncMock(  # type: ignore[method-assign]
        side_effect=ProviderStreamLimitError(provider, 15)
    )
    # another item is available, so a skip would otherwise be attempted
    ctrl._get_next_index = Mock(return_value=0)  # type: ignore[method-assign]
    ctrl.stop = AsyncMock()  # type: ignore[method-assign]

    with pytest.raises(ProviderStreamLimitError):
        await ctrl.play_index(QUEUE_ID, 1)

    assert queue_item.available
    assert ctrl._load_item.await_count == 1
    ctrl.stop.assert_awaited_once_with(QUEUE_ID)


@pytest.mark.asyncio
async def test_play_index_stops_and_reports_a_full_radio_station() -> None:
    """A full radio station stops the queue and reaches the user instead of a skip."""
    ctrl, _queue, _signals = _controller_with_stale_queue()
    queue_item = ctrl._queue_data[QUEUE_ID].items[1]
    ctrl._load_item = AsyncMock(  # type: ignore[method-assign]
        side_effect=RadioStreamRefusedError(
            "http://radio.example.com/stream", "403 Too many clients connected"
        )
    )
    # another item is available, so a skip would otherwise be attempted
    ctrl._get_next_index = Mock(return_value=0)  # type: ignore[method-assign]
    ctrl.stop = AsyncMock()  # type: ignore[method-assign]

    with pytest.raises(RadioStreamRefusedError):
        await ctrl.play_index(QUEUE_ID, 1)

    assert queue_item.available
    assert ctrl._load_item.await_count == 1
    ctrl.stop.assert_awaited_once_with(QUEUE_ID)


@pytest.mark.parametrize("command", ["index", "cue", "play", "replace", "next", "previous"])
async def test_manual_track_change_keeps_the_flow(command: str) -> None:
    """All routes to a manual start keep the active decoder until its tail is collected."""
    ctrl, queue, _signals = _controller_with_stale_queue()
    data = ctrl._queue_data[QUEUE_ID]
    data.session_id = "live"
    queue.state = PlaybackState.PLAYING
    queue.crossfade_enabled = queue.flow_mode = True
    mass = cast("MagicMock", ctrl.mass)
    mass.config.get_effective_player_queue_config_value.return_value = True
    mass.config.get_raw_core_config_value.side_effect = lambda _, key, _default: (
        True if key == CONF_DJ_MODE_ENABLED else 5
    )
    player = mass.players.get_player.return_value
    player.playback_state = PlaybackState.PLAYING
    player.fake_paused = False
    player.extra_data = {}
    mass.streams.trigger_flow_skip = AsyncMock(return_value=True)
    target = data.items[1]
    target.media_item = Track(item_id="test", provider="test", name="test", provider_mappings=set())
    if command in ("next", "previous"):
        if command == "next":
            ctrl._get_next_index = Mock(return_value=1)  # type: ignore[method-assign]
            await ctrl.next(QUEUE_ID)
        else:
            data.items.reverse()
            queue.current_index = 1
            queue.elapsed_time = 0
            queue.elapsed_time_last_updated = time.time()
            await ctrl.previous(QUEUE_ID)
        # Run the existing debounced callback without waiting a real second.
        step = next(
            call for call in mass.call_later.call_args_list if call.args[1] == ctrl._move_to_index
        )
        await step.args[1](*step.args[2:])
    elif command == "cue":
        await ctrl.play_index(QUEUE_ID, target.queue_item_id, seek_position=30)
    elif command == "index":
        await ctrl.play_index(QUEUE_ID, target.queue_item_id)
    else:
        data.items.pop()
        queue.items = 1
        await ctrl._enqueue_with_option(QUEUE_ID, [target], QueueOption(command))
    position = 30 if command == "cue" else 0
    mass.streams.trigger_flow_skip.assert_awaited_once_with(
        QUEUE_ID, target, seek_position=position
    )
    mass.players.play_media.assert_not_awaited()
    mass.streams.release_queue_streams.assert_not_called()
    assert data.session_id == "live"
    assert queue.current_item is target
    assert queue.current_index == (0 if command in ("replace", "previous") else 1)
    assert queue.elapsed_time == position


@pytest.mark.parametrize(
    "reason", ["disabled", "per_item", "paused", "zero", "no_stream", "off", "master_off"]
)
async def test_manual_skip_falls_back_to_player_restart(reason: str) -> None:
    """A refused skip and every disabled prerequisite use the ordinary player start."""
    ctrl, queue, _signals = _controller_with_stale_queue()
    queue.state = PlaybackState.PAUSED if reason == "paused" else PlaybackState.PLAYING
    queue.crossfade_enabled = reason != "off"
    queue.flow_mode = reason != "per_item"
    mass = cast("MagicMock", ctrl.mass)
    mass.config.get_effective_player_queue_config_value.return_value = reason != "disabled"
    mass.config.get_raw_core_config_value.side_effect = lambda _, key, _default: (
        reason != "master_off" if key == CONF_DJ_MODE_ENABLED else (0 if reason == "zero" else 5)
    )
    player = mass.players.get_player.return_value
    player.playback_state = queue.state
    player.extra_data = {}
    mass.streams.trigger_flow_skip = AsyncMock(return_value=False)
    target = ctrl._queue_data[QUEUE_ID].items[1]
    target.media_item = Track(item_id="test", provider="test", name="test", provider_mappings=set())
    await ctrl.play_index(QUEUE_ID, 1, seek_position=30)
    assert queue.elapsed_time == 30
    assert mass.streams.trigger_flow_skip.await_count == int(reason == "no_stream")
    mass.players.play_media.assert_awaited_once()


@pytest.mark.parametrize("stale", [False, True])
async def test_failed_cue_restarts_once_at_position(stale: bool) -> None:
    """A failed source retries the requested position unless a new session owns playback."""
    ctrl, queue, _signals = _controller_with_stale_queue()
    data = ctrl._queue_data[QUEUE_ID]
    log = FlowLog("live")
    data.flow_mode_stream_log = log
    data.session_id = "new" if stale else "live"
    queue.state = PlaybackState.PLAYING
    queue.current_index = 1
    queue.current_item = data.items[1]
    mass = cast("MagicMock", ctrl.mass)
    await ctrl.restart_failed_cue(data.items[1], 30, log)
    mass.streams.trigger_flow_skip.assert_not_called()
    if stale:
        mass.players.play_media.assert_not_awaited()
    else:
        mass.players.play_media.assert_awaited_once()
        assert queue.elapsed_time == 30


def _playing_album() -> tuple[PlayerQueuesController, FlowLog, QueueItem]:
    """Two tracks with the automatic same-album crossfade disabled."""
    ctrl, queue, _signals = _controller_with_stale_queue()
    data = ctrl._queue_data[QUEUE_ID]
    data.items = [album_queue_item(name, PROVIDER_ALBUM) for name in ("a", "b")]
    for item in data.items:
        item.queue_id = QUEUE_ID
        item.streamdetails = StreamDetails(
            provider="test",
            item_id=item.queue_item_id,
            audio_format=TEST_PCM_FORMAT,
            duration=180,
            allow_seek=True,
        )
    queue.state = PlaybackState.PLAYING
    queue.crossfade_enabled = queue.flow_mode = True
    data.session_id = "live"
    log = FlowLog(data.session_id)
    data.flow_mode_stream_log = log
    queue.current_item = log.current = data.items[0]
    mass = cast("MagicMock", ctrl.mass)
    mass.config.get_effective_player_queue_config_value.return_value = True
    settings = {CONF_DJ_MODE_ENABLED: True, CONF_CROSSFADE_DURATION: 15}
    mass.config.get_raw_core_config_value.side_effect = lambda _, key, default: settings.get(
        key, default
    )
    player = mass.players.get_player.return_value
    player.playback_state = PlaybackState.PLAYING
    player.extra_data = {}
    mass.player_queues = ctrl
    mass.streams.mass = mass
    mass.streams.audio = StreamsAudio(mass)
    mass.streams.get_crossfade_mode.return_value = CrossfadeMode.STANDARD_CROSSFADE
    mass.streams.trigger_flow_skip = partial(StreamsController.trigger_flow_skip, mass.streams)
    return ctrl, log, data.items[1]


async def test_explicit_transition_overrides_only_automatic_album_rule() -> None:
    """An explicit transition may mix this album, including a cue, without changing policy."""
    ctrl, log, target = _playing_album()
    mass = cast("MagicMock", ctrl.mass)
    assert not await mass.streams.trigger_flow_skip(QUEUE_ID, target)
    assert await ctrl.flow_transition(QUEUE_ID, "a", "b", 48) == {"status": "accepted"}
    assert log.target is target
    assert log.target_seek_position == 48
    assert log.skip_duration == 15
    assert ctrl._queue_data[QUEUE_ID].queue.elapsed_time == 48
    assert await ctrl.flow_transition(QUEUE_ID, "a", "b") == {"status": "already_buffered"}
    assert log.take_target() == (target, 48)
    await ctrl.restart_failed_cue(target, 48, log)
    mass.players.play_media.assert_not_awaited()
    mass.streams.release_queue_streams.assert_not_called()
    assert not await mass.streams.trigger_flow_skip(QUEUE_ID, target)


@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("ahead", "already_buffered"),
        ("late", "already_buffered"),
        ("seek", "not_ready"),
        ("replaced", "not_ready"),
        ("live", "not_mixable"),
        ("same_track", "not_mixable"),
        ("nonseekable", "invalid_cue"),
        ("end", "invalid_cue"),
        ("unknown", "invalid_cue"),
        ("negative", "invalid_cue"),
        ("error", "unavailable"),
        ("missing", "unavailable"),
        ("stale", "source_changed"),
        ("mixing", "busy"),
        ("seeking", "busy"),
        ("resolving", "busy"),
    ],
)
async def test_refused_transition_never_restarts(case: str, status: str) -> None:
    """A refusal leaves the queue, original player stream and cue untouched."""
    ctrl, log, target = _playing_album()
    data = ctrl._queue_data[QUEUE_ID]
    source = data.items[0]
    details = target.streamdetails
    assert details is not None
    cue = 48
    if case == "ahead":
        log.current = target
    elif case == "late":
        cast("AsyncMock", ctrl._load_item).side_effect = lambda _: setattr(log, "current", target)
    elif case == "seek":
        data.queue.flow_mode = False
    elif case == "replaced":
        cast("AsyncMock", ctrl._load_item).side_effect = lambda _: setattr(
            data, "flow_mode_stream_log", FlowLog("live")
        )
    elif case == "live":
        details.is_realtime = True
        cue = 0
    elif case == "same_track":
        target.media_item = source.media_item
    elif case == "nonseekable":
        details.allow_seek = False
    elif case == "end":
        cue = 177
    elif case == "negative":
        cue = -1
    elif case == "unknown":
        details.duration = None
    elif case == "error":
        cast("AsyncMock", ctrl._load_item).side_effect = MediaNotFoundError("unavailable")
    elif case == "seeking":
        data.transitioning = True
    elif case == "resolving":
        log.resolving_transition = True
    elif case == "mixing":
        log.mixing_skip = True
    result = await ctrl.flow_transition(
        QUEUE_ID, "stale" if case == "stale" else "a", "missing" if case == "missing" else "b", cue
    )
    assert result == {"status": status}
    assert log.resolving_transition == (case == "resolving")
    if case in ("ahead", "seek", "stale", "mixing"):
        cast("AsyncMock", ctrl._load_item).assert_not_awaited()
    assert data.queue.current_item is source
    assert data.queue.elapsed_time == STALE_ELAPSED
    assert not log.skip_event.is_set()
    mass = cast("MagicMock", ctrl.mass)
    mass.players.play_media.assert_not_awaited()
    mass.streams.release_queue_streams.assert_not_called()
