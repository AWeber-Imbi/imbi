"""Tests for the agent memory endpoints (ADR 0036), against the live
Postgres that ``root:services`` boots."""

import io
import typing
import zipfile
from unittest import mock

import httpx

from apps.api.tests.endpoints import test_agent_tasks
from imbi.api import memory, model_calls, orphan_purge, preferences
from imbi.api.maintenance import operations
from imbi.api.memory import files, subjects, sweeper
from imbi.common import relational
from imbi.common.graph import embeddings

ALL = frozenset(f'memory:{action}' for action in ('read', 'write', 'admin'))


def text(body: str = 'Text', description: str = 'A thing.') -> str:
    return f'---\ntype: Reference\ndescription: {description}\n---\n\n{body}\n'


class MemoryTestCase(test_agent_tasks.AgentTaskTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.permissions |= ALL
        await memory.initialize()
        self.addAsyncCleanup(self._purge)
        self.embed_with(
            lambda texts, _=None: [[1.0] + [0.0] * 383] * len(texts)
        )
        self.file = f'projects/{self.project_id}/releases.md'
        self.preferences = f'people/{self.email}/preferences.md'

    def embed_with(self, embed: typing.Any) -> None:
        patcher = mock.patch.object(embeddings, 'embed', embed)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _purge(self) -> None:
        async with self.pool.connection() as conn:
            for org in (self.org, self.other_org):
                await memory.purge(conn, org, '')

    def path(self, path: str = '', org: str | None = None) -> str:
        return f'/organizations/{org or self.org}/memory/{path}'

    async def put(
        self,
        path: str,
        content: str | None = None,
        version: int | None = None,
        org: str | None = None,
    ) -> httpx.Response:
        return await self.client.put(
            self.path('file', org),
            params={'path': path},
            json={'content': content or text(), 'version': version},
        )

    async def made(self, *args: typing.Any) -> dict[str, typing.Any]:
        response = await self.put(*args)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def get(
        self, route: str = '', **params: typing.Any
    ) -> httpx.Response:
        return await self.client.get(self.path(route), params=params)

    async def found(self, route: str = '', **params: typing.Any) -> typing.Any:
        response = await self.get(route, **params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def revert(self, path: str, version: int) -> httpx.Response:
        return await self.client.post(
            self.path('revert'), json={'path': path, 'version': version}
        )

    async def agent_edit(
        self,
        path: str,
        content: str,
        version: int | None = None,
        trust: typing.Any = 'agent',
    ) -> None:
        await memory.edit(
            self.graph,
            self.org,
            path,
            lambda _: content,
            memory.Author('triage', trust, {'kind': 'agent'}),
            version,
        )

    async def files(self, org: str) -> list[str]:
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT path FROM memory.files WHERE organization_id = %s',
                (org,),
            )
            return [path for (path,) in await cursor.fetchall()]


class CrudTests(MemoryTestCase):
    async def test_round_trip(self) -> None:
        made = await self.made(self.file)
        self.assertEqual(made['version'], 1)
        self.assertEqual(made['title'], 'Releases')
        self.assertEqual(made['trust'], 'member')
        self.assertEqual(made['author'], self.email)
        self.assertEqual(await self.found('file', path=self.file), made)
        listed = await self.found(folder=f'projects/{self.project_id}')
        self.assertEqual([f['path'] for f in listed['files']], [self.file])
        self.assertIn('[Releases](releases.md) - A thing.', listed['index'])

    async def test_stale_write(self) -> None:
        await self.made(self.file)
        self.assertEqual((await self.put(self.file)).status_code, 409)
        self.assertEqual((await self.put(self.file, None, 2)).status_code, 409)
        self.assertEqual(
            (await self.put('org/new.md', None, 1)).status_code, 409
        )
        made = await self.made(self.file, text('New'), 1)
        self.assertEqual(made['version'], 2)
        # An edit that changes nothing makes no revision.
        made = await self.made(self.file, text('New'), 2)
        self.assertEqual(made['version'], 2)

    async def test_refuses(self) -> None:
        for path, content in (
            ('org/index.md', None),
            ('projects/nope/a.md', None),
            ('people/nobody@example.com/a.md', None),
            (self.file, 'no frontmatter'),
            (self.file, text('password: hunter2')),
        ):
            with self.subTest(path=path, content=content):
                response = await self.put(path, content)
                self.assertEqual(response.status_code, 422, response.text)

    async def _team_gone(self) -> tuple[str, str]:
        """Return a stored path of a team that goes, and the id of a new
        team that has the id of the old team as its slug."""
        gone = f'gone-{self.team_id}'
        await self.graph.execute(
            'MATCH (o:Organization {{id: {org}}})'
            ' CREATE (t:Team {{id: {id}, slug: {id}, name: {id}}})'
            '-[:BELONGS_TO]->(o) RETURN t.id AS id',
            {'org': self.org, 'id': gone},
            ['id'],
        )
        stored, _ = await subjects.resolve(
            self.graph, self.org, f'teams/{gone}/a.md'
        )
        # The team goes, and a new team has its id as the slug.
        await self.graph.execute(
            'MATCH (t:Team {{id: {id}}}) SET t.id = {new} RETURN t.id AS id',
            {'id': gone, 'new': f'new-{gone}'},
            ['id'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (t:Team {{id: {id}}}) DETACH DELETE t RETURN 1 AS ok',
            {'id': f'new-{gone}'},
            ['ok'],
        )
        return stored, f'new-{gone}'

    async def test_a_stored_path_resolves_by_id_only(self) -> None:
        stored, new = await self._team_gone()
        with self.assertRaises(files.Invalid):
            await subjects.resolve(self.graph, self.org, stored, by_id=True)
        self.assertEqual(
            (await subjects.resolve(self.graph, self.org, stored))[0],
            f'teams/{new}/a.md',
        )

    async def test_read_by_id_does_not_use_the_slug(self) -> None:
        stored, _ = await self._team_gone()
        with self.assertRaises(files.Invalid):
            await memory.read(self.graph, self.org, stored, by_id=True)
        self.assertIsNone(await memory.read(self.graph, self.org, stored))

    async def test_slug_change_keeps_the_memory(self) -> None:
        await self.made(self.file)
        await self.graph.execute(
            'MATCH (p:Project {{id: {id}}}) SET p.slug = {slug}'
            ' RETURN p.id AS id',
            {'id': self.project_id, 'slug': f'new-{self.project_id}'},
            ['id'],
        )
        path = f'projects/new-{self.project_id}/releases.md'
        self.assertEqual((await self.found('file', path=path))['path'], path)
        self.assertEqual(
            [f['path'] for f in (await self.found())['files']], [path]
        )

    async def test_delete_and_revert(self) -> None:
        made = await self.made(self.file)
        for version, status in ((5, 409), (1, 204), (1, 404)):
            response = await self.client.delete(
                self.path('file'),
                params={'path': self.file, 'version': version},
            )
            self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(
            (await self.get('file', path=self.file)).status_code, 404
        )
        self.assertEqual((await self.found())['files'], [])
        response = await self.revert(self.file, 2)
        self.assertEqual(response.json()['content'], made['content'])
        self.assertEqual(response.json()['version'], 3)

    async def test_revisions_and_revert(self) -> None:
        await self.made(self.file, text('one\ntwo'))
        await self.agent_edit(self.file, text('one\nwrong'), 1)
        await self.agent_edit(self.file, text('one\nworse'), 2)
        found = await self.found('revisions', path=self.file)
        self.assertEqual([r['version'] for r in found], [3, 2, 1])
        self.assertEqual(
            (found[1]['author'], found[1]['trust']), ('triage', 'agent')
        )
        self.assertIn('-two\n+wrong', found[1]['diff'])
        older = await self.found('revisions', path=self.file, before=2)
        self.assertEqual([r['version'] for r in older], [1])
        response = await self.revert(self.file, 2)
        self.assertEqual(response.status_code, 409, response.text)
        response = await self.revert(self.file, 3)
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.revert(self.file, 2)
        self.assertEqual(response.json()['content'], text('one\ntwo'))
        # The line has the trust that it had.
        self.assertEqual(response.json()['trust'], 'member')
        self.assertEqual((await self.revert(self.file, 9)).status_code, 404)

    async def test_revert_writes_the_subject_that_it_read(self) -> None:
        # A second lookup of the slug can find another subject.
        await self.made(self.file)
        with mock.patch.object(
            subjects, 'resolve', wraps=subjects.resolve
        ) as resolve:
            await memory.revert(
                self.graph,
                self.org,
                self.file,
                1,
                memory.Author(self.email, 'member', {'kind': 'person'}),
            )
        resolve.assert_called_once()

    async def test_revert_of_a_create_deletes(self) -> None:
        await self.made(self.file)
        response = await self.revert(self.file, 1)
        self.assertIsNone(response.json())

    async def test_a_new_create_keeps_the_trust(self) -> None:
        await self.agent_edit(
            self.file, text('From outside'), None, 'external'
        )
        await memory.edit(
            self.graph,
            self.org,
            self.file,
            lambda _: None,
            memory.Author('triage', 'agent', {'kind': 'agent'}),
            1,
        )
        await self.agent_edit(self.file, text('From outside'))
        found = await self.found('file', path=self.file)
        self.assertEqual(found['line_trust'][-1], 'external')

    async def test_a_purge_of_one_file_leaves_the_others(self) -> None:
        await self.made('org/a.md')
        await self.made('org/a.md.md')
        response = await self.client.delete(
            self.path(), params={'folder': 'org/a.md'}
        )
        self.assertEqual(response.status_code, 204)
        self.assertEqual(await self.files(self.org), ['org/a.md.md'])

    async def test_organizations_are_separate(self) -> None:
        await self.made('org/a.md')
        response = await self.client.get(self.path(org=self.other_org))
        self.assertEqual(response.json()['files'], [])
        response = await self.client.get(self.path(org=self.foreign_org))
        self.assertEqual(response.status_code, 403)
        response = await self.put(
            f'projects/{self.project_id}/a.md', org=self.other_org
        )
        self.assertEqual(response.status_code, 422)

    async def test_export(self) -> None:
        await self.made(self.file)
        response = await self.get('export')
        bundle = zipfile.ZipFile(io.BytesIO(response.content))
        self.assertEqual(
            set(bundle.namelist()),
            {
                'index.md',
                f'projects/{self.project_id}/index.md',
                self.file,
            },
        )
        self.assertIn(b'okf_version: "0.3"', bundle.read('index.md'))
        self.assertIn(
            f'by: human:{self.email}'.encode(), bundle.read(self.file)
        )


class AccessTests(MemoryTestCase):
    async def test_own_folder_needs_no_permission(self) -> None:
        self.permissions -= ALL
        made = await self.made(self.preferences)
        self.assertEqual(made['trust'], 'person')
        await self.agent_edit(f'people/{self.email}/time-off.md', text())
        listed = await self.found()
        self.assertEqual(len(listed['files']), 2)
        response = await self.revert(f'people/{self.email}/time-off.md', 1)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            (await self.revert(self.preferences, 1)).status_code, 200
        )
        response = await self.put(f'people/{self.email}/time-off.md')
        self.assertEqual(response.status_code, 403)

    async def test_permissions(self) -> None:
        await self.made(self.file)
        await self.make_agent()
        for held, path, status in (
            (ALL, f'people/{self.member}/preferences.md', 403),
            (ALL - {'memory:write'}, self.file, 403),
            (ALL - {'memory:admin'}, 'agents/triage/a.md', 403),
            (ALL, 'agents/triage/a.md', 200),
            (ALL, f'people/{self.member}/time-off.md', 200),
        ):
            self.permissions = (self.permissions - ALL) | held
            with self.subTest(path=path, held=held):
                response = await self.put(
                    path, text('x'), 1 if path == self.file else None
                )
                self.assertEqual(response.status_code, status, response.text)
        self.permissions -= ALL
        for route in ('file', 'revisions'):
            response = await self.get(route, path=self.file)
            self.assertEqual(response.status_code, 403)
        response = await self.get(folder='org')
        self.assertEqual(response.status_code, 403)
        response = await self.get(
            'search', q='x', folder=f'people/{self.member}'
        )
        self.assertEqual(response.status_code, 403)

    async def test_the_store_guards_preferences(self) -> None:
        for trust in ('agent', 'member', 'external'):
            with self.subTest(trust=trust), self.assertRaises(files.Invalid):
                await self.agent_edit(self.preferences, text(), None, trust)
        await self.agent_edit(self.preferences, text(), None, 'person')

    async def test_service_account_cannot_write(self) -> None:
        await self.act_as_service_account(member=True)
        self.assertEqual((await self.put('org/a.md')).status_code, 403)

    async def test_purge(self) -> None:
        await self.made(self.file, text('one'))
        await self.made(self.file, text('two'), 1)
        self.permissions -= {'memory:admin'}
        route, params = self.path(), {'folder': self.file}
        response = await self.client.delete(route, params=params)
        self.assertEqual(response.status_code, 403)
        self.permissions |= ALL
        response = await self.client.delete(route, params=params)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(await self.found('revisions', path=self.file), [])
        response = await self.client.delete(route, params=params)
        self.assertEqual(response.status_code, 404)
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT count(*) FROM public.embeddings'
                " WHERE node_label = 'MemoryFile'"
                " AND split_part(node_id, '@', 1) NOT IN"
                ' (SELECT id::text FROM memory.files)'
            )
            self.assertEqual(await cursor.fetchone(), (0,))


