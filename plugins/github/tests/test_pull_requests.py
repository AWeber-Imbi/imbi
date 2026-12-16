"""Tests for the GitHub pull-request history sync capability."""

import datetime
import typing
import unittest
import zoneinfo
from unittest import mock

import httpx
import respx
from clickhouse_connect.driver import binding
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from imbi.common.plugins.base import PluginContext
from imbi.plugins.github import _app_auth, pull_requests
from imbi.plugins.github.plugin import GitHubPlugin, GitHubWebhookActions

_CREDS = {'access_token': 'gho_test'}
_REPO = 'https://api.github.com/repos/octo/demo'


def _gen_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


# Generated once for the module; signing only needs a valid RSA key.
_APP_KEY_PEM = _gen_pem()
# ``sync_all_history`` publishes through ``_publish_best_effort`` (defined in
# commits.py), so its ClickHouse call resolves in the commits namespace.
_INSERT_BACKFILL = 'imbi.plugins.github.commits.iggy.publish'
# The webhook action publishes directly through the pull_requests namespace.
_INSERT_WEBHOOK = 'imbi.plugins.github.pull_requests.iggy.publish'
# The stale-row prune ``sync_all_history`` runs after a complete walk:
# a select for the stale rows, then a delete of exactly those.
_SELECT_STALE = 'imbi.plugins.github.pull_requests.clickhouse.query'
_DELETE_STALE = 'imbi.plugins.github.pull_requests.clickhouse.command'


def _connection(
    flavor: str = 'github', host: str | None = None
) -> dict[str, typing.Any]:
    options: dict[str, typing.Any] = {'flavor': flavor}
    if host is not None:
        options['host'] = host
    return options


def _ctx(
    *,
    connection: dict[str, typing.Any] | None = None,
    project_links: dict[str, str] | None = None,
) -> PluginContext:
    return PluginContext(
        project_id='proj-1',
        project_slug='proj',
        org_slug='octo',
        integration_options=connection
        if connection is not None
        else _connection(),
        project_links=(
            project_links
            if project_links is not None
            else {'github-repository': 'https://github.com/octo/demo'}
        ),
    )


def _streams(insert: mock.AsyncMock) -> list[str]:
    """The stream of each publish, in order."""
    return [call.args[0] for call in insert.await_args_list]


def _published(insert: mock.AsyncMock, stream: str) -> list[typing.Any]:
    """Every record published to ``stream``."""
    return [
        record
        for call in insert.await_args_list
        if call.args[0] == stream
        for record in call.args[2]
    ]


def _event(body: dict[str, typing.Any]) -> dict[str, typing.Any]:
    return {
        'type': '',
        'integration': '',
        'attributed_to': '',
        'metadata': {'headers': {}},
        'payload': body,
    }


def _pr(**overrides: typing.Any) -> dict[str, typing.Any]:
    pr: dict[str, typing.Any] = {
        'id': 555,
        'number': 7,
        'title': 'Add feature',
        'html_url': 'https://github.com/octo/demo/pull/7',
        'state': 'open',
        'user': {'login': 'octocat'},
        'draft': False,
        'merged': False,
        'created_at': '2026-01-01T00:00:00Z',
        'updated_at': '2026-01-02T00:00:00Z',
        'merged_at': None,
    }
    pr.update(overrides)
    return pr


class ManifestTestCase(unittest.TestCase):
    def test_pr_sync_capability(self) -> None:
        cap = GitHubPlugin.manifest.get_capability('pr-sync')
        assert cap is not None
        self.assertIs(cap.handler, pull_requests.GitHubPullRequestSync)

    def test_action_catalogued(self) -> None:
        names = [d.name for d in GitHubWebhookActions.actions()]
        self.assertIn('sync_pull_requests', names)
        self.assertIn('sync_pull_request_reviews', names)


