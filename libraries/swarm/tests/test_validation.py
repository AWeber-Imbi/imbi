"""Tests for definition validation (D16) and the light models import."""

import subprocess
import sys
import unittest

from imbi.swarm import models, validation


def _definition(**extra: object) -> dict[str, object]:
    return {
        'name': 'test',
        'actions': [{'name': 'a', 'type': 'shell', 'command': 'true'}],
        **extra,
    }


class ValidateTestCase(unittest.TestCase):
    def test_valid(self) -> None:
        result = validation.validate(_definition(), set(), ())
        self.assertIsInstance(result, models.WorkflowConfiguration)

    def test_errors_are_listed(self) -> None:
        result = validation.validate({'actions': 'no'}, set(), ())
        self.assertIsInstance(result, list)
        self.assertTrue(any(e.startswith('name: ') for e in result))
        self.assertTrue(any(e.startswith('actions: ') for e in result))

    def test_mcp_servers_refused(self) -> None:
        result = validation.validate(
            _definition(mcp_servers={'x': {'type': 'stdio'}}), set(), ()
        )
        self.assertIsInstance(result, list)
        self.assertIn('mcp_servers is not supported', '\n'.join(result))

    def test_jira_action_refused(self) -> None:
        jira = {'name': 'ticket', 'type': 'jira', 'command': 'create_ticket'}
        result = validation.validate(_definition(actions=[jira]), set(), ())
        self.assertIsInstance(result, list)
        self.assertIn('jira action not supported (ticket)', '\n'.join(result))

    def test_non_list_actions_listed_as_error(self) -> None:
        result = validation.validate({'name': 'test', 'actions': 1}, set(), ())
        self.assertIsInstance(result, list)
        self.assertTrue(any(e.startswith('actions: ') for e in result))

    def test_marketplace_allow_list(self) -> None:
        data = _definition(
            plugins={
                'marketplaces': {
                    'ours': {'source': 'github', 'repo': 'org/ours'},
                    'theirs': {'source': 'github', 'repo': 'x/theirs'},
                },
                'enabled_plugins': {
                    'tool@ours': True,
                    'other@elsewhere': True,
                },
            }
        )
        self.assertEqual(
            validation.validate(data, {'ours'}, ()),
            [
                "plugins: marketplace 'elsewhere' is not allowed in this "
                'organization',
                "plugins: marketplace 'theirs' is not allowed in this "
                'organization',
            ],
        )
        self.assertIsInstance(
            validation.validate(data, {'ours', 'theirs', 'elsewhere'}, ()),
            models.WorkflowConfiguration,
        )

    def test_callable_is_a_reference(self) -> None:
        action = {'name': 'c', 'type': 'callable', 'callable': 'no colon'}
        result = validation.validate(_definition(actions=[action]), set(), ())
        self.assertIsInstance(result, list)

    def test_prompt_must_be_a_file(self) -> None:
        action = {
            'name': 'c',
            'type': 'claude',
            'task_prompt': './prompts/task.md',
            'validation_prompt': 'Analyze this project',
        }
        data = _definition(actions=[action])
        self.assertEqual(
            validation.validate(data, set(), {'prompts/task.md'}),
            [
                "actions.0.validation_prompt: 'Analyze this project' is "
                'not a file of the version; give the path of a file, for '
                'example prompts/task.md'
            ],
        )
        self.assertIsInstance(
            validation.validate(
                data, set(), {'prompts/task.md', 'Analyze this project'}
            ),
            models.WorkflowConfiguration,
        )
        result = validation.validate(data, set(), ())
        assert isinstance(result, list)
        self.assertTrue(result[0].startswith('actions.0.task_prompt: '))

    def test_json_schema(self) -> None:
        schema = validation.json_schema()
        self.assertEqual(schema['title'], 'WorkflowConfiguration')
        self.assertIn('actions', schema['properties'])
        self.assertNotIn('mcp_servers', schema['properties'])


class ModelsImportTestCase(unittest.TestCase):
    def test_no_engine_dependencies(self) -> None:
        code = (
            'import sys\n'
            'import imbi.swarm, imbi.swarm.models, imbi.swarm.validation\n'
            "heavy = {'claude_agent_sdk', 'anthropic', 'httpx', 'jinja2'}\n"
            "print(sorted(heavy & {m.split('.')[0] for m in sys.modules}))\n"
        )
        result = subprocess.run(
            [sys.executable, '-c', code],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.stdout.strip(), '[]')

    def test_version(self) -> None:
        import imbi.swarm

        self.assertRegex(imbi.swarm.__version__, r'^\d+\.\d+\.\d+')
