"""Tests for ticket links: pull requests and reference URLs."""

import typing

import httpx

from apps.api.tests.endpoints import test_harness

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
