"""The turns of initiatives in a pool of workers (ADR 0038).

Each initiative with ready work has a counter. A start adds ``1 /
weight`` to it, and the lowest counter goes next, so the starts follow
the weights. These rules keep each wait short:

- An initiative that gets ready work joins one turn behind the lowest
  counter that waits, or keeps its own counter when it is higher. To join
  level would let new initiatives pass one that waits, without end.
- Equal counters: the longest wait goes first. A wait starts at the last
  start or at the join, the later of the two.
- When nothing waits, all counters go back to zero.
- An initiative that waits for a worker of another kind saves no turns:
  its counter follows the lowest counter that this worker can serve.

This module has no I/O: the caller keeps :meth:`Turns.dump` in the
``tickets.share_pools`` row of the pool, and holds its lock.
"""

import typing
from collections import abc

#: The key of the tickets with no initiative.
NO_INITIATIVE = ''

#: The starts that :meth:`Turns.actual` counts.
RECENT = 100


class Turns:
    """The counters of one pool."""

    def __init__(self, state: abc.Mapping[str, typing.Any] | None = None):
        state = state or {}
        #: Counts the joins and the starts: the clock of the waits.
        self._clock: int = state.get('clock', 0)
        self._counters: dict[str, float] = dict(state.get('counters', {}))
        #: When the wait of each initiative with ready work started.
        self._waiting: dict[str, int] = dict(state.get('waiting', {}))
        #: The last starts, for :meth:`actual`. They survive a reset.
        self._recent: list[str] = list(state.get('recent', []))

    def dump(self) -> dict[str, typing.Any]:
        return {
            'clock': self._clock,
            'counters': self._counters,
            'waiting': self._waiting,
            'recent': self._recent,
        }

    def _tick(self) -> int:
        self._clock += 1
        return self._clock

    def ready(
        self,
        weights: abc.Mapping[str, float],
        others: abc.Container[str] = (),
    ) -> None:
        """Set which initiatives have ready work, with the weight of
        each. Those that are new join in the order of ``weights``. This
        worker cannot serve the ``others``."""
        self._waiting = {
            key: since
            for key, since in self._waiting.items()
            if key in weights
        }
        if not self._waiting:
            self._counters = {}
        served = [key for key in self._waiting if key not in others]
        if served:
            self._lift(min(self._counters[key] for key in served), others)
        lowest = min(
            (self._counters[key] for key in served or self._waiting),
            default=None,
        )
        for key, weight in weights.items():
            if key in self._waiting:
                continue
            joins = 0.0 if lowest is None else lowest + 1 / weight
            self._counters[key] = max(self.counter(key), joins)
            self._waiting[key] = self._tick()
            if lowest is None:
                lowest = self._counters[key]
        # A lower counter of one that left has no effect when it returns.
        self._counters = {
            key: counter
            for key, counter in self._counters.items()
            if key in self._waiting
            or (lowest is not None and counter > lowest)
        }

    def _lift(self, lowest: float, others: abc.Container[str]) -> None:
        """Raise the counters of the others to ``lowest``, all by the same
        amount, so that the shares between them stay correct."""
        lifted = [key for key in self._waiting if key in others]
        if not lifted:
            return
        gap = lowest - min(self._counters[key] for key in lifted)
        if gap > 0:
            for key in lifted:
                self._counters[key] += gap

    def order(self) -> list[str]:
        """Return the initiatives with ready work, the next one first."""
        return sorted(
            self._waiting,
            # Sums of 1 / weight that are equal can differ in the last bit.
            key=lambda key: (
                round(self._counters[key], 9),
                self._waiting[key],
            ),
        )

    def counter(self, key: str) -> float:
        return self._counters.get(key, 0.0)

    def since(self, key: str) -> int:
        return self._waiting.get(key, 0)

    def actual(self, key: str) -> float | None:
        """The part of the last starts that ``key`` got."""
        if not self._recent:
            return None
        return self._recent.count(key) / len(self._recent)

    def start(self, key: str, weight: float) -> None:
        """Count a start of ``key``."""
        self._counters[key] = self.counter(key) + 1 / weight
        self._waiting[key] = self._tick()
        self._recent = [*self._recent, key][-RECENT:]

    def undo(self, key: str, weight: float) -> None:
        """Give back a start that the worker did not get."""
        if key in self._counters:
            self._counters[key] = max(0.0, self._counters[key] - 1 / weight)
        if key in self._recent:
            last = len(self._recent) - 1 - self._recent[::-1].index(key)
            del self._recent[last]
