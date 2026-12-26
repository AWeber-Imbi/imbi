"""Unit tests for the targets of initiatives (PRD K1 to K3). The DB
tests are in ``endpoints/test_swarms.py``."""

import unittest
import uuid
from unittest import mock

import pydantic

from imbi.api import initiative_targets, pm_claims
from imbi.api.endpoints.initiatives import InitiativeTarget


class TargetModelTests(unittest.TestCase):
    def test_exactly_one_kind(self) -> None:
        for body in ({}, {'project_types': ['api'], 'project_ids': ['a']}):
            with self.assertRaises(pydantic.ValidationError):
                InitiativeTarget.model_validate(body)
        self.assertEqual(
            InitiativeTarget(project_ids=['a', 'a', 'b']).project_ids,
            ['a', 'b'],
        )

    def test_no_empty_list(self) -> None:
        with self.assertRaises(pydantic.ValidationError):
            InitiativeTarget(project_ids=[])


class StateTests(unittest.TestCase):
    def test_state(self) -> None:
        state = initiative_targets._state  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(state(True, True), 'open')
        self.assertEqual(state(False, True), 'done')
        self.assertEqual(state(False, False), 'closed')


class PMCoverageTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_target(self) -> None:
        wake = {'id': uuid.uuid4(), 'target': None}
        self.assertIsNone(
            await pm_claims._coverage(mock.Mock(), 'org', wake)  # pyright: ignore[reportPrivateUsage]
        )

    async def test_projects_with_no_ticket(self) -> None:
        found = {
            'done': 1,
            'total': 3,
            'projects': [
                {'slug': 'a', 'state': 'done'},
                {'slug': 'b', 'state': 'none'},
                {'slug': 'c', 'state': 'open'},
            ],
        }
        for project in found['projects']:
            project.update(name=project['slug'].upper(), type='api')
        wake = {
            'id': uuid.uuid4(),
            'kind': 'stream',
            'cadence': None,
            'target': {'project_types': ['api']},
        }
        with mock.patch.object(
            initiative_targets, 'coverage', mock.AsyncMock(return_value=found)
        ):
            result = await pm_claims._coverage(mock.Mock(), 'org', wake)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(
            result,
            {
                'done': 1,
                'total': 3,
                'no_ticket': [{'slug': 'b', 'name': 'B', 'type': 'api'}],
            },
        )


class ProjectOrderTests(unittest.IsolatedAsyncioTestCase):
    async def test_order_of_the_target_then_name(self) -> None:
        def row(id_: str, name: str, kind: str) -> dict[str, str]:
            values = {'id': id_, 'slug': id_, 'name': name, 'type': kind}
            return {k: f'"{v}"' for k, v in values.items()}

        db = mock.AsyncMock()
        db.execute.return_value = [
            row('a', ' zeta', 'daemons'),
            row('b', 'Beta', 'apis'),
            row('c', '  alpha', 'daemons'),
            # Two types: it counts as the first of the target.
            row('a', ' zeta', 'apis'),
        ]
        found = await initiative_targets.projects(
            db, 'org', {'project_types': ['apis', 'daemons']}
        )
        self.assertEqual(
            [(p['id'], p['type']) for p in found],
            [('b', 'apis'), ('a', 'apis'), ('c', 'daemons')],
        )