class PrRecordTestCase(unittest.TestCase):
    def test_merged_from_flag(self) -> None:
        record = pull_requests._pr_record(
            _pr(state='closed', merged=True, merged_at='2026-01-03T00:00:00Z'),
            project_id='p1',
            organization_id='o1',
        )
        assert record is not None
        self.assertTrue(record.merged)

    def test_merged_inferred_from_merged_at_on_list_payload(self) -> None:
        # ``GET /pulls`` (the backfill source) has no ``merged`` key.
        pr = _pr(state='closed', merged_at='2026-01-03T00:00:00Z')
        del pr['merged']
        record = pull_requests._pr_record(
            pr, project_id='p1', organization_id='o1'
        )
        assert record is not None
        self.assertTrue(record.merged)

    def test_requested_reviewers_and_teams(self) -> None:
        record = pull_requests._review_requests_record(
            _pr(
                requested_reviewers=[{'login': 'alice'}, {'login': 'bob'}],
                requested_teams=[{'slug': 'platform'}],
            ),
            project_id='p1',
            organization_id='o1',
        )
        assert record is not None
        self.assertEqual(record.pr_id, '555')
        self.assertEqual(record.requested_reviewers, ['alice', 'bob'])
        self.assertEqual(record.requested_teams, ['platform'])

    def test_review_requests_versioned_by_updated_at(self) -> None:
        # A backfill snapshot must not outrank a newer webhook row, so
        # the version is GitHub's time, not the time Imbi wrote it.
        record = pull_requests._review_requests_record(
            _pr(updated_at='2026-01-05T06:07:08Z'),
            project_id='p1',
            organization_id='o1',
        )
        assert record is not None
        self.assertEqual(
            record.recorded_at,
            datetime.datetime(2026, 1, 5, 6, 7, 8, tzinfo=datetime.UTC),
        )

    def test_missing_review_requests_are_empty(self) -> None:
        record = pull_requests._review_requests_record(
            _pr(), project_id='p1', organization_id='o1'
        )
        assert record is not None
        self.assertEqual(record.requested_reviewers, [])
        self.assertEqual(record.requested_teams, [])

    def test_head_branch_and_merger(self) -> None:
        record = pull_requests._pr_record(
            _pr(
                state='closed',
                merged=True,
                merged_at='2026-01-03T00:00:00Z',
                head={'ref': 'feature/t-12-fix', 'sha': 'abc'},
                merged_by={'login': 'hubot'},
                merge_commit_sha='def',
            ),
            project_id='p1',
            organization_id='o1',
        )
        assert record is not None
        self.assertEqual(record.head_ref, 'feature/t-12-fix')
        self.assertEqual(record.merged_by, 'hubot')
        self.assertEqual(record.merge_commit_sha, 'def')

    def test_test_merge_commit_of_an_open_pr_is_not_kept(self) -> None:
        record = pull_requests._pr_record(
            _pr(merge_commit_sha='def'), project_id='p1', organization_id='o1'
        )
        assert record is not None
        self.assertEqual(record.merge_commit_sha, '')

    def test_missing_head_branch_and_merger_are_empty(self) -> None:
        record = pull_requests._pr_record(
            _pr(), project_id='p1', organization_id='o1'
        )
        assert record is not None
        self.assertEqual((record.head_ref, record.merged_by), ('', ''))

    def test_closed_without_merge_is_not_merged(self) -> None:
        pr = _pr(state='closed')
        del pr['merged']
        record = pull_requests._pr_record(
            pr, project_id='p1', organization_id='o1'
        )
        assert record is not None
        self.assertFalse(record.merged)


class SyncPullRequestsActionTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_opened_records_one_row(self) -> None:
        with mock.patch(_INSERT_WEBHOOK, new=mock.AsyncMock()) as insert:
            await pull_requests.sync_pull_requests(
                ctx=_ctx(),
                credentials=_CREDS,
                external_identifier='',
                action_config=pull_requests.SyncPRsConfig(),
                event=_event({'action': 'opened', 'pull_request': _pr()}),
            )
        self.assertEqual(
            _streams(insert),
            ['pull_requests', 'pull_request_review_requests'],
        )
        records = _published(insert, 'pull_requests')
        self.assertEqual(records[0].pr_number, 7)
        self.assertEqual(records[0].author, 'octocat')

    async def test_review_requested_records_reviewers(self) -> None:
        with mock.patch(_INSERT_WEBHOOK, new=mock.AsyncMock()) as insert:
            await pull_requests.sync_pull_requests(
                ctx=_ctx(),
                credentials=_CREDS,
                external_identifier='',
                action_config=pull_requests.SyncPRsConfig(),
                event=_event(
                    {
                        'action': 'review_requested',
                        'pull_request': _pr(
                            requested_reviewers=[{'login': 'alice'}]
                        ),
                    }
                ),
            )
        requests = _published(insert, 'pull_request_review_requests')
        self.assertEqual(requests[0].requested_reviewers, ['alice'])

    async def _sync_action(
        self, action: str, pr: dict[str, typing.Any]
    ) -> mock.AsyncMock:
        with mock.patch(_INSERT_WEBHOOK, new=mock.AsyncMock()) as insert:
            await pull_requests.sync_pull_requests(
                ctx=_ctx(),
                credentials=_CREDS,
                external_identifier='',
                action_config=pull_requests.SyncPRsConfig(),
                event=_event({'action': action, 'pull_request': pr}),
            )
        return insert

    async def test_ready_for_review_records_not_draft(self) -> None:
        insert = await self._sync_action('ready_for_review', _pr(draft=False))
        records = _published(insert, 'pull_requests')
        self.assertEqual(len(records), 1)
        self.assertFalse(records[0].draft)

    async def test_converted_to_draft_records_draft(self) -> None:
        insert = await self._sync_action('converted_to_draft', _pr(draft=True))
        records = _published(insert, 'pull_requests')
        self.assertEqual(len(records), 1)
        self.assertTrue(records[0].draft)

    async def test_edited_records_new_title(self) -> None:
        insert = await self._sync_action(
            'edited', _pr(title='PSE-123 Add feature')
        )
        records = _published(insert, 'pull_requests')
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].title, 'PSE-123 Add feature')

    async def test_ignored_action_no_insert(self) -> None:
        with mock.patch(_INSERT_WEBHOOK, new=mock.AsyncMock()) as insert:
            await pull_requests.sync_pull_requests(
                ctx=_ctx(),
                credentials=_CREDS,
                external_identifier='',
                action_config=pull_requests.SyncPRsConfig(),
                event=_event({'action': 'labeled', 'pull_request': _pr()}),
            )
        insert.assert_not_awaited()

    async def test_malformed_pr_no_insert(self) -> None:
        with mock.patch(_INSERT_WEBHOOK, new=mock.AsyncMock()) as insert:
            await pull_requests.sync_pull_requests(
                ctx=_ctx(),
                credentials=_CREDS,
                external_identifier='',
                action_config=pull_requests.SyncPRsConfig(),
                event=_event(
                    {'action': 'opened', 'pull_request': {'number': 7}}
                ),
            )
        insert.assert_not_awaited()


def _review(**overrides: typing.Any) -> dict[str, typing.Any]:
    review: dict[str, typing.Any] = {
        'id': 901,
        'user': {'login': 'alice'},
        'state': 'APPROVED',
        'submitted_at': '2026-01-02T03:00:00Z',
    }
    review.update(overrides)
    return review


class SyncPullRequestReviewsActionTestCase(unittest.IsolatedAsyncioTestCase):
    async def _sync(self, body: dict[str, typing.Any]) -> mock.AsyncMock:
        with mock.patch(_INSERT_WEBHOOK, new=mock.AsyncMock()) as insert:
            await pull_requests.sync_pull_request_reviews(
                ctx=_ctx(),
                credentials=_CREDS,
                external_identifier='',
                action_config=pull_requests.SyncPRReviewsConfig(),
                event=_event(body),
            )
        return insert

    async def test_submitted_records_review_and_requests(self) -> None:
        # Bob's submission removed him from the request list; carol is
        # still waiting.
        insert = await self._sync(
            {
                'action': 'submitted',
                'review': _review(user={'login': 'bob'}),
                'pull_request': _pr(requested_reviewers=[{'login': 'carol'}]),
            }
        )
        self.assertEqual(
            _streams(insert),
            ['pull_request_reviews', 'pull_request_review_requests'],
        )
        review = _published(insert, 'pull_request_reviews')[0]
        self.assertEqual(review.pr_id, '555')
        self.assertEqual(review.review_id, '901')
        self.assertEqual(review.reviewer, 'bob')
        self.assertEqual(review.state, 'approved')
        requests = _published(insert, 'pull_request_review_requests')[0]
        self.assertEqual(requests.requested_reviewers, ['carol'])

    async def test_dismissed_records_dismissed_state(self) -> None:
        insert = await self._sync(
            {
                'action': 'dismissed',
                'review': _review(state='DISMISSED'),
                'pull_request': _pr(),
            }
        )
        review = _published(insert, 'pull_request_reviews')[0]
        self.assertEqual(review.state, 'dismissed')

    async def test_pending_review_not_recorded(self) -> None:
        insert = await self._sync(
            {
                'action': 'submitted',
                'review': _review(state='PENDING', submitted_at=None),
                'pull_request': _pr(),
            }
        )
        self.assertEqual(_published(insert, 'pull_request_reviews'), [])

    async def test_ignored_action_no_insert(self) -> None:
        insert = await self._sync(
            {
                'action': 'requested',
                'review': _review(),
                'pull_request': _pr(),
            }
        )
        insert.assert_not_awaited()


