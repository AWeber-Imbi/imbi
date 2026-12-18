"""Tests for the rules of memory files (ADR 0036)."""

import datetime
import unittest

from imbi.api.memory import files

HEAD = '---\ntype: Playbook\ndescription: How to release.\n---\n'
NOW = datetime.datetime(2026, 12, 17, 12, tzinfo=datetime.UTC)


class PathTests(unittest.TestCase):
    def test_valid(self) -> None:
        for path in (
            'people/a.b+c@example.com/preferences.md',
            'projects/billing-api/how-to-test.md',
            'org/glossary.md',
            'people/a@example.md/preferences.md',
            'agents/notifier/held/a@example.com.md',
        ):
            with self.subTest(path=path):
                self.assertEqual(files.check_path(path), path)
        self.assertEqual(files.check_path('/org/a.md'), 'org/a.md')

    def test_invalid(self) -> None:
        for path in (
            '',
            'org',
            'org/',
            'org/a.txt',
            'projects/a.md',
            'tickets/T-1/a.md',
            'org/../people/a/b.md',
            'org/.hidden.md',
            'org//a.md',
            'org/a b.md',
            'org/index.md',
            'projects/a/log.md',
            'projects/a/b.md/c.md',
            'org/b.md/c.md',
            'org/' + 'a' * 600 + '.md',
        ):
            with self.subTest(path=path), self.assertRaises(files.Invalid):
                files.check_path(path)

    def test_folder(self) -> None:
        for given, folder in (
            ('', ''),
            ('/', ''),
            ('org', 'org/'),
            ('projects/a', 'projects/a/'),
            ('projects/a/index.md', 'projects/a/'),
            ('index.md', ''),
            ('org/a.md', 'org/a.md'),
        ):
            with self.subTest(given=given):
                self.assertEqual(files.check_folder(given), folder)


class ParseTests(unittest.TestCase):
    def test_keeps_unknown_keys_and_text(self) -> None:
        text = (
            '---\ntype: Reference\ndescription: A host.\nx-team: core\n'
            'tags: one\nstale_after: 2026-12-01\n---\n\nText\n'
        )
        content, meta = files.parse(text)
        self.assertEqual(content, text)
        self.assertEqual(meta.tags, ['one'])
        self.assertEqual(
            meta.stale_after,
            datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC),
        )

    def test_keeps_date_keys(self) -> None:
        text = (
            '---\ntype: A\ndescription: B\nx-history:\n'
            '  2026-12-17: reviewed\n---\n'
        )
        self.assertEqual(files.parse(text)[0], text)

    def test_drops_the_keys_of_imbi(self) -> None:
        content, _ = files.parse(
            '---\ntype: A\nverified:\n- by: human:me\n  at: 2026-01-01\n'
            'generated: {by: "human:me"}\ndescription: B\n'
            'x-imbi-trust: person\n---\nText'
        )
        self.assertEqual(content, '---\ntype: A\ndescription: B\n---\nText\n')

    def test_refuses(self) -> None:
        for text in (
            'No frontmatter',
            '---\ntype: A\ndescription: B\n',
            '---\ntype: A\n---\n',
            '---\ntype: ""\ndescription: B\n---\n',
            '---\n- a\n---\n',
            '---\ntype: [\n---\n',
            '---\n{type: A, description: B, "verified": x}\n---\n',
            '---\ntype: A\ndescription: B\nstale_after: soon\n---\n',
            HEAD + 'password: hunter2\n',
            '---\ntype: A\ndescription: "\\x67hp_' + 'A' * 36 + '"\n---\n',
            '---\ntype: A\ndescription: B\nx-key: "\\x41KIA'
            + 'A' * 16
            + '"\n---\n',
            HEAD + '\x00',
            HEAD + 'x' * 300_000,
            '---\ntype: A\ndescription: B\nstale_after: 2027-02-30\n---\n',
            '---\ntype: A\ndescription: "a\\0b"\n---\n',
            '---\ntype: ' + '[' * 3000 + '\n---\n',
            '---\ntype: A\ndescription: B\nx-note: "\\x67hp_'
            + 'A' * 36
            + '"\nx-note: ordinary\n---\n',
            '---\ntype: A\ndescription: B\nx: {<<: {k: 1}, k: 2}\n---\n',
            '---\ntype: A\ndescription: B\nx:\n  2026-12-17: "\\x67hp_'
            + 'A' * 36
            + '"\n---\n',
            '---\ntype: A\ndescription: B\n"\\x70assword": hunter2\n---\n',
        ):
            with self.subTest(text=text), self.assertRaises(files.Invalid):
                files.parse(text)

    def test_refuses_aliases(self) -> None:
        bomb = '\n'.join(
            [
                '---',
                'type: A',
                'description: B',
                'a: &a [x, x, x, x, x, x, x, x, x, x]',
                *(
                    f'{c}: &{c} [{", ".join([f"*{p}"] * 10)}]'
                    for p, c in zip('abcdefgh', 'bcdefghi', strict=True)
                ),
                '---',
            ]
        )
        with self.assertRaisesRegex(files.Invalid, 'aliases'):
            files.parse(bomb)

    def test_export_can_be_parsed_again(self) -> None:
        text = files.export(HEAD + 'Text\n', 'agent', 'agent:triage', NOW)
        self.assertIn('x-imbi-trust: agent', text)
        self.assertEqual(files.parse(text)[0], HEAD + 'Text\n')


