"""Smart Fades Mixer - Mixes audio tracks using smart fades."""

from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncGenerator
from contextlib import aclosing, suppress
from typing import TYPE_CHECKING, cast

from music_assistant_models.enums import CrossfadeMode

from music_assistant.constants import CONF_DJ_BPM_SYNC, CONF_PLAYER_QUEUES
from music_assistant.controllers.streams.audio_analysis import SMART_FADES_ANALYSIS_DOMAIN
from music_assistant.controllers.streams.smart_fades.dj import (
    adaptive_enabled,
    bass_handoff,
    select_adaptive_transition,
)
from music_assistant.controllers.streams.smart_fades.fades import (
    SmartCrossFade,
    SmartFade,
    SmartFadeNotApplicable,
    StandardCrossFade,
    VoiceOverFade,
)
from music_assistant.controllers.streams.smart_fades.helpers import (
    MIN_EFFECTIVE_FADE_BUFFER,
    detect_effective_audio_end,
)
from music_assistant.controllers.streams.smart_fades.vocal import (
    PROTECTIVE_VOCAL_CONFIG,
    VocalMask,
    build_vocal_windows,
    parse_vocal_probabilities,
)
from music_assistant.controllers.streams.smart_fades.window import analysis_window
from music_assistant.helpers.audio import align_audio_to_frame_boundary, strip_silence
from music_assistant.models.audio_analysis import AudioAnalysisData

if TYPE_CHECKING:
    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.controllers.streams.controller import StreamsController

# marks the end of the mix stream on the pump queue (a chunk is always bytes)
_MIX_DONE = object()


