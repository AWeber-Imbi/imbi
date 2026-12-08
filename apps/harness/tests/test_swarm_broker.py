"""The broker of a swarm task: scope rules, dry run, write records, and
the push with its lease (ADR 0029). GitHub and Imbi are mocked; the push
tests use real git with a local remote."""

import asyncio
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import typing
import unittest
from unittest import mock

import httpx

from imbi.harness import swarm_broker
from imbi.swarm import broker as engine_broker
from imbi.swarm import errors as engine_errors

BRANCH = 'imbi-automations/fix-ci'
PROJECT = swarm_broker.Scope(
    organization='org',
    planner=False,
    dry_run=False,
    project_id='p1',
    repository='acme/app',
    branches=frozenset({BRANCH}),
)
#: A definition with ``create_pull_request = false``.
DEFAULT_PUSH = PROJECT._replace(
    branches=frozenset({BRANCH, 'main'}), default_branch='main'
)
PLANNER = swarm_broker.Scope(organization='org', planner=True, dry_run=False)


class GitHubScopeTestCase(unittest.TestCase):
    def test_reads_of_the_task_repository(self) -> None:
        for path in (
            '/repos/acme/app',
            '/repos/Acme/App/contents/a/b.txt',
            '/repos/acme/app/git/trees/abc',
            '/repos/acme/app/pulls',
            '/repos/acme/app/pulls/3/reviews',
            '/repos/acme/app/pulls/3/comments',
            '/repos/acme/app/commits/abc/check-runs',
            '/repos/acme/app/actions/runs',
            '/repos/acme/app/actions/runs/9/jobs',
            '/repos/acme/app/actions/jobs/9/logs',
            '/repos/acme/app/environments',
            '/repositories/123',
        ):
            self.assertEqual(
                swarm_broker.github_purpose('GET', path, PROJECT),
                'swarm_read',
                path,
            )

    def test_refused_routes(self) -> None:
        for method, path in (
            ('GET', '/repos/acme/other'),
            ('GET', '/repos/acme/app/issues'),
            ('GET', '/repos/acme/app/hooks'),
            ('GET', '/user'),
            ('GET', '/repos/acme/app/contents/../../other/x'),
            ('GET', '/repos/acme/app/contents/%2e%2e/x'),
            ('POST', '/repos/acme/app/issues'),
            ('POST', '/repos/acme/other/pulls'),
            ('PATCH', '/repos/acme/app'),
            ('PUT', '/repos/acme/app/environments/prod'),
            ('DELETE', '/repos/acme/app/git/refs/heads/main'),
            ('POST', '/repositories/123'),
        ):
            self.assertIsNone(
                swarm_broker.github_purpose(method, path, PROJECT), path
            )

    def test_writes(self) -> None:
        self.assertEqual(
            swarm_broker.github_purpose(
                'POST', '/repos/acme/app/pulls', PROJECT
            ),
            'swarm_write',
        )
        environments = PROJECT._replace(environments=True)
        for method in ('PUT', 'DELETE'):
            self.assertEqual(
                swarm_broker.github_purpose(
                    method, '/repos/acme/app/environments/prod', environments
                ),
                'swarm_admin',
            )
        attributes = PROJECT._replace(repository_attributes={'private': None})
        self.assertEqual(
            swarm_broker.github_purpose(
                'PATCH', '/repos/acme/app', attributes
            ),
            'swarm_admin',
        )

    def test_admin_writes_need_their_action(self) -> None:
        # sync_environments only: no PATCH.
        environments = PROJECT._replace(environments=True)
        self.assertIsNone(
            swarm_broker.github_purpose(
                'PATCH', '/repos/acme/app', environments
            )
        )
        # update_repository only: no environment write.
        attributes = PROJECT._replace(repository_attributes={'private': None})
        for method in ('PUT', 'DELETE'):
            self.assertIsNone(
                swarm_broker.github_purpose(
                    method, '/repos/acme/app/environments/prod', attributes
                )
            )

    def test_planner_reads_any_repository_and_writes_nothing(self) -> None:
        self.assertEqual(
            swarm_broker.github_purpose('GET', '/repos/x/y/pulls', PLANNER),
            'swarm_read',
        )
        for method, path in (
            ('POST', '/repos/x/y/pulls'),
            ('PATCH', '/repos/x/y'),
        ):
            self.assertIsNone(
                swarm_broker.github_purpose(
                    method,
                    path,
                    PLANNER._replace(
                        environments=True,
                        repository_attributes={'private': None},
                    ),
                )
            )


