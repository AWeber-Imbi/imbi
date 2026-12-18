"""Tests for seeding the prompts Imbi ships."""

import unittest
from unittest import mock

from imbi.api.prompts import seed
from imbi.common.prompts import resolve, system


class SeedDefaultPromptsTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_creates_missing_and_skips_existing(self) -> None:
        async def fetch(
            _db: object, namespace: str, slug: str, *, org_id: None
        ) -> object:
            if namespace != 'imbi-assistant':
                return object(), 3
            raise resolve.PromptNotFound(f'{namespace}/{slug}')

        insert = mock.AsyncMock()
        with (
            mock.patch.object(resolve, 'fetch_prompt', side_effect=fetch),
            mock.patch.object(seed.prompt_endpoints, 'insert_prompt', insert),
        ):
            results = await seed.seed_default_prompts(mock.AsyncMock())

        self.assertEqual(
            results,
            [
                seed.SeedResult('imbi-assistant/system', created=True),
                seed.SeedResult('imbi-slackbot/system', created=False),
                seed.SeedResult('imbi-api/ticket-subject', created=False),
                seed.SeedResult(
                    'imbi-api/workflow-description', created=False
                ),
                seed.SeedResult('imbi-api/agent-description', created=False),
                seed.SeedResult('imbi-pm/plan', created=False),
            ],
        )
        insert.assert_awaited_once()
        _db, data, author = insert.await_args.args
        self.assertEqual(author, 'imbi-setup')
        self.assertTrue(insert.await_args.kwargs['label_first_version'])
        self.assertEqual(
            (data.namespace, data.slug), ('imbi-assistant', 'system')
        )
        self.assertEqual(data.default_label, 'stable')
        self.assertIsNone(data.version.model)
        self.assertEqual(data.version.system, system.ASSISTANT.text())
        self.assertEqual(
            set(data.version.variable_schema), set(system.ASSISTANT.variables)
        )

    async def test_seeds_the_user_message(self) -> None:
        async def fetch(
            _db: object, namespace: str, slug: str, *, org_id: None
        ) -> object:
            if namespace != 'imbi-pm':
                return object(), 3
            raise resolve.PromptNotFound(f'{namespace}/{slug}')

        insert = mock.AsyncMock()
        with (
            mock.patch.object(resolve, 'fetch_prompt', side_effect=fetch),
            mock.patch.object(seed.prompt_endpoints, 'insert_prompt', insert),
        ):
            await seed.seed_default_prompts(mock.AsyncMock())

        data = insert.await_args.args[1]
        self.assertEqual(
            [(m.role, m.content) for m in data.version.messages],
            [('user', system.PM_PLAN.user_text())],
        )
        self.assertEqual(set(data.version.variable_schema), {'facts'})
