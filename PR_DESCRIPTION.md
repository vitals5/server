# Crossfade on skip for continuous playback

## Behaviour and configuration

Enable **Crossfade on skip** under **Settings → Playback → Crossfade** for
all players or set it on an individual queue. The global default is off.
Queues inherit the global value unless they have an explicit override.
Enable regular crossfade as well. Smart Crossfade plans the transition at the actual cut
using the buffered audio and cached beat and vocal analysis. When the
window or analysis is insufficient, it uses the standard crossfade.

The playback owner's queue selects Continuous stream (Flow Mode) on supported
protocols while the option is active. The stored playback method remains
intact and takes effect again when the option is disabled. A local change
restarts that queue if it is playing. A global change leaves existing streams
running and selects the method at the next playback start.

A speaker can hold several seconds of audio that the server has already sent.
Expect a delay of roughly 2–10 seconds depending on the device. Preparing the
new source can add more time. Disabling the setting restores the regular
player restart.

## How the transition works

- Next and previous keep the existing debounce and previous-track rules.
  They converge with play by index and play or replace media at the queue's
  start path. Transport seeks and fade-in starts retain their existing handling.
  An explicit play-by-index cue targets a source second in the incoming
  track. A cue requires a seekable track with over three seconds remaining.
  The play log credits the overlap to the incoming track from its first
  frame. Smart Crossfade rebases its grid on the cue and adjusts overlap
  on the outgoing side to keep the cue intact.
  The queue checks the player's state and the opt-in before opening a new
  playback session. A refused request falls through to the regular start.
- Each producer owns a flow log, session ID, event and pending target. Only
  the active session accepts requests. Track eligibility includes the existing
  album policy. Live radio, announcements and declared voice overlaps are
  excluded. Repeated requests replace the pending selection. Once a target
  has been taken, another skip applies to the new track.
- The decoder retains the first unplayed PCM frames up to the configured
  window or EOF. Closing its generator and stale prefetch releases readers
  before the new source opens. The stream keeps its PCM format and hands
  the two parts to the configured mixer. A manual cut can be shorter
  than three seconds and bypasses the natural ending's 200 ms silence trim.
- Output bytes and the incoming seek offset follow the existing play log.
  A skip never writes the shortened playback length back as the full song
  duration. A replacement keeps the outgoing reader alive across the list
  swap. Pause during a transition uses the existing stop-and-resume path.
  If a cue fails to open, the active queue retries once through a regular
  player start at the requested position.

## Verification

The starting point was upstream dev at `994933fb5`. Local checks used Python
3.14.11 and FFmpeg 8.1. The clean baseline had 40,297 passing tests, 19 skips
and three failures involving root permissions, OpenSSL subject formatting
and a scenario timeout.

The full feature run had 40,312 passing tests, 19 skips and five failures.
Two exposed regressions in dynamic replacement and pause on an offline
player. Both were fixed. All five passed on rerun with restricted file
permissions and Debian Trixie's OpenSSL 3.5.9. The file-stream and grouping
tests passed in isolation. These counts distinguish the full run from the
targeted reruns.

After the corrections, all 5,651 tests under `tests/controllers/player_queues`
and `tests/controllers/streams` passed. Ruff lint and format checks, mypy,
all pre-commit hooks and actionlint passed.

The new coverage includes queue commands, fallback, rapid requests, short
tails, cancellation, failure to open a target and a real FFmpeg sample check.
The FFmpeg test verifies the full 1.5-second overlap with a longer
configured duration. No physical speaker or Home Assistant Supervisor was used.

The automatic Flow Mode and global default update passed all 9,808 tests in
the queue, stream, configuration, player controller and model suites. The
settings API tests cover inheritance, local overrides and reset. The protocol
tests cover group playback and restoration of both per-track methods. A
separate routing check verified HTTP and raw PCM selection with an inherited
setting and a local override, including the radio exclusion. Ruff, mypy and
all repository hooks passed.
