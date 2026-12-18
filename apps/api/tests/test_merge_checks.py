"""Tests for the check that a gate before a merge puts on a pull request
(ADR 0039)."""

import asyncio
import datetime
import typing
from unittest import mock

from apps.api.tests.endpoints.test_initiative_stages import (
    ACTOR,
    ProcessTestCase,
    decision,
)
from apps.api.tests.test_initiative_facts import PR, fact
from imbi.api import (
    initiative_facts,
    merge_checks,
    stage_approvals,
    tickets,
)
from imbi.api.endpoints import project_deployments
from imbi.common import clickhouse
from imbi.common.plugins import errors

OLD, NEW = 'a' * 40, 'b' * 40


class MergeCheckTestCase(ProcessTestCase):
    """``review`` is before the merge. Pull request 1 is of the ticket,
    and no ticket links pull request 2."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        tickets.register_commit_reader(stage_approvals.approved_commits)
        self.addCleanup(tickets.register_commit_reader, None)
        self.act_as_user()
        response = await self.patch(
            'LEADS',
            stages=[
                decision('review', role='product-owner'),
                fact('merged', stage='merge'),
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.lead = await self.ticket('LEADS')
        await self.store.add_link(
            self.org,
            self.lead,
            tickets.Link(PR.format(1), kind='pull_request'),
            ACTOR,
        )
        self.open = {PR.format(1): NEW, PR.format(2): OLD}

        def row(link: str) -> dict[str, typing.Any]:
            return {
                'link': link,
                'project_id': self.project_id,
                'state': 'open',
                'merged': False,
                'sha': '',
                'head_sha': self.open[link],
                'head_ref': 'fix',
            }

        async def query(
            *_: object, **__: object
        ) -> list[dict[str, typing.Any]]:
            return [row(link) for link in self.open]

        async def pull_requests(
            urls: typing.Iterable[str], *_: object
        ) -> list[dict[str, typing.Any]]:
            links = {tickets.url_key(url) for url in urls}
            return [row(link) for link in self.open if link in links]

        self.handler = mock.AsyncMock()
        self.handler.requires_status.return_value = 'not_required'
        for target, name, fake in (
            (clickhouse, 'query', query),
            (initiative_facts, 'pull_requests', pull_requests),
            (
                project_deployments,
                'watcher_capability',
                mock.AsyncMock(return_value=(self.handler, mock.Mock(), {})),
            ),
        ):
            patcher = mock.patch.object(target, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def sent(self) -> dict[str, str]:
        """The states that one round sends, by the commit."""
        self.handler.set_commit_status.reset_mock()
        await merge_checks.reconcile(self.graph, self.store)
        return {
            call.args[2]: call.kwargs['state']
            for call in self.handler.set_commit_status.await_args_list
        }

    async def problems(self, key: str = 'LEADS') -> list[str | None]:
        self.act_as_user()
        response = await self.client.get(
            f'/organizations/{self.org}/initiatives/{key}/merge-checks'
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(
            all(c['project_id'] == self.project_id for c in response.json())
        )
        return [check['problem'] for check in response.json()]

    async def wait(self) -> None:
        """Make the last look at the repository old."""
        async with self.graph.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.merge_checks SET checked_at = %s'
                ' WHERE project_id = %s',
                (
                    datetime.datetime.now(datetime.UTC)
                    - 2 * merge_checks.RECHECK,
                    self.project_id,
                ),
            )

    async def test_the_approval_changes_the_check(self) -> None:
        self.assertEqual(await self.sent(), {NEW: 'pending', OLD: 'success'})
        self.assertEqual(await self.sent(), {})
        await self.decide(self.lead, 'review')
        self.assertEqual(await self.sent(), {NEW: 'success'})
        # A new commit needs a new approval.
        self.open[PR.format(1)] = 'c' * 40
        self.assertEqual(await self.sent(), {'c' * 40: 'pending'})

    async def test_a_push_during_the_round_waits(self) -> None:
        await self.decide(self.lead, 'review')
        self.assertEqual((await self.sent()).get(NEW), 'success')
        # The gates see the approved commit, and the push comes after.
        approved = await initiative_facts.pull_requests([PR.format(1)])
        self.open[PR.format(1)] = 'c' * 40

        async def before(*_: object) -> list[dict[str, typing.Any]]:
            return approved

        with mock.patch.object(initiative_facts, 'pull_requests', before):
            self.assertEqual(await self.sent(), {'c' * 40: 'pending'})

    async def test_one_waiting_pull_request_holds_the_commit(self) -> None:
        # Pull request 2 has the head of pull request 1, and no ticket.
        self.open[PR.format(2)] = NEW
        self.assertEqual(await self.sent(), {NEW: 'pending'})
        for call in self.handler.set_commit_status.await_args_list:
            self.assertTrue(call.kwargs['description'].startswith(self.lead))

    async def test_a_fork_with_the_commit_is_not_held(self) -> None:
        self.open['https://github.com/fork/web/pull/2'] = NEW
        await self.sent()
        self.assertEqual(
            sorted(
                call.kwargs['state']
                for call in self.handler.set_commit_status.await_args_list
                if call.args[2] == NEW
            ),
            ['pending', 'success'],
        )

    async def test_each_open_pull_request_keeps_a_check(self) -> None:
        self.handler.requires_status.return_value = 'required'
        await self.sent()
        # GitHub waits for the check after the last gate is gone too.
        response = await self.patch('LEADS', stages=[])
        self.assertEqual(response.status_code, 200, response.text)
        self.open[PR.format(3)] = 'd' * 40
        self.assertEqual(
            await self.sent(), {NEW: 'success', 'd' * 40: 'success'}
        )
        self.assertEqual(await self.problems(), [])

    async def test_imbi_forgets_a_repository_that_does_not_wait(self) -> None:
        await self.sent()
        response = await self.patch('LEADS', stages=[])
        self.assertEqual(response.status_code, 200, response.text)
        self.open[PR.format(3)] = 'd' * 40
        # GitHub gets success, and Imbi asks once more before it forgets.
        self.assertEqual(
            await self.sent(), {NEW: 'success', 'd' * 40: 'success'}
        )
        self.handler.requires_status.assert_awaited()
        self.handler.requires_status.reset_mock()
        self.assertEqual(await self.sent(), {})
        self.handler.requires_status.assert_not_awaited()

    async def test_a_required_check_is_not_forgotten(self) -> None:
        await self.sent()
        self.handler.requires_status.return_value = 'required'
        response = await self.patch('LEADS', stages=[])
        self.assertEqual(response.status_code, 200, response.text)
        await self.sent()
        self.open[PR.format(3)] = 'd' * 40
        self.assertEqual(await self.sent(), {'d' * 40: 'success'})

    async def test_a_required_check_is_sent_again(self) -> None:
        self.handler.requires_status.return_value = 'required'
        self.assertEqual(len(await self.sent()), 2)
        self.assertEqual(await self.sent(), {})
        async with self.graph.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.merge_checks SET checked_at = %s',
                (
                    datetime.datetime.now(datetime.UTC)
                    - 2 * merge_checks.RECHECK_DONE,
                ),
            )
        # GitHub can have lost a check, for example after an App change.
        self.assertEqual(len(await self.sent()), 2)

    def test_an_organization_that_failed_still_holds(self) -> None:
        link = 'https://github.com/acme/web/pull/1'
        sent = {link: [NEW, 'pending', 'LEADS-1 waits', None]}
        holds = merge_checks._holds(
            [], ['org-a'], {'org-a': {'p1': {'sent': sent}}}
        )
        self.assertEqual(
            holds[('https://github.com/acme/web', NEW)][0], 'org-a'
        )

    async def test_a_pull_request_that_did_not_sync_waits(self) -> None:
        await self.decide(self.lead, 'review')
        self.assertEqual(await self.sent(), {NEW: 'success', OLD: 'success'})
        # Pull request 3 is linked and open, but its row came after the
        # read of the linked pull requests.
        await self.store.add_link(
            self.org,
            self.lead,
            tickets.Link(PR.format(3), kind='pull_request'),
            ACTOR,
        )
        real = initiative_facts.pull_requests

        async def before(*args: typing.Any) -> list[dict[str, typing.Any]]:
            return [r for r in await real(*args) if r['link'] != PR.format(3)]

        self.open[PR.format(3)] = 'd' * 40
        with mock.patch.object(initiative_facts, 'pull_requests', before):
            self.assertEqual(await self.sent(), {'d' * 40: 'pending'})

    async def test_a_stopped_round_sends_again(self) -> None:
        await self.sent()
        await self.decide(self.lead, 'review')
        self.handler.set_commit_status.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.sent()
        self.handler.set_commit_status.side_effect = None
        self.assertEqual(await self.sent(), {NEW: 'success'})

    async def test_one_round_sends_a_limit(self) -> None:
        with mock.patch.object(merge_checks, 'MAX_WRITES', 1):
            self.assertEqual(len(await self.sent()), 1)
            self.assertEqual(len(await self.sent()), 1)
            self.assertEqual(await self.sent(), {})

    async def test_it_warns_when_the_repository_does_not_wait(self) -> None:
        self.assertEqual(await self.problems(), [])
        await self.sent()
        self.assertEqual(await self.problems(), ['not_required'])
        await self.made(key='OTHER', name='Other')
        self.assertEqual(await self.problems('OTHER'), [])
        self.handler.requires_status.return_value = 'any_source'
        await self.sent()
        self.assertEqual(await self.problems(), ['not_required'])
        await self.wait()
        await self.sent()
        self.assertEqual(await self.problems(), ['any_source'])
        self.handler.requires_status.return_value = 'required'
        await self.wait()
        await self.sent()
        self.assertEqual(await self.problems(), [None])
        # Imbi asks again only after a long time.
        self.handler.requires_status.reset_mock()
        await self.wait()
        await self.sent()
        self.handler.requires_status.assert_not_awaited()

    async def test_a_missing_permission_waits(self) -> None:
        self.handler.set_commit_status.side_effect = (
            errors.PluginPermissionMissing('Commit statuses: write')
        )
        self.assertEqual(len(await self.sent()), 1)
        self.assertEqual(await self.problems(), ['no_permission'])
        self.assertEqual(await self.sent(), {})
        self.handler.set_commit_status.side_effect = None
        await self.wait()
        self.assertEqual(len(await self.sent()), 2)

    async def test_one_failed_write_does_not_stop_the_rest(self) -> None:
        self.handler.set_commit_status.side_effect = [RuntimeError(), None]
        with self.assertLogs(merge_checks.LOGGER, 'ERROR'):
            self.assertEqual(len(await self.sent()), 2)
        self.handler.set_commit_status.side_effect = None
        self.assertEqual(len(await self.sent()), 1)

    async def test_an_error_tries_again(self) -> None:
        self.handler.set_commit_status.side_effect = [None, RuntimeError()]
        with self.assertLogs(merge_checks.LOGGER, 'ERROR'):
            self.assertEqual(len(await self.sent()), 2)
        self.handler.set_commit_status.side_effect = None
        self.assertEqual(len(await self.sent()), 1)
