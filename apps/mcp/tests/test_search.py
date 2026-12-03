import unittest

from fastmcp import tools as fastmcp_tools

from imbi.mcp import search


def _tool(name: str, description: str = '') -> fastmcp_tools.Tool:
    return fastmcp_tools.Tool(
        name=f'{name}_api_organizations',
        description=description,
        parameters={'type': 'object', 'properties': {'org_slug': {}}},
    )


class SearchTestCase(unittest.IsolatedAsyncioTestCase):
    async def ranked(self, query: str, *names: str) -> list[str]:
        tools = [_tool(name) for name in names]
        return [
            tool.name.removesuffix('_api_organizations')
            for tool in await search.search(tools, query)
        ]

    async def test_name_outranks_description(self) -> None:
        tools = [
            _tool('get_team', 'Return a team, its project count and project.'),
            _tool('get_project', 'Return one by its id.'),
        ]
        ranked = await search.search(tools, 'project')
        self.assertEqual(ranked[0].name, 'get_project_api_organizations')

    async def test_plural_finds_the_list(self) -> None:
        self.assertEqual(
            await self.ranked(
                'projects', 'get_project', 'delete_team', 'list_projects'
            ),
            ['list_projects', 'get_project'],
        )

    async def test_singular_finds_the_plural(self) -> None:
        self.assertEqual(
            await self.ranked('policy', 'list_policies', 'get_team'),
            ['list_policies'],
        )
        self.assertEqual(
            await self.ranked('note', 'list_notes', 'get_team'),
            ['list_notes'],
        )
        self.assertEqual(
            await self.ranked('releases', 'get_release', 'get_team'),
            ['get_release'],
        )

    async def test_past_tense_finds_the_verb(self) -> None:
        self.assertEqual(
            await self.ranked('archived', 'archive_project', 'get_team'),
            ['archive_project'],
        )

    async def test_word_ending_in_s_is_not_a_plural(self) -> None:
        self.assertEqual(
            await self.ranked('status', 'get_status', 'list_projects'),
            ['get_status'],
        )

    async def test_verb_synonym(self) -> None:
        self.assertEqual(
            await self.ranked('add a team', 'delete_team', 'create_team'),
            ['create_team', 'delete_team'],
        )
        ranked = await self.ranked(
            'add a team member', 'create_team', 'add_team_member'
        )
        self.assertEqual(ranked[0], 'add_team_member')

    async def test_words_in_order_in_the_name(self) -> None:
        tools = [
            _tool('create_step_ticket', 'Create a ticket step.'),
            _tool('create_ticket', 'Open one, with a subject and a body.'),
        ]
        for query in ('create a ticket', 'add a ticket'):
            ranked = await search.search(tools, query)
            self.assertEqual(
                ranked[0].name, 'create_ticket_api_organizations', query
            )

    async def test_current_user(self) -> None:
        ranked = await self.ranked(
            'who am I', 'get_user_users', 'get_current_user_users_me'
        )
        self.assertEqual(ranked[0], 'get_current_user_users_me')

    async def test_query_of_stop_words(self) -> None:
        tools = [_tool('get_project', 'Return the project of the team.')]
        self.assertEqual(await search.search(tools, 'the of a'), [])
