"""Tests for the memory of an agent session (ADR 0036)."""

import datetime
import json
import typing
import uuid
from unittest import mock

from apps.api.tests.endpoints import test_harness
from imbi.api import memory
from imbi.api import tickets as task_store
from imbi.api.memory import session
from imbi.common.graph import embeddings


def text(body: str = 'Text', description: str = 'A thing.') -> str:
    return f'---\ntype: Reference\ndescription: {description}\n---\n\n{body}\n'


class HarnessMemoryTests(test_harness.RunnerTestCase):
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
        claim = await self.claim(await self.register())
        assert claim is not None
        self.token: str = claim['agent_token']
        self.version: int = claim['task']['agent_version']
        self.slug: str = claim['bundle']['agent_slug']
        self.project = f'projects/{self.project_id}'
        self.preferences = f'people/{self.email}/preferences.md'
        self.seen: dict[str, int | None] = {}
        self.file_ids: dict[str, str | None] = {}
        await self.store.associate_project(
            self.org,
            'T-1',
            self.project_id,
            self.project_id,
            task_store.Actor('human', self.email, 'web'),
        )
        await self.turn_on()

    async def _purge(self) -> None:
        async with self.pool.connection() as conn:
            await memory.purge(conn, self.org, '')

    async def turn_on(self, **setting: typing.Any) -> None:
        snapshot = {
            'slug': self.slug,
            'settings': {'memory': {'enabled': True, **setting}},
        }
        await self.graph.execute(
            """
            MATCH (a:Agent {{id: {id}}})
            MERGE (v:AgentVersion {{agent_id: {id}, n: {n}}})
                  -[:VERSION_OF]->(a)
            SET v.snapshot = {snapshot}
            RETURN v.n AS n
            """,
            {
                'id': self.agent_id,
                'n': self.version,
                'snapshot': json.dumps(snapshot),
            },
            ['n'],
        )

    async def set_origin(self, kind: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET origin_kind = %s'
                ' WHERE organization_id = %s',
                (kind, self.org),
            )

    async def person(
        self, path: str, content: str, trust: typing.Any = 'person'
    ) -> None:
        await memory.edit(
            self.graph,
            self.org,
            path,
            lambda _: content,
            memory.Author(self.email, trust, {'kind': 'person'}),
            None,
        )

    async def call(self, method: str, **kwargs: typing.Any) -> typing.Any:
        response = await self.client.request(
            method,
            '/harness/tickets/T-1/memory',
            headers={'Authorization': f'Bearer {self.token}'},
            **kwargs,
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def tool(self, command: str, path: str = '', **args: typing.Any):
        """Run a command as the harness does, and return its text."""
        result = await self.call(
            'POST',
            json={
                'command': command,
                'path': path,
                'version': self.seen.get(path),
                'file_id': self.file_ids.get(path),
                **args,
            },
        )
        if result['path']:
            self.seen[path] = result['version']
            self.file_ids[path] = result['file_id']
        return result

    async def ok(self, *args: typing.Any, **kwargs: typing.Any) -> str:
        result = await self.tool(*args, **kwargs)
        self.assertFalse(result['error'], result['text'])
        return result['text']

    async def refused(self, *args: typing.Any, **kwargs: typing.Any) -> str:
        result = await self.tool(*args, **kwargs)
        self.assertTrue(result['error'], result['text'])
        return result['text']

    async def test_off_by_default(self) -> None:
        await self.turn_on(enabled=False)
        self.assertFalse((await self.call('GET'))['enabled'])
        response = await self.client.post(
            '/harness/tickets/T-1/memory',
            json={'command': 'view'},
            headers={'Authorization': f'Bearer {self.token}'},
        )
        self.assertEqual(response.status_code, 409)

    async def test_block(self) -> None:
        await self.person(self.preferences, text('No Slack after 6pm.'))
        await self.person(f'{self.project}/a.md', text(description='Tests.'))
        await self.person('org/hosts.md', text(), 'external')
        await self.person(f'people/{self.member}/preferences.md', text('No'))
        for email in (self.email, self.member):
            await self.ok(
                'create',
                f'agents/{self.slug}/held/{email}.md',
                file_text=text(description=f'Held for {email}.'),
            )
        block = await self.call('GET')
        self.assertIn(f'`agents/{self.slug}/`', block['guide'])
        self.assertIn('No Slack after 6pm.', block['text'])
        self.assertIn('[A](a.md) - Tests.', block['text'])
        self.assertIn('has text from outside Imbi', block['text'])
        self.assertIn(f'Held for {self.email}.', block['text'])
        # A person who is not on the ticket.
        self.assertNotIn(self.member, block['text'])

    async def test_block_without_a_deleted_project(self) -> None:
        await self.person(self.preferences, text('No Slack after 6pm.'))
        await self.store.associate_project(
            self.org,
            'T-1',
            'gone',
            'gone',
            task_store.Actor('human', self.email, 'web'),
        )
        self.assertIn('No Slack after 6pm.', (await self.call('GET'))['text'])
        self.assertIn('preferences.md', await self.ok('view'))

    async def test_block_skips_a_slug_like_a_deleted_project_id(self) -> None:
        other = f'px-{uuid.uuid4().hex[:8]}'
        gone = f'gone-{uuid.uuid4().hex[:8]}'
        await self.graph.execute(
            """
            MATCH (t:Team {{id: {team}}})
            CREATE (p:Project {{id: {id}, slug: {slug}, name: 'B'}})
            CREATE (p)-[:OWNED_BY]->(t)
            RETURN p.id AS id
            """,
            {'team': self.team_id, 'id': other, 'slug': gone},
            ['id'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (p:Project {{id: {id}}}) DETACH DELETE p RETURN 1 AS ok',
            {'id': other},
            ['ok'],
        )
        await self.person(
            f'projects/{other}/b.md', text(description='Other project.')
        )
        await self.store.associate_project(
            self.org,
            'T-1',
            gone,
            gone,
            task_store.Actor('human', self.email, 'web'),
        )
        # A slug in the settings must not keep the deleted folder.
        await self.turn_on(read=[f'projects/{gone}/'])
        self.assertNotIn('Other project.', (await self.call('GET'))['text'])

    async def test_block_has_the_team_of_the_ticket(self) -> None:
        team = f'team-{uuid.uuid4().hex[:8]}'
        await self.graph.execute(
            'MATCH (o:Organization {{id: {org}}})'
            ' CREATE (t:Team {{id: {team}, slug: {team}, name: {team}}})'
            ' CREATE (t)-[:BELONGS_TO]->(o) RETURN t.id AS id',
            {'org': self.org, 'team': team},
            ['id'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (t:Team {{id: {id}}}) DETACH DELETE t RETURN 1 AS ok',
            {'id': team},
            ['ok'],
        )
        await self.person(f'teams/{team}/a.md', text(description='Team.'))
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET team_id = %s'
                ' WHERE organization_id = %s',
                (team, self.org),
            )
        self.assertIn('[A](a.md) - Team.', (await self.call('GET'))['text'])

    async def test_block_cuts_indexes_first(self) -> None:
        await self.person(self.preferences, text('Short days.'))
        for n in range(5):
            await self.person(f'org/{n}.md', text(description='x' * 200))
        with mock.patch.object(session, 'MAX_BLOCK_BYTES', 700):
            block = await self.call('GET')
        self.assertIn('Short days.', block['text'])
        self.assertNotIn('# org', block['text'])
        self.assertIn('`org/`', block['guide'])

    async def test_edits(self) -> None:
        path = f'agents/{self.slug}/notes.md'
        await self.ok('create', path, file_text=text('one\ntwo'))
        self.assertIn(
            'exists', await self.refused('create', path, file_text=text())
        )
        await self.ok('str_replace', path, old_str='two', new_str='three')
        await self.ok('insert', path, insert_line=6, insert_text='between\n')
        self.assertIn(
            '6\tone\n     7\tbetween\n     8\tthree',
            await self.ok('view', path),
        )
        self.assertIn(
            '0 times', await self.refused('str_replace', path, old_str='two')
        )
        self.seen[path] = 1
        self.assertIn('changed', await self.refused('delete', path))
        self.seen.pop(path)
        self.assertIn('View', await self.refused('delete', path))
        await self.ok('view', path)
        await self.ok('delete', path)
        self.assertIn('no file', await self.refused('view', path))

    async def new_project(self, slug: str) -> str:
        """Create a project of the team, and return its id."""
        project_id = f'px-{uuid.uuid4().hex[:8]}'
        await self.graph.execute(
            """
            MATCH (t:Team {{id: {team}}})
            CREATE (p:Project {{id: {id}, slug: {slug}, name: {slug}}})
            CREATE (p)-[:OWNED_BY]->(t)
            RETURN p.id AS id
            """,
            {'team': self.team_id, 'id': project_id, 'slug': slug},
            ['id'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (p:Project {{id: {id}}}) DETACH DELETE p RETURN 1 AS ok',
            {'id': project_id},
            ['ok'],
        )
        return project_id

    async def test_an_edit_needs_the_file_that_it_viewed(self) -> None:
        slug = f'old-{uuid.uuid4().hex[:8]}'
        first = await self.new_project(slug)
        second = await self.new_project(f'new-{uuid.uuid4().hex[:8]}')
        for project_id in (first, second):
            await self.person(
                f'projects/{project_id}/x.md', text(f'About {project_id}.')
            )
        await self.turn_on(write=[f'projects/{first}/', f'projects/{second}/'])
        path = f'projects/{slug}/x.md'
        self.assertIn(f'About {first}.', await self.ok('view', path))
        # The first project gets a new slug, and the second takes its
        # old one: the path now names another file, at the same version.
        for project_id, new in ((first, f'renamed-{slug}'), (second, slug)):
            await self.graph.execute(
                'MATCH (p:Project {{id: {id}}}) SET p.slug = {slug}'
                ' RETURN p.id AS id',
                {'id': project_id, 'slug': new},
                ['id'],
            )
        self.assertIn(
            'changed',
            await self.refused(
                'str_replace', path, old_str='About', new_str='Not'
            ),
        )
        row = await memory.read(
            self.graph, self.org, f'projects/{second}/x.md'
        )
        assert row is not None
        self.assertEqual(row['version'], 1)
        # After a view of the file at the path, the edit is done.
        self.assertIn(f'About {second}.', await self.ok('view', path))
        await self.ok('str_replace', path, old_str='About', new_str='Not')

    async def test_edits_the_checked_path_by_id(self) -> None:
        path = f'agents/{self.slug}/notes.md'
        with mock.patch.object(memory, 'edit', wraps=memory.edit) as edit:
            await self.ok('create', path, file_text=text())
        self.assertTrue(edit.call_args.kwargs['by_id'])

    async def test_writes_need_the_setting(self) -> None:
        path = f'{self.project}/a.md'
        args = {'file_text': text()}
        self.assertIn(
            'cannot write', await self.refused('create', path, **args)
        )
        await self.turn_on(write=[f'{self.project}/', 'projects/gone/'])
        await self.ok('create', path, **args)
        row = await memory.read(self.graph, self.org, path)
        assert row is not None
        self.assertEqual((row['author'], row['trust']), (self.slug, 'agent'))
        self.assertEqual(row['source']['ticket'], 'T-1')
        self.assertIn(
            'cannot write', await self.refused('create', 'org/a.md', **args)
        )

    async def test_reads_only_its_folders(self) -> None:
        path = f'people/{self.member}/notes.md'
        await self.person(path, text('secret plan'), 'member')
        await self.person('org/a.md', text())
        self.assertIn('cannot read', await self.refused('view', path))
        self.assertNotIn(self.member, await self.ok('view'))
        self.assertNotIn('plan', await self.ok('search', query='secret plan'))
        # A folder whose name starts with the path of the file.
        await self.turn_on(read=[f'{path}-old/'])
        self.assertIn('cannot read', await self.refused('view', path))
        await self.turn_on(read=['people/'])
        self.assertIn('plan', await self.ok('view', path))
        self.assertIn('plan', await self.ok('search', query='secret plan'))

    async def test_preferences_are_the_words_of_the_person(self) -> None:
        args = {'file_text': text('No Slack.')}
        other = f'people/{self.member}/preferences.md'
        await self.store.reply(
            self.org,
            'T-1',
            'Do not use Slack.',
            task_store.Actor('human', self.member, 'web'),
        )
        await self.turn_on(write=['people/'])
        self.assertIn(
            'words', await self.refused('create', self.preferences, **args)
        )
        await self.ok('create', other, **args)
        row = await memory.read(self.graph, self.org, other)
        assert row is not None
        self.assertEqual(row['trust'], 'person')
        # The person has no role on the ticket, and can have a file.
        await self.ok('view', other)
        # The words of another person, and then of a workflow.
        for actor in (
            task_store.Actor('human', self.email, 'web'),
            task_store.Actor('system', 'workflows', 'workflow'),
        ):
            await self.store.reply(self.org, 'T-1', 'A note.', actor)
            self.assertIn('words', await self.refused('delete', other))

    async def test_the_last_resolver_is_the_speaker(self) -> None:
        args = {'file_text': text('No Slack.')}
        await self.store.reply(
            self.org,
            'T-1',
            'A note.',
            task_store.Actor('human', self.email, 'web'),
        )
        _task, request, _ = await self.store.open_request(
            self.org,
            'T-1',
            task_store.NewRequest(
                'feedback', 'Slack?', None, None, None, None, None, None
            ),
            task_store.Actor('agent', self.agent_id, 'harness'),
        )
        await self.store.resolve_request(
            self.org,
            'T-1',
            request['id'],
            task_store.Resolution('answered', 'No Slack.', [], None),
            task_store.Actor('human', self.member, 'web'),
        )
        await self.turn_on(write=['people/'])
        await self.ok('create', f'people/{self.member}/preferences.md', **args)
        self.assertIn(
            'words', await self.refused('create', self.preferences, **args)
        )

    async def test_no_speaker_after_the_first_archive(self) -> None:
        task = await self.store.get(self.org, 'T-1')
        # The first archive deletes the events and keeps archived_seq null.
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM tickets.events WHERE ticket_id = %s',
                (task['id'],),
            )
        task = {
            **task,
            'origin_kind': 'human',
            'origin': {'user': self.email},
            'archived_seq': None,
            'log_archived_at': None,
        }
        self.assertEqual(await self.store.speaker(task), self.email)
        task['log_archived_at'] = datetime.datetime.now(datetime.UTC)
        self.assertIsNone(await self.store.speaker(task))

    async def test_outside_text(self) -> None:
        # The ticket of a child run of a webhook run has this kind.
        await self.set_origin('workflow')
        self.assertIn(
            'words',
            await self.refused('create', self.preferences, file_text=text()),
        )
        path = f'agents/{self.slug}/a.md'
        await self.ok('create', path, file_text=text('From a webhook'))
        self.assertIn(
            '[outside Imbi] From a webhook', await self.ok('view', path)
        )

    async def test_a_name_that_ends_with_index(self) -> None:
        path = f'agents/{self.slug}/api-index.md'
        await self.ok('create', path, file_text=text('Routes'))
        self.assertIn('Routes', await self.ok('view', path))

    async def test_similar_text(self) -> None:
        await self.person('org/a.md', text())
        self.assertIn(
            'org/a.md has similar text',
            await self.ok(
                'create', f'agents/{self.slug}/b.md', file_text=text()
            ),
        )