class SweepTests(MemoryTestCase):
    async def test_expired_lines(self) -> None:
        await self.made(
            self.file, text('Out (until 2020-01-01)\nIn (until 2999-01-01)')
        )
        self.assertGreaterEqual(await sweeper.remove_expired(self.graph), 1)
        found = await self.found('file', path=self.file)
        self.assertEqual(found['content'], text('In (until 2999-01-01)'))
        self.assertEqual(found['source']['kind'], 'system')
        # The other lines keep their trust.
        self.assertEqual(found['trust'], 'member')

    async def test_deleted_subjects(self) -> None:
        await relational.initialize_deleted_organizations()
        await self.made('org/a.md')
        await self.made(self.file)
        await self.graph.execute(
            'MATCH (p:Project {{id: {id}}}) DETACH DELETE p RETURN 1 AS ok',
            {'id': self.project_id},
            ['ok'],
        )
        self.assertEqual(len((await self.found())['files']), 1)
        for grace, left in ((1, 2), (0, 1)):
            await orphan_purge._purge_memory(self.graph, grace)
            self.assertEqual(len(await self.files(self.org)), left)


class PlatformTests(MemoryTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await preferences.initialize()
        await model_calls.initialize()

    async def test_delete_user_removes_their_memory(self) -> None:
        await self.made(f'people/{self.member}/time-off.md')
        await self.made('org/a.md')
        self.permissions.add('user:delete')
        response = await self.client.delete(f'/users/{self.member}')
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(await self.files(self.org), ['org/a.md'])

    async def test_delete_organization_removes_its_memory(self) -> None:
        await self.made('org/a.md', None, None, self.other_org)
        self.permissions.add('organization:delete')
        response = await self.client.delete(f'/organizations/{self.other_org}')
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(await self.files(self.other_org), [])

    async def test_search_reindex(self) -> None:
        await self.made('org/a.md')
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT id::text FROM memory.files WHERE organization_id = %s',
                (self.org,),
            )
            (file_id,) = await cursor.fetchone() or ('',)
            await conn.execute(
                'DELETE FROM public.embeddings'
                " WHERE node_label = 'MemoryFile'"
                " AND split_part(node_id, '@', 1) = %s",
                (file_id,),
            )
        self.assertEqual(await self.found('search', q='Text'), [])
        items = [
            item
            for item in await operations.enumerate_embeddable_nodes(self.graph)
            if item.startswith('MemoryFile') and item.endswith(file_id)
        ]
        self.assertEqual(len(items), 1)
        for item in items:
            await operations.execute_search_reindex(
                self.graph, mock.Mock(), item, ctx=mock.Mock()
            )
        self.assertEqual(len(await self.found('search', q='Text')), 1)

    async def test_search_has_no_text_of_another_version(self) -> None:
        await self.agent_edit(
            self.file, text('From outside'), None, 'external'
        )
        self.assertEqual(len(await self.found('search', q='outside')), 1)
        # The reindex fails, so the search text is of version 1.
        with mock.patch.object(
            memory, 'reindex', mock.AsyncMock(return_value=False)
        ):
            await self.made(self.file, text('Mine'), 1)
        self.assertEqual(await self.found('search', q='outside'), [])


