"""Tests for the routes of the memory_read and memory_edit steps."""

import typing
import uuid
from unittest import mock

import httpx
from psycopg.types import json as pg_json

from apps.api.tests.endpoints import test_workflow_runs
from imbi.api import memory, models, workflows
from imbi.api.auth import organizations, permissions
from imbi.api.endpoints import memory as memory_endpoints
from imbi.api.workflows import memory_steps
from imbi.common.graph import embeddings

TEXT = '---\ntype: Reference\ndescription: Sample.\n---\n\nOne\n'


class WorkflowMemoryTests(test_workflow_runs.WorkflowRunTestCase):
    """A run of a workflow whose step ``make`` the tests write."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await memory.initialize()
        self.addAsyncCleanup(self._purge)
        patcher = mock.patch.object(
            embeddings,
            'embed',
            lambda texts, _=None: [[1.0] + [0.0] * 383] * len(texts),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        engine = permissions.AuthContext(
            service_account=models.ServiceAccount(
                slug='imbi-workflows', display_name='Imbi Workflows'
            ),
            auth_method='client_credentials',
        )
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = lambda: engine
        overrides[organizations.member_org_id] = lambda: self.org
        self.agent = 'triage'
        await self.new_workflow()

    async def new_workflow(
        self, params: dict[str, typing.Any] | None = None
    ) -> None:
        """Make a workflow whose step ``make`` has ``params``, and a
        run of it."""
        self.slug = f'mem-{uuid.uuid4().hex[:8]}'
        await self.store.create(
            self.org,
            self.slug,
            workflows.Definition(
                name='Notes',
                description='',
                owner_team_id=self.team,
                graph={
                    'nodes': [
                        test_workflow_runs._node('start', 'manual'),
                        test_workflow_runs._node(
                            'make', 'memory_edit', params
                        ),
                    ],
                    'edges': [
                        {'source': 'start', 'port': 0, 'target': 'make'}
                    ],
                },
                settings={},
                validation={'issues': []},
                author=self.email,
            ),
        )
        await self.store.activate(self.org, self.slug, 1, self.email, [])
        await self.new_run()

    async def new_run(
        self,
        origin_kind: str = 'human',
        origin: dict[str, typing.Any] | None = None,
    ) -> None:
        workflow = await self.store.get(self.org, self.slug)
        assert workflow is not None
        run, _ = await self.runs.create(
            workflows.NewRun(
                organization_id=self.org,
                workflow_id=workflow['id'],
                version=1,
                trigger_node_id='start',
                origin_kind=origin_kind,
                origin_id=self.email,
                origin=origin or {'kind': 'human', 'user': self.email},
                idempotency_key=None,
                payload={},
                concurrency_key=None,
                activated_by=self.email,
            )
        )
        self.run_id = str(run['id'])
        self.step_url = (
            f'{self.base}/{self.slug}/runs/{self.run_id}/steps/make/'
        )

    async def _purge(self) -> None:
        async with self.pool.connection() as conn:
            await memory.purge(conn, self.org, '')

    async def call(
        self,
        node_type: str,
        key: str | None = None,
        route: str | None = None,
        **params: typing.Any,
    ) -> httpx.Response:
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM workflow_runtime.step_runs WHERE run_id = %s',
                (self.run_id,),
            )
            await conn.execute(
                'INSERT INTO workflow_runtime.step_runs (run_id, node_id,'
                ' node_key, node_type, title, status, input)'
                " VALUES (%s, 'make', 'make', %s, 'Make', 'running', %s)",
                (self.run_id, node_type, pg_json.Jsonb(params)),
            )
        return await self.client.post(
            self.step_url + (route or node_type.replace('_', '-')),
            headers={'Idempotency-Key': key or uuid.uuid4().hex},
        )

    async def edit(self, **params: typing.Any) -> dict[str, typing.Any]:
        response = await self.call('memory_edit', **params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def refused(self, node_type: str, **params: typing.Any) -> str:
        response = await self.call(node_type, **params)
        self.assertEqual(response.status_code, 422, response.text)
        detail = response.json()['detail']
        self.assertIn(detail['error'], ('memory_refused', 'memory_not_found'))
        return detail['message']

    async def trust(self, path: str) -> str:
        row = await memory.read(self.graph, self.org, path)
        assert row is not None
        source = memory_endpoints.MemorySource.model_validate(row['source'])
        self.assertEqual(source.run_id, self.run_id)
        return row['trust']

    async def test_edits(self) -> None:
        path = 'org/a.md'
        done = await self.edit(command='create', path=path, file_text=TEXT)
        self.assertEqual((done['path'], done['version']), (path, 1))
        self.assertEqual(await self.trust(path), 'member')
        # A repeat of the call changes nothing.
        for _ in range(2):
            response = await self.call(
                'memory_edit',
                key=f'{self.run_id}:insert',
                command='insert',
                path=path,
                insert_line=6,
                insert_text='Two',
            )
            self.assertEqual(response.json()['version'], 2, response.text)
        await self.edit(
            command='str_replace', path=path, old_str='One', new_str='1'
        )
        found = (await self.call('memory_read', path=path)).json()
        self.assertTrue(found['content'].endswith('\n1\nTwo\n'))
        self.assertEqual(found['version'], 3)
        await self.edit(command='delete', path=path)
        self.assertIn('no file', await self.refused('memory_read', path=path))

    async def test_edit_stays_on_the_file_it_read(self) -> None:
        # Two projects with the same file version swap slugs between
        # the read of the step and its write.
        ids = [f'{self.project}-a', f'{self.project}-b']
        await self.graph.execute(
            """
            MATCH (t:Team {{id: {team}}})
            CREATE (:Project {{id: {a}, slug: 'mem-a', name: 'A'}})
                   -[:OWNED_BY]->(t)
            CREATE (:Project {{id: {b}, slug: 'mem-b', name: 'B'}})
                   -[:OWNED_BY]->(t)
            RETURN 1 AS ok
            """,
            {'team': self.team, 'a': ids[0], 'b': ids[1]},
            ['ok'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (n:Project) WHERE n.id IN {ids} DETACH DELETE n'
            ' RETURN 1 AS ok',
            {'ids': ids},
            ['ok'],
        )
        for slug in ('mem-a', 'mem-b'):
            await self.edit(
                command='create', path=f'projects/{slug}/a.md', file_text=TEXT
            )
        read = memory.read

        async def read_then_swap(*args: typing.Any, **kwargs: typing.Any):
            row = await read(*args, **kwargs)
            await self.graph.execute(
                """
                MATCH (a:Project {{id: {a}}}), (b:Project {{id: {b}}})
                SET a.slug = 'mem-gone', b.slug = 'mem-a'
                RETURN 1 AS ok
                """,
                {'a': ids[0], 'b': ids[1]},
                ['ok'],
            )
            return row

        with mock.patch.object(memory_steps.memory, 'read', read_then_swap):
            await self.edit(
                command='str_replace',
                path='projects/mem-a/a.md',
                old_str='One',
                new_str='1',
            )
        for id_, text in zip(ids, ('\n1\n', '\nOne\n'), strict=True):
            row = await memory.read(
                self.graph, self.org, f'projects/{id_}/a.md'
            )
            assert row is not None
            self.assertTrue(row['content'].endswith(text), row['content'])

    async def test_edit_does_not_follow_a_deleted_subject(self) -> None:
        # The project of the file is deleted between the read of the
        # step and its write, and another project gets its id as slug.
        ids = [f'{self.project}-c', f'{self.project}-d']
        await self.graph.execute(
            """
            MATCH (t:Team {{id: {team}}})
            CREATE (:Project {{id: {a}, slug: 'mem-c', name: 'C'}})
                   -[:OWNED_BY]->(t)
            CREATE (:Project {{id: {b}, slug: 'mem-d', name: 'D'}})
                   -[:OWNED_BY]->(t)
            RETURN 1 AS ok
            """,
            {'team': self.team, 'a': ids[0], 'b': ids[1]},
            ['ok'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (n:Project) WHERE n.id IN {ids} DETACH DELETE n'
            ' RETURN 1 AS ok',
            {'ids': ids},
            ['ok'],
        )
        for slug in ('mem-c', 'mem-d'):
            await self.edit(
                command='create', path=f'projects/{slug}/a.md', file_text=TEXT
            )
        read = memory.read

        async def read_then_delete(*args: typing.Any, **kwargs: typing.Any):
            row = await read(*args, **kwargs)
            await self.graph.execute(
                """
                MATCH (a:Project {{id: {a}}}) DETACH DELETE a
                WITH 1 AS one
                MATCH (b:Project {{id: {b}}}) SET b.slug = {a}
                RETURN 1 AS ok
                """,
                {'a': ids[0], 'b': ids[1]},
                ['ok'],
            )
            return row

        with mock.patch.object(memory_steps.memory, 'read', read_then_delete):
            await self.refused(
                'memory_edit',
                command='str_replace',
                path='projects/mem-c/a.md',
                old_str='One',
                new_str='1',
            )
        row = await memory.read(
            self.graph, self.org, f'projects/{ids[1]}/a.md'
        )
        assert row is not None
        self.assertTrue(row['content'].endswith('\nOne\n'), row['content'])

    async def test_reads(self) -> None:
        await self.edit(command='create', path='org/a.md', file_text=TEXT)
        listed = (await self.call('memory_read', path='org/')).json()
        self.assertEqual(listed['files'][0]['description'], 'Sample.')
        self.assertIsNone(listed['files'][0]['text'])
        found = (await self.call('memory_read', query='one')).json()
        self.assertIn('One', found['files'][0]['text'])
        await self.refused('memory_read', path='projects/none/')
        await self.refused('memory_read', path='people/')

    async def test_only_the_run_of_a_person_is_not_external(self) -> None:
        for n, kind in enumerate(('webhook', 'workflow', 'schedule')):
            await self.new_run(kind, {'kind': kind})
            path = f'org/{n}.md'
            await self.edit(command='create', path=path, file_text=TEXT)
            self.assertEqual(await self.trust(path), 'external')

    async def test_templated_text_is_external(self) -> None:
        for field, params in (
            ('file_text', {'command': 'create', 'file_text': TEXT}),
            ('new_str', {'command': 'str_replace', 'old_str': 'One'}),
            ('insert_text', {'command': 'insert', 'insert_line': 6}),
        ):
            with self.subTest(field=field):
                path = f'org/{field}.md'
                if field != 'file_text':
                    await self.new_workflow()
                    await self.edit(
                        command='create', path=path, file_text=TEXT
                    )
                    self.assertEqual(await self.trust(path), 'member')
                await self.new_workflow({field: '{{ trigger.text }}'})
                await self.edit(path=path, **{field: 'Two'} | params)
                self.assertEqual(await self.trust(path), 'external')

    async def test_refusals(self) -> None:
        for path in (
            f'people/{self.email}/preferences.md',
            f'agents/{self.agent}/a.md',
        ):
            await self.refused(
                'memory_edit', command='create', path=path, file_text=TEXT
            )
        self.assertIn(
            'credential',
            await self.refused(
                'memory_edit',
                command='create',
                path='org/a.md',
                file_text=TEXT + 'password=hunter2',
            ),
        )
        for path in (
            f'org/../people/{self.email}/preferences.md',
            f'org/../agents/{self.agent}/a.md',
        ):
            await self.refused('memory_read', path=path)
            await self.refused(
                'memory_edit', command='create', path=path, file_text=TEXT
            )
        # The organization has no agent, so only people/ can have a file.
        self.assertIsNone(
            await memory.read(
                self.graph, self.org, f'people/{self.email}/preferences.md'
            )
        )
        await self.refused('memory_edit', command='delete', path='org/a.md')
        await self.edit(command='create', path='org/a.md', file_text=TEXT)
        await self.refused(
            'memory_edit', command='create', path='org/a.md', file_text=TEXT
        )

    async def test_hint_names_no_file_outside_the_write_folders(
        self,
    ) -> None:
        agent_id = uuid.uuid4().hex
        await self.graph.execute(
            """
            MATCH (o:Organization {{id: {org}}})
            CREATE (:Agent {{id: {id}, slug: {slug}}})-[:BELONGS_TO]->(o)
            """,
            {'org': self.org, 'id': agent_id, 'slug': self.agent},
        )
        await memory.edit(
            self.graph,
            self.org,
            f'agents/{agent_id}/a.md',
            lambda _: TEXT,
            memory.Author(self.email, 'person', {'kind': 'person'}),
            None,
        )
        done = await self.edit(
            command='create', path='org/b.md', file_text=TEXT
        )
        self.assertNotIn('agents/', done['message'])

    async def test_another_step_type(self) -> None:
        response = await self.call(
            'memory_read', route='memory-edit', path='org/'
        )
        self.assertEqual(response.status_code, 409)