class OpenPrReviewsTestCase(unittest.IsolatedAsyncioTestCase):
    @respx.mock
    async def test_fetches_reviews_for_open_prs_only(self) -> None:
        open_route = respx.get(f'{_REPO}/pulls/1/reviews').mock(
            return_value=httpx.Response(
                200,
                json=[
                    _review(id=1),
                    _review(id=2, state='PENDING', submitted_at=None),
                ],
            )
        )
        closed_route = respx.get(f'{_REPO}/pulls/2/reviews')
        async with httpx.AsyncClient(base_url=_REPO) as client:
            records = await pull_requests._open_pr_reviews(
                client,
                [
                    _pr(id=11, number=1),
                    _pr(id=12, number=2, state='closed'),
                ],
                project_id='proj-1',
                organization_id='o1',
                max_wait=0,
            )
        self.assertTrue(open_route.called)
        self.assertFalse(closed_route.called)
        self.assertEqual(len(records), 1)
        record = typing.cast('typing.Any', records[0])
        self.assertEqual(record.pr_id, '11')
        self.assertEqual(record.organization_id, 'o1')

    @respx.mock
    async def test_one_failed_fetch_keeps_the_others(self) -> None:
        respx.get(f'{_REPO}/pulls/1/reviews').mock(
            return_value=httpx.Response(500)
        )
        respx.get(f'{_REPO}/pulls/2/reviews').mock(
            return_value=httpx.Response(200, json=[_review()])
        )
        async with httpx.AsyncClient(base_url=_REPO) as client:
            with self.assertLogs(pull_requests.LOGGER, level='ERROR'):
                records = await pull_requests._open_pr_reviews(
                    client,
                    [_pr(id=11, number=1), _pr(id=12, number=2)],
                    project_id='proj-1',
                    organization_id='o1',
                    max_wait=0,
                )
        self.assertEqual(
            [typing.cast('typing.Any', r).pr_id for r in records], ['12']
        )

    @respx.mock
    async def test_malformed_responses_are_skipped(self) -> None:
        respx.get(f'{_REPO}/pulls/1/reviews').mock(
            return_value=httpx.Response(200, json={'message': 'odd'})
        )
        respx.get(f'{_REPO}/pulls/2/reviews').mock(
            return_value=httpx.Response(200, text='not json')
        )
        respx.get(f'{_REPO}/pulls/3/reviews').mock(
            return_value=httpx.Response(200, json=['junk', _review()])
        )
        async with httpx.AsyncClient(base_url=_REPO) as client:
            with self.assertLogs(pull_requests.LOGGER, level='WARNING'):
                records = await pull_requests._open_pr_reviews(
                    client,
                    [
                        _pr(id=11, number=1),
                        _pr(id=12, number=2),
                        _pr(id=13, number=3),
                    ],
                    project_id='proj-1',
                    organization_id='o1',
                    max_wait=0,
                )
        self.assertEqual(
            [typing.cast('typing.Any', r).pr_id for r in records], ['13']
        )

    async def test_rate_limit_stops_without_raising(self) -> None:
        fetch = mock.AsyncMock(
            side_effect=pull_requests.PluginRateLimited(0.0)
        )
        with mock.patch.object(pull_requests, '_fetch_reviews', new=fetch):
            async with httpx.AsyncClient(base_url=_REPO) as client:
                with self.assertLogs(pull_requests.LOGGER, level='WARNING'):
                    records = await pull_requests._open_pr_reviews(
                        client,
                        [_pr(id=11, number=1), _pr(id=12, number=2)],
                        project_id='proj-1',
                        organization_id='o1',
                        max_wait=0,
                    )
        self.assertEqual(records, [])

    @respx.mock
    async def test_gone_pr_yields_nothing(self) -> None:
        respx.get(f'{_REPO}/pulls/1/reviews').mock(
            return_value=httpx.Response(404)
        )
        async with httpx.AsyncClient(base_url=_REPO) as client:
            records = await pull_requests._open_pr_reviews(
                client,
                [_pr(id=11, number=1)],
                project_id='proj-1',
                organization_id='o1',
                max_wait=0,
            )
        self.assertEqual(records, [])