#: ``(path, description, text)`` of each file, and the questions with the
#: file that answers each one (ADR 0036).
CORPUS = (
    (
        'org/testing.md',
        'How to run the tests of a Python service.',
        'Start the containers with `just services`, then run `uv run pytest`.',
    ),
    (
        'org/release-steps.md',
        'Who releases, and when.',
        'Only the platform team ships to production. Never on a Friday.',
    ),
    (
        'org/hosts.md',
        'Where the databases run.',
        'The primary is db-prod-7.example.net and the replica is'
        ' db-prod-9.example.net.',
    ),
    (
        'org/incident-notes.md',
        'What past incidents taught us.',
        'T-20400: the queue filled because the consumer stopped. Restart the'
        ' worker first.',
    ),
    (
        'org/schema.md',
        'Where the database schema is.',
        'The migrations are in the `ledger-schema` repository. Call'
        ' `apply_ledger_patch` to add a column.',
    ),
    (
        'org/style.md',
        'How we write documents.',
        'Short sentences. One idea in each. No idioms.',
    ),
    (
        'org/time-off.md',
        'Who is away.',
        'Robin is on vacation in the second half of August.',
    ),
)
QUESTIONS = (
    ('how do I run unit tests', 'org/testing.md'),
    ('who can deploy to prod', 'org/release-steps.md'),
    ('is it safe to ship at the end of the week', 'org/release-steps.md'),
    ('db-prod-9.example.net', 'org/hosts.md'),
    ('T-20400', 'org/incident-notes.md'),
    ('messages pile up and nothing reads them', 'org/incident-notes.md'),
    ('apply_ledger_patch', 'org/schema.md'),
    ('how to change a table', 'org/schema.md'),
    ('writing guidelines', 'org/style.md'),
    ('who is on holiday in summer', 'org/time-off.md'),
)


