"""Find a regular run of drum attacks in a short PCM prefix."""

from __future__ import annotations

from collections import deque
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

# 40 ms Hann windows with a 20 ms hop. Each spectrum bin spans about 25 Hz.
_HOPS_PER_SECOND = 50
_MIN_PERIOD = 14  # 280 ms
_MAX_PERIOD = 50  # 1 second
_JITTER = 2  # 40 ms of onset variation
_MIN_POWER = 1e-5


class _Frame(NamedTuple):
    """Band energies, bass centroid in Hz and treble spread for one hop."""

    total: float
    bass: float
    bass_hz: float
    broad: float
    spread: float


def _attack(before: float, left: float, peak: float, right: float, tail: float) -> bool:
    """Require a sharp local maximum and a clear decay over the next 100 ms."""
    return peak >= max(_MIN_POWER, 5 * before, right, 3 * tail) and peak > left


def _is_kick(frames: deque[_Frame]) -> bool:
    """Look for a bass drum's falling pitch or a very short sub-bass thump."""
    peak, body, tail = frames[4], frames[6], frames[8]
    if not _attack(
        max(frames[0].bass, frames[1].bass),
        frames[3].bass,
        peak.bass,
        frames[5].bass,
        frames[9].bass,
    ):
        return False
    # Bass leakage from the start of a higher note vanishes immediately.
    # A kick has a low resonant body still present 40 ms after its peak.
    if (
        peak.bass < 0.1 * peak.total
        or body.bass < 0.04 * peak.bass
        or not 35 <= body.bass_hz <= 100
    ):
        return False
    # With a hit straddling a hop the pitch sweep can precede the peak.
    onset = frames[3]
    if peak.bass_hz - body.bass_hz >= 4 or (
        onset.bass > 0.25 * peak.bass and onset.bass_hz - body.bass_hz >= 10
    ):
        return True
    # Some electronic kicks have almost no pitch sweep. Limit these to a
    # rapidly decaying sub with no strong upper bass harmonics.
    return (
        peak.bass_hz < 80
        and abs(peak.bass_hz - body.bass_hz) < 4
        and body.bass < 0.35 * peak.bass
        and tail.bass < 0.1 * peak.bass
    )


def _is_snare(frames: deque[_Frame]) -> bool:
    """Require a burst of noise across the mids and highs that outlasts a click."""
    peak, body, decay = frames[4], frames[5], frames[6]
    return (
        _attack(
            max(frames[0].broad, frames[1].broad),
            frames[3].broad,
            peak.broad,
            body.broad,
            frames[9].broad,
        )
        and peak.broad >= 0.01 * peak.total
        and min(peak.spread, body.spread) >= 0.4
        and decay.spread >= 0.5
        and body.broad >= 0.025 * peak.broad
        and decay.broad >= 0.004 * peak.broad
        # A slap bass transient leaves a strong low note behind the noise.
        and (peak.bass < 0.4 * peak.total or peak.bass_hz > 150)
        and (frames[7].broad > 0.001 * peak.broad or decay.spread > 0.65)
    )


class _PulseTrain:
    """Confirm four successive attacks of the same kind at a consistent tempo."""

    def __init__(self) -> None:
        self._hits: deque[int] = deque(maxlen=4)

    def add(self, tick: int) -> int | None:
        """Return the first hit once all three intervals fit the same pulse."""
        if self._hits and tick - self._hits[-1] < 6:
            return None
        self._hits.append(tick)
        if len(self._hits) < 4:
            return None
        first, second, third, last = self._hits
        periods = (second - first, third - second, last - third)
        if (
            min(periods) >= _MIN_PERIOD
            and max(periods) <= _MAX_PERIOD
            and max(periods) - min(periods) <= _JITTER
        ):
            return first
        return None


class DrumBeatDetector:
    """Search bass drum and broadband percussion separately without a beat grid."""

    def __init__(self) -> None:
        """Start with no spectral history for this track."""
        self._kick = _PulseTrain()
        self._percussion = _PulseTrain()
        self._frames: deque[_Frame] = deque([_Frame(0, 0, 0, 0, 0)] * 4, maxlen=10)
        self._tail: NDArray[np.float64] | None = None
        self._tick = 0

    def consume(self, samples: NDArray[np.float64], channels: int) -> float | None:
        """Analyze a 100 ms block and return the first confirmed hit in stream seconds."""
        import numpy as np  # noqa: PLC0415 - load only when the intro scanner runs

        frames = samples.reshape(-1, channels)
        hop = len(frames) // 5
        if self._tail is None:
            self._tail = np.zeros_like(frames[:hop])
        joined = np.concatenate((self._tail, frames))
        self._tail = frames[-hop:].copy()
        blocks = np.stack([joined[i * hop : (i + 2) * hop] for i in range(5)])
        window = np.hanning(2 * hop)
        spectrum = np.fft.rfft(blocks * window[None, :, None], axis=1)
        # Combine channel powers rather than samples so opposite stereo phases survive.
        power = np.mean(np.abs(spectrum) ** 2, axis=2) / window.sum() ** 2
        bass = power[:, 1:8]
        low = bass.sum(axis=1)
        bass_hz = (bass @ np.arange(25, 200, 25)) / np.maximum(low, 1e-15)
        high = power[:, 80:320]
        treble = high.sum(axis=1)
        broad = np.minimum(power[:, 12:80].sum(axis=1), treble)
        # The squared mean amplitude divided by the mean power approaches
        # one for a full band and stays small for a few pitched harmonics.
        spread = np.sqrt(high).sum(axis=1) ** 2 / np.maximum(treble * high.shape[1], 1e-15)
        for values in zip(power.sum(axis=1), low, bass_hz, broad, spread, strict=True):
            self._frames.append(_Frame(*values))
            tick = self._tick - 5
            self._tick += 1
            if len(self._frames) < 10:
                continue
            if _is_kick(self._frames) and (hit := self._kick.add(tick)) is not None:
                return hit / _HOPS_PER_SECOND
            if _is_snare(self._frames) and (hit := self._percussion.add(tick)) is not None:
                return hit / _HOPS_PER_SECOND
        return None
