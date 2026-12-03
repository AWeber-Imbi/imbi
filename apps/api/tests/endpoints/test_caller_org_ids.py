"""``caller_org_ids`` for a scheduler request."""

import unittest
from unittest import mock

from imbi.api.endpoints import _helpers
from imbi.common import models
from imbi.common.auth import permissions


class CallerOrgIdsTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_scheduler_request_keeps_only_shared_orgs(self) -> None:
        # The scheduler is in a, b, and c; the accountable user in a only.
        db = mock.AsyncMock()
        db.execute.side_effect = [
            [
                {'slug': '"a"', 'id': '"ia"'},
                {'slug': '"b"', 'id': '"ib"'},
                {'slug': '"c"', 'id': '"ic"'},
            ],
            [{'slug': '"a"', 'id': '"ia"'}],
        ]
        auth = permissions.AuthContext(
            service_account=models.ServiceAccount(
                slug='imbi-scheduler', display_name='Scheduler'
            ),
            auth_method='client_credentials',
            on_behalf_of=('User', 'email', 'dev@example.com'),
        )
        self.assertEqual(['ia'], await _helpers.caller_org_ids(db, auth))
        self.assertEqual(
            {'value': 'dev@example.com'},
            db.execute.await_args_list[1].args[1],
        )
