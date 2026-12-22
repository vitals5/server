"""Playback log and manual transitions owned by a single flow producer."""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from math import isfinite
from typing import TYPE_CHECKING

from music_assistant_models.player_queue import PlayLogEntry

from music_assistant.constants import MIN_CROSSFADE_DURATION

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant_models.queue_item import QueueItem


def cue_allowed(item: QueueItem, position: int) -> bool:
    """Check a nonzero cue against the resolved provider and its remaining audio."""
    details = item.streamdetails
    return (
        details is not None
        and not details.is_realtime
        and details.allow_seek
        and details.duration is not None
        and isfinite(details.duration)
        and 0 < position < details.duration - MIN_CROSSFADE_DURATION
    )


class FlowLog(list[PlayLogEntry]):
    """Keep control of a flow stream with its log, including when a player probes twice."""

    def __init__(self, session_id: str | None) -> None:
        """Create an empty log for one playback session."""
        super().__init__()
        self.session_id = session_id
        self.running = True
        self.current: QueueItem | None = None
        self.skip_event = asyncio.Event()
        self.target: QueueItem | None = None
        self.target_seek_position = 0
        self.skip_duration = 0.0
        self.cue_tempos: dict[int, tuple[float, float]] = {}
        self.live_transition = False
        self.allow_cue_restart = True
        self.resolving_transition = False
        self.mixing_skip = False
        self._stream: AsyncGenerator[bytes] | None = None
        self._reader: asyncio.Task[object] | None = None
        self._closed = asyncio.Event()

    def request(
        self,
        target: QueueItem,
        duration: float,
        seek_position: int = 0,
        *,
        allow_cue_restart: bool = True,
        live_transition: bool = False,
    ) -> None:
        """Replace an unconsumed request without starting a second producer."""
        self.skip_duration = duration
        self.allow_cue_restart = allow_cue_restart
        self.live_transition = live_transition
        self.target, self.target_seek_position = target, seek_position
        self.skip_event.set()

    def cancel_request(self) -> None:
        """Clear a pending or failed live request without stopping the producer."""
        self._clear_request()

    def take_target(self) -> tuple[QueueItem | None, int]:
        """Commit to the incoming track. Further requests apply to its own tail."""
        target, position = self.target, self.target_seek_position
        self._clear_request()
        self.mixing_skip = target is not None
        return target, position

    def cue_adjustment(self, index: int, elapsed: float) -> float:
        """Map elapsed output to source time during and after a tempo-matched cue."""
        if index not in self.cue_tempos:
            return 0
        duration, delta = self.cue_tempos[index]
        return delta * min(1.0, max(0.0, elapsed / duration))

    async def abort_skip(self) -> bool:
        """Close a suspended transition or interrupt the read currently feeding it."""
        pending = self.skip_event.is_set() or self.mixing_skip
        self._clear_request()
        if not pending or self._stream is None:
            return False
        if self._reader is None:
            await self._stream.aclose()
        elif self._reader is not asyncio.current_task():
            self._reader.cancel()
            await self._closed.wait()
        return True

    async def read(self, stream: AsyncGenerator[bytes]) -> AsyncGenerator[bytes]:
        """Track the reader only during a pull, never while the consumer owns the chunk."""
        self._stream = stream
        try:
            async with aclosing(stream):
                while True:
                    self._reader = asyncio.current_task()
                    try:
                        chunk = await anext(stream)
                    except StopAsyncIteration:
                        return
                    finally:
                        self._reader = None
                    yield chunk
        finally:
            self._stream = None
            self._clear_request()
            self.current = None
            self.running = False
            self._closed.set()

    def _clear_request(self) -> None:
        """Discard the whole pending request, including its source offset."""
        self.target = None
        self.target_seek_position = 0
        self.live_transition = False
        self.skip_event.clear()
        self.mixing_skip = False