_OPEN_PR_REVIEWS = 'imbi.plugins.github.pull_requests._open_pr_reviews'


class SyncAllHistoryTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # Review fetches are covered by OpenPrReviewsTestCase.
        reviews = mock.patch(
            _OPEN_PR_REVIEWS, new=mock.AsyncMock(return_value=[])
        )
        self.reviews: mock.AsyncMock = reviews.start()
        self.addCleanup(reviews.stop)
        # Every test patches the prune so none of them reaches ClickHouse.
        # The select finds nothing stale unless a test says otherwise.
        select = mock.patch(_SELECT_STALE, new=mock.AsyncMock(return_value=[]))
        self.select: mock.AsyncMock = select.start()
        self.addCleanup(select.stop)
        delete = mock.patch(_DELETE_STALE, new=mock.AsyncMock())
        self.delete: mock.AsyncMock = delete.start()
        self.addCleanup(delete.stop)

    def _select(self) -> tuple[str, dict[str, typing.Any]]:
        self.select.assert_awaited_once()
        call = self.select.await_args_list[0]
        sql, params = call.args
        self.assertIn('FROM pull_requests FINAL', sql)
        return sql, typing.cast('dict[str, typing.Any]', params)

    def _listed(self) -> list[str]:
        _sql, params = self._select()
        return [
            pr_id
            for name in sorted(params, key=lambda k: (len(k), k))
            if name.startswith('listed_')
            for pr_id in params[name]
        ]

    async def _sync(self, ctx: PluginContext | None = None) -> int:
        with mock.patch(_INSERT_BACKFILL, new=mock.AsyncMock()):
            return (
                await pull_requests.GitHubPullRequestSync().sync_all_history(
                    ctx=ctx or _ctx(), credentials=_CREDS
                )
            )

    @respx.mock
    async def test_records_full_history(self) -> None:
        respx.get(f'{_REPO}/pulls').mock(
            return_value=httpx.Response(
                200, json=[_pr(id=1, number=1), _pr(id=2, number=2)]
            )
        )
        before = datetime.datetime.now(datetime.UTC)
        with mock.patch(_INSERT_BACKFILL, new=mock.AsyncMock()) as insert:
            count = (
                await pull_requests.GitHubPullRequestSync().sync_all_history(
                    ctx=_ctx(), credentials=_CREDS
                )
            )
        self.assertEqual(count, 2)
        self.assertEqual(_streams(insert).count('pull_requests'), 1)
        sql, params = self._select()
        self.assertEqual(params['project_id'], 'proj-1')
        # Only open rows on the synced host are candidates: closed and
        # merged history, and a second Integration's host, are kept.
        self.assertIn("state = 'open'", sql)
        self.assertIn('startsWith(url, {url_prefix:String})', sql)
        self.assertEqual(params['url_prefix'], 'https://github.com/')
        self.assertEqual(self._listed(), ['1', '2'])
        # The cutoff sits a margin before the sync started.
        cutoff = params['cutoff_64']
        self.assertIsInstance(cutoff, datetime.datetime)
        self.assertLessEqual(
            cutoff,
            before
            - pull_requests._PRUNE_MARGIN  # pyright: ignore[reportPrivateUsage]
            + datetime.timedelta(seconds=1),
        )
        # Nothing stale, so no delete mutation at all.
        self.delete.assert_not_awaited()

    @respx.mock
    async def test_records_open_pr_reviews(self) -> None:
        respx.get(f'{_REPO}/pulls').mock(
            return_value=httpx.Response(200, json=[_pr(id=1, number=1)])
        )
        review = pull_requests._review_record(
            _review(), project_id='proj-1', organization_id='o1', pr_id='1'
        )
        self.reviews.return_value = [review]
        with mock.patch(_INSERT_BACKFILL, new=mock.AsyncMock()) as insert:
            await pull_requests.GitHubPullRequestSync().sync_all_history(
                ctx=_ctx(), credentials=_CREDS
            )
        # The PR rows go out before any review fetch.
        self.assertEqual(
            _streams(insert),
            [
                'pull_requests',
                'pull_request_review_requests',
                'pull_request_reviews',
            ],
        )

    @respx.mock
    async def test_stale_rows_are_logged_then_deleted(self) -> None:
        respx.get(f'{_REPO}/pulls').mock(
            return_value=httpx.Response(200, json=[_pr(id=1, number=1)])
        )
        self.select.return_value = [
            {'pr_id': '99', 'url': 'https://github.com/octo/other/pull/9'},
            {'pr_id': '98', 'url': 'https://github.com/octo/other/pull/8'},
        ]
        with self.assertLogs(pull_requests.LOGGER, level='WARNING') as cm:
            await self._sync()
        self.delete.assert_awaited_once()
        sql, params = self.delete.await_args_list[0].args
        self.assertIn('DELETE FROM pull_requests', sql)
        self.assertIn('pr_id IN {stale_0:Array(String)}', sql)
        self.assertIn("recorded_at < {cutoff:DateTime64(3, 'UTC')}", sql)
        # The delete repeats the select's host filter.
        self.assertIn('startsWith(url, {url_prefix:String})', sql)
        self.assertEqual(params['stale_0'], ['98', '99'])
        log = '\n'.join(cm.output)
        self.assertIn('removing 2 stale open PR row(s)', log)
        self.assertIn('https://github.com/octo/other/pull/9', log)

    @respx.mock
    async def test_malformed_pr_keeps_its_row(self) -> None:
        # A PR too malformed to record is still listed by GitHub, so its
        # existing row must not be pruned.
        respx.get(f'{_REPO}/pulls').mock(
            return_value=httpx.Response(
                200,
                json=[_pr(id=1, number=1), _pr(id=2, created_at=None)],
            )
        )
        with mock.patch(_INSERT_BACKFILL, new=mock.AsyncMock()) as insert:
            count = (
                await pull_requests.GitHubPullRequestSync().sync_all_history(
                    ctx=_ctx(), credentials=_CREDS
                )
            )
        self.assertEqual(count, 1)
        self.assertEqual(len(_published(insert, 'pull_requests')), 1)
        self.assertEqual(self._listed(), ['1', '2'])

    @respx.mock
    async def test_empty_repo_selects_every_open_row(self) -> None:
        respx.get(f'{_REPO}/pulls').mock(
            return_value=httpx.Response(200, json=[])
        )
        count = await self._sync()
        self.assertEqual(count, 0)
        sql, _params = self._select()
        self.assertNotIn('NOT IN', sql)
        self.assertEqual(self._listed(), [])

    @respx.mock
    async def test_integration_link_key_is_authoritative(self) -> None:
        # The Integration's own link key names the repo as well as
        # ``github-repository`` does.
        ctx = _ctx(project_links={'ghe': 'https://github.com/octo/demo'})
        ctx = ctx.model_copy(update={'integration_slug': 'ghe'})
        respx.get(f'{_REPO}/pulls').mock(
            return_value=httpx.Response(200, json=[_pr(id=1, number=1)])
        )
        await self._sync(ctx)
        self.assertEqual(self._listed(), ['1'])

    @respx.mock
    async def test_page_cap_skips_prune(self) -> None:
        link = f'<{_REPO}/pulls?page=2>; rel="next"'
        respx.get(f'{_REPO}/pulls').mock(
            return_value=httpx.Response(
                200, json=[_pr(id=1, number=1)], headers={'link': link}
            )
        )
        with (
            mock.patch.object(pull_requests, '_MAX_HISTORY_PAGES', 2),
            self.assertLogs(pull_requests.LOGGER, level='WARNING') as cm,
        ):
            await self._sync()
        self.select.assert_not_awaited()
        self.delete.assert_not_awaited()
        self.assertTrue(any('2-page cap' in x for x in cm.output))

    @respx.mock
    async def test_unfollowable_next_link_skips_prune(self) -> None:
        # A next link with no page param leaves later pages unread, so
        # the listing is incomplete and must not drive a delete.
        link = f'<{_REPO}/pulls?after=abc>; rel="next"'
        respx.get(f'{_REPO}/pulls').mock(
            return_value=httpx.Response(
                200, json=[_pr(id=1, number=1)], headers={'link': link}
            )
        )
        with self.assertLogs(pull_requests.LOGGER, level='WARNING') as cm:
            count = await self._sync()
        self.assertEqual(count, 1)
        self.select.assert_not_awaited()
        self.delete.assert_not_awaited()
        self.assertTrue(any('without a page param' in x for x in cm.output))

    @respx.mock
    async def test_type_slug_fallback_skips_prune(self) -> None:
        # A repo guessed from the project type and slug has no authority,
        # so it still backfills but never deletes stored rows.
        ctx = PluginContext(
            project_id='proj-1',
            project_slug='demo',
            org_slug='octo',
            integration_options=_connection(),
            project_links={},
            project_type_slugs=['octo'],
        )
        respx.get(f'{_REPO}/pulls').mock(
            return_value=httpx.Response(200, json=[_pr(id=1, number=1)])
        )
        count = await self._sync(ctx)
        self.assertEqual(count, 1)
        self.select.assert_not_awaited()
        self.delete.assert_not_awaited()

    @respx.mock
    async def test_other_same_host_link_skips_prune(self) -> None:
        # A link to some other repo on the same host resolves a target,
        # but it is not the project's repository link, so no delete.
        ctx = _ctx(project_links={'docs': 'https://github.com/octo/demo'})
        respx.get(f'{_REPO}/pulls').mock(
            return_value=httpx.Response(200, json=[])
        )
        await self._sync(ctx)
        self.select.assert_not_awaited()
        self.delete.assert_not_awaited()

    async def test_large_listing_splits_listed_ids(self) -> None:
        # Near the 10k page cap, one array would overrun ClickHouse's
        # per-field limit; every ID must still be excluded.
        pr_ids = [str(1_000_000_000 + n) for n in range(9_999)]
        started_at = datetime.datetime.now(datetime.UTC)
        await pull_requests._prune_stale_prs(  # pyright: ignore[reportPrivateUsage]
            'proj-1', 'github.com', started_at, pr_ids
        )
        sql, params = self._select()
        chunks = [v for k, v in params.items() if k.startswith('listed_')]
        self.assertEqual(len(chunks), 10)
        for index, chunk in enumerate(chunks):
            self.assertLessEqual(len(chunk), 1000)
            self.assertIn(
                f'pr_id NOT IN {{listed_{index}:Array(String)}}', sql
            )
        self.assertEqual(self._listed(), pr_ids)

    @respx.mock
    async def test_prune_failure_is_swallowed(self) -> None:
        self.select.side_effect = Exception('boom')
        respx.get(f'{_REPO}/pulls').mock(
            return_value=httpx.Response(200, json=[_pr(id=1, number=1)])
        )
        with self.assertLogs(pull_requests.LOGGER, level='ERROR') as cm:
            count = await self._sync()
        self.assertEqual(count, 1)
        self.delete.assert_not_awaited()
        self.assertTrue(any('proj-1' in x for x in cm.output))

    async def test_raises_without_host(self) -> None:
        with self.assertRaises(ValueError):
            await pull_requests.GitHubPullRequestSync().sync_all_history(
                ctx=_ctx(connection={}), credentials=_CREDS
            )

    @respx.mock
    async def test_repo_gone_404_skips(self) -> None:
        # IMBI-36: a renamed/removed repo returns 404 on the pulls list;
        # the backfill must skip cleanly (return 0, log a warning) so the
        # worker doesn't emit a Sentry error.
        pulls = respx.get(f'{_REPO}/pulls').mock(
            return_value=httpx.Response(404, json={'message': 'Not Found'})
        )
        handler = pull_requests.GitHubPullRequestSync()
        with mock.patch(_INSERT_BACKFILL, new=mock.AsyncMock()) as insert:
            with self.assertLogs(pull_requests.LOGGER, level='WARNING') as cm:
                count = await handler.sync_all_history(
                    ctx=_ctx(), credentials=_CREDS
                )
        self.assertEqual(count, 0)
        self.assertEqual(1, pulls.call_count)
        insert.assert_not_awaited()
        self.select.assert_not_awaited()
        self.delete.assert_not_awaited()
        self.assertTrue(any('nothing to sync' in x for x in cm.output))

    @respx.mock
    async def test_later_page_404_keeps_partial(self) -> None:
        # A 404 on a later page (not the first) stops pagination but keeps
        # the PRs already collected; the count and warning must reflect the
        # partial result rather than claiming "nothing to sync".
        link = f'<{_REPO}/pulls?page=2>; rel="next"'
        pulls = respx.get(f'{_REPO}/pulls').mock(
            side_effect=[
                httpx.Response(
                    200,
                    json=[_pr(id=1, number=1)],
                    headers={'link': link},
                ),
                httpx.Response(404, json={'message': 'Not Found'}),
            ]
        )
        handler = pull_requests.GitHubPullRequestSync()
        with mock.patch(_INSERT_BACKFILL, new=mock.AsyncMock()) as insert:
            with self.assertLogs(pull_requests.LOGGER, level='WARNING') as cm:
                count = await handler.sync_all_history(
                    ctx=_ctx(), credentials=_CREDS
                )
        self.assertEqual(count, 1)
        self.assertEqual(2, pulls.call_count)
        self.assertEqual(_streams(insert).count('pull_requests'), 1)
        self.select.assert_not_awaited()
        self.delete.assert_not_awaited()
        self.assertTrue(any('stopping after 1 PRs' in x for x in cm.output))

    @respx.mock
    async def test_pulls_non_404_propagates(self) -> None:
        # A non-404 failure on the pulls list is a real error and must
        # still propagate rather than be swallowed as "repo gone".
        respx.get(f'{_REPO}/pulls').mock(
            return_value=httpx.Response(500, json={'message': 'boom'})
        )
        with mock.patch(_INSERT_BACKFILL, new=mock.AsyncMock()):
            with self.assertRaises(httpx.HTTPStatusError):
                await pull_requests.GitHubPullRequestSync().sync_all_history(
                    ctx=_ctx(), credentials=_CREDS
                )

    @respx.mock
    async def test_app_not_installed_skips(self) -> None:
        # IMBI-37: the shared GitHub App discovery 404s when the App is
        # not installed for the repo; the backfill must skip cleanly.
        _app_auth.reset_cache()
        self.addCleanup(_app_auth.reset_cache)
        discovery = respx.get(f'{_REPO}/installation').mock(
            return_value=httpx.Response(404, json={'message': 'Not Found'})
        )
        creds = {'app_id': '971', 'private_key': _APP_KEY_PEM}
        handler = pull_requests.GitHubPullRequestSync()
        with mock.patch(_INSERT_BACKFILL, new=mock.AsyncMock()) as insert:
            with self.assertLogs(pull_requests.LOGGER, level='WARNING') as cm:
                count = await handler.sync_all_history(
                    ctx=_ctx(), credentials=creds
                )
        self.assertEqual(count, 0)
        self.assertEqual(1, discovery.call_count)
        insert.assert_not_awaited()
        self.select.assert_not_awaited()
        self.delete.assert_not_awaited()
        self.assertTrue(any('skipping backfill' in x for x in cm.output))


