# Home Assistant DJ Mode — Upstream PR Roadmap & Fork Documentation

This document catalogs every extension added in [`vitals5/server`](https://github.com/vitals5/server) on top of upstream `dev` (`d37a863e0`) for the Home Assistant DJ Desk integration ([`vitals5/ha-music-assistant-dj`](https://github.com/vitals5/ha-music-assistant-dj)), organized so each feature can be submitted cleanly as a focused upstream Pull Request to `music-assistant/server`.

- **Integration / release branch:** `build/ha-dj-mode` (at `0cb9418a5`)
- **Upstream base commit:** `d37a863e0` (`Update music-assistant-frontend to 2.17.409 (#9201)`)
- **Add-on packaging repository (fork-only):** [`vitals5/ha-music-assistant-fork`](https://github.com/vitals5/ha-music-assistant-fork)

---

## 1. Stacked Upstream PR Roadmap

Submit PRs in the dependency order below. Independent branches (PRs 1, 4, 5, 6, 7, and 10) can be opened in parallel against `upstream/dev`.

| PR | Branch / Source | Commits | Base | Depends On | Scope | Status |
| --- | --- | --- | --- | --- | --- | --- |
| **1** | [`feat/manual-skip-crossfade`](https://github.com/vitals5/server/tree/feat/manual-skip-crossfade) | `5dcc6c670`, `fade17602` | `d37a863e0` (`dev`) | — | Manual skip crossfades in continuous flow, `crossfade_on_skip` (global + per-queue), automatic continuous playback selection, manual Smart Crossfade planning at the actual PCM cut | Branch ready |
| **2** | [`feat/flow-cue-point-crossfade`](https://github.com/vitals5/server/tree/feat/flow-cue-point-crossfade) | `41ec1a570`, `09dafe82e` | `fade17602` | PR 1 | `player_queues.play_index(..., seek_position=...)` direct crossfade to a protected cue point, accurate cue clock, transport seek bypass assertion | Branch ready |
| **3** | [`feat/flow-transition`](https://github.com/vitals5/server/tree/feat/flow-transition) | `b0ab49f61`, `574f662c9` | `09dafe82e` | PR 2 | Non-restarting `player_queues/flow_transition` command returning explicit `status` (no restart on refusal), `source_item_id` parameter | Branch ready |
| **4** | [`feat/dj-transition-presets`](https://github.com/vitals5/server/tree/feat/dj-transition-presets) | `9e282c18f`, `8c3c93f39`, `b566385ce`, `1682e9bfa` | `d37a863e0` (`dev`) | — | `dj_transition_preset` (`standard`, `club_bass_swap`, `quick_cut`, `echo_out`), phase-aligned 250 Hz bass split, incoming downbeat handoff, standard fallback | Branch ready |
| **5** | [`feat/flow-master-limiter`](https://github.com/vitals5/server/tree/feat/flow-master-limiter) | `fa529a432` | `d37a863e0` (`dev`) | — | Opt-in `flow_master_limiter` limiting peaks at 95% full scale across continuous output and crossfade overlaps | Branch ready |
| **6** | [`feat/smart-intro-skip`](https://github.com/vitals5/server/tree/feat/smart-intro-skip) | `a2127a9d6`, `b41acc66d`, `d530b7939`, `116bd5c4c` | `d37a863e0` (`dev`) | — | Bounded PCM lookahead intro skip (`off`, `silence`, `quiet_intro`, `aggressive`, `drum_beat`), lazy NumPy loading, stricter kick/snare attack detection, `dj_intro_skip_max_seconds` | Branch ready |
| **7** | [`feat/smart-outro-trigger`](https://github.com/vitals5/server/tree/feat/smart-outro-trigger) | `132f97ffd` | `d37a863e0` (`dev`) | — | `dj_outro_trim_mode` (`off`, `silence`, `energy_drop`) early crossfade detection within final 25 s while preserving source duration | Branch ready |
| **8** | [`feat/adaptive-dj-transitions`](https://github.com/vitals5/server/tree/feat/adaptive-dj-transitions) | `4e7db4ffe` | `8c3c93f39` | PR 4 | `dj_adaptive_transitions` (cached Smart Fades BPM comparison with half/double-time matching) & `dj_bpm_sync` (`atempo` 0.94–1.06) | Branch ready |
| **9** | Extract from `build/ha-dj-mode` | `83bbb27c2`, `0cb9418a5` | `dev` + PRs 1–8 | PRs 1–8 | Global `dj_mode_enabled` master switch gating all DJ controls without losing saved preferences, plus same-album/folder crossfade override when DJ Mode is active | Needs clean branch extraction |
| **10** | Extract from `build/ha-dj-mode` | `51ce273cc` + radio preview hunks of `6b9f0aa5b` / `61e52aaf8` | `d37a863e0` (`dev`) | — | Authorized `music/tracks/cue_preview` (5–45 s seekable AAC windows) and `music/radios/live_preview` (10–600 s live AAC stream, `X-Preview-Live: 1`), 60 s tokens, slot cleanup on disconnect | Needs clean branch extraction |
| **11** | [`feat/live-stream-transitions`](https://github.com/vitals5/server/tree/feat/live-stream-transitions) | `ce48aaa54`, `99b04bd54`, `93055231d` | `574f662c9` | PR 3, PR 9 | Isolated `live_transition.py` pipeline (`dj_live_transitions`) for Radio ↔ Track and Radio ↔ Radio, single-stream buffered-tail handover interface, unknown-duration track regression fix | Branch ready |

> **Fastest first PR:** **PR 10** (`cue_preview` + `live_preview`) is completely self-contained and has zero dependency on PRs 1–9, so it can be extracted and opened against `upstream/dev` immediately alongside **PRs 1, 4, 5, 6, and 7**.

---

## 2. Strict Upstream vs. Fork-Only Separation

The following files exist **only** for building and publishing the custom Home Assistant add-on from `build/ha-dj-mode` and **must never be included in any upstream PR** to `music-assistant/server`:

| File | Reason (Fork-Only) |
| --- | --- |
| `.github/workflows/build-ha-addon.yml` | Builds amd64/arm64 GHCR images from `build/ha-dj-mode` and bumps `vitals5/ha-music-assistant-fork` using `ADDON_REPO_PAT`. |
| `Dockerfile` | Installs `git` and `jq`, copies `repo_ref.sh` and `ha-addon-entrypoint.sh` for the HA add-on `provider_repo` option. |
| `scripts/ha-addon-entrypoint.sh` | Reads `/data/options.json` `provider_repo`, clones public provider repos into `/data/provider-repo-*`, and passes `--dev-providers-dir` with `PYTHONDEVMODE=1`. |
| `tests/scripts/test_ha_addon_entrypoint.py` | Unit tests for `scripts/ha-addon-entrypoint.sh`. |
| `PR_DESCRIPTION.md` | This tracking/roadmap document. |

### Preparing Clean Branches for Upstream PRs

Add the upstream remote once:
```bash
git remote add upstream https://github.com/music-assistant/server.git
git fetch upstream
```

Rebase an existing independent branch onto latest `upstream/dev`:
```bash
git checkout feat/manual-skip-crossfade
git rebase upstream/dev
```

Rebase a stacked branch after its parent PR is rebased or merged:
```bash
# Example: PR 2 stacked on PR 1
git rebase --onto feat/manual-skip-crossfade fade17602 feat/flow-cue-point-crossfade

# Example: PR 3 stacked on PR 2
git rebase --onto feat/flow-cue-point-crossfade 09dafe82e feat/flow-transition

# Example: PR 8 stacked on PR 4
git rebase --onto feat/dj-transition-presets 8c3c93f39 feat/adaptive-dj-transitions
```

Extract **PR 10** (Track Cue Preview + Live Radio Preview) cleanly onto `upstream/dev`:
```bash
git checkout -b feat/authorized-cue-and-radio-previews upstream/dev
git cherry-pick --no-commit 51ce273cc
# Copy only the radio preview hunks from build/ha-dj-mode:
#   - music_assistant/controllers/music/media/radio.py
#   - music_assistant/controllers/webserver/controller.py (media_type + X-Preview-Live header)
#   - music_assistant/controllers/streams/controller.py (MediaType.RADIO guard in get_preview_stream)
#   - tests/controllers/streams/test_cue_preview_stream.py
#   - tests/controllers/webserver/test_preview_token.py
git commit -m "Serve authorized seekable AAC cue windows and live radio previews"
```

Extract **PR 9** (DJ Mode Master Switch + Same-Album Override) once PRs 1–8 have landed:
```bash
git checkout -b feat/dj-mode-master-switch upstream/dev
git cherry-pick 83bbb27c2 0cb9418a5
```

> **Translations hygiene:** Check `music_assistant/translations/en.json` and `de.json` after rebasing — keep keys sorted and run `scripts/run-in-env.sh -m scripts.build_translations` if any `strings.json` file changed.

---

## 3. Detailed Per-PR Technical Specifications

### PR 1 — `feat/manual-skip-crossfade`
- **Motivation:** Manual track skips normally tear down and restart the player stream, producing a hard cut or audible silence gap.
- **Changes:**
  - Adds `CONF_CROSSFADE_ON_SKIP` (`crossfade_on_skip`, global default `False`, per-queue override).
  - Introduces `music_assistant/controllers/streams/flow_skip.py` (`FlowLog`, session-owned skip target queuing, cancellation, and mixing state).
  - Automatically selects continuous Flow Mode in `player_protocol.py` when `crossfade_on_skip` is enabled and the protocol supports it, while preserving the user's stored playback method when disabled.
  - Updates `SmartFadesMixer._plan_skip()` and `smart_fades/window.py` to plan native Smart Crossfades directly at the actual PCM cut using cached beat grids, energy, and vocal envelopes; falls back cleanly to standard crossfade when analysis or < 8 s of audio is unavailable.
- **Tests:** `tests/controllers/streams/test_flow_skip.py`, `tests/controllers/streams/smart_fades/test_skip.py`, `tests/controllers/config/test_player_queue_config.py`, `tests/models/test_player_playback_method.py`.

### PR 2 — `feat/flow-cue-point-crossfade`
- **Motivation:** DJs and smart transitions need to enter an incoming seekable track at an explicit drop/cue position without restarting playback.
- **Changes:**
  - Extends `player_queues.play_index(queue_id, index, seek_position=...)` (whole seconds) to crossfade into the requested position.
  - Rebases cached Smart Fades analysis via `window.py` so the cue entry frame is preserved instead of trimmed, and aligns the UI media clock accurately at the cue (including tempo-matching adjustments via `FlowLog.cue_tempos`).
  - Automatically bypasses automatic intro/drum scanning when `seek_position > 0`.
  - Falls back to normal player restart for transport seeks, explicit fade-ins, non-seekable/live sources, or cues with ≤ 3 s remaining; retries restart on failed cue open only while the same session stays active.
- **Tests:** `tests/controllers/player_queues/test_play_index_elapsed.py`, `tests/controllers/player_queues/test_seek_in_file.py`.

### PR 3 — `feat/flow-transition`
- **Motivation:** External UIs (such as a DJ deck) need a transactional transition trigger that never accidentally restarts playback or overwrites a newer track on race conditions.
- **Changes:**
  - Registers `player_queues/flow_transition(queue_id, source_item_id, queue_item_id, seek_position=0)`.
  - Returns `{"status": "<result>"}` with explicit refusal statuses: `accepted`, `already_buffered`, `source_changed`, `busy`, `not_ready`, `unavailable`, `invalid_cue`, `not_mixable`.
  - Allows mixing different tracks from the same album at this explicit user-chosen boundary without changing automatic album gapless policy or transport commands.
  - No fallback restart is performed on refusal; clients are expected to close any preview stream first to release single-stream provider slots.
- **Tests:** `tests/controllers/player_queues/test_play_index_elapsed.py`.

### PR 4 — `feat/dj-transition-presets`
- **Motivation:** Standard equal-power fades often cause muddy bass buildup during electronic/club transitions.
- **Changes:**
  - Adds `CONF_DJ_TRANSITION_PRESET` (`standard`, `club_bass_swap`, `quick_cut`, `echo_out`).
  - Adds `music_assistant/controllers/streams/smart_fades/dj.py` with FFmpeg filter graphs:
    - `club_bass_swap`: zero-phase 250 Hz low-pass forward/reverse split; upper band reconstructed by subtracting the low band from the original signal to prevent phase cancellation; exchanges lows smoothly over ~1/3 of the overlap ending on an incoming downbeat (when Smart Fades downbeats exist) or at 2/3 of the overlap.
    - `quick_cut`: caps overlap and collected manual tail at `1.5 s`.
    - `echo_out`: bounded `aecho` + low-pass fade-out contained inside the overlap duration.
  - Keeps `CONF_ENTRY_CROSSFADE_DURATION` (`3–15 s`, default `8 s`) visible for both Standard and Smart Crossfade modes so fixed DJ presets can configure duration.
  - Automatically retries a failed DJ FFmpeg graph once with standard crossfade.
- **Tests:** `tests/controllers/streams/smart_fades/test_dj.py`, `tests/controllers/streams/smart_fades/test_filters.py`.

### PR 5 — `feat/flow-master-limiter`
- **Motivation:** Overlapping two loud mastered tracks can clip integer PCM output.
- **Changes:**
  - Adds `CONF_FLOW_MASTER_LIMITER` (`flow_master_limiter`, default `False`).
  - Applies `FLOW_MASTER_LIMITER` (limits peaks at 95% of full scale) both inside the crossfade mixer before integer PCM conversion and on continuous flow output.
- **Tests:** `tests/controllers/streams/test_flow_master_limiter.py`.

### PR 6 — `feat/smart-intro-skip`
- **Motivation:** Silence, ambient intros, and spoken/sparse openings stall energy in continuous party playback.
- **Changes:**
  - Adds `CONF_DJ_INTRO_SKIP_MODE` (`off`, `silence`, `quiet_intro`, `aggressive`, `drum_beat`) and `CONF_DJ_INTRO_SKIP_MAX_SECONDS` (`5–45 s`, default `20 s`, capped at 25% of track duration).
  - Adds `music_assistant/controllers/streams/intro.py` (bounded PCM lookahead, 2.5 s wall-clock timeout, 200 ms preroll preserved, NumPy loaded lazily off the startup path) and `drum_beat.py` (requires 4 consecutive kick/snare attacks at a steady tempo; validates low-frequency body/decay or broadband noise spectrum to reject rhythmic melodies and short clicks).
  - Reports exact `skipped_seconds` into the media-time play log clock; skipped automatically when an explicit manual `seek_position` cue is supplied.
- **Tests:** `tests/controllers/streams/test_intro.py`.

### PR 7 — `feat/smart-outro-trigger`
- **Motivation:** Tracks with long quiet fade-outs produce dead air before the trailing crossfade window arrives.
- **Changes:**
  - Adds `CONF_DJ_OUTRO_TRIM_MODE` (`off`, `silence` = -40 dBFS, `energy_drop` = -20 dBFS).
  - Adds `music_assistant/controllers/streams/outro.py` (`OutroDetector`) inspecting the final 25 s of finite tracks ≥ 20 s long; triggers an early crossfade after 8 consecutive 250 ms windows (2 s) below threshold while preserving the track's true duration.
- **Tests:** `tests/controllers/streams/test_outro.py`.

### PR 8 — `feat/adaptive-dj-transitions`
- **Motivation:** Not every pair of tracks suits the same transition style; large BPM jumps sound better with echo-out or quick-cut than long bass swaps.
- **Changes:**
  - Adds `CONF_DJ_ADAPTIVE_TRANSITIONS` and `CONF_DJ_BPM_SYNC` (both default `False`).
  - Reads only existing cached Smart Fades analysis rows (never blocks or enqueues new analysis); normalizes incoming BPM across half-, normal-, and double-time:
    - `≤ 12%` difference → `club_bass_swap`
    - `≤ 20%` difference → `echo_out`
    - `> 20%` difference → `quick_cut` (`1.5 s`)
    - Missing tempo → falls back immediately to `dj_transition_preset`.
  - When `dj_bpm_sync=True` and difference `≤ 6%` during an adaptive bass swap, applies FFmpeg `atempo` (clamped `0.94–1.06`) to the incoming overlap only and adjusts the media clock for the actual consumed frames; track resumes native tempo right after the overlap.
- **Tests:** `tests/controllers/streams/smart_fades/test_dj.py`, `tests/controllers/streams/test_dj_mode_flow.py`.

### PR 9 — DJ Mode Master Switch & Same-Album Override (`83bbb27c2`, `0cb9418a5`)
- **Motivation:** Users need one master toggle to disable all DJ behavior cleanly while keeping preferences intact, and folder/album queues in DJ Mode should crossfade instead of suddenly falling silent at track boundaries.
- **Changes:**
  - Adds `music_assistant/helpers/dj_mode.py` (`dj_mode_enabled(mass)`) and `CONF_DJ_MODE_ENABLED` (`dj_mode_enabled`, default `False`, including on upgrade).
  - Hides and deactivates all DJ settings while off without erasing saved values or per-queue `crossfade_on_skip` overrides.
  - Overrides the `allow_crossfade_same_album` guard in `StreamsAudio.crossfade_allowed()` whenever `dj_mode_enabled(self.mass)` is `True` (so tracks queued from the same album or album folder crossfade naturally at EOF in DJ Mode; normal behavior is unchanged when DJ Mode is off).
- **Tests:** `tests/controllers/streams/test_dj_mode_flow.py`, `tests/controllers/streams/test_crossfade_same_album.py`.

### PR 10 — Authorized Track Cue Preview & Live Radio Preview (`51ce273cc` + radio preview hunks)
- **Motivation:** Existing `music/tracks/preview` only serves provider samples or a 30 s clip starting at 0 s; DJ cueing requires seekable previews across the full track and live radio monitoring.
- **Changes:**
  - Registers `music/tracks/cue_preview` (`Scope.QUEUES_CONTROL`): accepts `provider_instance_id_or_domain`, `item_id`, `start` (whole seconds, default `0`), `duration` (default `30`, clamped `5–45 s` and capped to remaining track duration). Returns `{"url": "/preview?token=...", "start": ..., "duration": ..., "track_duration": ...}`.
  - Registers `music/radios/live_preview` (`Scope.QUEUES_CONTROL`): accepts `provider_instance_id_or_domain`, `item_id`, `duration` (default `600`, clamped `10–600 s`, `start=0` only). Returns `{"url": "/preview?token=...", "is_live": True, "duration": ...}` and sets response header `X-Preview-Live: 1`.
  - Token store holds `(provider, item_id, start, duration, media_type, expires)` with a 60 s TTL; query parameters cannot move the authorized window; disconnects immediately close the upstream stream to release provider slots.
  - Existing `music/tracks/preview` (`library.read`) remains untouched.
- **Tests:** `tests/controllers/music/test_cue_preview.py`, `tests/controllers/streams/test_cue_preview_stream.py`, `tests/controllers/webserver/test_preview_token.py`.

### PR 11 — `feat/live-stream-transitions`
- **Motivation:** Live internet radio and realtime sources have no finite duration or seeking, so they were previously excluded from flow crossfades.
- **Changes:**
  - Adds `CONF_DJ_LIVE_TRANSITIONS` (`dj_live_transitions`, default `False`, gated by `dj_mode_enabled`).
  - Adds isolated `music_assistant/controllers/streams/live_transition.py` module (0 changes to the regular `smart_fades` / `intro.py` / `outro.py` track pipeline):
    - **Strategy A — Dual-Stream Overlap:** Pre-opens Source B asynchronously while Source A plays seamlessly until B yields its first PCM chunk (6.0 s timeout; failed/timed-out B restores Source A pointer and keeps A playing). Caps overlap at `min(crossfade_duration, 6.0)` s (`1.5 s` for `quick_cut`), applies DJ FFmpeg presets + optional limiter, runs intro scan/cue on Radio → Track targets, and closes Source A explicitly after the mix.
    - **Strategy B — Buffered-Tail Handover:** Prepared interface for single-stream-only providers (`single_stream_only=True` or `max_concurrent_streams == 1`); buffers up to 4 s of Source A's tail, strictly closes Source A before opening Source B, and blends the tail against B's opening audio.
  - Updates `_plays_as_flow()` and `_flow_stream_needs_restart()` to allow `MediaType.RADIO` inside flow streams only when `dj_live_transitions=True`.
  - Fixes `is_endless_live_stream()` (`93055231d`) so non-realtime `MediaType.TRACK` items missing duration metadata keep normal EOF crossfading and duration writeback, while `is_live_source()` still handles them for manual transitions.
- **Tests:** `tests/controllers/streams/test_live_transition.py`.

---

## 4. Config Keys & New API Reference

### Config Keys (`player_queues` core domain)

| Key | Type | Default | Range / Options | Category | Gated by `dj_mode_enabled` |
| --- | --- | --- | --- | --- | --- |
| `dj_mode_enabled` | Boolean | `False` | — | `dj_mode` | Master switch |
| `crossfade_on_skip` | Boolean | `False` | Global + per-queue override | `dj_mode` | Yes |
| `dj_transition_preset` | String | `"standard"` | `standard`, `club_bass_swap`, `quick_cut`, `echo_out` | `dj_mode` | Yes |
| `flow_master_limiter` | Boolean | `False` | — | `dj_mode` | Yes |
| `dj_intro_skip_mode` | String | `"off"` | `off`, `silence`, `quiet_intro`, `aggressive`, `drum_beat` | `dj_mode` | Yes |
| `dj_intro_skip_max_seconds` | Integer | `20` | `5–45` s | `dj_mode` | Yes |
| `dj_outro_trim_mode` | String | `"off"` | `off`, `silence`, `energy_drop` | `dj_mode` | Yes |
| `dj_adaptive_transitions` | Boolean | `False` | — | `dj_mode` | Yes |
| `dj_bpm_sync` | Boolean | `False` | — | `dj_mode` | Yes |
| `dj_live_transitions` | Boolean | `False` | — | `dj_mode` | Yes |
| `crossfade_duration` *(existing)* | Integer | `8` | `3–15` s (now visible for Smart Crossfade too) | `crossfade` | No (independent) |

### New WebSocket / HTTP Endpoints

| Command / Route | Scope | Parameters | Response |
| --- | --- | --- | --- |
| `player_queues/flow_transition` | `QUEUES_CONTROL` | `queue_id`, `source_item_id`, `queue_item_id`, `seek_position=0` | `{"status": "accepted" \| "already_buffered" \| "source_changed" \| "busy" \| "not_ready" \| "unavailable" \| "invalid_cue" \| "not_mixable"}` |
| `music/tracks/cue_preview` | `QUEUES_CONTROL` | `provider_instance_id_or_domain`, `item_id`, `start=0`, `duration=30` (clamped `5–45`) | `{"url": "/preview?token=...", "start": int, "duration": int, "track_duration": int}` |
| `music/radios/live_preview` | `QUEUES_CONTROL` | `provider_instance_id_or_domain`, `item_id`, `duration=600` (clamped `10–600`) | `{"url": "/preview?token=...", "is_live": true, "duration": int}` |
| `GET /preview?token=...` *(extended)* | Signed 60 s token | `token` (bound to source, `start`, `duration`, `media_type`) | `audio/aac` stream (`X-Preview-Start`, `X-Preview-Duration`, `Cache-Control: no-store`, plus `X-Preview-Live: 1` for radio) |

---

## 5. Complete File Inventory (`d37a863e0..0cb9418a5`, 58 files)

### Core & Player Queues
- `music_assistant/constants.py` — 10 DJ constants; `CONF_ENTRY_CROSSFADE_DURATION` kept visible for Smart Crossfade
- `music_assistant/helpers/dj_mode.py` *(new)* — shared `dj_mode_enabled()` helper
- `music_assistant/models/player_protocol.py` — continuous playback method selection when `crossfade_on_skip` is active
- `music_assistant/controllers/config/queues.py` — skip-override config change handling
- `music_assistant/controllers/player_queues/base.py` — base typing hook
- `music_assistant/controllers/player_queues/config.py` — `dj_mode` config entries & visibility gating
- `music_assistant/controllers/player_queues/controller.py` — `flow_transition`, cue `play_index`, `restore_failed_live_transition`
- `music_assistant/controllers/player_queues/playback_tracker.py` — cue/intro offset tracking
- `music_assistant/controllers/player_queues/queue_loader.py` — flow session & queue loading adjustments
- `music_assistant/controllers/player_queues/strings.json`, `README.md`

### Streams, Smart Fades & Previews
- `music_assistant/controllers/streams/audio.py` — flow skip, cue, outro, intro, limiter, live transition adoption, DJ Mode same-album override
- `music_assistant/controllers/streams/constants.py` — `FLOW_MASTER_LIMITER` & constants
- `music_assistant/controllers/streams/controller.py` — `trigger_flow_skip`, `_plays_as_flow`, `get_preview_stream` radio support
- `music_assistant/controllers/streams/drum_beat.py` *(new)* — rhythmic kick/snare attack detector
- `music_assistant/controllers/streams/flow_skip.py` *(new)* — session-owned `FlowLog` & request state
- `music_assistant/controllers/streams/intro.py` *(new)* — bounded PCM intro lookahead & trimming
- `music_assistant/controllers/streams/live_transition.py` *(new)* — isolated live dual-stream & single-stream handover pipeline
- `music_assistant/controllers/streams/outro.py` *(new)* — sustained quiet outro detector
- `music_assistant/controllers/streams/smart_fades/dj.py` *(new)* — DJ FFmpeg graphs, adaptive selector, bass downbeat handoff
- `music_assistant/controllers/streams/smart_fades/fades.py` — preset rendering, `atempo` framing, limiter, fallback
- `music_assistant/controllers/streams/smart_fades/filters.py` — filter helper update
- `music_assistant/controllers/streams/smart_fades/mixer.py` — manual skip planning, adaptive selection, bass handoff
- `music_assistant/controllers/streams/smart_fades/models.py` — timing metadata field
- `music_assistant/controllers/streams/smart_fades/planner/context.py` & `planner.py` — manual skip cut planning
- `music_assistant/controllers/streams/smart_fades/window.py` *(new)* — Smart Fades analysis rebasing for cues/skips
- `music_assistant/controllers/streams/README.md`
- `music_assistant/controllers/music/media/tracks.py` — `music/tracks/cue_preview`
- `music_assistant/controllers/music/media/radio.py` — `music/radios/live_preview`
- `music_assistant/controllers/webserver/controller.py` & `README.md` — extended preview token store & `X-Preview-Live: 1`

### Translations
- `music_assistant/strings.json`
- `music_assistant/translations/de.json`
- `music_assistant/translations/en.json`

### Tests (18 files)
- `tests/controllers/config/test_player_queue_config.py`
- `tests/controllers/music/test_cue_preview.py` *(new)*
- `tests/controllers/player_queues/test_config_entries.py`
- `tests/controllers/player_queues/test_play_index_elapsed.py`
- `tests/controllers/player_queues/test_seek_in_file.py`
- `tests/controllers/streams/smart_fades/test_dj.py` *(new)*
- `tests/controllers/streams/smart_fades/test_filters.py`
- `tests/controllers/streams/smart_fades/test_skip.py` *(new)*
- `tests/controllers/streams/test_crossfade_same_album.py`
- `tests/controllers/streams/test_cue_preview_stream.py` *(new)*
- `tests/controllers/streams/test_dj_mode_flow.py` *(new)*
- `tests/controllers/streams/test_flow_master_limiter.py` *(new)*
- `tests/controllers/streams/test_flow_skip.py` *(new)*
- `tests/controllers/streams/test_intro.py` *(new)*
- `tests/controllers/streams/test_live_transition.py` *(new)*
- `tests/controllers/streams/test_outro.py` *(new)*
- `tests/controllers/webserver/test_preview_token.py`
- `tests/models/test_player_playback_method.py`

### Fork-Only Packaging (Excluded from Upstream PRs)
- `.github/workflows/build-ha-addon.yml` *(new)*
- `Dockerfile`
- `scripts/ha-addon-entrypoint.sh` *(new)*
- `tests/scripts/test_ha_addon_entrypoint.py` *(new)*
- `PR_DESCRIPTION.md` *(new)*

---

## 6. Fork-Only Home Assistant Add-on Packaging

Pushes to `build/ha-dj-mode` (without `[skip ci]`) run `.github/workflows/build-ha-addon.yml`:
1. Generates a numeric calendar build version (`YYYY.MM.DD.<run_number>`) so Home Assistant Supervisor compares builds numerically (including `9 → 10`).
2. Builds the server wheel and publishes multi-arch (`amd64` + `arm64`) images to `ghcr.io/vitals5/music-assistant-server` (must remain public for anonymous Supervisor pulls).
3. Updates [`vitals5/ha-music-assistant-fork`](https://github.com/vitals5/ha-music-assistant-fork) (`music_assistant_fork/config.yaml` and `CHANGELOG.md`) via the `ADDON_REPO_PAT` secret.
4. Supports the optional add-on setting **`provider_repo`** (comma-/whitespace-separated `owner/repo@ref` entries) via `scripts/ha-addon-entrypoint.sh`, allowing custom providers from GitHub repositories to be loaded at startup just like the upstream dev image.

---

## 7. Verification & Pre-PR Quality Checklist

Before opening any upstream PR:

1. **Linters, formatting, method order & types:**
   ```bash
   pre-commit run --all-files
   ```
   *(Specifically verifies `ruff check`, `ruff format --check`, `mypy`, `check_config_entries`, `check_method_order`, and `build_translations`.)*
2. **Test suite:**
   ```bash
   python -m pytest -n auto --dist loadfile
   ```
   *(Note: tests invoking real FFmpeg require `ffmpeg 8.0+` in `PATH`. In environments without `ffmpeg`, pass `-k "not real_ffmpeg"` for unit checks and verify full tests in GitHub Actions.)*
3. **Key end-to-end integration test:** `tests/controllers/streams/test_dj_mode_flow.py` exercises real FFmpeg mixing, peak limiting, intro detection, cue points, adaptive tempo matching (126 → 120 BPM, `1.05` ratio), and media-clock tracking across natural, early, and manual transitions.
4. **Add-on workflow check (fork-only):**
   ```bash
   actionlint .github/workflows/build-ha-addon.yml
   ```
5. **Diff hygiene check:**
   ```bash
   git diff --stat upstream/dev...HEAD
   ```
   Confirm none of the 5 fork-only files listed in Section 2 appear in the PR diff.
