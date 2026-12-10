"""Agent documents on the real graph: hidden from the org index by
default, listed by agent, and deleted with the agent."""

import asyncio
import json
import typing
import unittest
import uuid
from unittest import mock

import fastapi
import psycopg
import starlette.requests

from apps.api.tests import support
from imbi.api.endpoints import agents, documents
from imbi.common import graph


def _request(query: str) -> starlette.requests.Request:
    return starlette.requests.Request(
        {
            'type': 'http',
            'method': 'GET',
            'scheme': 'http',
            'server': ('test', 80),
            'path': '/documents/',
            'query_string': query.encode(),
            'headers': [],
        }
    )


class AgentDocumentsTestCase(unittest.IsolatedAsyncioTestCase):
    """Org A has an agent (with a version and a document) and a user
    document."""

    async def asyncSetUp(self) -> None:
        s = uuid.uuid4().hex[:10]
        self.p = {
            'org': f'ado-{s}',
            'agent': f'ada-{s}',
            'version': f'adv-{s}',
            'user': f'adu-{s}@example.com',
            'd_agent': f'add-agent-{s}',
            'd_user': f'add-user-{s}',
        }
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self._cleanup)
        await self.graph.execute(
            """
            CREATE (o:Organization {{id: {org}, slug: {org}, name: {org}}})
            CREATE (a:Agent {{id: {agent}, slug: {agent}, name: 'Triage'}})
            CREATE (a)-[:BELONGS_TO]->(o)
            CREATE (:AgentVersion {{id: {version}}})-[:VERSION_OF]->(a)
            CREATE (u:User {{id: {user}, email: {user}}})
            CREATE (u)-[:MEMBER_OF]->(o)
            CREATE (da:Document {{id: {d_agent}, title: 'a', content: 'a',
                                  created_by: {user},
                                  created_at: '2026-12-01T00:00:00+00:00'}})
            CREATE (da)-[:ATTACHED_TO]->(a)
            CREATE (da)-[:BELONGS_TO]->(o)
            CREATE (du:Document {{id: {d_user}, title: 'u', content: 'u',
                                  created_by: {user},
                                  created_at: '2026-12-02T00:00:00+00:00'}})
            CREATE (du)-[:ATTACHED_TO]->(u)
            CREATE (du)-[:BELONGS_TO]->(o)
            RETURN 1 AS ok
            """,
            self.p,
            ['ok'],
        )

    async def _cleanup(self) -> None:
        await self.graph.execute(
            'MATCH (n) WHERE n.id IN {ids} DETACH DELETE n RETURN 1 AS ok',
            {'ids': list(self.p.values())},
            ['ok'],
        )
        await self.graph.close()

    async def _list(self, query: str = '', **kwargs: object) -> list[str]:
        response = await documents._list_documents_impl(
            request=_request(query),
            db=self.graph,
            org_slug=self.p['org'],
            limit=50,
            cursor=None,
            **kwargs,  # pyright: ignore[reportArgumentType]
        )
        body = json.loads(bytes(response.body))
        return [d['id'] for d in body['data']]

    async def test_index_hides_agent_documents_by_default(self) -> None:
        self.assertEqual(await self._list(), [self.p['d_user']])
        self.assertEqual(
            set(await self._list(include_agents=True)),
            {self.p['d_user'], self.p['d_agent']},
        )

    async def test_list_by_agent(self) -> None:
        self.assertEqual(
            await self._list(agent_slug=self.p['agent']),
            [self.p['d_agent']],
        )

    async def test_fetch_reports_the_agent_attachment(self) -> None:
        document = await documents.fetch_document(
            self.graph, self.p['org'], self.p['d_agent']
        )
        assert document is not None
        self.assertEqual(
            document['attached_to'],
            {'kind': 'agent', 'id': self.p['agent'], 'name': 'Triage'},
        )

    async def test_agent_delete_removes_its_documents(self) -> None:
        with mock.patch.object(
            documents._search_index, 'drop', mock.AsyncMock()
        ) as drop:
            records = await documents.delete_attached(
                self.graph,
                'MATCH (target:Agent {{id: {id}}})',
                {'id': self.p['agent']},
                agents._DELETE_AGENT_QUERY,  # pyright: ignore[reportPrivateUsage]
                ['deleted'],
                'test-lock',
                before=(agents._DELETE_VERSIONS_QUERY,),  # pyright: ignore[reportPrivateUsage]
            )
        self.assertTrue(records)
        remaining = await self.graph.execute(
            'MATCH (n) WHERE n.id IN {ids} RETURN n.id AS id',
            {'ids': list(self.p.values())},
            ['id'],
        )
        self.assertEqual(
            {str(graph.parse_agtype(r['id'])) for r in remaining},
            {self.p['org'], self.p['user'], self.p['d_user']},
        )
        drop.assert_awaited_once_with(self.graph, mock.ANY, self.p['d_agent'])

    async def test_create_waits_for_a_delete_of_a_renamed_agent(self) -> None:
        held, release = asyncio.Event(), asyncio.Event()
        holder: list[psycopg.AsyncConnection[typing.Any]] = []

        async def delete_agent(
            execute: graph.CypherExecute,
            conn: psycopg.AsyncConnection[typing.Any],
        ) -> None:
            holder.append(conn)
            held.set()
            await release.wait()
            await execute(
                'MATCH (a:Agent {{id: {id}}}) DETACH DELETE a RETURN 1 AS ok',
                {'id': self.p['agent']},
                ['ok'],
            )

        key = documents.attachment_lock_key(
            'agent', self.p['org'], self.p['agent']
        )
        deleting = asyncio.create_task(
            self.graph.locked_with_connection(key, delete_agent)
        )
        await held.wait()
        # A rename during the delete: the create looks the agent up by
        # its new slug, and the lock key (the id) is still the same.
        await self.graph.execute(
            'MATCH (a:Agent {{id: {id}}}) SET a.slug = {slug} RETURN 1 AS ok',
            {'id': self.p['agent'], 'slug': f'{self.p["agent"]}-renamed'},
            ['ok'],
        )
        creating = asyncio.create_task(
            documents.create_agent_document(
                self.p['org'],
                f'{self.p["agent"]}-renamed',
                documents.DocumentCreate(title='t', content='c'),
                self.graph,  # pyright: ignore[reportArgumentType]
                mock.Mock(principal_name=self.p['user']),
                fastapi.BackgroundTasks(),
            )
        )
        await support.until_blocked_by(self.graph.pool, holder[0])
        self.assertFalse(creating.done())
        release.set()
        await deleting
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await creating
        self.assertEqual(ctx.exception.status_code, 404)
