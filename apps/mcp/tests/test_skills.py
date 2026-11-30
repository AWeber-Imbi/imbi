import typing
import unittest
from unittest import mock

import fastmcp
import httpx2
from fastmcp.skills import client as skills_client

from imbi.mcp import skills

type Body = dict[str, typing.Any]


def _prompt(slug: str, labels: dict[str, int], **fields: typing.Any) -> Body:
    return {
        'id': f'id-{slug}',
        'slug': slug,
        'name': slug.title(),
        'description': f'Use {slug}\n  when asked.',
        'kind': 'generative',
        'default_label': 'production',
        'labels': [{'name': n, 'version': v} for n, v in labels.items()],
        **fields,
    }


PROMPTS = [
    _prompt('review', {'stable': 2, 'production': 1}),
    _prompt('deploy', {'production': 3}),
    _prompt('draft', {}),
    _prompt('decide', {'stable': 1}, kind='decision'),
    _prompt('Not_Valid', {'stable': 1}),
    _prompt('blank', {'stable': 1}, description=' \n '),
]


class PromptSkillsTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.status = 200
        self.prompts = PROMPTS
        self.owners: dict[str, str] = {}
        self.requests: list[httpx2.Request] = []
        client = httpx2.AsyncClient(
            base_url='http://api', transport=httpx2.MockTransport(self._api)
        )
        self.server = fastmcp.FastMCP('test')
        self.server.add_provider(skills.PromptSkills(client, '/api'))

    def _client(self) -> fastmcp.Client[typing.Any]:
        return fastmcp.Client(
            self.server, extensions=[skills_client.SkillsClientExtension()]
        )

    def _api(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if request.url.path in (
            '/api/prompts/',
            '/api/organizations/acme/prompts/',
        ):
            assert request.url.params['namespace'] == skills.NAMESPACE
            return httpx2.Response(self.status, json=self.prompts)
        *_, slug, _versions, n = request.url.path.split('/')
        owner = self.owners.get(slug, f'id-{slug}')
        return httpx2.Response(
            200, json={'prompt_id': owner, 'system': f'# {slug} v{n}\n'}
        )

    async def test_promoted_prompts_are_skills(self) -> None:
        async with self._client() as client:
            listed = await client.list_skills()
            skill = await client.read_skill('skill://review/SKILL.md')
            blank = await client.read_skill('skill://blank/SKILL.md')
        self.assertEqual(
            sorted(s.frontmatter.name for s in listed),
            ['blank', 'deploy', 'review'],
        )
        self.assertEqual(skill.description, 'Use review when asked.')
        self.assertEqual(blank.description, 'Blank')
        text = skill.files['SKILL.md'].decode()
        self.assertTrue(text.startswith('---\n'))
        self.assertIn('# review v2', text)
        paths = {r.url.path for r in self.requests}
        self.assertIn('/api/prompts/mcp-skills/deploy/versions/3', paths)

    async def test_a_version_is_fetched_once(self) -> None:
        async with self._client() as client:
            await client.list_skills()
            await client.list_skills()
        fetched = [
            r for r in self.requests if r.url.path.endswith('/versions/2')
        ]
        self.assertEqual(len(fetched), 1)

    async def test_a_caller_without_prompt_read_gets_no_skills(self) -> None:
        self.status = 403
        async with self._client() as client:
            self.assertEqual(await client.list_skills(), [])

    async def test_a_slug_that_moved_to_another_prompt_is_skipped(
        self,
    ) -> None:
        # review was renamed and another prompt took its slug between
        # the list call and the version fetch.
        self.owners['review'] = 'id-other'
        async with self._client() as client:
            listed = await client.list_skills()
            self.owners.clear()
            again = await client.list_skills()
        self.assertNotIn('review', [s.frontmatter.name for s in listed])
        self.assertIn('review', [s.frontmatter.name for s in again])


class OrgSkillsTestCase(PromptSkillsTestCase):
    """ADR 0035: a token with an org_slug claim reads that
    organization's skills."""

    def _token(self, claims: dict[str, typing.Any] | None) -> typing.Any:
        token = None if claims is None else mock.Mock(claims=claims)
        return mock.patch.object(
            skills, 'get_access_token', return_value=token
        )

    async def test_org_claim_reads_the_org_route(self) -> None:
        with self._token({'org_slug': 'acme'}):
            async with self._client() as client:
                await client.read_skill('skill://review/SKILL.md')
        paths = {r.url.path for r in self.requests}
        self.assertIn('/api/organizations/acme/prompts/', paths)
        self.assertIn(
            '/api/organizations/acme/prompts/mcp-skills/review/versions/2',
            paths,
        )
        self.assertNotIn('/api/prompts/', paths)

    async def test_without_an_org_only_default_skills(self) -> None:
        self.prompts = [
            _prompt('review', {'stable': 2}, scope='default'),
            _prompt('mine', {'stable': 1}, scope='override'),
        ]
        with self._token({}):
            async with self._client() as client:
                listed = await client.list_skills()
        self.assertEqual([s.frontmatter.name for s in listed], ['review'])