class PruneCutoffBindingTestCase(unittest.TestCase):
    """The cutoff reaches ClickHouse as UTC text on any server timezone."""

    def test_cutoff_is_bound_as_utc_on_a_non_utc_server(self) -> None:
        cutoff = datetime.datetime(
            2026, 1, 5, 12, 0, 0, 500_000, tzinfo=datetime.UTC
        )
        berlin = zoneinfo.ZoneInfo('Europe/Berlin')
        for sql in (
            pull_requests._SELECT_STALE_SQL,  # pyright: ignore[reportPrivateUsage]
            pull_requests._DELETE_STALE_SQL,  # pyright: ignore[reportPrivateUsage]
        ):
            _query, bound = binding.bind_query(
                sql,
                {
                    'project_id': 'proj-1',
                    'url_prefix': 'https://github.com/',
                    'cutoff_64': cutoff,
                },
                berlin,
            )
            self.assertEqual(
                bound['param_cutoff'], '2026-01-05 12:00:00.500000'
            )


class CheckAvailableTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_available_with_host_and_repo(self) -> None:
        available = (
            await pull_requests.GitHubPullRequestSync().check_available(
                ctx=_ctx(), credentials=_CREDS
            )
        )
        self.assertTrue(available)

    async def test_unavailable_without_host(self) -> None:
        available = (
            await pull_requests.GitHubPullRequestSync().check_available(
                ctx=_ctx(connection={}), credentials=_CREDS
            )
        )
        self.assertFalse(available)

    async def test_unavailable_without_repo(self) -> None:
        available = (
            await pull_requests.GitHubPullRequestSync().check_available(
                ctx=_ctx(project_links={}), credentials=_CREDS
            )
        )
        self.assertFalse(available)


if __name__ == '__main__':
    unittest.main()
