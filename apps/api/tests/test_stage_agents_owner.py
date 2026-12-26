"""The team that owns the projects of a ticket (``stage_agents.owner``)."""

import unittest
from unittest import mock

from imbi.api import stage_agents, teams


class OwnerTests(unittest.IsolatedAsyncioTestCase):
    async def test_each_project_has_the_same_owner(self) -> None:
        owners = {'a': ['t1'], 'b': ['t1'], 'c': ['t2'], 'd': []}

        async def owner_ids(_db: object, _org: str, ids: list[str]) -> object:
            return owners[ids[0]]

        with mock.patch.object(teams, 'owner_ids', owner_ids):
            for projects, expected in (
                (['a', 'b'], 't1'),
                (['a', 'c'], None),
                (['a', 'd'], None),
            ):
                self.assertEqual(
                    await stage_agents.owner(mock.Mock(), 'org', projects),
                    expected,
                )
