"""Find the first repeated percussive attack in a short PCM prefix."""

from __future__ import annotations

from collections import deque
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

# 40 ms Hann windows with a 20 ms hop. Each spectrum bin spans about 25 Hz.
_HOPS_PER_SECOND = 50
_MIN_PERIOD = 14  # 280 ms
_MAX_PERIOD = 50  # 1 second
_JITTER = 2  # 40 ms between successive beat intervals
_MIN_POWER = 1e-5


class _PulseTrain:
    """Track sharp, decaying attacks in one band, rejecting isolated hits."""

    def __init__(self) -> None:
        self._power: deque[float] = deque([0.0] * 4, maxlen=11)
        self._hits: deque[int] = deque()

    def add(self, tick: int, power: float) -> int | None:
        """Return the first of three evenly spaced attacks, in hop units."""
        self._power.append(power)
        if len(self._power) < 11:
            return None
        # The candidate is 120 ms behind the newest measurement. Require a
        # sharp rise over the preceding 60-80 ms and decay within 120 ms.
        levels = self._power
        peak = levels[4]
        if (
            peak < _MIN_POWER
            or peak < 5 * max(levels[0], levels[1])
            or peak <= levels[3]
            or peak < levels[5]
            or peak < levels[9] + levels[10]
        ):
            return None
        hit = tick - 6
        if self._hits and hit - self._hits[-1] < 6:
            return None
        while self._hits and hit - self._hits[0] > 2 * _MAX_PERIOD:
            self._hits.popleft()
        for middle in self._hits:
            period = hit - middle
            if _MIN_PERIOD <= period <= _MAX_PERIOD:
                for first in self._hits:
                    if abs(middle - first - period) <= _JITTER:
                        return first
        self._hits.append(hit)
        return None


class DrumBeatDetector:
    """Search bass drum and broadband percussion separately without a beat grid."""

    def __init__(self) -> None:
        """Start with no spectral history for this track."""
        self._kick = _PulseTrain()
        self._percussion = _PulseTrain()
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
        bass = power[:, 2:8].sum(axis=1)
        # A simultaneous mid and high frequency transient is more likely to
        # be a snare than an isolated change of note in a melody.
        broad = np.minimum(power[:, 12:80].sum(axis=1), power[:, 80:320].sum(axis=1))
        for low, high in zip(bass, broad, strict=True):
            kick = self._kick.add(self._tick, float(low))
            percussion = self._percussion.add(self._tick, float(high))
            self._tick += 1
            if kick is not None or percussion is not None:
                return min(t for t in (kick, percussion) if t is not None) / _HOPS_PER_SECOND
        return None