class SmartFadesMixer:
    """Smart fades mixer class that mixes tracks based on analysis data."""

    def __init__(self, streams: StreamsController) -> None:
        """Initialize smart fades mixer."""
        self.streams = streams
        self.logger = streams.logger.getChild("smart_fades_mixer")

    async def build(  # noqa: PLR0913 - independent timing and policy inputs
        self,
        fade_in_streamdetails: StreamDetails,
        fade_out_streamdetails: StreamDetails,
        pcm_format: AudioFormat,
        standard_crossfade_duration: int,
        mode: CrossfadeMode,
        fade_out_data: bytes,
        fade_in_bytes_len: int,
        *,
        manual_skip: bool = False,
        manual_end: float | None = None,
        cue_position: float = 0,
        preset: str = "standard",
        early_cut: bool = False,
    ) -> SmartFade:
        """
        Pick the SmartFade implementation, prime its filters, and return it.

        For the standard crossfade path (explicit mode or smart-crossfade fallback)
        the trailing silence in ``fade_out_data`` is measured so that ``timing_info``
        reflects the audio that will actually be rendered.  The trim itself is deferred
        to ``apply()``, which executes it as a plain slice — no bytes are modified here.

        :param fade_in_streamdetails: Stream details for the incoming track.
        :param fade_out_streamdetails: Stream details for the outgoing track.
        :param pcm_format: Audio format of both input buffers (and mix output).
        :param standard_crossfade_duration: Duration in seconds for standard crossfade.
        :param mode: Smart fades mode (SMART_CROSSFADE, STANDARD_CROSSFADE or VOICE_OVER).
        :param fade_out_data: PCM buffer of the outgoing track's tail.
        :param fade_in_bytes_len: Expected length in bytes of the fade-in input.
        :param early_cut: Preserve a tail collected at an early outro boundary.
        :param manual_skip: Blend an arbitrary cut without trimming a natural track ending.
        :param manual_end: Source end of a manual cut.
        :param cue_position: First source second of B to preserve.
        :param preset: Fixed transition to use with a standard crossfade.
        """
        if mode == CrossfadeMode.VOICE_OVER:
            # a declared transition: played as declared, never planned or degraded
            voice_over = VoiceOverFade(logger=self.logger)
            voice_over.build(len(fade_out_data), fade_in_bytes_len, pcm_format)
            self.logger.debug(
                "Built voice over: tail=%.2fs fade_in=%.2fs overlap=%.2fs",
                len(fade_out_data) / pcm_format.pcm_sample_size,
                fade_in_bytes_len / pcm_format.pcm_sample_size,
                voice_over.timing_info.crossfade_duration,
            )
            return voice_over
        # degradation chain: smart-crossfade → standard; richer modes prepend their builder
        smart_fade: SmartFade | None = None
        fade_out_analysis: AudioAnalysisData | None = None
        tempo_ratio = 1.0
        adaptive = adaptive_enabled(self.streams.mass)
        incoming_row = None
        if adaptive:
            preset, tempo_ratio, incoming_row = await self.adaptive_transition(
                fade_out_streamdetails, fade_in_streamdetails, preset
            )
        if manual_skip and not adaptive and preset == "standard":
            if (
                mode == CrossfadeMode.SMART_CROSSFADE
                and manual_end is not None
                and len(fade_out_data) >= MIN_EFFECTIVE_FADE_BUFFER * pcm_format.pcm_sample_size
            ):
                planned = await self._plan_skip(
                    fade_out_streamdetails,
                    fade_in_streamdetails,
                    manual_end,
                    cue_position,
                    len(fade_out_data),
                    fade_in_bytes_len,
                    pcm_format,
                )
                if planned is not None:
                    return planned
        if manual_skip or early_cut:
            # At an artificial boundary the collected samples are the transition.
            # A quick cut must not play the unused tail before its 1.5 s overlap.
            fade = StandardCrossFade(
                self.logger, standard_crossfade_duration, preset=preset, tempo_ratio=tempo_ratio
            )
            if preset == "quick_cut":
                limit = int(fade.crossfade_duration * pcm_format.pcm_sample_size)
                fade.trailing_silence_bytes = max(0, len(fade_out_data) - limit)
            fade.build(
                len(fade_out_data) - fade.trailing_silence_bytes, fade_in_bytes_len, pcm_format
            )
            smart_fade = fade
        elif not adaptive and mode == CrossfadeMode.SMART_CROSSFADE:
            smart_fade, fade_out_analysis = await self._build_smart_crossfade(
                fade_in_streamdetails=fade_in_streamdetails,
                fade_out_streamdetails=fade_out_streamdetails,
                fade_out_bytes_len=len(fade_out_data),
                fade_in_bytes_len=fade_in_bytes_len,
                pcm_format=pcm_format,
                cue_position=cue_position,
            )
        if smart_fade is None:
            smart_fade = await self._build_standard_crossfade(
                fade_out_data=fade_out_data,
                fade_in_bytes_len=fade_in_bytes_len,
                pcm_format=pcm_format,
                standard_crossfade_duration=standard_crossfade_duration,
                fade_out_analysis=fade_out_analysis,
                preset=preset,
                tempo_ratio=tempo_ratio,
            )
        if isinstance(smart_fade, StandardCrossFade) and smart_fade.preset == "club_bass_swap":
            try:
                if not adaptive:
                    incoming_row = await self.streams.audio_analysis.get_audio_analysis(
                        fade_in_streamdetails.item_id,
                        fade_in_streamdetails.provider,
                        priority=(SMART_FADES_ANALYSIS_DOMAIN,),
                    )
                smart_fade.bass_handoff = bass_handoff(
                    smart_fade.timing_info.crossfade_duration,
                    incoming_row,
                    cue_position,
                    smart_fade.tempo_ratio,
                )
            except Exception as err:  # noqa: BLE001 - optional beat information
                self.logger.debug("Using timed bass swap: %s", err)
        return smart_fade

    async def adaptive_transition(
        self, outgoing: StreamDetails, incoming: StreamDetails, fallback: str
    ) -> tuple[str, float, AudioAnalysisData | None]:
        """Read only existing Smart Fades rows. Never enqueue or wait for analysis."""
        try:
            a, b = await self._load_analyses(outgoing, incoming)
        except Exception as err:  # noqa: BLE001 - optional metadata must not interrupt playback
            self.logger.warning("Cannot read Smart Fades tempos, using %s: %s", fallback, err)
            return fallback, 1.0, None
        sync = (
            self.streams.mass.config.get_raw_core_config_value(
                CONF_PLAYER_QUEUES, CONF_DJ_BPM_SYNC, False
            )
            is True
        )
        preset, ratio = select_adaptive_transition(
            a.bpm if a else None, b.bpm if b else None, fallback, sync
        )
        return preset, ratio, b

    async def mix(
        self,
        smart_fade: SmartFade,
        fade_in_part: bytes | AsyncGenerator[bytes],
        fade_out_part: bytes,
        pcm_format: AudioFormat,
    ) -> AsyncGenerator[bytes]:
        """
        Run the already-built SmartFade and yield mixed PCM audio chunks.

        Closing the returned generator promptly tears down the underlying fade,
        including its ffmpeg process, wherever consumption stopped.
        """
        # The fade runs in a pump task feeding a one-slot queue so this generator only
        # ever awaits the queue: closing it reliably cancels the pump, and the
        # cancellation unwinds the fade's ffmpeg from its deepest await. Closing the
        # nested fade generators directly would instead abandon the process mid-read
        # whenever the chain is parked in anext, leaking ffmpeg.
        queue: asyncio.Queue[bytes | object] = asyncio.Queue(maxsize=1)
        pump_error: list[Exception] = []

        async def _pump() -> None:
            try:
                async with aclosing(
                    smart_fade.apply(fade_out_part, fade_in_part, pcm_format)
                ) as mixed:
                    async for chunk in mixed:
                        await queue.put(chunk)
            except asyncio.CancelledError:
                # teardown: the consumer is gone, so don't hand it a completion marker
                raise
            except Exception as err:  # noqa: BLE001 - the error is handed to the consumer and raised there
                pump_error.append(err)
            await queue.put(_MIX_DONE)

        pump_task = asyncio.create_task(_pump())
        try:
            while True:
                item = await queue.get()
                if item is _MIX_DONE:
                    break
                yield cast("bytes", item)
            if pump_error:
                raise pump_error[0]
        finally:
            if not pump_task.done():
                pump_task.cancel()
            with suppress(asyncio.CancelledError):
                await pump_task

    async def _build_standard_crossfade(
        self,
        fade_out_data: bytes,
        fade_in_bytes_len: int,
        pcm_format: AudioFormat,
        standard_crossfade_duration: int,
        fade_out_analysis: AudioAnalysisData | None = None,
        preset: str = "standard",
        tempo_ratio: float = 1.0,
    ) -> StandardCrossFade:
        """
        Build a StandardCrossFade — the tail of the degradation chain, never fails.

        Measures the trailing silence here so timing_info reflects the audio that
        will actually be rendered; apply() executes the cut as a plain slice.

        :param fade_out_data: PCM buffer of the outgoing track's tail.
        :param fade_in_bytes_len: Expected length in bytes of the fade-in input.
        :param preset: Fixed transition to use with a standard crossfade.
        :param pcm_format: Audio format of both input buffers.
        :param standard_crossfade_duration: Duration in seconds for standard crossfade.
        :param fade_out_analysis: Outgoing analysis retained from a failed smart
            build, or ``None`` for the regular standard path.
        """
        trailing_silence_bytes = 0
        try:
            stripped = align_audio_to_frame_boundary(
                await strip_silence(fade_out_data, pcm_format=pcm_format, reverse=True),
                pcm_format,
            )
            retained_bytes = max(
                len(stripped),
                self._get_vocal_retention_bytes(
                    fade_out_analysis,
                    len(fade_out_data),
                    pcm_format,
                ),
            )
            trailing_silence_bytes = max(0, len(fade_out_data) - retained_bytes)
        except Exception as err:  # noqa: BLE001 - see the comment below
            # a failed measurement counts no trailing silence instead of killing
            # the stream
            self.logger.warning("Measuring trailing silence failed: %s", err)
        smart_fade = StandardCrossFade(
            logger=self.logger,
            crossfade_duration=standard_crossfade_duration,
            trailing_silence_bytes=trailing_silence_bytes,
            tempo_ratio=tempo_ratio,
            preset=preset,
        )
        smart_fade.build(len(fade_out_data) - trailing_silence_bytes, fade_in_bytes_len, pcm_format)
        self.logger.debug(
            "Built standard fade: tail=%.2fs silence=%.2fs usable=%.2fs fade_in=%.2fs "
            "requested=%.2fs applied=%.2fs",
            len(fade_out_data) / pcm_format.pcm_sample_size,
            trailing_silence_bytes / pcm_format.pcm_sample_size,
            (len(fade_out_data) - trailing_silence_bytes) / pcm_format.pcm_sample_size,
            fade_in_bytes_len / pcm_format.pcm_sample_size,
            float(standard_crossfade_duration),
            smart_fade.timing_info.crossfade_duration,
        )
        return smart_fade

    async def _build_smart_crossfade(
        self,
        fade_in_streamdetails: StreamDetails,
        fade_out_streamdetails: StreamDetails,
        fade_out_bytes_len: int,
        fade_in_bytes_len: int,
        pcm_format: AudioFormat,
        cue_position: float = 0.0,
    ) -> tuple[SmartFade | None, AudioAnalysisData | None]:
        """
        Attempt to build a SmartCrossFade and retain outgoing analysis for fallback.

        Returns the built fade (or ``None`` when fallback is needed) together
        with the outgoing analysis row, when available.
        """
        analyses = await self._load_analyses(fade_out_streamdetails, fade_in_streamdetails)
        fade_out_analysis, fade_in_analysis = analyses
        if not (
            fade_out_analysis
            and fade_in_analysis
            and fade_out_analysis.bpm
            and fade_in_analysis.bpm
            and fade_out_analysis.beats is not None
            and fade_in_analysis.beats is not None
        ):
            self.logger.debug(
                "Smart fade lacks analysis: out_row=%s out_bpm=%s out_beats=%s | "
                "in_row=%s in_bpm=%s in_beats=%s",
                fade_out_analysis is not None,
                fade_out_analysis.bpm if fade_out_analysis else None,
                fade_out_analysis.beats is not None if fade_out_analysis else None,
                fade_in_analysis is not None,
                fade_in_analysis.bpm if fade_in_analysis else None,
                fade_in_analysis.beats is not None if fade_in_analysis else None,
            )
            return None, fade_out_analysis
        try:
            if cue_position > 0:
                fade_in_analysis = analysis_window(
                    fade_in_analysis, cue_position, fade_in_analysis.duration or 0
                )
                if (
                    not fade_in_analysis.beats
                    or fade_in_analysis.beats[0] >= fade_in_bytes_len / pcm_format.pcm_sample_size
                ):
                    self.logger.debug(
                        "Smart crossfade not applicable: no beat grid after intro/cue offset"
                    )
                    return None, fade_out_analysis
            smart_fade = SmartCrossFade(
                logger=self.logger,
                fade_out_analysis=fade_out_analysis,
                fade_in_analysis=fade_in_analysis,
            )
            smart_fade.build(
                fade_out_bytes_len,
                fade_in_bytes_len,
                pcm_format,
                preserve_entry=bool(cue_position),
            )
            if smart_fade.timing_info.crossfade_duration <= 0:
                raise SmartFadeNotApplicable("Incoming entry falls outside the available head")  # noqa: TRY301
        except SmartFadeNotApplicable as e:
            self.logger.debug("Smart crossfade not applicable: %s - using standard crossfade", e)
            return None, fade_out_analysis
        except Exception as e:  # noqa: BLE001 - falls back to a standard crossfade
            self.logger.warning(
                "Smart crossfade build failed: %s, falling back to standard crossfade", e
            )
            return None, fade_out_analysis
        return smart_fade, fade_out_analysis

    async def _plan_skip(
        self,
        outgoing: StreamDetails,
        incoming: StreamDetails,
        end: float,
        cue_position: float,
        tail_bytes: int,
        head_bytes: int,
        pcm_format: AudioFormat,
    ) -> SmartCrossFade | None:
        """Plan a manual cut from available analysis without waiting for a new scan."""
        try:
            a, b = await self._load_analyses(outgoing, incoming)
            if not a or not b or not a.bpm or not b.bpm or not a.beats or not b.beats:
                return None
            return await asyncio.to_thread(
                self._build_skip, a, b, end, cue_position, tail_bytes, head_bytes, pcm_format
            )
        except SmartFadeNotApplicable as err:
            self.logger.debug("Smart skip unavailable: %s", err)
        except Exception as err:  # noqa: BLE001 - optional planning must never interrupt the stream
            self.logger.warning("Cannot plan smart skip, using standard fade: %s", err)
        return None

    def _build_skip(
        self,
        outgoing: AudioAnalysisData,
        incoming: AudioAnalysisData,
        end: float,
        cue_position: float,
        tail_bytes: int,
        head_bytes: int,
        pcm_format: AudioFormat,
    ) -> SmartCrossFade:
        """Build the native plan against the actual cut without changing the stored rows."""
        tail = analysis_window(outgoing, 0, end)
        start = end - tail_bytes / pcm_format.pcm_sample_size
        if not tail.beats or tail.beats[-1] < start:
            raise SmartFadeNotApplicable("No beat grid at the skip position")
        if cue_position:
            incoming = analysis_window(incoming, cue_position, incoming.duration or 0)
            if not incoming.beats or incoming.beats[0] >= head_bytes / pcm_format.pcm_sample_size:
                raise SmartFadeNotApplicable("No beat grid after the cue")
        fade = SmartCrossFade(self.logger, tail, incoming)
        fade.build(
            tail_bytes, head_bytes, pcm_format, manual_skip=True, preserve_entry=bool(cue_position)
        )
        if fade.timing_info.crossfade_duration <= 0:
            raise SmartFadeNotApplicable("Incoming entry falls outside the available head")
        return fade

    async def _load_analyses(
        self,
        fade_out_streamdetails: StreamDetails,
        fade_in_streamdetails: StreamDetails,
    ) -> tuple[AudioAnalysisData | None, AudioAnalysisData | None]:
        """
        Load both tracks' analysis rows for a planned fade.

        Rows are returned independently so a failed smart build can still use a
        valid outgoing row to protect vocals in the standard fallback.
        """
        fade_out_analysis = await self.streams.audio_analysis.get_audio_analysis(
            fade_out_streamdetails.item_id,
            fade_out_streamdetails.provider,
            priority=(SMART_FADES_ANALYSIS_DOMAIN,),
        )
        fade_in_analysis = await self.streams.audio_analysis.get_audio_analysis(
            fade_in_streamdetails.item_id,
            fade_in_streamdetails.provider,
            priority=(SMART_FADES_ANALYSIS_DOMAIN,),
        )
        return fade_out_analysis, fade_in_analysis

    @staticmethod
    def _get_vocal_retention_bytes(
        analysis: AudioAnalysisData | None,
        fade_out_bytes_len: int,
        pcm_format: AudioFormat,
    ) -> int:
        """
        Return the frame-aligned outgoing length needed to retain an audible vocal.

        Invalid or stale vocal data, missing/invalid RMS data, and vocals beyond
        the RMS-audible boundary return zero so standard silence removal keeps its
        existing behavior.

        :param analysis: Outgoing track analysis retained from the smart path.
        :param fade_out_bytes_len: Full outgoing PCM buffer length in bytes.
        :param pcm_format: Audio format of the outgoing buffer.
        """
        if analysis is None or analysis.rms_energy is None:
            return 0
        rms_energy = analysis.rms_energy
        if len(rms_energy) < 2 or any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0.0
            for value in rms_energy
        ):
            return 0
        timeline = parse_vocal_probabilities(analysis)
        if timeline is None:
            return 0

        buffer_duration = fade_out_bytes_len / pcm_format.pcm_sample_size
        track_duration = analysis.duration
        assert track_duration is not None  # guaranteed by the validated timeline
        buffer_offset = max(0.0, track_duration - buffer_duration)
        vocal_mask = build_vocal_windows(
            timeline.probabilities,
            timeline.frame_duration,
            buffer_offset,
            track_duration,
            beat_duration=60.0 / analysis.bpm if analysis.bpm and analysis.bpm > 0.0 else None,
            config=PROTECTIVE_VOCAL_CONFIG,
        )
        if not vocal_mask.windows:
            return 0

        audio_end = detect_effective_audio_end(
            rms_energy,
            track_duration,
            buffer_duration,
        )
        buffer_local_mask = VocalMask(
            windows=[
                (left - buffer_offset, right - buffer_offset) for left, right in vocal_mask.windows
            ]
        ).clamped_to(audio_end)
        retained_seconds = buffer_local_mask.last_end()
        frame_size = pcm_format.channels * pcm_format.bit_depth // 8
        retained_frames = math.ceil(retained_seconds * pcm_format.pcm_sample_size / frame_size)
        return min(fade_out_bytes_len, retained_frames * frame_size)
