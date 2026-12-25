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
        wake = {'id': uuid.uuid4(), 'target': {'project_types': ['api']}}
        with mock.patch.object(
            initiative_targets, 'coverage', mock.AsyncMock(return_value=found)
        ):
            result = await pm_claims._coverage(mock.Mock(), 'org', wake)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(result, {'done': 1, 'total': 3, 'no_ticket': ['b']})
