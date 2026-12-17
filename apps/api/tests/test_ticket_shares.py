"""The share rule of ADR 0038, as a simulation."""

import collections
import itertools
import json
import random
import unittest

from imbi.api.tickets import shares


class TurnsTests(unittest.TestCase):
    def starts(
        self, weights: dict[str, float], count: int = 10000
    ) -> list[str]:
        turns, starts = shares.Turns(), []
        for _ in range(count):
            # As the claim does: the state goes through JSON each time.
            turns = shares.Turns(json.loads(json.dumps(turns.dump())))
            turns.ready(weights)
            key = turns.order()[0]
            turns.start(key, weights[key])
            starts.append(key)
        return starts

    def test_shares_follow_the_weights(self) -> None:
        starts = self.starts({'leads': 4, 'a': 4, 'b': 2})
        count = collections.Counter(starts)
        self.assertEqual(
            {key: round(n / 100) for key, n in count.items()},
            {'leads': 40, 'a': 40, 'b': 20},
        )
        places = [n for n, key in enumerate(starts) if key == 'b']
        gaps = [b - a for a, b in itertools.pairwise(places)]
        self.assertLessEqual(max(gaps), 5)

    def test_high_and_low(self) -> None:
        count = collections.Counter(self.starts({'high': 4, 'low': 1}))
        self.assertEqual(round(count['high'] / 100), 80)

    def test_new_initiatives_do_not_pass_one_that_waits(self) -> None:
        """A new initiative with one ticket arrives before each claim."""
        for weight in (1, 2, 4):
            turns, gap = shares.Turns(), 0
            ready = {'old': 1.0}
            turns.ready(ready)
            limit = 0.0
            for n in range(2000):
                ready[f'new{n}'] = weight
                turns.ready(ready)
                limit = max(
                    limit, sum(w + 1 for k, w in ready.items() if k != 'old')
                )
                key = turns.order()[0]
                turns.start(key, ready[key])
                gap += 1
                if key == 'old':
                    gap, limit = 0, 0.0
                else:
                    del ready[key]
                self.assertLessEqual(gap, limit + 1)

    def test_random_arrivals_keep_waits_short(self) -> None:
        for seed in range(100):
            rand = random.Random(seed)
            turns = shares.Turns()
            weights = {f'i{n}': rand.choice([1, 2, 4]) for n in range(6)}
            ready = {'always': rand.choice([1, 2, 4])}
            gap = worst = 0
            for _ in range(1000):
                for key, weight in weights.items():
                    if rand.random() < 0.5:
                        ready.setdefault(key, weight)
                turns.ready(ready)
                key = turns.order()[0]
                turns.start(key, ready[key])
                gap = 0 if key == 'always' else gap + 1
                worst = max(worst, gap)
                if key != 'always' and rand.random() < 0.6:
                    del ready[key]
            self.assertLessEqual(worst, 30, seed)

    def test_no_credit_for_idle_time(self) -> None:
        turns = shares.Turns()
        turns.ready({'a': 1, 'back': 1})
        for _ in range(1000):
            turns.ready({'a': 1})
            turns.start('a', 1)
        starts = []
        for _ in range(10):
            turns.ready({'a': 1, 'back': 1})
            key = turns.order()[0]
            turns.start(key, 1)
            starts.append(key)
        self.assertEqual(collections.Counter(starts), {'a': 5, 'back': 5})

    def test_counters_reset_when_nothing_waits(self) -> None:
        turns = shares.Turns()
        turns.ready({'a': 1})
        turns.start('a', 1)
        turns.ready({})
        self.assertEqual(turns.counter('a'), 0)

    def test_a_worker_of_another_kind(self) -> None:
        """Only one in ten workers can serve ``g`` and ``h``."""
        turns = shares.Turns()
        most, few = {'a': 1, 'b': 1}, {'g': 4, 'h': 1, 'a': 1}
        count: collections.Counter[str] = collections.Counter()
        for n in range(10000):
            serves = few if n % 10 == 0 else most
            turns.ready(few | most, {'a', 'b', 'g', 'h'} - set(serves))
            key = turns.order()
            took = next(k for k in key if k in serves)
            turns.start(took, serves[took])
            count[took] += n % 10 == 0
        self.assertGreater(count['g'], 2.5 * count['h'])
        self.assertGreater(count['h'], 50)
        # It saved no turns while it waited for another worker.
        starts = []
        for _ in range(20):
            turns.ready({'a': 1, 'b': 1, 'g': 4})
            starts.append(turns.order()[0])
            turns.start(starts[-1], 4 if starts[-1] == 'g' else 1)
        self.assertGreaterEqual(len(set(starts[:8])), 2)

    def test_actual_share(self) -> None:
        turns = shares.Turns()
        self.assertIsNone(turns.actual('a'))
        turns.ready({'a': 1, 'b': 1})
        turns.start('a', 1)
        turns.start('b', 1)
        self.assertEqual(turns.actual('a'), 0.5)
        turns.undo('b', 1)
        self.assertEqual(turns.actual('a'), 1)

    def test_undo(self) -> None:
        turns = shares.Turns()
        turns.ready({'a': 4})
        turns.start('a', 4)
        turns.undo('a', 4)
        self.assertEqual(turns.counter('a'), 0)
        turns.undo('gone', 4)
