"""Tests for ticket links: pull requests and reference URLs."""

import typing
import uuid
from unittest import mock

import httpx

from apps.api.tests.endpoints import test_harness
from imbi.api import initiative_facts

PR = 'https://github.com/acme/app/pull/7'
DOC = 'https://wiki.example.com/runbook'


def multibyte_url(count: int) -> str:
    """A URL with ``count`` different 3-byte characters in its path."""
    return 'https://example.com/' + ''.join(
        chr(0x4E00 + i) for i in range(count)
    )


class LinkTests(test_harness.RunnerTestCase):
    """``T-1`` is an agent ticket that a runner claimed."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        claim = await self.claim(await self.register())
        assert claim is not None
        self.token: str = claim['agent_token']

    async def agent_add(self, **body: typing.Any) -> httpx.Response:
        return await self.client.post(
            '/harness/tickets/T-1/links',
            json=body,
            headers={'Authorization': f'Bearer {self.token}'},
        )

    async def links(self) -> list[dict[str, typing.Any]]:
        response = await self.as_user('GET', 'T-1/links')
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_agent_adds_a_pull_request(self) -> None:
        response = await self.agent_add(
            url=PR, title='Fix the build', kind='pull_request'
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['added_by'], self.agent_id)
        # A repeat changes nothing.
        response = await self.agent_add(url=PR, kind='pull_request')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['title'], 'Fix the build')
        (link,) = await self.links()
        self.assertEqual(
            (link['url'], link['kind'], link['added_by_kind']),
            (PR, 'pull_request', 'agent'),
        )
        added = [e for e in await self.events() if e['type'] == 'link.added']
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]['actor_kind'], 'agent')

    async def states(
        self, pull_requests: mock.AsyncMock
    ) -> dict[str, str | None]:
        """The state of each link, with ``pull_requests`` as the read of
        the synced pull requests."""
        with mock.patch.object(
            initiative_facts, 'pull_requests', new=pull_requests
        ):
            return {link['url']: link['state'] for link in await self.links()}

    async def test_lists_the_state_of_each_pull_request(self) -> None:
        project = f'p-{uuid.uuid4().hex[:8]}'
        await self.graph.execute(
            'MATCH (t:Team {{id: {team}}})'
            ' CREATE (p:Project {{id: {id}, slug: {id}, name: {id}}})'
            '-[:OWNED_BY]->(t) RETURN p.id AS id',
            {'team': self.team_id, 'id': project},
            ['id'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (p:Project {{id: {id}}}) DETACH DELETE p RETURN 1 AS ok',
            {'id': project},
            ['ok'],
        )
        base = 'https://github.com/Acme/app/pull'
        rows: list[dict[str, typing.Any]] = []
        for number, project_id, state, draft, merged in (
            (1, project, 'open', False, False),
            (2, project, 'open', True, False),
            (3, project, 'closed', False, True),
            (4, project, 'closed', False, False),
            # The project is not in the organization of the ticket.
            (5, 'elsewhere', 'open', False, False),
        ):
            rows.append(
                {
                    'link': f'{base}/{number}'.lower(),
                    'project_id': project_id,
                    'state': state,
                    'draft': draft,
                    'merged': merged,
                    'merged_at': None,
                    'sha': '',
                }
            )
        for number in range(1, 7):
            response = await self.agent_add(
                url=f'{base}/{number}', kind='pull_request'
            )
            self.assertEqual(response.status_code, 201, response.text)
        await self.agent_add(url=DOC)
        read = mock.AsyncMock(return_value=rows)
        self.assertEqual(
            await self.states(read),
            {
                f'{base}/1': 'open',
                f'{base}/2': 'draft',
                f'{base}/3': 'merged',
                f'{base}/4': 'closed',
                f'{base}/5': None,
                f'{base}/6': None,
                DOC: None,
            },
        )
        read.assert_awaited_once_with(
            [f'{base}/{number}' for number in range(1, 7)]
        )

    async def test_lists_the_links_when_the_states_fail(self) -> None:
        await self.agent_add(url=PR, kind='pull_request')
        read = mock.AsyncMock(side_effect=RuntimeError('down'))
        with self.assertLogs('imbi.api.endpoints.tickets', 'ERROR'):
            self.assertEqual(await self.states(read), {PR: None})

    async def test_person_adds_and_removes_a_reference(self) -> None:
        response = await self.as_user('POST', 'T-1/links', json={'url': DOC})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['kind'], 'reference')
        self.assertEqual(response.json()['added_by'], self.email)
        response = await self.as_user(
            'DELETE', 'T-1/links', params={'url': DOC}
        )
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(await self.links(), [])
        removed = (await self.events())[-1]
        self.assertEqual(removed['type'], 'link.removed')
        self.assertEqual(removed['payload']['url'], DOC)

    async def test_longest_url_fits_the_index(self) -> None:
        url = multibyte_url(676)  # 2048 bytes
        self.assertEqual(len(url.encode()), 2048)
        response = await self.as_user('POST', 'T-1/links', json={'url': url})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual([link['url'] for link in await self.links()], [url])

    async def test_refusals(self) -> None:
        for body in (
            {'url': 'javascript:alert(1)'},
            {'url': 'ftp://example.com/x'},
            {'url': DOC, 'kind': 'other'},
            {'url': DOC, 'title': ''},
            {'url': 'https://?q=1'},
            {'url': multibyte_url(700)},  # 720 characters, 2120 bytes
        ):
            with self.subTest(body=body):
                response = await self.as_user('POST', 'T-1/links', json=body)
                self.assertEqual(response.status_code, 422, response.text)
        response = await self.as_user('POST', 'T-9/links', json={'url': DOC})
        self.assertEqual(response.status_code, 404, response.text)
