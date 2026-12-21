# Home Assistant DJ Mode

Use `build/ha-dj-mode` for combined testing and add-on releases.
The outro branch starts at `dev` (`d37a863e0`). The adaptive branch stacks
on the preset change at `8c3c93f39`. Review it against that preset commit,
then target upstream dev once the preset change has landed. The cue branch builds on the manual skip branch.

| Branch | Scope |
| --- | --- |
| [feat/manual-skip-crossfade](https://github.com/vitals5/server/tree/feat/manual-skip-crossfade) | Manual transitions in a running flow, global default, queue overrides and automatic continuous playback |
| [feat/flow-cue-point-crossfade](https://github.com/vitals5/server/tree/feat/flow-cue-point-crossfade) | Play by index at a protected source position, with a matching play log |
| [feat/flow-transition](https://github.com/vitals5/server/tree/feat/flow-transition) | Explicit transitions without a player restart, stacked on the cue branch |
| [feat/dj-transition-presets](https://github.com/vitals5/server/tree/feat/dj-transition-presets) | Fixed DJ transitions and standard fallback if FFmpeg rejects a preset |
| [feat/flow-master-limiter](https://github.com/vitals5/server/tree/feat/flow-master-limiter) | Optional peak control at the transition and final continuous output |
| [feat/smart-intro-skip](https://github.com/vitals5/server/tree/feat/smart-intro-skip) | Bounded lookahead and media-time offsets for incoming music tracks |
| [feat/smart-outro-trigger](https://github.com/vitals5/server/tree/feat/smart-outro-trigger) | Early crossfades at quiet endings in continuous playback |
| [feat/adaptive-dj-transitions](https://github.com/vitals5/server/tree/feat/adaptive-dj-transitions) | Tempo-based preset selection and optional incoming tempo correction |

## Playback settings

Open **Settings → Playback → DJ Mode** and select **Enable DJ Mode**.
The switch defaults to off, including on upgrade. All eight DJ options
are hidden and inactive while off. Their values and per-queue skip overrides
are retained. The next stream uses the stored playback method and output
settings. Regular crossfade and its duration remain under **Playback →
Crossfade**. Enable crossfade for blended transitions. An individual
queue can override the global skip setting when DJ Mode is on. Enabling skip fades selects continuous playback when
supported and leaves the saved playback method intact. Audio already
buffered at the speaker can delay a skip by roughly 2–10 seconds.

For a **Transition Now** button, use [`player_queues/flow_transition`](music_assistant/controllers/player_queues/README.md)
with the source and target queue item IDs. Close the preview first. Only the
`accepted` status schedules a mix. The request respects the DJ Mode switch,
a live queue's skip setting and the requested cue. Different tracks on the
same album can mix at this explicit boundary. Normal playback keeps its
album rules. No stream reader, native buffer policy or transport seek changes
are required. The player can still be ahead of the UI, and a slow provider
can still deliver too little audio for a full overlap.

- For native **Smart Crossfade** on skip, enable **Crossfade on skip**,
  select **Standard** as the DJ preset, turn adaptive selection off
  and select Smart Crossfade in the regular crossfade settings.
  The planner uses the current cut, cached beat grids, energy and vocal
  activity. Without usable analysis or eight seconds of outgoing audio
  it keeps the full manual tail for a standard crossfade.
- **Club bass swap** keeps the outgoing bass while the upper bands
  blend over the whole selected duration. A smooth exchange of the lows
  finishes on an incoming downbeat near two thirds of the overlap, or
  at two thirds when the grid is unavailable. The 250 Hz split reconstructs
  the upper band by subtracting the low band from the original signal.
  Set the duration globally under **Playback → Crossfade**.
  **Quick cut** caps the overlap at 1.5 seconds, including the outgoing
  tail collected on a skip. **Echo out** confines the echo to the overlap.
- **Flow master limiter** limits peaks at 95% of full scale. Enable it before
  starting a stream. The mixer also applies the limit before conversion
  back to integer PCM.
- **Skip quiet intros** starts with the second track, including a manual
  skip. The level modes require three consecutive 100 ms windows above
  the threshold. **Find drum beat** requires four consecutive attacks at a
  consistent tempo in one drum family. It checks the low-frequency
  body and decay of kicks and the noise spectrum of snares. Short
  sub-bass synth notes can still resemble electronic kicks.
  Both approaches retain 200 ms of lead-in. Scanning stops at the smaller of the
  configured limit and 25% of the track, or after 2.5 seconds of wall time.
  On timeout or without a clear match, playback starts at the first audible window
  or at the beginning if there was none.

## Manual cue points

Call `player_queues.play_index(queue_id, index, seek_position=30)` to
crossfade to second 30 of a seekable music track. The API accepts whole
seconds. Automatic intro and drum detection are skipped. The planner
rebases the incoming grid and moves the overlap on the outgoing side
instead of trimming the selected entry. The UI clock starts at the cue
when the overlap begins, including when tempo matching is active.
Transport seeks, explicit fade-ins, live sources and cues with at most
three seconds remaining use the ordinary player restart. A failed cue
open retries through that path only while the same session is active.
The add-on provides the API. There is no cue editor or preview deck.

## Quiet endings and adaptive transitions

All three new controls default to off.

- **Fade early on quiet outros** checks the final 25 seconds of finite music
  tracks at least 20 seconds long. Eight consecutive 250 ms windows below
  -40 dBFS (silence) or -20 dBFS (quiet fade-out) start a fade when another
  track can be mixed and enough audio remains. The producer closes the
  outgoing reader after collecting the tail and preserves the source duration.
  A quiet musical passage within that window can also trigger a transition.
- **Adaptive DJ transitions** reads the two existing Smart Fades analysis
  rows at the boundary, including manual skips. Missing tempo data uses
  the chosen preset immediately. No separate analysis job or store is needed.
  The closest of half, normal and double time determines the tempo difference.
  Up to 12% selects bass swap, up to 20% selects echo out, and larger changes
  select a 1.5-second quick cut.
- **Match tempo during bass swaps** applies FFmpeg `atempo` to the incoming
  overlap for differences up to 6%. The ratio is limited to 0.94–1.06.
  The track resumes at its original tempo after the overlap. This matches
  speed without aligning downbeats. The media clock accounts for the actual
  incoming frames consumed, including any intro skipped before the blend.
  A failed DJ graph retries the overlap once using standard crossfade.

## Verification and release

The combined test in `tests/controllers/streams/test_dj_mode_flow.py`
exercises real FFmpeg mixing, the limiter, intro detection and progress
tracking for natural, early and manual transitions. It covers both
cached tempos and missing analysis, including a 126 to 120 BPM transition
with drum detection and a 1.05 tempo ratio. The cue integration tests also
render a protected entry through Smart Crossfade, each DJ preset and
adaptive tempo matching. Run the repository
checks with `pre-commit run --all-files` and the test suite with
`python -m pytest -n auto --dist loadfile`. Check the integration workflow
with `actionlint .github/workflows/build-ha-addon.yml`.

A push to this branch publishes versioned amd64 and arm64 images on
GHCR. The workflow then updates
[the Home Assistant add-on repository](https://github.com/vitals5/ha-music-assistant-fork)
using the server repository's `ADDON_REPO_PAT` secret. The package must
remain public for anonymous pulls by Supervisor. The add-on slug and
repository URL stay the same across updates.