class TrustTests(unittest.TestCase):
    def test_only_changed_lines(self) -> None:
        self.assertEqual(
            files.trust_lines(
                ['a', 'b', 'c'],
                ['person', 'member', 'external'],
                ['a', 'x', 'c', 'd'],
                'agent',
            ),
            ['person', 'agent', 'external', 'agent'],
        )

    def test_an_agent_does_not_raise_external_text(self) -> None:
        for trust, result in (('agent', 'external'), ('person', 'person')):
            with self.subTest(trust=trust):
                self.assertEqual(
                    files.trust_lines(['a'], ['external'], ['b'], trust),
                    [result],
                )

    def test_an_agent_does_not_raise_text_that_it_moves(self) -> None:
        self.assertEqual(
            files.trust_lines(
                ['h', 'out', 'a', 'b'],
                ['agent', 'external', 'agent', 'agent'],
                ['h', 'a', 'b', 'out'],
                'agent',
            ),
            ['agent', 'agent', 'agent', 'external'],
        )

    def test_an_agent_does_not_raise_text_that_it_moves_and_changes(
        self,
    ) -> None:
        self.assertEqual(
            files.trust_lines(
                ['h', 'out', 'a', 'b'],
                ['agent', 'external', 'agent', 'agent'],
                ['h', 'a', 'b', 'OUT'],
                'agent',
            ),
            ['agent', 'agent', 'agent', 'external'],
        )


class UndoTests(unittest.TestCase):
    @staticmethod
    def lines(text: str, trust: str = 'agent') -> list[files.Line]:
        return [(line, trust) for line in text.split()]

    def test_keeps_later_edits(self) -> None:
        before = self.lines('1 2 3 4 5 6 7 8 9', 'person')
        after = self.lines('1 X 3 4 5 6 7 8 9')
        current = self.lines('1 X 3 4 5 6 7 8 9 10')
        self.assertEqual(
            files.undo(before, after, current),
            [current[0], before[1], *current[2:]],
        )

    def test_conflict(self) -> None:
        before, after = self.lines('1 2 3'), self.lines('1 X 3')
        with self.assertRaises(files.Conflict):
            files.undo(before, after, self.lines('1 Y 3'))

    def test_same_text_in_another_section(self) -> None:
        before = self.lines('A x 1 y B x 2 y')
        after = self.lines('A x 2 y B x 2 y')
        with self.assertRaises(files.Conflict):
            files.undo(before, after, self.lines('A x 3 y B x 2 y'))
        # A later edit of the other section only.
        self.assertEqual(
            files.undo(before, after, self.lines('A x 2 y B x 4 y')),
            self.lines('A x 1 y B x 4 y'),
        )

    def test_create_and_delete(self) -> None:
        text = self.lines('1 2')
        self.assertEqual(files.undo([], text, text), [])
        self.assertEqual(files.undo(text, [], []), text)
        with self.assertRaises(files.Conflict):
            files.undo([], text, self.lines('1 2 3'))
        with self.assertRaises(files.Conflict):
            files.undo(text, [], text)


class ViewTests(unittest.TestCase):
    def test_unexpired(self) -> None:
        text = (
            HEAD + 'Out (until 2026-12-15)\nAway (until 2026-12-17)\n'
            'From (until 2026-01-01) on\nStay\n'
        )
        self.assertEqual(
            files.unexpired(text, NOW),
            HEAD
            + 'Away (until 2026-12-17)\nFrom (until 2026-01-01) on\nStay\n',
        )

    def test_index(self) -> None:
        self.assertEqual(
            files.index(
                'projects/a/',
                [
                    (
                        'projects/a/how-to-test.md',
                        {
                            'description': 'Run it.',
                            'stale_after': '2026-12-01T00:00:00Z',
                        },
                        'external',
                    ),
                    (
                        'projects/a/b.md',
                        {'title': 'Bee', 'description': 'Buzz.'},
                        'agent',
                    ),
                ],
                NOW,
            ),
            '# projects/a\n\n'
            '* [How to test](how-to-test.md) - Run it. (stale: check it'
            ' before use; has text from outside Imbi)\n'
            '* [Bee](b.md) - Buzz.\n',
        )
