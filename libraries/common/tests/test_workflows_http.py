"""Tests for the ``http`` step type."""

import typing
import unittest
from collections import abc

import pydantic

from imbi.common.workflows import graph, validation
from imbi.common.workflows.registry import http

SECRETS: dict[str, typing.Any] = {
    'github': {'reference': 'secret://github/reader', 'purpose': 'github_read'}
}


def _params(**overrides: typing.Any) -> http.Params:
    return http.Params.model_validate(
        {'url': 'https://api.github.com/repos/{{ trigger.repo }}'} | overrides
    )


def _node(node_id: str, step: str, params: dict[str, typing.Any]) -> dict:
    return {
        'id': node_id,
        'key': node_id,
        'type': step,
        'title': node_id.title(),
        'position': {'x': 0, 'y': 0},
        'params': params,
    }


class ParamsTestCase(unittest.TestCase):
    def test_valid(self) -> None:
        params = _params(secrets=SECRETS, auth='github')
        secret = params.secrets['github']
        self.assertEqual(
            (secret.header, secret.prefix), ('Authorization', 'Bearer ')
        )
        self.assertEqual(params.method, 'GET')

    def test_invalid(self) -> None:
        for overrides, message in (
            ({'auth': 'github'}, 'auth names no secret'),
            ({'secrets': SECRETS, 'auth': '{{ trigger.x }}'}, 'templates'),
            (
                {
                    'secrets': {
                        'github': SECRETS['github']
                        | {'reference': 'secret://{{ trigger.ref }}'}
                    }
                },
                'templates',
            ),
            (
                {
                    'secrets': {
                        'github': SECRETS['github'] | {'reference': 'x'}
                    }
                },
                'not a secret reference',
            ),
            (
                {
                    'secrets': {
                        'github': SECRETS['github'] | {'prefix': 'a\nb'}
                    }
                },
                'control character',
            ),
            (
                {
                    'secrets': SECRETS,
                    'auth': 'github',
                    'headers': {'authorization': 'Bearer x'},
                },
                'sets the authorization header',
            ),
            ({'headers': {'HOST': 'evil.example.com'}}, 'sets the host'),
            ({'headers': {'Transfer-Encoding': 'x'}}, 'transfer-encoding'),
            (
                {
                    'secrets': {
                        'github': SECRETS['github'] | {'header': 'Host'}
                    },
                    'auth': 'github',
                },
                'cannot set the host header',
            ),
            ({'body': {'a': 1}}, 'GET request has no body'),
            ({'method': 'TRACE'}, 'method'),
        ):
            with (
                self.subTest(message),
                self.assertRaisesRegex(pydantic.ValidationError, message),
            ):
                _params(**overrides)

    def test_secret_references(self) -> None:
        nodes = graph.Graph.model_validate(
            {
                'nodes': [
                    _node(
                        'fetch',
                        'http',
                        {
                            'url': 'https://x.example.com',
                            'secrets': {
                                'a': SECRETS['github']
                                | {'reference': 'secret://github/reader#token'}
                            },
                        },
                    ),
                    _node('bad', 'http', {'auth': 'missing'}),
                    _node('wait', 'wait', {'duration': '1s'}),
                ],
                'edges': [],
            }
        ).nodes
        self.assertEqual(
            http.secret_references(nodes), {'secret://github/reader'}
        )


class ValidationTestCase(unittest.TestCase):
    def _issues(
        self, params: dict[str, typing.Any], reference: str
    ) -> list[graph.ValidationIssue]:
        wf_graph = graph.Graph.model_validate(
            {
                'nodes': [
                    _node('start', 'manual', {}),
                    _node('fetch', 'http', params),
                    _node(
                        'use',
                        'http',
                        {
                            'url': 'https://x.example.com',
                            'query': {'q': reference},
                        },
                    ),
                ],
                'edges': [
                    {'source': 'start', 'port': 0, 'target': 'fetch'},
                    {'source': 'fetch', 'port': 0, 'target': 'use'},
                ],
            }
        )
        return validation.validate(wf_graph, graph.Settings()).issues

    def test_result_fields_are_checked(self) -> None:
        params = {
            'url': 'https://x.example.com',
            'output_fields': [{'name': 'body', 'type': 'string'}],
        }
        self.assertEqual(self._issues(params, '{{ fetch.result.body }}'), [])
        self.assertEqual(
            [
                i.code
                for i in self._issues(params, '{{ fetch.result.missing }}')
            ],
            ['unknown_output_field'],
        )

    def test_step_with_a_secret_is_valid(self) -> None:
        params = {
            'url': 'https://x.example.com',
            'secrets': SECRETS,
            'auth': 'github',
        }
        self.assertEqual(self._issues(params, '{{ fetch.json.body }}'), [])

    def test_invalid_params(self) -> None:
        issues = self._issues(
            {'url': 'https://x.example.com', 'auth': 'missing'},
            '{{ fetch.status }}',
        )
        self.assertIn('invalid_param', [i.code for i in issues])


class MayGrantTestCase(unittest.IsolatedAsyncioTestCase):
    """The rule of activation for the secrets of HTTP request steps."""

    REFERENCES: typing.ClassVar[set[str]] = {'secret://github/reader'}

    async def _may(
        self,
        held: abc.Container[str],
        *,
        grantable: set[str] | None = None,
        member: bool = True,
        is_admin: bool = False,
        references: set[str] | None = None,
    ) -> bool:
        async def grantable_of(wanted: set[str]) -> set[str]:
            return wanted & (grantable or set())

        async def owner_team_member() -> bool:
            return member

        return await http.may_grant(
            self.REFERENCES if references is None else references,
            is_admin=is_admin,
            held=held,
            grantable=grantable_of,
            owner_team_member=owner_team_member,
        )

    async def test_admin_and_no_secret_pass(self) -> None:
        self.assertTrue(await self._may(set(), is_admin=True, member=False))
        self.assertTrue(await self._may(set(), references=set()))

    async def test_needs_secret_grant_write(self) -> None:
        self.assertFalse(
            await self._may(
                {'secret_binding:write'}, grantable=self.REFERENCES
            )
        )

    async def test_binding_writer_needs_no_grantable_binding(self) -> None:
        self.assertTrue(
            await self._may(
                {'secret_grant:write', 'secret_binding:write'}, member=False
            )
        )

    async def test_grantable_binding_and_owner_team(self) -> None:
        held = {'secret_grant:write'}
        self.assertTrue(await self._may(held, grantable=self.REFERENCES))
        self.assertFalse(await self._may(held))
        self.assertFalse(
            await self._may(held, grantable=self.REFERENCES, member=False)
        )

    async def test_wildcard_is_not_a_permission(self) -> None:
        self.assertFalse(
            await self._may({'*', 'secret_grant:*'}, grantable=self.REFERENCES)
        )