class ImbiScopeTestCase(unittest.TestCase):
    def test_project_run(self) -> None:
        allowed = (
            ('GET', '/api/organizations/org/projects/p1'),
            ('PATCH', '/api/organizations/org/projects/p1'),
            ('POST', '/api/organizations/org/projects/p1/facts'),
            ('GET', '/api/organizations/org/project-types/'),
            ('GET', '/api/organizations/org/projects/'),
        )
        refused = (
            ('GET', '/api/organizations/other/projects/p1'),
            ('GET', '/api/organizations/org/projects/p2'),
            ('PATCH', '/api/organizations/org/projects/p2'),
            ('POST', '/api/organizations/org/teams/'),
            ('GET', '/api/organizations/org/projects/p1/../p2'),
            ('GET', '/api/admin/users'),
        )
        for method, path in allowed:
            self.assertTrue(
                swarm_broker.imbi_allowed(method, path, PROJECT), path
            )
        for method, path in refused:
            self.assertFalse(
                swarm_broker.imbi_allowed(method, path, PROJECT), path
            )

    def test_planner_reads_only(self) -> None:
        self.assertTrue(
            swarm_broker.imbi_allowed(
                'GET', '/api/organizations/org/projects/p9', PLANNER
            )
        )
        self.assertFalse(
            swarm_broker.imbi_allowed(
                'PATCH', '/api/organizations/org/projects/p9', PLANNER
            )
        )


class Owner:
    """A fake task: it logs each record, so a test sees the order."""

    def __init__(self, log: list[str]) -> None:
        self.log = log
        self.tokens = {'swarm_read': 'r1', 'swarm_write': 'w1'}
        self.result: dict[str, typing.Any] | None = None
        self.heads: list[tuple[str, str | None, str]] = []
        self.events: list[dict[str, typing.Any]] = []
        self.candidates: list[str] = []
        self.token_repositories: list[str | None] = []
        self.on_write: typing.Callable[[], None] | None = None

    async def github_token(
        self,
        purpose: str,
        failed: str | None = None,
        repository: str | None = None,
    ) -> str:
        self.token_repositories.append(repository)
        if failed is not None:
            self.tokens[purpose] = failed + '-new'
        return self.tokens.get(purpose, purpose)

    def imbi_token(self) -> str:
        return 'iat'

    async def record_write(self, kind: str, target: str) -> None:
        if self.on_write is not None:
            self.on_write()
        self.log.append(f'record {kind} {target}')

    async def record_head(
        self, branch: str, head: str | None, by: str
    ) -> None:
        self.heads.append((branch, head, by))

    def spec(self) -> dict[str, typing.Any]:
        return {'kind': 'project'}

    def cancelled(self) -> bool:
        return True

    async def take_events(self, body: dict[str, typing.Any]) -> None:
        self.events.append(body)

    async def set_candidates(self, project_ids: list[str]) -> None:
        self.candidates = project_ids

    def set_result(self, body: dict[str, typing.Any]) -> None:
        self.result = body

    async def run_session(
        self, request: dict[str, typing.Any]
    ) -> dict[str, typing.Any]:
        return {'session': request}


class BrokerTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.log: list[str] = []
        self.owner = Owner(self.log)
        self.sent: list[httpx.Request] = []
        self.answer = httpx.Response(201, json={'number': 7})

        def handler(request: httpx.Request) -> httpx.Response:
            self.log.append(f'send {request.method} {request.url.path}')
            self.sent.append(request)
            return self.answer

        self.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(self.http.aclose)

    def broker(
        self, scope: swarm_broker.Scope = PROJECT
    ) -> swarm_broker.Broker:
        return swarm_broker.Broker(
            scope,
            self.owner,
            swarm_broker.Git({}, pathlib.Path(tempfile.gettempdir())),
            self.http,
            github_api_url='https://api.github.com',
            imbi_url='http://imbi-api:8000',
        )

    async def test_a_write_is_recorded_before_it_is_sent(self) -> None:
        status, _, body = await self.broker().reply(
            'POST',
            '/github/repos/acme/app/pulls',
            {'content-type': 'application/json', 'cookie': 'x'},
            b'{"title": "t"}',
        )
        self.assertEqual((status, json.loads(body)), (201, {'number': 7}))
        self.assertEqual(
            self.log,
            [
                'record pull_request POST /repos/acme/app/pulls',
                'send POST /repos/acme/app/pulls',
            ],
        )
        request = self.sent[0]
        self.assertEqual(request.headers['authorization'], 'Bearer w1')
        self.assertNotIn('cookie', request.headers)

    async def test_patch_sets_only_the_declared_attributes(self) -> None:
        broker = self.broker(
            PROJECT._replace(
                repository_attributes={
                    'visibility': frozenset({'"internal"'}),
                    'description': None,
                },
            )
        )
        for body in (
            b'{"visibility": "internal"}',
            # A templated value: any value of the key.
            b'{"description": "Owned by ops", "visibility": "internal"}',
        ):
            status, _, _ = await broker.reply(
                'PATCH', '/github/repos/acme/app', {}, body
            )
            self.assertEqual(status, 201, body)
        for body in (
            b'{"visibility": "public"}',
            b'{"private": false}',
            b'[]',
        ):
            status, _, _ = await broker.reply(
                'PATCH', '/github/repos/acme/app', {}, body
            )
            self.assertEqual(status, 403, body)
        self.assertEqual(len(self.sent), 2)

    async def test_environment_put_has_no_settings(self) -> None:
        broker = self.broker(PROJECT._replace(environments=True))
        target = '/github/repos/acme/app/environments/production'
        for body in (b'', b'{}'):
            status, _, _ = await broker.reply('PUT', target, {}, body)
            self.assertEqual(status, 201, body)
        status, _, content = await broker.reply(
            'PUT', target, {}, b'{"reviewers": []}'
        )
        self.assertEqual(status, 403)
        self.assertEqual(
            json.loads(content)['error'], 'environment_settings_not_allowed'
        )
        status, _, _ = await broker.reply('DELETE', target, {}, b'')
        self.assertEqual(status, 201)
        self.assertEqual(len(self.sent), 3)

    async def test_dry_run_answers_202_and_sends_nothing(self) -> None:
        subject = self.broker(PROJECT._replace(dry_run=True))
        for method, target, body in (
            ('POST', '/github/repos/acme/app/pulls', b'{}'),
            ('PATCH', '/imbi/api/organizations/org/projects/p1', b'[]'),
        ):
            status, headers, content = await subject.reply(
                method, target, {}, body
            )
            self.assertEqual(status, 202, target)
            self.assertEqual(headers, {'X-Swarm-Would-Write': 'true'})
            self.assertEqual(content, b'')
        self.assertEqual(self.log, [])
        self.answer = httpx.Response(200, json={'id': 1})
        status, _, _ = await subject.reply(
            'GET', '/github/repos/acme/app', {}, b''
        )
        self.assertEqual(status, 200)

    async def test_out_of_scope_requests_are_refused(self) -> None:
        subject = self.broker()
        for method, target in (
            ('GET', '/github/repos/acme/other'),
            ('DELETE', '/imbi/api/organizations/org/projects/p2'),
        ):
            status, _, _ = await subject.reply(method, target, {}, b'')
            self.assertEqual(status, 403, target)
        status, _, body = await subject.reply(
            'POST', '/jira/rest/api/3/issue', {}, b'{}'
        )
        self.assertEqual(status, 501)
        self.assertIn('Jira plugin', json.loads(body)['message'])
        self.assertEqual(self.sent, [])

    async def test_planner_gets_no_write_and_no_push(self) -> None:
        subject = self.broker(PLANNER)
        for method, target in (
            ('POST', '/github/repos/acme/app/pulls'),
            ('PATCH', '/imbi/api/organizations/org/projects/p1'),
            ('POST', '/git/push'),
            ('POST', '/git/delete-branch'),
        ):
            status, _, _ = await subject.reply(
                method, target, {}, b'{"branch": "main"}'
            )
            self.assertEqual(status, 403, target)
        self.assertEqual(self.log, [])

    async def test_imbi_request_uses_the_agent_api_token(self) -> None:
        self.answer = httpx.Response(200, json={'id': 'p1'})
        status, _, _ = await self.broker().reply(
            'GET', '/imbi/api/organizations/org/projects/p1?x=1', {}, b''
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            str(self.sent[0].url),
            'http://imbi-api:8000/organizations/org/projects/p1?x=1',
        )
        self.assertEqual(self.sent[0].headers['authorization'], 'Bearer iat')

    async def test_a_401_renews_the_token_once(self) -> None:
        answers = iter([httpx.Response(401), httpx.Response(200, json={})])

        def handler(request: httpx.Request) -> httpx.Response:
            self.sent.append(request)
            return next(answers)

        self.http._transport = httpx.MockTransport(handler)
        status, _, _ = await self.broker().reply(
            'GET', '/github/repos/acme/app', {}, b''
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            [r.headers['authorization'] for r in self.sent],
            ['Bearer r1', 'Bearer r1-new'],
        )

    async def test_repository_by_id_must_be_the_task_repository(self) -> None:
        self.answer = httpx.Response(200, json={'full_name': 'acme/other'})
        status, _, _ = await self.broker().reply(
            'GET', '/github/repositories/5', {}, b''
        )
        self.assertEqual(status, 403)
        self.answer = httpx.Response(200, json={'full_name': 'Acme/App'})
        status, _, _ = await self.broker().reply(
            'GET', '/github/repositories/5', {}, b''
        )
        self.assertEqual(status, 200)

    async def test_planner_names_the_repository_of_each_token(self) -> None:
        self.answer = httpx.Response(200, json={'full_name': 'octo/app'})
        subject = self.broker(PLANNER)
        # A repository id names no owner, so no installation.
        status, _, body = await subject.reply(
            'GET', '/github/repositories/5', {}, b''
        )
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)['error'], 'route_not_allowed')
        self.assertEqual(self.sent, [])
        for path in ('/github/repos/octo/app', '/github/repos/tools/lint'):
            status, _, _ = await subject.reply('GET', path, {}, b'')
            self.assertEqual(status, 200)
        self.assertEqual(
            self.owner.token_repositories, ['octo/app', 'tools/lint']
        )

    async def test_project_run_token_names_no_repository(self) -> None:
        self.answer = httpx.Response(200, json={'full_name': 'acme/app'})
        await self.broker().reply('GET', '/github/repositories/5', {}, b'')
        self.assertEqual(self.owner.token_repositories, [None])

    async def test_channel(self) -> None:
        subject = self.broker(PLANNER)
        status, _, body = await subject.reply('GET', '/swarm/cancel', {}, b'')
        self.assertEqual((status, json.loads(body)), (200, {'cancel': True}))
        await subject.reply(
            'POST', '/swarm/candidates', {}, b'{"project_ids": [1, "2"]}'
        )
        self.assertEqual(self.owner.candidates, ['1', '2'])
        await subject.reply('POST', '/swarm/result', {}, b'{"selection": {}}')
        self.assertEqual(self.owner.result, {'selection': {}})
        _, _, body = await self.broker().reply(
            'POST', '/swarm/session', {}, b'{"prompt": "p"}'
        )
        self.assertEqual(json.loads(body), {'session': {'prompt': 'p'}})
        # The engine (and the model of a session) cannot make a tool
        # decision or a relayed call: the runner makes each one in the
        # session. The planner runs no session.
        for path in ('/swarm/hook', '/swarm/tool', '/swarm/permit'):
            status, _, _ = await self.broker().reply('POST', path, {}, b'{}')
            self.assertEqual(status, 404, path)
        status, _, _ = await subject.reply('POST', '/swarm/session', {}, b'{}')
        self.assertEqual(status, 404)
        status, _, _ = await self.broker().reply(
            'POST', '/swarm/candidates', {}, b'{"project_ids": []}'
        )
        self.assertEqual(status, 404)


