"""Tests for swarm sources (ADR 0029, Sources).

A fake repository reader stands in for the GitHub integration of the
organization; the rest runs against the live Postgres of
``root:services``, with the fixtures of
:class:`test_swarms.SwarmTestCase`.
"""

import asyncio
import datetime
import hashlib
import io
import posixpath
import tarfile
import typing
import unittest
import uuid
from unittest import mock

import psycopg_pool

from apps.api.tests.endpoints import test_swarms
from imbi.api import swarms
from imbi.api.endpoints import harness as harness_endpoints
from imbi.api.harness import marketplaces, platform
from imbi.api.swarms import sources
from imbi.common.plugins import base, errors

URL = 'https://github.com/acme/swarms'

DEFINITION = 'name = "Bump"\n[github]\ncreate_pull_request = true\n'


def _sha(text: str | bytes) -> str:
    data = text if isinstance(text, bytes) else text.encode()
    return hashlib.sha1(data).hexdigest()


class FakeRepository:
    """A :class:`base.RepositoryReader` of one branch, ``main``, whose
    head is the last commit of :meth:`commit`."""

    def __init__(self) -> None:
        self.commits: dict[str, dict[str, str | bytes]] = {}
        #: The git mode of a file, by path, when not ``100644``. A
        #: commit keeps the modes of its time.
        self.modes: dict[str, str] = {}
        self.commit_modes: dict[str, dict[str, str]] = {}
        self.head = ''
        self.fail = False
        self.truncated = False
        self.error = 'GitHub is down'
        #: Paths that the tree lists but a read does not find.
        self.missing: set[str] = set()
        #: The tree and file reads, in order.
        self.reads: list[str] = []

    def commit(self, files: dict[str, str | bytes]) -> str:
        self.head = _sha(repr((sorted(files.items()), self.modes)))
        self.commits[self.head] = files
        self.commit_modes[self.head] = dict(self.modes)
        return self.head

    def _check(self) -> None:
        if self.fail:
            raise RuntimeError(self.error)

    async def list_refs(
        self, _ctx: object, _credentials: object, /, kind: str = 'all'
    ) -> list[base.Ref]:
        del kind
        self._check()
        return [base.Ref(name='main', kind='default', sha=self.head)]

    async def resolve_committish(
        self, _ctx: object, _credentials: object, ref: str, /
    ) -> base.Ref:
        self._check()
        sha = self.head if ref == 'main' else ref
        if sha not in self.commits:
            raise ValueError(f'no ref {ref}')
        return base.Ref(name=ref, kind='branch', sha=sha)

    @staticmethod
    def _entries(
        files: dict[str, str | bytes], modes: dict[str, str], prefix: str = ''
    ) -> list[base.TreeEntry]:
        def mode(path: str) -> str:
            return modes.get(prefix + path, '100644')

        dirs: dict[str, list[str]] = {}
        for path, text in files.items():
            parent = posixpath.dirname(path)
            while parent:
                rest = path[len(parent) + 1 :]
                dirs.setdefault(parent, []).append(
                    f'{rest}:{mode(path)}:{text!r}'
                )
                parent = posixpath.dirname(parent)
        return [
            base.TreeEntry(path=p, type='tree', sha=_sha(repr(sorted(c))))
            for p, c in dirs.items()
        ] + [
            base.TreeEntry(
                path=p,
                type='blob',
                sha=_sha(t),
                size=len(t if isinstance(t, bytes) else t.encode()),
                mode=mode(p),
            )
            for p, t in files.items()
        ]

    async def list_tree(
        self, _ctx: object, _credentials: object, sha: str, /
    ) -> list[base.TreeEntry]:
        """List a commit, or a tree of a commit (paths relative to it)."""
        self._check()
        self.reads.append(f'tree {sha}')
        if self.truncated:
            raise errors.TreeTruncatedError
        if sha in self.commits:
            return self._entries(self.commits[sha], self.commit_modes[sha])
        for commit, files in self.commits.items():
            modes = self.commit_modes[commit]
            for entry in self._entries(files, modes):
                if entry.type == 'tree' and entry.sha == sha:
                    prefix = entry.path + '/'
                    return self._entries(
                        {
                            p[len(prefix) :]: t
                            for p, t in files.items()
                            if p.startswith(prefix)
                        },
                        modes,
                        prefix,
                    )
        raise ValueError(f'no tree {sha}')

    async def get_file_bytes(
        self, _ctx: object, _credentials: object, path: str, ref: str, /
    ) -> bytes | None:
        self._check()
        self.reads.append(f'file {path}')
        if path in self.missing:
            return None
        found = self.commits[ref].get(path)
        return found.encode() if isinstance(found, str) else found