class SearchTests(MemoryTestCase):
    async def test_words(self) -> None:
        """With equal vectors, only the words decide."""
        await self.made('org/a.md', text('The host is db-prod-7.'))
        await self.made('org/b.md', text('Nothing here.'))
        await self.made(self.file, text('Also db-prod-7.'))
        found = await self.found('search', q='db-prod-7', folder='org')
        self.assertEqual(found[0]['path'], 'org/a.md')
        self.assertIn('db-prod-7', found[0]['text'])
        self.assertNotIn(self.file, [f['path'] for f in found])

    async def test_questions(self) -> None:
        """The search must not get worse. See ADR 0036."""
        self.enterContext(mock.patch.object(embeddings, 'embed', REAL_EMBED))
        try:
            REAL_EMBED(['warm'])
        except Exception as err:  # noqa: BLE001
            self.skipTest(f'The embedding model is not available: {err}')
        for path, description, body in CORPUS:
            await self.made(path, text(body, description))
        ranks: dict[str, int] = {}
        for question, path in QUESTIONS:
            found = await self.found('search', q=question)
            ranks[question] = [f['path'] for f in found].index(path) + 1
        # Raise these limits when a change makes the search better.
        self.assertLessEqual(max(ranks.values()), 3, ranks)
        self.assertGreaterEqual(list(ranks.values()).count(1), 8, ranks)

    async def test_similar(self) -> None:
        await self.made('org/a.md')
        for path, near in (('org/a.md', None), (self.file, 'org/a.md')):
            with self.subTest(path=path):
                self.assertEqual(
                    await memory.similar(
                        self.graph, self.org, ['org/'], path, 'Text'
                    ),
                    near,
                )


REAL_EMBED = embeddings.embed
