"""Cross-feature checks for the combined continuous playback pipeline."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from music_assistant_models.enums import CrossfadeMode, MediaType, StreamType
from music_assistant_models.errors import QueueEmpty

from music_assistant.constants import (
    CONF_CROSSFADE_DURATION,
    CONF_CROSSFADE_ON_SKIP,
    CONF_DJ_ADAPTIVE_TRANSITIONS,
    CONF_DJ_BPM_SYNC,
    CONF_DJ_INTRO_SKIP_MODE,
    CONF_DJ_MODE_ENABLED,
    CONF_DJ_OUTRO_TRIM_MODE,
    CONF_DJ_TRANSITION_PRESET,
    CONF_FLOW_MASTER_LIMITER,
)
from music_assistant.controllers.streams import StreamsController
from music_assistant.controllers.streams.audio import (
    STANDARD_CROSSFADE_SILENCE_HEADROOM,
    StreamsAudio,
    held_tail_seconds,
    tail_hold_target,
)
from music_assistant.controllers.streams.constants import flow_limiter_enabled
from music_assistant.controllers.streams.flow_skip import FlowLog
from music_assistant.controllers.streams.intro import intro_scan_for
from music_assistant.controllers.streams.live_transition import is_live_source
from music_assistant.controllers.streams.outro import outro_detector
from music_assistant.controllers.streams.smart_fades.dj import adaptive_enabled, transition_preset
from music_assistant.controllers.streams.smart_fades.fades import (
    SmartCrossFade,
    SmartFade,
    StandardCrossFade,
)
from music_assistant.controllers.streams.smart_fades.mixer import SmartFadesMixer
from tests.controllers.streams.smart_fades.test_skip import track
from tests.controllers.streams.transition_rig import (
    SAMPLE_SIZE,
    TEST_PCM_FORMAT,
    flow_queue_item,
    install_lossless_mixer,
    two_track_flow_audio,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterator


def _dj_mode_setup(
    monkeypatch: pytest.MonkeyPatch, *, manual: bool
) -> tuple[StreamsAudio, SimpleNamespace, MagicMock, SimpleNamespace, SimpleNamespace]:
    """Keep the real mixer and feed it two music items with an optional manual cut."""
    first = flow_queue_item("a", "A", 40)
    target = flow_queue_item("b", "B", 40)
    first.streamdetails.buffer.eof = not manual
    first.streamdetails.buffer.has_readers = False
    for item in (first, target):
        item.streamdetails.item_id = item.queue_item_id
        item.streamdetails.provider = "music"
    with monkeypatch.context() as rig:
        audio, queue, mass = two_track_flow_audio(
            rig,
            next_item=None if manual else target,
            load_next=[QueueEmpty] if manual else [target, QueueEmpty],
        )
    monkeypatch.setattr(audio, "mark_new_playback", lambda _: None)
    monkeypatch.setattr(
        audio, "get_audio_buffer", AsyncMock(return_value=target.streamdetails.buffer)
    )
    mass.streams.mass = mass
    mass.streams.audio = audio
    data = mass.player_queues.queue_data.return_value
    data.queue = queue
    mass.player_queues.queue_data_or_none.return_value = data
    return audio, queue, mass, first, target


def _drum_track() -> Iterator[bytes]:
    """Play an audible melody before adding 120 BPM kicks eight seconds in."""
    keys = np.repeat(9750 * np.sin(np.arange(8000) * np.pi / 8), 2)
    for _ in range(8):
        yield keys.astype("<i2").tobytes()
    t = np.arange(4000) / 8000
    kicks = np.tile(np.repeat(18000 * np.sin(2 * np.pi * 65 * t) * np.exp(-18 * t), 2), 2)
    for _ in range(32):
        yield (keys + kicks).astype("<i2").tobytes()


@pytest.mark.parametrize("mode", ["quiet_intro", "drum_beat"])
@pytest.mark.parametrize(
    ("manual", "preset", "duration"),
    [
        (False, "quick_cut", 8),
        (True, "quick_cut", 8),
        (True, "club_bass_swap", 3),
        (True, "club_bass_swap", 12),
    ],
)
async def test_preset_skips_intro_and_limits_peaks(
    monkeypatch: pytest.MonkeyPatch, mode: str, preset: str, duration: int, *, manual: bool
) -> None:
    """The configured transition must keep the 200 ms preroll and media clock."""
    audio, queue, mass, first, target = _dj_mode_setup(monkeypatch, manual=manual)
    settings = {
        CONF_DJ_MODE_ENABLED: True,
        CONF_CROSSFADE_DURATION: duration,
        CONF_DJ_TRANSITION_PRESET: preset,
        CONF_DJ_INTRO_SKIP_MODE: mode,
        CONF_FLOW_MASTER_LIMITER: True,
    }
    mass.config.get_raw_core_config_value.side_effect = lambda _core, key, default: settings.get(
        key, default
    )
    data = mass.player_queues.queue_data.return_value
    tone = np.repeat((32500 * np.sin(np.arange(8000) * np.pi / 8)).astype("<i2"), 2).tobytes()

    async def items(item: SimpleNamespace, **_kwargs: Any) -> AsyncGenerator[bytes]:
        if item is first:
            for _ in range(40):
                yield tone
        elif mode == "drum_beat":
            for block in _drum_track():
                yield block
        else:
            yield bytes(8 * SAMPLE_SIZE)
            for _ in range(32):
                yield tone

    monkeypatch.setattr(audio, "get_queue_item_stream", items)
    stream = audio.get_queue_flow_stream(cast("Any", queue), cast("Any", first), TEST_PCM_FORMAT)
    first_part = await anext(stream)
    if manual:
        assert await StreamsController.trigger_flow_skip(
            mass.streams, queue.queue_id, cast("Any", target)
        )
    output = b"".join([part async for part in stream])
    log = data.flow_mode_stream_log
    assert len(log) == 2
    # The synthetic kick peaks one 20 ms hop after the keys-only section.
    skipped = 7.82 if mode == "drum_beat" else 7.8
    overlap = 1.5 if preset == "quick_cut" else duration
    assert log[1].seek_position == pytest.approx(skipped + overlap)
    assert log[1].seconds_streamed == pytest.approx(40 - skipped - overlap)
    assert target.streamdetails.duration == pytest.approx(40)
    if manual:
        assert len(first_part) == SAMPLE_SIZE
        assert len(output) == round((40 - skipped) * SAMPLE_SIZE)
        mix = np.frombuffer(output[: round(overlap * SAMPLE_SIZE)], dtype="<i2")
        assert 30000 < np.max(np.abs(mix)) <= 31131


@pytest.mark.parametrize(
    ("manual", "bpm_b", "preset", "ratio"),
    [
        (False, 120, "club_bass_swap", 1.05),
        (True, 120, "club_bass_swap", 1.05),
        (True, 160, "quick_cut", 1.0),
        (True, None, "echo_out", 1.0),
    ],
)
async def test_adaptive_dj_mode_flow(
    monkeypatch: pytest.MonkeyPatch, *, manual: bool, bpm_b: float | None, preset: str, ratio: float
) -> None:
    """Combine early endings, Smart Fades tempos, drum detection and peak limiting."""
    audio, queue, mass, first, target = _dj_mode_setup(monkeypatch, manual=manual)
    settings = {
        CONF_DJ_MODE_ENABLED: True,
        CONF_CROSSFADE_DURATION: 5,
        CONF_DJ_ADAPTIVE_TRANSITIONS: True,
        CONF_DJ_BPM_SYNC: True,
        CONF_DJ_OUTRO_TRIM_MODE: "energy_drop",
        CONF_DJ_INTRO_SKIP_MODE: "drum_beat",
        CONF_DJ_TRANSITION_PRESET: "echo_out" if bpm_b is None else "quick_cut",
        CONF_FLOW_MASTER_LIMITER: True,
    }
    mass.config.get_raw_core_config_value.side_effect = lambda _core, key, default: settings.get(
        key, default
    )
    queue.crossfade_enabled = True
    mass.streams.smart_fades_available = True
    mass.streams.get_crossfade_mode.side_effect = lambda q: StreamsController.get_crossfade_mode(
        mass.streams, q
    )
    getter = AsyncMock(side_effect=[SimpleNamespace(bpm=126), SimpleNamespace(bpm=bpm_b)])
    mass.streams.audio_analysis.get_audio_analysis = getter
    data = mass.player_queues.queue_data.return_value
    tone = np.repeat(32500 * np.sin(np.arange(8000) * np.pi / 8), 2)

    async def items(item: SimpleNamespace, **_kwargs: Any) -> AsyncGenerator[bytes]:
        if item is first:
            for i in range(40):
                yield (tone if i < 20 else tone * 0.04).astype("<i2").tobytes()
            return
        for block in _drum_track():
            yield block

    monkeypatch.setattr(audio, "get_queue_item_stream", items)
    plans: list[StandardCrossFade] = []
    build = audio.smart_fades_mixer.build

    async def remember(**kwargs: Any) -> Any:
        fade = await build(**kwargs)
        assert isinstance(fade, StandardCrossFade)
        plans.append(fade)
        return fade

    monkeypatch.setattr(audio.smart_fades_mixer, "build", remember)
    stream = audio.get_queue_flow_stream(cast("Any", queue), cast("Any", first), TEST_PCM_FORMAT)
    first_part = await anext(stream)
    if manual:
        assert await StreamsController.trigger_flow_skip(
            mass.streams, queue.queue_id, cast("Any", target)
        )
    output = first_part + b"".join([part async for part in stream])
    assert getter.await_count == 2
    assert len(plans) == 1
    assert plans[0].master_limiter
    assert plans[0].preset == preset
    assert plans[0].tempo_ratio == ratio
    start = len(first_part) / SAMPLE_SIZE if manual else 22
    overlap = 1.5 if preset == "quick_cut" else 5
    seek = 7.82 + overlap * ratio
    log = data.flow_mode_stream_log
    assert log[0].seconds_streamed == pytest.approx(start + overlap)
    assert log[1].seek_position == pytest.approx(seek)
    assert log[1].seconds_streamed == pytest.approx(40 - seek)
    assert len(output) == round((start + overlap + 40 - seek) * SAMPLE_SIZE)
    assert first.streamdetails.duration == target.streamdetails.duration == 40
    mixed = np.frombuffer(
        output[round(start * SAMPLE_SIZE) : round((start + overlap) * SAMPLE_SIZE)], dtype="<i2"
    )
    assert 0 < np.max(np.abs(mixed)) <= 31131


@pytest.mark.parametrize(
    "regular", [CrossfadeMode.STANDARD_CROSSFADE, CrossfadeMode.SMART_CROSSFADE]
)
async def test_master_bypasses_saved_dj_preferences(regular: CrossfadeMode) -> None:
    """Disabling DJ Mode restores ordinary crossfades even with every preference saved."""
    mass = MagicMock()
    preferences = {
        CONF_DJ_MODE_ENABLED: False,
        CONF_CROSSFADE_ON_SKIP: True,
        CONF_FLOW_MASTER_LIMITER: True,
        CONF_DJ_TRANSITION_PRESET: "club_bass_swap",
        CONF_DJ_INTRO_SKIP_MODE: "aggressive",
        CONF_DJ_OUTRO_TRIM_MODE: "energy_drop",
        CONF_DJ_ADAPTIVE_TRANSITIONS: True,
        CONF_DJ_BPM_SYNC: True,
    }
    mass.config.get_raw_core_config_value.side_effect = lambda _, key, default: preferences.get(
        key, default
    )
    mass.config.get_effective_player_queue_config_value.return_value = regular
    queue = MagicMock(crossfade_enabled=True)
    mass.streams.mass = mass
    mass.streams.smart_fades_available = True
    item = cast("Any", flow_queue_item("a", "A", 40))
    assert StreamsController.get_crossfade_mode(mass.streams, queue) == regular
    assert not await StreamsController.trigger_flow_skip(mass.streams, "queue-1", item)
    mass.player_queues.queue_data_or_none.assert_not_called()
    assert not flow_limiter_enabled(mass)
    assert not adaptive_enabled(mass)
    assert transition_preset(mass) == "standard"
    assert intro_scan_for(mass, item, TEST_PCM_FORMAT, 1) is None
    assert outro_detector(mass, item, regular, TEST_PCM_FORMAT, 1) is None
    preferences[CONF_DJ_MODE_ENABLED] = True
    assert flow_limiter_enabled(mass)
    assert adaptive_enabled(mass)
    assert transition_preset(mass) == "club_bass_swap"
    assert intro_scan_for(mass, item, TEST_PCM_FORMAT, 1) is not None
    assert outro_detector(mass, item, regular, TEST_PCM_FORMAT, 1) is not None
    assert (
        StreamsController.get_crossfade_mode(mass.streams, queue) == CrossfadeMode.SMART_CROSSFADE
    )


async def test_dj_mode_standard_preset_uses_standard_crossfade() -> None:
    """DJ Mode without Adaptive Crossfade uses deterministic StandardCrossFade."""
    mass = MagicMock()
    settings: dict[str, Any] = {
        CONF_DJ_MODE_ENABLED: True,
        CONF_DJ_ADAPTIVE_TRANSITIONS: False,
        CONF_DJ_TRANSITION_PRESET: "standard",
    }
    mass.config.get_raw_core_config_value.side_effect = lambda _, key, default: settings.get(
        key, default
    )
    mass.config.get_effective_player_queue_config_value.return_value = CrossfadeMode.SMART_CROSSFADE
    queue = MagicMock(crossfade_enabled=True)
    mass.streams.mass = mass
    mass.streams.smart_fades_available = True

    assert (
        StreamsController.get_crossfade_mode(mass.streams, queue)
        == CrossfadeMode.STANDARD_CROSSFADE
    )

    settings[CONF_DJ_ADAPTIVE_TRANSITIONS] = True
    assert (
        StreamsController.get_crossfade_mode(mass.streams, queue) == CrossfadeMode.SMART_CROSSFADE
    )

    settings[CONF_DJ_ADAPTIVE_TRANSITIONS] = False
    settings[CONF_DJ_MODE_ENABLED] = False
    assert (
        StreamsController.get_crossfade_mode(mass.streams, queue) == CrossfadeMode.SMART_CROSSFADE
    )


async def test_smart_crossfade_rebases_cue_position_and_falls_back() -> None:
    """_build_smart_crossfade rebases incoming analysis by cue_position and preserves entry."""
    streams = MagicMock()
    streams.logger = MagicMock()
    streams.mass.config.get_raw_core_config_value.return_value = False
    out_row = track()
    out_row.rms_energy = [0.6] * 1800
    in_row = track(0.25)
    streams.audio_analysis.get_audio_analysis = AsyncMock(side_effect=[out_row, in_row])
    mixer = SmartFadesMixer(streams)
    fade = await mixer.build(
        fade_in_streamdetails=MagicMock(item_id="b", provider="p"),
        fade_out_streamdetails=MagicMock(item_id="a", provider="p"),
        pcm_format=TEST_PCM_FORMAT,
        standard_crossfade_duration=8,
        mode=CrossfadeMode.SMART_CROSSFADE,
        fade_out_data=bytes(20 * SAMPLE_SIZE),
        fade_in_bytes_len=20 * SAMPLE_SIZE,
        preset="standard",
        cue_position=31.0,
    )
    assert isinstance(fade, SmartCrossFade)
    assert fade.timing_info.fadein_trimmed_duration == 0
    assert fade.fade_in_analysis.downbeats
    assert fade.fade_in_analysis.downbeats[0] == 1.25

    # When cue_position leaves no beat grid in the available head, degrade cleanly to standard.
    in_no_beats = track(0.25)
    in_no_beats.duration = 40.0
    in_no_beats.beats = [5.0, 6.0]
    in_no_beats.downbeats = [5.0]
    streams.audio_analysis.get_audio_analysis = AsyncMock(side_effect=[out_row, in_no_beats])
    fallback = await mixer.build(
        fade_in_streamdetails=MagicMock(item_id="b", provider="p"),
        fade_out_streamdetails=MagicMock(item_id="a", provider="p"),
        pcm_format=TEST_PCM_FORMAT,
        standard_crossfade_duration=8,
        mode=CrossfadeMode.SMART_CROSSFADE,
        fade_out_data=bytes(20 * SAMPLE_SIZE),
        fade_in_bytes_len=20 * SAMPLE_SIZE,
        preset="standard",
        cue_position=31.0,
    )
    assert isinstance(fallback, StandardCrossFade)


async def test_fade_source_pending_waits_when_buffer_is_invalid() -> None:
    """An invalidated buffer with ready set must wait for the replacement preparation."""
    mass = MagicMock()
    audio = StreamsAudio(cast("Any", mass))
    ready_event = MagicMock()
    ready_event.is_set.return_value = True
    stale_buffer = MagicMock(has_error=False, ready=ready_event)
    stale_buffer.is_valid.return_value = False
    item = cast("Any", SimpleNamespace(streamdetails=SimpleNamespace(buffer=stale_buffer)))
    running_prep = MagicMock()
    running_prep.done.return_value = False
    assert audio._fade_source_pending(item, running_prep) is True

    done_prep = MagicMock()
    done_prep.done.return_value = True
    assert audio._fade_source_pending(item, done_prep) is False

    stale_buffer.is_valid.return_value = True
    assert audio._fade_source_pending(item, running_prep) is False

    ready_event.is_set.return_value = False
    assert audio._fade_source_pending(item, running_prep) is True


@pytest.mark.parametrize(
    "policy", ["standard", "club_bass_swap", "adaptive", "quick_cut", "echo_out"]
)
@pytest.mark.parametrize("transition_only", [False, True])
async def test_cue_point_disables_intro_skip(  # noqa: PLR0915 - full stream and clock assertions
    monkeypatch: pytest.MonkeyPatch, policy: str, *, transition_only: bool
) -> None:
    """Render the cue from B with deterministic standard/DJ graphs, tempo matching and limiting."""
    audio, queue, mass, first, target = _dj_mode_setup(monkeypatch, manual=True)
    settings = {
        CONF_DJ_MODE_ENABLED: True,
        CONF_CROSSFADE_DURATION: 8,
        CONF_DJ_ADAPTIVE_TRANSITIONS: policy == "adaptive",
        CONF_DJ_BPM_SYNC: True,
        CONF_DJ_INTRO_SKIP_MODE: "drum_beat",
        CONF_DJ_TRANSITION_PRESET: "standard" if policy in ("standard", "adaptive") else policy,
        CONF_FLOW_MASTER_LIMITER: True,
    }
    mass.config.get_raw_core_config_value.side_effect = lambda _core, key, default: settings.get(
        key, default
    )
    mass.config.get_effective_player_queue_config_value.return_value = CrossfadeMode.SMART_CROSSFADE
    queue.crossfade_enabled = True
    mass.streams.smart_fades_available = True
    mass.streams.get_crossfade_mode.side_effect = lambda q: StreamsController.get_crossfade_mode(
        mass.streams, q
    )
    first.streamdetails.duration = first.duration = 180
    target.streamdetails.duration = target.duration = 180
    target.streamdetails.allow_seek = True
    first.uri = first.streamdetails.uri
    target.uri = target.streamdetails.uri
    a, b = track(), track(0.25)
    if policy == "adaptive":
        a.bpm = 126
    getter = AsyncMock(side_effect=lambda item_id, *_args, **_kwargs: {"a": a, "b": b}[item_id])
    mass.streams.audio_analysis.get_audio_analysis = getter
    scanner = MagicMock(side_effect=AssertionError("Cue must bypass intro detection"))
    monkeypatch.setattr("music_assistant.controllers.streams.audio.intro_scan_for", scanner)
    tone = np.repeat((32500 * np.sin(np.arange(8000) * np.pi / 8)).astype("<i2"), 2).tobytes()

    async def items(item: SimpleNamespace, **kwargs: Any) -> AsyncGenerator[bytes]:
        if item is target:
            assert kwargs["seek_position"] == 31
            assert kwargs["exact_seek"] is True
        for _ in range(149 if item is target else 180):
            yield tone

    monkeypatch.setattr(audio, "get_queue_item_stream", items)
    plans: list[SmartFade] = []
    build = audio.smart_fades_mixer.build

    async def remember(**kwargs: Any) -> SmartFade:
        fade = await build(**kwargs)
        plans.append(fade)
        return fade

    monkeypatch.setattr(audio.smart_fades_mixer, "build", remember)
    stream = audio.get_queue_flow_stream(cast("Any", queue), cast("Any", first), TEST_PCM_FORMAT)
    sent = 0
    while sent < 64 * SAMPLE_SIZE:
        sent += len(await anext(stream))
    assert await StreamsController.trigger_flow_skip(
        mass.streams,
        queue.queue_id,
        cast("Any", target),
        seek_position=31,
        transition_only=transition_only,
    )
    output = b"".join([part async for part in stream])
    scanner.assert_not_called()
    assert len(plans) == 1
    fade = plans[0]
    assert fade.master_limiter
    if policy == "standard":
        assert isinstance(fade, StandardCrossFade)
        assert fade.preset == "standard"
        assert fade.timing_info.crossfade_duration == pytest.approx(8.0)
    else:
        assert isinstance(fade, StandardCrossFade)
        assert fade.preset == ("club_bass_swap" if policy == "adaptive" else policy)
        if fade.preset == "club_bass_swap":
            assert fade.bass_handoff == pytest.approx(5.25 / fade.tempo_ratio)
            assert getter.await_count == (2 if policy == "adaptive" else 1)
    log = mass.player_queues.queue_data.return_value.flow_mode_stream_log
    assert log[1].seek_position == target.streamdetails.seek_position == 31
    correction = 0.4 if policy == "adaptive" else 0
    assert log.cue_adjustment(1, 0) == 0
    assert log.cue_adjustment(1, 4) == pytest.approx(correction / 2)
    assert log.cue_adjustment(1, 12) == pytest.approx(correction)
    assert log[1].seconds_streamed == pytest.approx(149 - correction, abs=0.002)
    assert target.streamdetails.duration == pytest.approx(180, abs=0.002)
    assert (len(output) + sent) / SAMPLE_SIZE == pytest.approx(
        log[0].seconds_streamed + log[1].seconds_streamed, abs=0.002
    )


async def test_dj_standard_crossfade_holds_silence_headroom() -> None:
    """DJ Mode holds extra tail headroom so gentle fade-outs keep their full 8s crossfade."""
    assert held_tail_seconds(None, CrossfadeMode.STANDARD_CROSSFADE, 8, 200.0) == pytest.approx(8.0)
    assert held_tail_seconds(
        None,
        CrossfadeMode.STANDARD_CROSSFADE,
        8,
        200.0,
        silence_headroom=STANDARD_CROSSFADE_SILENCE_HEADROOM,
    ) == pytest.approx(18.0)
    # Still capped by half the item duration for short tracks.
    assert held_tail_seconds(
        None,
        CrossfadeMode.STANDARD_CROSSFADE,
        8,
        20.0,
        silence_headroom=STANDARD_CROSSFADE_SILENCE_HEADROOM,
    ) == pytest.approx(10.0)

    # Even when the last 6s of an 18s held tail fade below -34 dBFS, the remaining 12s
    # keeps the full 8s StandardCrossFade overlap intact.
    streams = MagicMock()
    streams.logger = MagicMock()
    mixer = SmartFadesMixer(streams)
    loud_tail = np.repeat(
        (16000 * np.sin(np.arange(12 * 8000) * np.pi / 8)).astype("<i2"), 2
    ).tobytes()
    quiet_fade = np.repeat(
        (100 * np.sin(np.arange(6 * 8000) * np.pi / 8)).astype("<i2"), 2
    ).tobytes()
    fade = await mixer._build_standard_crossfade(
        fade_out_data=loud_tail + quiet_fade,
        fade_in_bytes_len=20 * SAMPLE_SIZE,
        pcm_format=TEST_PCM_FORMAT,
        standard_crossfade_duration=8,
    )
    assert fade.timing_info.crossfade_duration == pytest.approx(8.0, abs=0.1)


async def test_buffered_crossfade_checks_validity_at_cue_seek_position() -> None:
    """Buffers started at cue > 60s must pass seek_position_ms to is_valid()."""
    mass = MagicMock()
    audio = StreamsAudio(cast("Any", mass))
    ready_event = MagicMock()
    ready_event.is_set.return_value = True
    buf = MagicMock(has_error=False, eof=False, ready=ready_event, duration_available=30.0)
    buf.is_valid.side_effect = lambda seek_ms=0: seek_ms >= 75000
    streamdetails = SimpleNamespace(
        uri="file:///music/song.mp3",
        buffer=buf,
        duration=200.0,
        seek_position=75.0,
    )
    item = cast("Any", SimpleNamespace(streamdetails=streamdetails))
    assert audio._fade_source_pending(item, None) is False
    mode, window = audio._select_buffered_crossfade(
        cast("Any", streamdetails),
        CrossfadeMode.STANDARD_CROSSFADE,
        8,
        fade_out_seconds=8.0,
        manual_skip=True,
    )
    assert mode == CrossfadeMode.STANDARD_CROSSFADE
    assert window == pytest.approx(8.0)


async def test_local_file_without_duration_is_not_live_and_can_skip() -> None:
    """Local MP3 files lacking duration metadata are finite and mixable at seek_position=0."""
    local_item = flow_queue_item("loc1", "Local VBR", duration=0)
    local_item.uri = "file:///music/local_vbr.mp3"
    local_item.duration = None
    local_item.streamdetails.media_type = MediaType.TRACK
    local_item.streamdetails.stream_type = StreamType.LOCAL_FILE
    local_item.streamdetails.is_realtime = False
    local_item.streamdetails.duration = None
    assert is_live_source(local_item.streamdetails, local_item.media_type) is False

    cur = flow_queue_item("cur1", "Current Track", duration=200)
    cur.uri = "file:///music/current.mp3"
    cur.streamdetails.media_type = MediaType.TRACK
    cur.streamdetails.stream_type = StreamType.LOCAL_FILE
    mass = MagicMock()
    mass.config.get_raw_core_config_value.side_effect = lambda _c, key, default: {
        CONF_DJ_MODE_ENABLED: True,
        CONF_CROSSFADE_DURATION: 8,
    }.get(key, default)
    mass.streams.mass = mass
    mass.streams.get_crossfade_mode.return_value = CrossfadeMode.STANDARD_CROSSFADE
    data = MagicMock()
    data.session_id = "s1"
    data.queue.queue_id = "queue-1"
    log = FlowLog("s1")
    log.running = True
    log.current = cast("Any", cur)
    data.flow_mode_stream_log = log
    mass.player_queues.queue_data_or_none.return_value = data

    assert (
        await StreamsController.trigger_flow_skip(
            mass.streams, "queue-1", cast("Any", local_item), seek_position=0, transition_only=True
        )
        is True
    )
    assert (
        await StreamsController.trigger_flow_skip(
            mass.streams, "queue-1", cast("Any", local_item), seek_position=10, transition_only=True
        )
        is False
    )


async def test_tail_hold_target_uses_fallback_buffer_when_detached() -> None:
    """Detaching streamdetails.buffer mid-track must not drop held tail if source_buffer hit EOF."""
    detached = SimpleNamespace(eof=True, has_error=False)
    item = cast("Any", SimpleNamespace(streamdetails=SimpleNamespace(buffer=None)))
    assert tail_hold_target(item, 64000, 4) == 0
    assert tail_hold_target(item, 64000, 4, fallback_buffer=cast("Any", detached)) == 64000


async def test_dj_natural_transition_prepares_missing_incoming_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In DJ Mode, a natural transition prepares incoming audio even if prepare_next returns None."""
    audio, queue, mass, first, target = _dj_mode_setup(monkeypatch, manual=False)
    settings = {
        CONF_DJ_MODE_ENABLED: True,
        CONF_CROSSFADE_DURATION: 8,
        CONF_DJ_TRANSITION_PRESET: "standard",
        CONF_DJ_INTRO_SKIP_MODE: "off",
        CONF_FLOW_MASTER_LIMITER: False,
    }
    mass.config.get_raw_core_config_value.side_effect = lambda _core, key, default: settings.get(
        key, default
    )
    mass.player_queues.prepare_next_audio_buffer.return_value = None
    target_buffer = target.streamdetails.buffer
    target.streamdetails.buffer = None
    prepared_calls: list[str] = []

    async def _fake_get_buf(item: SimpleNamespace, **_kwargs: Any) -> Any:
        prepared_calls.append(item.queue_item_id)
        item.streamdetails.buffer = target_buffer
        return target_buffer

    monkeypatch.setattr(audio, "get_audio_buffer", _fake_get_buf)
    install_lossless_mixer(monkeypatch, audio)
    tone = np.repeat((16000 * np.sin(np.arange(8000) * np.pi / 8)).astype("<i2"), 2).tobytes()

    async def items(_item: SimpleNamespace, **_kwargs: Any) -> AsyncGenerator[bytes]:
        for _ in range(30):
            yield tone

    monkeypatch.setattr(audio, "get_queue_item_stream", items)
    stream = audio.get_queue_flow_stream(cast("Any", queue), cast("Any", first), TEST_PCM_FORMAT)
    _ = b"".join([part async for part in stream])
    assert prepared_calls == ["b"]
    assert target.streamdetails.buffer is target_buffer
    log = mass.player_queues.queue_data.return_value.flow_mode_stream_log
    assert len(log) == 2
    assert log[1].seek_position > 0
