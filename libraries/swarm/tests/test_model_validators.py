import pathlib
import re
import unittest

import pydantic

from imbi.swarm import validation
from imbi.swarm.models.workflow import (
    ResourceUrl,
    WorkflowCondition,
    WorkflowConfiguration,
    WorkflowDockerAction,
    WorkflowDockerActionCommand,
    WorkflowFileAction,
    WorkflowFileActionCommand,
    WorkflowTemplateAction,
)


class ModelValidatorsTestCase(unittest.TestCase):
    def test_docker_build_requires_path(self) -> None:
        with self.assertRaises(ValueError):
            WorkflowDockerAction(
                name='d',
                type='docker',
                command=WorkflowDockerActionCommand.build,
                image='x',
            )
        # valid when path is provided
        action = WorkflowDockerAction(
            name='d',
            type='docker',
            command=WorkflowDockerActionCommand.build,
            image='x',
            path=pathlib.Path('Dockerfile'),
        )
        # path is now a ResourceUrl, check string representation
        self.assertEqual(str(action.path), 'file:///Dockerfile')

    def test_docker_pull_forbids_path(self) -> None:
        with self.assertRaises(ValueError):
            WorkflowDockerAction(
                name='d',
                type='docker',
                command=WorkflowDockerActionCommand.pull,
                image='x',
                path=pathlib.Path('.'),
            )

    def test_file_delete_requires_path_or_pattern(self) -> None:
        with self.assertRaises(ValueError):
            WorkflowFileAction(
                name='f', type='file', command=WorkflowFileActionCommand.delete
            )
        # Valid with path
        WorkflowFileAction(
            name='f',
            type='file',
            command=WorkflowFileActionCommand.delete,
            path=pathlib.Path('foo'),
        )
        # Valid with pattern
        WorkflowFileAction(
            name='f',
            type='file',
            command=WorkflowFileActionCommand.delete,
            pattern=re.compile(r'.*'),
        )

    def test_file_append_requires_path_and_content(self) -> None:
        with self.assertRaises(ValueError):
            WorkflowFileAction(
                name='f',
                type='file',
                command=WorkflowFileActionCommand.append,
                path=pathlib.Path('a'),
            )
        with self.assertRaises(ValueError):
            WorkflowFileAction(
                name='f',
                type='file',
                command=WorkflowFileActionCommand.append,
                content='x',
            )
        # valid
        WorkflowFileAction(
            name='f',
            type='file',
            command=WorkflowFileActionCommand.append,
            path=pathlib.Path('a'),
            content='x',
        )

    def test_condition_exactly_one(self) -> None:
        with self.assertRaises(ValueError):
            WorkflowCondition()
        with self.assertRaises(ValueError):
            WorkflowCondition(file_exists='a', remote_file_exists='b')
        # valid: paired
        c = WorkflowCondition(file_contains='x', file=pathlib.Path('f'))
        self.assertIsNotNone(c)

    def test_condition_pairing_errors(self) -> None:
        with self.assertRaises(ValueError):
            WorkflowCondition(file_contains='x')
        with self.assertRaises(ValueError):
            WorkflowCondition(file=pathlib.Path('f'))

    def test_file_copy_survives_a_dump_round_trip(self) -> None:
        # A stored definition is a full model_dump, so the default
        # encoding comes back as an explicitly set field.
        configuration = WorkflowConfiguration.model_validate(
            {
                'name': 't',
                'actions': [
                    {
                        'name': 'copy-script',
                        'type': 'file',
                        'command': 'copy',
                        'source': 'workflow:///script.sh',
                        'destination': 'repository:///script.sh',
                    }
                ],
            }
        )
        dumped = configuration.model_dump(mode='json')
        self.assertEqual(dumped['actions'][0]['encoding'], 'utf-8')
        reloaded = WorkflowConfiguration.model_validate(dumped)
        self.assertEqual(reloaded.actions[0].command, 'copy')

    def test_file_copy_with_default_encoding_is_allowed(self) -> None:
        action = WorkflowFileAction(
            name='f',
            type='file',
            command=WorkflowFileActionCommand.copy,
            source='workflow:///a',
            destination='repository:///a',
            encoding='utf-8',
        )
        self.assertEqual(action.encoding, 'utf-8')

    def test_file_copy_with_other_encoding_is_refused(self) -> None:
        with self.assertRaisesRegex(
            ValueError, "Field 'encoding' is not allowed for command 'copy'"
        ):
            WorkflowFileAction(
                name='f',
                type='file',
                command=WorkflowFileActionCommand.copy,
                source='workflow:///a',
                destination='repository:///a',
                encoding='utf-16',
            )

    def test_docker_pull_survives_a_dump_round_trip(self) -> None:
        action = WorkflowDockerAction(
            name='d',
            type='docker',
            command=WorkflowDockerActionCommand.pull,
            image='x',
        )
        reloaded = WorkflowDockerAction.model_validate(
            action.model_dump(mode='json')
        )
        self.assertEqual(reloaded.tag, 'latest')


if __name__ == '__main__':
    unittest.main()


class CommonActionFieldsTestCase(unittest.TestCase):
    def test_error_fields_are_allowed_for_a_command_action(self) -> None:
        configuration = WorkflowConfiguration.model_validate(
            {
                'name': 't',
                'actions': [
                    {
                        'name': 'f',
                        'type': 'file',
                        'command': 'write',
                        'path': 'repository:///X',
                        'content': 'x',
                        'ignore_errors': True,
                    },
                    {
                        'name': 'fix',
                        'type': 'file',
                        'command': 'write',
                        'path': 'repository:///Y',
                        'content': 'y',
                        'stage': 'on_error',
                        'committable': False,
                        'recovery_behavior': 'retry',
                        'max_retry_attempts': 1,
                        'error_filter': {'action_types': ['file']},
                    },
                ],
            }
        )
        self.assertTrue(configuration.actions[0].ignore_errors)

    def test_dangling_on_error_is_refused_by_validate(self) -> None:
        result = validation.validate(
            {
                'name': 't',
                'actions': [
                    {
                        'name': 'a',
                        'type': 'shell',
                        'command': 'true',
                        'on_error': 'missing',
                    }
                ],
            },
            set(),
            (),
        )
        self.assertIsInstance(result, list)
        self.assertIn('non-existent error handler', result[0])

    def test_resource_url_refuses_other_schemes(self) -> None:
        adapter = pydantic.TypeAdapter(ResourceUrl)
        self.assertEqual(
            str(adapter.validate_python('repository:///a')),
            'repository:///a',
        )
        with self.assertRaises(pydantic.ValidationError):
            adapter.validate_python('https://example.com/a')

    def test_union_fields_refuse_other_schemes(self) -> None:
        """The str branch of a ResourceUrl | str union is no bypass."""
        WorkflowTemplateAction(
            name='t', source='templates/a.j2', destination='repository:///a'
        )
        WorkflowCondition(file_exists='**/*.py')
        with self.assertRaises(pydantic.ValidationError):
            WorkflowTemplateAction(
                name='t', source='https://example.com/a', destination='a'
            )
        with self.assertRaises(pydantic.ValidationError):
            WorkflowCondition(file_exists='https://example.com/a')
        with self.assertRaises(pydantic.ValidationError):
            WorkflowCondition(file='ftp://x/a', file_contains='y')