#: The environment of the test git: no inherited repository location
#: (a git hook sets ``GIT_DIR``), and no user or system configuration.
GIT_ENV = {
    **{k: v for k, v in os.environ.items() if not k.startswith('GIT_')},
    'GIT_CONFIG_GLOBAL': os.devnull,
    'GIT_CONFIG_NOSYSTEM': '1',
}


def git(*args: str, cwd: pathlib.Path | None = None) -> str:
    return subprocess.run(
        ['git', '-c', 'protocol.file.allow=always', *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env=GIT_ENV,
    ).stdout.strip()


class GitOptionsTestCase(unittest.TestCase):
    def test_the_runner_git_is_https_only(self) -> None:
        args = swarm_broker.Git({}, pathlib.Path('/tmp'))._git(credential=True)
        allowed = [a for a in args if a.startswith('protocol.')]
        self.assertEqual(
            allowed, ['protocol.allow=never', 'protocol.https.allow=always']
        )
        self.assertIn('core.hooksPath=/dev/null', args)


class PushTestCase(unittest.IsolatedAsyncioTestCase):
    """The push and the delete with real git and a local remote."""

    async def asyncSetUp(self) -> None:
        # A short path: a unix socket path has at most 104 bytes.
        self.tmp = pathlib.Path(tempfile.mkdtemp(dir='/tmp'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.remote = self.tmp / 'remote.git'
        seed = self.tmp / 'seed'
        git('init', '-q', '--bare', '-b', 'main', str(self.remote))
        git('init', '-q', '-b', 'main', str(seed))
        (seed / 'README').write_text('one\n')
        git('-c', 'user.name=t', '-c', 'user.email=t@t', 'add', '.', cwd=seed)
        git(
            '-c',
            'user.name=t',
            '-c',
            'user.email=t@t',
            'commit',
            '-qm',
            'one',
            cwd=seed,
        )
        git('push', '-q', str(self.remote), 'main', cwd=seed)
        (seed / 'README').write_text('two\n')
        git(
            '-c',
            'user.name=t',
            '-c',
            'user.email=t@t',
            'commit',
            '-qam',
            'two',
            cwd=seed,
        )
        git('push', '-q', str(self.remote), 'main', cwd=seed)
        self.workspace = self.tmp / 'work'
        self.repository = self.workspace / 'repository'
        # A shallow clone, as the engine makes it.
        git(
            'clone',
            '-q',
            '--depth',
            '1',
            self.remote.as_uri(),
            str(self.repository),
        )
        (self.repository / 'CHANGE').write_text('change\n')
        git(
            '-c',
            'user.name=t',
            '-c',
            'user.email=t@t',
            'add',
            '.',
            cwd=self.repository,
        )
        git(
            '-c',
            'user.name=t',
            '-c',
            'user.email=t@t',
            'commit',
            '-qm',
            'change',
            cwd=self.repository,
        )
        self.commit = git('rev-parse', 'HEAD', cwd=self.repository)
        self.git = swarm_broker.Git(
            {}, self.tmp, protocols=('file',), as_agent=False
        )
        self.url = self.remote.as_uri()
        self.log: list[str] = []
        self.owner = Owner(self.log)
        default, heads = await self.git.remote_heads(self.url, [BRANCH], None)
        self.assertEqual(default, 'main')
        self.assertIsNone(heads[BRANCH])
        self.broker = swarm_broker.Broker(
            PROJECT,
            self.owner,
            self.git,
            httpx.AsyncClient(),
            github_api_url='https://api.github.com',
            imbi_url='http://imbi-api',
            remote_url=self.url,
            heads=heads,
            workspace=self.workspace,
        )
        self.addAsyncCleanup(self.broker.http.aclose)

    def remote_head(self, branch: str) -> str:
        return git('ls-remote', self.url, f'refs/heads/{branch}').partition(
            '\t'
        )[0]

    async def push(
        self, branch: str = BRANCH
    ) -> tuple[int, dict[str, typing.Any]]:
        status, _, body = await self.broker.reply(
            'POST',
            '/git/push',
            {},
            json.dumps(
                {
                    'repository': str(self.repository),
                    'branch': branch,
                    'commit': self.commit,
                }
            ).encode(),
        )
        return status, json.loads(body)

    async def test_push_records_first_then_pushes_and_records_the_head(
        self,
    ) -> None:
        self.owner.on_write = lambda: self.assertEqual(
            self.remote_head(BRANCH), ''
        )
        status, _ = await self.push()
        self.assertEqual(status, 200)
        self.assertEqual(self.log, [f'record push {BRANCH}'])
        self.assertEqual(self.remote_head(BRANCH), self.commit)
        self.assertEqual(self.owner.heads, [(BRANCH, self.commit, 'push')])
        self.owner.on_write = None
        # The same head again: the lease is the head that it recorded.
        status, _ = await self.push()
        self.assertEqual(status, 200)

    async def test_a_second_push_packs_only_the_new_commit(self) -> None:
        status, _ = await self.push()
        self.assertEqual(status, 200)
        first = self.commit
        (self.repository / 'MORE').write_text('more\n')
        identity = ['-c', 'user.name=t', '-c', 'user.email=t@t']
        git(*identity, 'add', '.', cwd=self.repository)
        git(*identity, 'commit', '-qm', 'more', cwd=self.repository)
        self.commit = git('rev-parse', 'HEAD', cwd=self.repository)
        with mock.patch.object(
            self.git, '_pack', wraps=self.git._pack
        ) as pack:
            status, _ = await self.push()
        self.assertEqual(status, 200)
        self.assertEqual(pack.call_args.args[3], first)
        self.assertEqual(self.remote_head(BRANCH), self.commit)
        self.git.close()
        self.assertIsNone(self.git.export_dir)

    async def test_a_change_by_a_person_is_a_conflict(self) -> None:
        main = self.remote_head('main')
        git(
            'push',
            '-q',
            self.url,
            f'{main}:refs/heads/{BRANCH}',
            cwd=self.remote,
        )
        status, body = await self.push()
        self.assertEqual(status, 409)
        self.assertIn('recorded head', body['message'])
        self.assertEqual(self.log, [])

    async def test_a_refused_lease_is_a_conflict(self) -> None:
        main = self.remote_head('main')
        with self.assertRaises(swarm_broker.Conflict):
            await self.git.prepare(self.repository, self.commit, main)
            await self.git.push(self.url, BRANCH, self.commit, main, None)
        self.assertEqual(self.remote_head(BRANCH), '')

    async def test_dry_run_does_not_push(self) -> None:
        self.broker.scope = PROJECT._replace(dry_run=True)
        status, _, _ = await self.broker.reply(
            'POST',
            '/git/push',
            {},
            json.dumps(
                {
                    'repository': str(self.repository),
                    'branch': BRANCH,
                    'commit': self.commit,
                }
            ).encode(),
        )
        self.assertEqual(status, 202)
        self.assertEqual((self.log, self.remote_head(BRANCH)), ([], ''))

    async def test_branch_outside_the_scope_is_refused(self) -> None:
        status, _ = await self.push('release')
        self.assertEqual(status, 403)
        status, _, _ = await self.broker.reply(
            'POST',
            '/git/push',
            {},
            json.dumps(
                {'repository': '/etc', 'branch': BRANCH, 'commit': self.commit}
            ).encode(),
        )
        self.assertEqual(status, 400)

    async def test_default_branch_only_for_a_push_with_no_pull_request(
        self,
    ) -> None:
        status, _ = await self.push('main')
        self.assertEqual(status, 403)
        self.broker.scope = DEFAULT_PUSH
        status, _ = await self.push('main')
        self.assertEqual(status, 200)
        self.assertEqual(self.remote_head('main'), self.commit)

    async def test_default_branch_push_must_be_a_fast_forward(self) -> None:
        self.broker.scope = DEFAULT_PUSH
        self.commit = git(
            '-c',
            'user.name=t',
            '-c',
            'user.email=t@t',
            'commit-tree',
            'HEAD^{tree}',
            '-m',
            'orphan',
            cwd=self.repository,
        )
        main = self.remote_head('main')
        status, body = await self.push('main')
        self.assertEqual(status, 409)
        self.assertIn('fast-forward', body['message'])
        self.assertEqual(self.remote_head('main'), main)
        # Refused before the record: no write.
        self.assertEqual(self.log, [])

    async def test_no_delete_of_the_default_branch(self) -> None:
        self.broker.scope = DEFAULT_PUSH
        status, _, _ = await self.broker.reply(
            'POST',
            '/git/delete-branch',
            {},
            json.dumps({'branch': 'main'}).encode(),
        )
        self.assertEqual(status, 403)
        self.assertEqual(self.log, [])

    async def test_delete_records_that_the_branch_does_not_exist(self) -> None:
        status, _, body = await self.broker.reply(
            'POST',
            '/git/delete-branch',
            {},
            json.dumps({'branch': BRANCH}).encode(),
        )
        # No branch: nothing to delete, and nothing written.
        self.assertEqual((status, json.loads(body)), (200, {'deleted': False}))
        await self.push()
        status, _, _ = await self.broker.reply(
            'POST',
            '/git/delete-branch',
            {},
            json.dumps({'branch': BRANCH}).encode(),
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.remote_head(BRANCH), '')
        self.assertEqual(self.owner.heads[-1], (BRANCH, None, 'delete'))
        self.assertEqual(self.log[-1], f'record branch_delete {BRANCH}')

    async def test_listen_does_not_stat_the_socket(self) -> None:
        """Root has no CAP_DAC_OVERRIDE: a stat of the socket in the
        0700 task directory of agent fails with EACCES."""
        socket = self.tmp / 'b.sock'
        real_stat = os.stat

        def stat(
            path: typing.Any, *args: typing.Any, **kwargs: typing.Any
        ) -> os.stat_result:
            if os.fspath(path) == str(socket):
                raise PermissionError(13, 'Permission denied', str(path))
            return real_stat(path, *args, **kwargs)

        with mock.patch('os.stat', stat):
            async with swarm_broker.listen(
                socket, self.broker, as_agent=False
            ):
                pass

    async def test_the_engine_pushes_over_the_socket(self) -> None:
        """The wire protocol of the engine's UnixSocketBroker."""
        socket = self.tmp / 'b.sock'
        async with swarm_broker.listen(socket, self.broker, as_agent=False):
            client = engine_broker.UnixSocketBroker(socket)
            await client.push(self.repository, BRANCH, self.commit)
            self.assertEqual(self.remote_head(BRANCH), self.commit)
            git(
                'push',
                '-q',
                '-f',
                self.url,
                f'{self.remote_head("main")}:refs/heads/{BRANCH}',
                cwd=self.remote,
            )
            with self.assertRaises(engine_errors.BranchConflict):
                await client.delete_branch(BRANCH)
            transport = httpx.AsyncHTTPTransport(uds=str(socket))
            async with httpx.AsyncClient(
                transport=transport, base_url='http://broker'
            ) as http:
                # A HEAD response has no body: the next response on the
                # same connection still parses.
                response = await http.head('/swarm/nothing')
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.content, b'')
                response = await http.get('/swarm/spec')
                self.assertEqual(response.json(), {'kind': 'project'})
                await asyncio.sleep(0)