class SourceTestCase(test_swarms.SwarmTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.permissions |= {'swarm_source:write'}
        self.repo = FakeRepository()
        readers = marketplaces.Readers(
            [
                marketplaces._Integration(
                    'github',
                    typing.cast('base.DeploymentCapability', self.repo),
                    base.PluginContext(
                        project_id='', project_slug='', org_slug=self.org
                    ),
                    {},
                )
            ],
            [],
        )
        patcher = mock.patch.object(
            marketplaces, 'organization_readers', return_value=readers
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addAsyncCleanup(self._drop_sources)
        self.sources = f'/organizations/{self.org}/swarm-sources'

    async def _drop_sources(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM swarms.swarm_sources WHERE organization_id = %s',
                (self.org,),
            )

    async def add(self, **body: typing.Any) -> dict[str, typing.Any]:
        response = await self.client.post(
            self.sources + '/',
            json={
                'name': 'Acme swarms',
                'repository_url': URL,
                'path': 'swarms',
                'owner_team': self.team_id,
                'agent': 'triage',
            }
            | body,
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    async def sync(self) -> dict[str, typing.Any]:
        response = await self.client.post(f'{self.sources}/acme-swarms/sync')
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def activate(self, slug: str, version: int) -> typing.Any:
        """Activate ``version`` with the ``updated_at`` of a fresh read."""
        read = await self.client.get(f'{self.base}/{slug}/versions/{version}')
        self.assertEqual(read.status_code, 200, read.text)
        return await self.client.post(
            f'{self.base}/{slug}/activate',
            json={'version': version, 'updated_at': read.json()['updated_at']},
        )

    async def versions(self, slug: str) -> list[dict[str, typing.Any]]:
        response = await self.client.get(f'{self.base}/{slug}/versions')
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()


class SyncTests(SourceTestCase):
    async def test_add_syncs_each_directory(self) -> None:
        sha = self.repo.commit(
            {
                'swarms/Python_Upgrade/workflow.toml': DEFINITION,
                'swarms/Python_Upgrade/prompts/a.md': 'Do it.',
                'swarms/broken/workflow.toml': 'name = 1\n',
                'swarms/old/config.toml': DEFINITION,
                'swarms/notes/README.md': 'not a swarm',
                'other/x/workflow.toml': DEFINITION,
            }
        )
        source = await self.add()
        self.assertIsNone(source['sync_error'])
        self.assertEqual(source['head_sha'], sha)
        self.assertEqual(source['swarm_count'], 1)
        found = {d['slug']: d for d in source['directories']}
        self.assertEqual(set(found), {'python-upgrade', 'broken', 'old'})
        self.assertEqual(found['python-upgrade']['result'], 'new')
        self.assertEqual(found['python-upgrade']['errors'], [])
        self.assertIn('workflow.toml: name', found['broken']['errors'][0])
        self.assertIn('rename it to workflow.toml', found['old']['errors'][0])
        self.assertEqual(
            source['swarms'], [{'slug': 'python-upgrade', 'name': 'Bump'}]
        )

        swarm = (await self.client.get(f'{self.base}/python-upgrade')).json()
        self.assertEqual(swarm['origin'], source['id'])
        self.assertEqual(swarm['draft_version'], 1)
        response = await self.client.get(
            f'{self.base}/python-upgrade/versions/1'
        )
        version = response.json()
        self.assertEqual(version['source_commit_sha'], sha)
        self.assertEqual(version['source_path'], 'swarms/Python_Upgrade')
        self.assertEqual(version['files'], [])

        # A sourced swarm is read-only.
        response = await self.client.put(
            f'{self.base}/python-upgrade',
            json={
                'name': 'x',
                'owner_team': self.team_id,
                'agent': 'triage',
                'definition': test_swarms.DEFINITION,
            },
        )
        self.assertEqual(response.status_code, 409, response.text)
        response = await self.client.delete(f'{self.base}/python-upgrade')
        self.assertEqual(response.status_code, 409, response.text)

    async def test_a_prompt_must_be_a_file_of_the_directory(self) -> None:
        claude = '[[actions]]\nname = "c"\ntype = "claude"\ntask_prompt = '
        self.repo.commit(
            {
                'swarms/good/workflow.toml': (
                    DEFINITION + claude + '"prompts/a.md"\n'
                ),
                'swarms/good/prompts/a.md': 'Do it.',
                'swarms/bad/workflow.toml': (
                    DEFINITION + claude + '"Analyze this project"\n'
                ),
                'swarms/self/workflow.toml': (
                    DEFINITION + claude + '"workflow.toml"\n'
                ),
            }
        )
        source = await self.add()
        found = {d['slug']: d['errors'] for d in source['directories']}
        self.assertEqual(found['good'], [])
        for slug in ('bad', 'self'):
            self.assertEqual(len(found[slug]), 1)
            self.assertTrue(
                found[slug][0].startswith(
                    'workflow.toml: actions.0.task_prompt:'
                )
            )
        # The activation checks the prompt against the git tree too.
        response = await self.activate('good', 1)
        self.assertEqual(response.status_code, 200, response.text)

    async def test_a_new_tree_makes_a_new_draft(self) -> None:
        self.repo.commit({'swarms/bump/workflow.toml': DEFINITION})
        await self.add()
        # Another directory changed: the tree of bump did not.
        self.repo.commit(
            {
                'swarms/bump/workflow.toml': DEFINITION,
                'swarms/other/config.toml': '',
            }
        )
        source = await self.sync()
        self.assertEqual(source['directories'][0]['result'], 'unchanged')
        self.assertEqual(len(await self.versions('bump')), 1)

        self.repo.commit(
            {'swarms/bump/workflow.toml': DEFINITION + 'description = "x"\n'}
        )
        source = await self.sync()
        self.assertEqual(source['directories'][0]['result'], 'new')
        self.assertEqual(source['directories'][0]['version'], 2)
        states = {
            v['version']: v['state'] for v in await self.versions('bump')
        }
        # The draft that no one activated is retired.
        self.assertEqual(states, {1: 'retired', 2: 'draft'})

    async def test_a_sync_keeps_the_slack_settings(self) -> None:
        self.repo.commit({'swarms/bump/workflow.toml': DEFINITION})
        await self.add()
        url = f'{self.base}/bump/slack'
        response = await self.client.put(url, json={'slack_channel': 'a b'})
        self.assertEqual(response.status_code, 422, response.text)
        response = await self.client.put(
            url, json={'slack_notify': False, 'slack_channel': ' #runs '}
        )
        self.assertEqual(response.status_code, 200, response.text)
        swarm = response.json()
        self.assertEqual(
            (swarm['slack_notify'], swarm['slack_channel']), (False, 'runs')
        )

        self.repo.commit(
            {'swarms/bump/workflow.toml': DEFINITION + 'description = "x"\n'}
        )
        source = await self.sync()
        self.assertEqual(source['directories'][0]['result'], 'new')
        swarm = (await self.client.get(f'{self.base}/bump')).json()
        self.assertEqual(
            (swarm['slack_notify'], swarm['slack_channel']), (False, 'runs')
        )

    async def test_the_same_commit_is_not_read_again(self) -> None:
        self.repo.commit({'swarms/bump/workflow.toml': DEFINITION})
        await self.add()
        self.repo.reads.clear()
        source = await self.sync()
        self.assertEqual(self.repo.reads, [])
        self.assertEqual(source['directories'][0]['result'], 'unchanged')

    async def test_an_unchanged_tree_is_not_read_again(self) -> None:
        self.repo.commit({'swarms/bump/workflow.toml': DEFINITION})
        await self.add()
        self.repo.commit(
            {
                'swarms/bump/workflow.toml': DEFINITION,
                'swarms/other/workflow.toml': DEFINITION,
            }
        )
        self.repo.reads.clear()
        await self.sync()
        files = [r for r in self.repo.reads if r.startswith('file ')]
        self.assertEqual(files, ['file swarms/other/workflow.toml'])

    async def test_a_failed_sync_keeps_the_last_commit(self) -> None:
        sha = self.repo.commit({'swarms/bump/workflow.toml': DEFINITION})
        await self.add()
        self.repo.fail = True
        source = await self.sync()
        self.assertIn(
            'repository read failed via github: RuntimeError',
            source['sync_error'],
        )
        self.assertEqual(source['head_sha'], sha)
        self.assertEqual(len(source['directories']), 1)

    async def test_a_listed_file_that_cannot_be_read_fails_the_sync(
        self,
    ) -> None:
        self.repo.commit({'swarms/bump/workflow.toml': DEFINITION})
        self.repo.missing.add('swarms/bump/workflow.toml')
        source = await self.add()
        self.assertIn('cannot be read', source['sync_error'])
        self.assertIsNone(source['head_sha'])
        # The next sync at the same commit reads it again.
        self.repo.missing.clear()
        source = await self.sync()
        self.assertIsNone(source['sync_error'])
        self.assertEqual(source['directories'][0]['result'], 'new')

    async def test_a_bad_definition_fails_only_its_directory(self) -> None:
        self.repo.commit(
            {
                'swarms/bump/workflow.toml': DEFINITION,
                'swarms/value/workflow.toml': DEFINITION
                + 'description = "a\\u0000b"\n',
                'swarms/key/workflow.toml': '"a\\u0000" = 1\n' + DEFINITION,
                'swarms/latin/workflow.toml': b'name = "Caf\xe9"\n',
                # Nesting deeper than the recursion limit permits.
                'swarms/deep/workflow.toml': 'a.' * 899 + 'b = "x"\n',
            }
        )
        source = await self.add()
        self.assertIsNone(source['sync_error'])
        self.assertEqual(source['swarm_count'], 1)
        found = {d['slug']: d['errors'] for d in source['directories']}
        nul = ['workflow.toml: a key or a value has a NUL character']
        self.assertEqual(found['value'], nul)
        self.assertEqual(found['key'], nul)
        self.assertEqual(
            found['latin'], ['workflow.toml: the file is not UTF-8 text']
        )
        self.assertEqual(
            found['deep'], ['workflow.toml: name: Field required']
        )
        self.assertEqual(found['bump'], [])

    async def test_the_read_budget_stops_the_sync(self) -> None:
        self.repo.commit(
            {
                'swarms/a/workflow.toml': DEFINITION,
                'swarms/b/workflow.toml': DEFINITION,
            }
        )
        budget = 2 * len(DEFINITION) - 1
        with mock.patch.object(sources, 'READ_BUDGET', budget):
            source = await self.add()
        self.assertIn('in total', source['sync_error'])
        self.assertIsNone(source['head_sha'])
        self.assertEqual(
            [r for r in self.repo.reads if r.startswith('file ')], []
        )

    async def test_a_file_with_no_size_fails_the_sync(self) -> None:
        sha = self.repo.commit({'swarms/bump/workflow.toml': DEFINITION})
        entries = self.repo._entries

        def unsized(
            files: dict[str, str | bytes], modes: dict[str, str]
        ) -> list[base.TreeEntry]:
            return [
                e.model_copy(update={'size': None})
                for e in entries(files, modes)
            ]

        with mock.patch.object(self.repo, '_entries', unsized):
            source = await self.add()
        self.assertEqual(
            source['sync_error'],
            'swarms/bump/workflow.toml: the git tree gives no size for '
            f'the file at {sha[:7]}',
        )
        self.assertIsNone(source['head_sha'])
        self.assertEqual(
            [r for r in self.repo.reads if r.startswith('file ')], []
        )

    async def test_a_truncated_tree_says_so(self) -> None:
        self.repo.commit({'swarms/bump/workflow.toml': DEFINITION})
        self.repo.truncated = True
        source = await self.add()
        self.assertEqual(
            source['sync_error'], 'the repository tree is too large to list'
        )

    async def test_an_allowlist_change_reads_each_directory_again(
        self,
    ) -> None:
        load = mock.AsyncMock(return_value=(1, platform.AgentPlatformConfig()))
        patcher = mock.patch.object(platform, 'load', load)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.repo.commit(
            {
                'swarms/bump/workflow.toml': DEFINITION
                + '[plugins.enabled_plugins]\n"tool@ours" = true\n'
            }
        )
        (found,) = (await self.add())['directories']
        self.assertIsNone(found['result'])
        self.assertTrue(found['errors'])

        config = platform.AgentPlatformConfig(allowed_marketplaces=['ours'])
        load.return_value = (2, config)
        (found,) = (await self.sync())['directories']
        self.assertEqual(found['result'], 'new')
        self.assertEqual(found['errors'], [])
        # The same allowlist: the same commit is not read again.
        self.repo.reads.clear()
        await self.sync()
        self.assertEqual(self.repo.reads, [])

    async def test_a_setup_failure_retries_at_the_next_pass(self) -> None:
        self.repo.commit({'swarms/bump/workflow.toml': DEFINITION})
        await self.add()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE swarms.swarm_sources SET attempted_at = NULL'
                ' WHERE organization_id = %s',
                (self.org,),
            )
        with mock.patch.object(
            harness_endpoints,
            'organization_slugs',
            side_effect=RuntimeError('the graph is down'),
        ):
            await swarms._sync_sources(self.graph, self.swarms)
        row = await self.swarms.source(self.org, 'acme-swarms')
        assert row is not None
        # Due again one check after the claim, not one sync interval.
        age = datetime.datetime.now(datetime.UTC) - row['attempted_at']
        self.assertGreater(
            age.total_seconds(),
            swarms.SOURCE_SYNC_SECONDS - swarms.SOURCE_CHECK_SECONDS - 60,
        )
        # A sync attempt after the claim keeps its time.
        claim = row | {
            'attempted_at': row['attempted_at'] - datetime.timedelta(1)
        }
        await self.swarms.release_source(claim, 600)
        after = await self.swarms.source(self.org, 'acme-swarms')
        assert after is not None
        self.assertEqual(after['attempted_at'], row['attempted_at'])

    async def test_a_pass_does_not_claim_a_released_source_again(
        self,
    ) -> None:
        self.repo.commit({'swarms/bump/workflow.toml': DEFINITION})
        await self.add()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE swarms.swarm_sources SET attempted_at = NULL'
                ' WHERE organization_id = %s',
                (self.org,),
            )
        # A release by the full interval makes the source due at once.
        with (
            mock.patch.object(swarms, 'SOURCE_CHECK_SECONDS', 0),
            mock.patch.object(
                harness_endpoints,
                'organization_slugs',
                side_effect=RuntimeError('the graph is down'),
            ) as slugs,
        ):
            await asyncio.wait_for(
                swarms._sync_sources(self.graph, self.swarms), 10
            )
        ours = [c for c in slugs.call_args_list if c.args[1] == [self.org]]
        self.assertEqual(len(ours), 1)

    async def test_a_lock_waiter_holds_no_connection(self) -> None:
        source_id = uuid.uuid4()
        entered = asyncio.Event()
        tried = asyncio.Event()
        sleep = asyncio.sleep

        async def pause(seconds: float) -> None:
            tried.set()  # The waiter tried the lock and did not get it.
            await sleep(seconds)

        async def wait() -> None:
            async with self.swarms.source_lock(source_id):
                entered.set()

        async with self.swarms.source_lock(source_id):
            with mock.patch.object(swarms.store.asyncio, 'sleep', pause):
                waiter = asyncio.create_task(wait())
                await asyncio.wait_for(tried.wait(), 5)
            stats = self.pool.get_stats()
            # Between tries, the waiter does not hold a connection.
            self.assertEqual(stats['pool_size'] - stats['pool_available'], 1)
            self.assertFalse(entered.is_set())
        await asyncio.wait_for(waiter, 5)
        self.assertTrue(entered.is_set())

    async def test_a_scheduled_sync_skips_a_held_lock(self) -> None:
        self.repo.commit({'swarms/bump/workflow.toml': DEFINITION})
        await self.add()
        row = await self.swarms.source(self.org, 'acme-swarms')
        assert row is not None
        self.repo.commit(
            {'swarms/bump/workflow.toml': DEFINITION + '\n# new\n'}
        )
        ctx = sources.Context(
            await marketplaces.organization_readers(self.graph, self.org), []
        )
        async with self.swarms.source_lock(row['id']):
            await asyncio.wait_for(
                sources.sync(self.swarms, ctx, row, 'tester', wait=False), 5
            )
        after = await self.swarms.source(self.org, 'acme-swarms')
        assert after is not None
        self.assertEqual(after['head_sha'], row['head_sha'])

    async def test_more_syncs_than_connections_finish(self) -> None:
        self.repo.commit({'swarms/bump/workflow.toml': DEFINITION})
        names = [f'Acme {n}' for n in range(4)]
        for name in names:
            await self.add(name=name, path=f'swarms-{name[-1]}')
        self.repo.commit(
            {f'swarms-{n}/bump{n}/workflow.toml': DEFINITION for n in range(4)}
        )
        pool = psycopg_pool.AsyncConnectionPool(
            self.pool.conninfo, min_size=1, max_size=2, timeout=10, open=False
        )
        await pool.open()
        self.addAsyncCleanup(pool.close)
        store = swarms.SwarmStore(pool)
        ctx = sources.Context(
            await marketplaces.organization_readers(self.graph, self.org), []
        )
        rows = [await store.source(self.org, f'acme-{n}') for n in range(4)]
        await asyncio.wait_for(
            asyncio.gather(
                *(
                    sources.sync(store, ctx, row, 'tester')
                    for row in rows
                    if row
                )
            ),
            20,
        )
        for n in range(4):
            row = await store.source(self.org, f'acme-{n}')
            assert row is not None
            self.assertIsNone(row['sync_error'])
            self.assertEqual(row['head_sha'], self.repo.head)

    async def test_a_failed_save_writes_no_draft(self) -> None:
        self.repo.commit(
            {
                'swarms/a/workflow.toml': DEFINITION,
                'swarms/b/workflow.toml': DEFINITION,
            }
        )
        save = self.swarms.save_sourced

        async def fail_b(*args: typing.Any) -> typing.Any:
            if args[2] == 'b':
                raise RuntimeError('the save of b failed')
            return await save(*args)

        with mock.patch.object(self.swarms, 'save_sourced', fail_b):
            source = await self.add()
        self.assertIn('internal error', source['sync_error'])
        self.assertIsNone(source['head_sha'])
        # The draft of a is not kept: it commits with the checkpoint.
        self.assertIsNone(await self.swarms.get(self.org, 'a'))
        source = await self.sync()
        self.assertIsNone(source['sync_error'])
        self.assertEqual(source['swarm_count'], 2)

    async def test_a_sync_error_has_no_credential(self) -> None:
        self.repo.fail = True
        self.repo.error = (
            'GET https://user:secret@github.com/acme?token=t1#x failed'
        )
        source = await self.add()
        for leak in ('secret', 'user', 't1'):
            self.assertNotIn(leak, source['sync_error'])
        response = await self.client.post(
            self.sources + '/test', json={'repository_url': URL}
        )
        self.assertEqual(response.status_code, 502, response.text)
        self.assertNotIn('secret', response.text)

    async def test_the_url_carries_no_credential(self) -> None:
        for url in (
            'http://github.com/acme/swarms',
            'https://user@github.com/acme/swarms',
            'https://user:secret@github.com/acme/swarms',
            'https://github.com/acme/swarms?token=t1',
            'https://github.com/acme/swarms#t1',
        ):
            with self.subTest(url=url):
                response = await self.client.post(
                    self.sources + '/test', json={'repository_url': url}
                )
                self.assertEqual(response.status_code, 422, response.text)

    async def test_a_swarm_of_imbi_keeps_its_slug(self) -> None:
        response = await self.create_swarm()
        self.assertEqual(response.status_code, 201, response.text)
        self.repo.commit({'swarms/bump/workflow.toml': DEFINITION})
        source = await self.add()
        (found,) = source['directories']
        self.assertEqual(found['result'], 'slug_in_use')
        self.assertIn('not of this source', found['errors'][0])

    async def test_a_slug_in_use_is_tried_again(self) -> None:
        response = await self.create_swarm()
        self.assertEqual(response.status_code, 201, response.text)
        self.repo.commit({'swarms/bump/workflow.toml': DEFINITION})
        await self.add()
        response = await self.client.delete(f'{self.base}/bump')
        self.assertEqual(response.status_code, 204, response.text)
        # The same commit: the directory is read again.
        (found,) = (await self.sync())['directories']
        self.assertEqual(found['result'], 'new')
        self.assertEqual(found['errors'], [])

    async def test_two_directories_with_one_slug_save_nothing(self) -> None:
        self.repo.commit(
            {
                'swarms/Bump/workflow.toml': DEFINITION,
                'swarms/bump/workflow.toml': DEFINITION,
            }
        )
        source = await self.add()
        self.assertEqual(source['swarm_count'], 0)
        self.assertEqual(
            sorted(d['path'] for d in source['directories']),
            ['swarms/Bump', 'swarms/bump'],
        )
        for found in source['directories']:
            self.assertIsNone(found['result'])
            self.assertIn('another directory', found['errors'][0])
        # When one is removed, the other, with the same tree, is saved.
        self.repo.commit({'swarms/bump/workflow.toml': DEFINITION})
        (found,) = (await self.sync())['directories']
        self.assertEqual(found['result'], 'new')
        self.assertEqual(found['errors'], [])

    async def test_a_legacy_directory_takes_no_slug(self) -> None:
        self.repo.commit(
            {
                'swarms/Bump/workflow.toml': DEFINITION,
                'swarms/bump/config.toml': DEFINITION,
            }
        )
        source = await self.add()
        found = {d['path']: d for d in source['directories']}
        self.assertEqual(found['swarms/Bump']['result'], 'new')
        self.assertIn('rename it', found['swarms/bump']['errors'][0])

    async def test_test_saves_nothing(self) -> None:
        self.repo.commit({'swarms/bump/workflow.toml': DEFINITION})
        response = await self.client.post(
            self.sources + '/test',
            json={'repository_url': URL, 'path': '/swarms/'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['directories'][0]['slug'], 'bump')
        self.assertEqual((await self.client.get(self.base + '/')).json(), [])

        response = await self.client.post(
            self.sources + '/test',
            json={'repository_url': URL, 'path': 'missing'},
        )
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'source_unreadable'
        )

    async def test_path_and_permission(self) -> None:
        for path in ('a/../b', 'teams\x00swarms'):
            response = await self.client.post(
                self.sources + '/test',
                json={'repository_url': URL, 'path': path},
            )
            self.assertEqual(response.status_code, 422, response.text)
        for body in (
            {'ref': 'ma\x00in'},
            {'name': 'Acme\x00', 'slug': 'acme'},
        ):
            response = await self.client.post(
                self.sources + '/',
                json={
                    'name': 'Acme swarms',
                    'repository_url': URL,
                    'owner_team': self.team_id,
                    'agent': 'triage',
                }
                | body,
            )
            self.assertEqual(response.status_code, 422, response.text)
        self.permissions -= {'swarm_source:write'}
        response = await self.client.post(
            self.sources + '/test', json={'repository_url': URL}
        )
        self.assertEqual(response.status_code, 403, response.text)

    async def test_remove_leaves_the_swarms(self) -> None:
        self.repo.commit({'swarms/bump/workflow.toml': DEFINITION})
        await self.add()
        response = await self.client.delete(f'{self.sources}/acme-swarms')
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(len(await self.versions('bump')), 1)
        # A swarm of a removed source can be deleted.
        response = await self.client.delete(f'{self.base}/bump')
        self.assertEqual(response.status_code, 204, response.text)

    async def test_a_removed_source_saves_nothing(self) -> None:
        self.repo.commit({'swarms/bump/workflow.toml': DEFINITION})
        await self.add()
        source = await self.swarms.source(self.org, 'acme-swarms')
        assert source is not None
        await self.swarms.delete_source(self.org, 'acme-swarms')
        # A sync that read the source before the removal writes nothing.
        async with self.pool.connection() as conn:
            result = await self.swarms.save_sourced(
                conn,
                source,
                'late',
                swarms.Version({'name': 'Late'}, {}, 'tester'),
                {
                    'url': URL,
                    'commit_sha': 'a' * 40,
                    'path': 'swarms/late',
                    'tree_sha': 'b' * 40,
                    'size': 10,
                },
            )
        self.assertEqual(result, ('source_gone', None))
        self.assertIsNone(await self.swarms.get(self.org, 'late'))


class VersionTests(SourceTestCase):
    async def test_activation_validates_with_the_current_config(
        self,
    ) -> None:
        """A sync keeps the result of an unchanged tree, so it does not
        see a marketplace that is no longer allowed; the activation
        does."""
        config = platform.AgentPlatformConfig(allowed_marketplaces=['ours'])
        load = mock.AsyncMock(return_value=(1, config))
        patcher = mock.patch.object(platform, 'load', load)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.repo.commit(
            {
                'swarms/bump/workflow.toml': DEFINITION
                + '[plugins.enabled_plugins]\n"tool@ours" = true\n'
            }
        )
        source = await self.add()
        self.assertEqual(source['directories'][0]['result'], 'new')

        load.return_value = (2, platform.AgentPlatformConfig())
        response = await self.activate('bump', 1)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'invalid_definition'
        )

    async def test_an_active_version_runs_with_no_git_read(self) -> None:
        """A run of an active version reads no git: a git outage must
        not stop it. Activation validated the files."""
        self.repo.commit({'swarms/bump/workflow.toml': DEFINITION})
        await self.add()
        response = await self.activate('bump', 1)
        self.assertEqual(response.status_code, 200, response.text)
        with mock.patch.object(
            sources, 'paths', side_effect=AssertionError('git read')
        ) as paths:
            response = await self.start()
        paths.assert_not_called()
        self.assertEqual(response.status_code, 201, response.text)

    async def test_diff_marks_new_capabilities(self) -> None:
        self.repo.commit(
            {
                'swarms/bump/workflow.toml': DEFINITION,
                'swarms/bump/prompts/a.md': 'one',
            }
        )
        await self.add()
        response = await self.activate('bump', 1)
        self.assertEqual(response.status_code, 200, response.text)
        shell = (
            DEFINITION + '[[actions]]\nname = "x"\ntype = "shell"\n'
            'command = "make"\n'
        )
        self.repo.commit(
            {
                'swarms/bump/workflow.toml': shell,
                'swarms/bump/prompts/a.md': 'two',
                'swarms/bump/prompts/b.md': 'new\n',
            }
        )
        await self.sync()
        response = await self.client.get(f'{self.base}/bump/versions/2/diff')
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['base_version'], 1)
        self.assertEqual(
            [(f['path'], f['status']) for f in body['files']],
            [
                ('workflow.toml', 'changed'),
                ('prompts/a.md', 'changed'),
                ('prompts/b.md', 'added'),
            ],
        )
        self.assertIn('+command = "make"', body['files'][0]['diff'])
        # Lines with no newline at the end stay separate.
        self.assertIn(
            '-one\n\\ No newline at end of file\n+two\n'
            '\\ No newline at end of file\n',
            body['files'][1]['diff'],
        )
        self.assertEqual(
            body['capabilities'],
            [{'label': 'Runs the shell command make', 'new': True}],
        )
        # An explicit base that is the version itself shows no change.
        response = await self.client.get(
            f'{self.base}/bump/versions/2/diff', params={'base': 2}
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['base_version'], 2)
        self.assertEqual(body['files'], [])
        self.assertFalse(any(c['new'] for c in body['capabilities']))

    async def test_a_binary_file_stays_binary(self) -> None:
        png = b'\x89PNG\r\n\x1a\n\xff\x00'
        self.repo.commit(
            {
                'swarms/bump/workflow.toml': DEFINITION,
                'swarms/bump/logo.png': png,
            }
        )
        await self.add()
        response = await self.client.get(f'{self.base}/bump/versions/1/export')
        self.assertEqual(response.status_code, 200, response.text)
        with tarfile.open(fileobj=io.BytesIO(response.content)) as archive:
            member = archive.extractfile('bump/logo.png')
            assert member is not None
            self.assertEqual(member.read(), png)
        # An editable swarm keeps its files as text.
        response = await self.client.post(
            f'{self.base}/bump/duplicate', json={'slug': 'bump-copy'}
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn('not UTF-8 text', response.text)

        self.assertEqual((await self.activate('bump', 1)).status_code, 200)
        self.repo.commit(
            {
                'swarms/bump/workflow.toml': DEFINITION,
                'swarms/bump/logo.png': png + b'\x01',
            }
        )
        await self.sync()
        response = await self.client.get(f'{self.base}/bump/versions/2/diff')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json()['files'],
            [
                {
                    'path': 'logo.png',
                    'status': 'changed',
                    'diff': 'Binary files a/logo.png and b/logo.png differ\n',
                }
            ],
        )

    async def test_diff_shows_a_mode_change(self) -> None:
        files: dict[str, str | bytes] = {
            'swarms/bump/workflow.toml': DEFINITION,
            # Binary: a mode-only change shows no content change.
            'swarms/bump/run.sh': b'\xffmake\n',
        }
        self.repo.commit(files)
        await self.add()
        self.assertEqual((await self.activate('bump', 1)).status_code, 200)
        self.repo.modes['swarms/bump/run.sh'] = '100755'
        self.repo.commit(files)
        source = await self.sync()
        self.assertEqual(source['directories'][0]['version'], 2)
        response = await self.client.get(f'{self.base}/bump/versions/2/diff')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json()['files'],
            [
                {
                    'path': 'run.sh',
                    'status': 'changed',
                    'diff': 'old mode 100644\nnew mode 100755\n',
                }
            ],
        )

    async def test_duplicate_as_editable(self) -> None:
        self.repo.commit(
            {
                'swarms/bump/workflow.toml': DEFINITION,
                'swarms/bump/prompts/a.md': 'Do it.',
            }
        )
        await self.add()
        response = await self.client.post(
            f'{self.base}/bump/duplicate',
            json={'slug': 'bump-copy', 'name': 'Bump Copy'},
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['origin'], 'imbi')
        response = await self.client.get(f'{self.base}/bump-copy/versions/1')
        self.assertEqual(
            [(f['path'], f['content']) for f in response.json()['files']],
            [('prompts/a.md', 'Do it.')],
        )
        self.assertEqual(response.json()['definition']['name'], 'Bump Copy')
        # The export of a sourced version has its files in git.
        response = await self.client.get(f'{self.base}/bump/versions/1/export')
        self.assertEqual(response.status_code, 200, response.text)
        with tarfile.open(fileobj=io.BytesIO(response.content)) as archive:
            self.assertEqual(
                sorted(archive.getnames()),
                ['bump/prompts/a.md', 'bump/workflow.toml'],
            )
        response = await self.client.post(
            f'{self.base}/bump/duplicate', json={'slug': 'bump-copy'}
        )
        self.assertEqual(response.status_code, 409, response.text)

    async def test_duplicate_copies_the_description_of_the_version(
        self,
    ) -> None:
        for text in ('Stable', 'Next'):
            self.repo.commit(
                {
                    'swarms/bump/workflow.toml': f'description = "{text}"\n'
                    + DEFINITION
                }
            )
            await (self.sync() if text == 'Next' else self.add())
        response = await self.client.post(
            f'{self.base}/bump/duplicate',
            json={'slug': 'bump-copy', 'version': 1},
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['description'], 'Stable')
        response = await self.client.get(f'{self.base}/bump-copy/versions/1')
        self.assertEqual(
            response.json()['definition']['description'], 'Stable'
        )

    async def test_duplicate_refuses_a_file_that_an_edit_refuses(
        self,
    ) -> None:
        self.repo.commit(
            {
                'swarms/bump/workflow.toml': DEFINITION,
                'swarms/bump/prompts/a\\b.md': 'Do it.',
                'swarms/nul/workflow.toml': DEFINITION,
                'swarms/nul/prompts/a.md': 'Do\x00it.',
            }
        )
        await self.add()
        for slug in ('bump', 'nul'):
            with self.subTest(slug=slug):
                response = await self.client.post(
                    f'{self.base}/{slug}/duplicate',
                    json={'slug': f'{slug}-copy'},
                )
                self.assertEqual(response.status_code, 422, response.text)


class HelperTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_failed_read_cancels_the_others(self) -> None:
        started: list[int] = []
        sibling_started = asyncio.Event()
        sibling_done = asyncio.Event()

        async def read(n: int) -> int:
            started.append(n)
            if n == 0:
                await sibling_started.wait()
                raise sources.SyncError('no')
            try:
                sibling_started.set()
                await asyncio.sleep(10)
            finally:
                if n == 1:
                    sibling_done.set()
            return n

        with self.assertRaises(sources.SyncError):
            await sources._gather(read(n) for n in range(20))
        # The read that started was cancelled and finished first.
        self.assertTrue(sibling_done.is_set())
        # The reads that waited for the semaphore did not start.
        self.assertLess(len(started), 20)
        self.assertEqual(await sources._gather(read(n) for n in ()), [])

    def test_a_symbolic_link_is_an_error(self) -> None:
        found = sources.SourceDirectory(
            path='s/bump', slug='bump', tree_sha='t'
        )
        files = [
            base.TreeEntry(path='s/bump/workflow.toml', type='blob', sha='a'),
            base.TreeEntry(
                path='s/bump/prompts', type='blob', sha='b', mode='120000'
            ),
        ]
        self.assertEqual(
            sources._check(found, files).errors,
            ['s/bump/prompts: the file is a symbolic link'],
        )

    def test_lines_split_at_lf_only(self) -> None:
        self.assertEqual(
            sources._lines('one\u2028two\nthree'.encode()),
            ['one\u2028two\n', 'three'],
        )
