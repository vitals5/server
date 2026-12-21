"""Rebase cached Smart Fades analysis on the actual media interval being played."""

from __future__ import annotations

import math
from dataclasses import replace
from typing import TYPE_CHECKING

from music_assistant.controllers.streams.smart_fades.models import SmartFadeNotApplicable

if TYPE_CHECKING:
    from music_assistant.controllers.streams.smart_fades.models import TransitionPlan
    from music_assistant.models.audio_analysis import AudioAnalysisData


def analysis_window(analysis: AudioAnalysisData, start: float, end: float) -> AudioAnalysisData:
    """Return a private view of the grid and time series between two media positions."""
    duration = analysis.duration
    if not duration or not math.isfinite(duration) or not 0 <= start < end <= duration:
        raise SmartFadeNotApplicable("Cut outside analyzed audio")

    def grid(points: list[float] | None) -> list[float] | None:
        if points is None:
            return None
        return [point - start for point in points if start <= point <= end]

    def envelope(values: list[float] | None) -> list[float] | None:
        # Keep each envelope's bin count. In particular the vocal and band
        # planners expect 1800 bins over the stated duration, even after a cut.
        if not values:
            return values
        count = len(values)
        first = start * count / duration
        step = (end - start) / duration
        return [values[min(count - 1, int(first + (i + 0.5) * step))] for i in range(count)]

    return replace(
        analysis,
        duration=end - start,
        beats=grid(analysis.beats),
        downbeats=grid(analysis.downbeats),
        rms_energy=envelope(analysis.rms_energy),
        spectral_centroid=envelope(analysis.spectral_centroid),
        vocal_activity=envelope(analysis.vocal_activity),
        band_rms_low=envelope(analysis.band_rms_low),
        band_rms_low_mid=envelope(analysis.band_rms_low_mid),
        band_rms_mid=envelope(analysis.band_rms_mid),
        band_rms_high=envelope(analysis.band_rms_high),
    )


def anchor_cue(
    plan: TransitionPlan,
    outgoing: list[float],
    incoming: list[float] | None,
    head_seconds: float,
) -> TransitionPlan:
    """Align the first downbeat after the cue by moving the overlap on A, never cutting B."""
    tempo = plan.tempo_plan
    end = plan.fade_out_window - tempo.savings_until(plan.fade_out_window)
    limit = min(head_seconds, end)
    duration = min(plan.crossfade_duration, limit)
    if incoming and incoming[0] < limit and duration >= 0.5:
        candidates = [end - (beat - tempo.savings_until(beat)) + incoming[0] for beat in outgoing]
        duration = min(
            (value for value in candidates if max(0.5, incoming[0]) <= value <= limit),
            key=lambda value: abs(value - duration),
            default=duration,
        )
    return replace(plan, fadein_trim_start=None, crossfade_duration=duration)
