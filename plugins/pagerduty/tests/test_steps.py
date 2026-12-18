"""Tests for the PagerDuty on-call workflow step."""

import typing
import unittest

import httpx
import respx

from imbi.common import plugins
from imbi.common.plugins import base, errors
from imbi.common.workflows import registry
from imbi.plugins.pagerduty import steps

_API = 'https://api.pagerduty.com'
_CREDS = {'api_key': 'k'}
_CALL = base.StepCall(
    run_id='r', workflow_slug='w', node_id='n', attempt=1, idempotency_key='k'
)
_OPTIONS = {
    'team_escalation_policy_mapping': {'platform': 'PTEAM'},
    'default_escalation_policy_id': 'PDEFAULT',
}


def _ctx(
    *,
    team_slug: str | None = 'platform',
    edge: str | None = None,
    options: dict[str, typing.Any] | None = None,
    links: dict[str, str] | None = None,
) -> base.PluginContext:
    connections = (
        [
            base.ServiceConnection(
                integration_slug='pagerduty',
                identifier=edge,
                canonical_url=f'{_API}/services/{edge}',
            )
        ]
        if edge
        else []
    )
    return base.PluginContext(
        project_id='p1',
        project_slug='demo',
        org_slug='org',
        team_slug=team_slug,
        integration_slug='pagerduty',
        integration_options=_OPTIONS if options is None else options,
        service_connections=connections,
        project_links=links or {},
    )


def _entry(
    user_id: str,
    *,
    schedule: bool = True,
    end: str | None = None,
    level: int = 1,
) -> dict[str, typing.Any]:
    return {
        'escalation_level': level,
        'schedule': {'id': 'PSCHED'} if schedule else None,
        'end': end,
        'user': {
            'id': user_id,
            'name': f'User {user_id}',
            'email': f'{user_id.lower()}@example.com',
        },
    }


def _no_service() -> None:
    respx.get(f'{_API}/services').mock(
        return_value=httpx.Response(200, json={'services': []})
    )


def _oncalls(*entries: dict[str, typing.Any]) -> respx.Route:
    return respx.get(f'{_API}/oncalls').mock(
        return_value=httpx.Response(200, json={'oncalls': list(entries)})
    )


async def _run(
    ctx: base.PluginContext, level: int = 1, policy_id: str | None = ''
) -> tuple[str, steps.OnCallOutput]:
    params = steps.OnCallParams(
        escalation_level=level, escalation_policy_id=policy_id
    )
    result = await steps.on_call(ctx, _CREDS, params, _CALL)
    return result.port, steps.OnCallOutput.model_validate(result.output)


class OnCallTestCase(unittest.IsolatedAsyncioTestCase):
    @respx.mock
    async def test_service_policy(self) -> None:
        respx.get(f'{_API}/services/PSVC').mock(
            return_value=httpx.Response(
                200,
                json={'service': {'escalation_policy': {'id': 'PSERVICE'}}},
            )
        )
        route = _oncalls(_entry('PUSER1', level=2))
        port, output = await _run(_ctx(edge='PSVC'), level=2)
        self.assertEqual(port, 'Found')
        self.assertEqual(
            output,
            steps.OnCallOutput(
                email='puser1@example.com',
                name='User PUSER1',
                user_id='PUSER1',
                escalation_policy_id='PSERVICE',
                escalation_level=2,
            ),
        )
        params = route.calls.last.request.url.params
        self.assertEqual(params['escalation_policy_ids[]'], 'PSERVICE')
        self.assertEqual(params['escalation_levels[]'], '2')
        self.assertEqual(params['include[]'], 'users')

    @respx.mock
    async def test_policy_override_skips_service_lookup(self) -> None:
        services = respx.get(url__startswith=f'{_API}/services')
        route = _oncalls(_entry('PUSER1'))
        port, output = await _run(_ctx(edge='PSVC'), policy_id='PXXXXXX')
        self.assertEqual(port, 'Found')
        self.assertEqual(output.escalation_policy_id, 'PXXXXXX')
        self.assertEqual(
            route.calls.last.request.url.params['escalation_policy_ids[]'],
            'PXXXXXX',
        )
        self.assertFalse(services.called)

    @respx.mock
    async def test_policy_override_nobody_on_call(self) -> None:
        _oncalls()
        port, output = await _run(_ctx(options={}), policy_id='PXXXXXX')
        self.assertEqual(port, 'No one on call')
        self.assertEqual(output.escalation_policy_id, 'PXXXXXX')

    @respx.mock
    async def test_blank_or_null_override_uses_project_policy(self) -> None:
        _no_service()
        route = _oncalls(_entry('PUSER1'))
        for policy_id in (None, '   '):
            with self.subTest(policy_id=policy_id):
                _, output = await _run(_ctx(), policy_id=policy_id)
                self.assertEqual(output.escalation_policy_id, 'PTEAM')
                self.assertEqual(
                    route.calls.last.request.url.params[
                        'escalation_policy_ids[]'
                    ],
                    'PTEAM',
                )

    @respx.mock
    async def test_override_is_stripped(self) -> None:
        route = _oncalls(_entry('PUSER1'))
        _, output = await _run(_ctx(options={}), policy_id=' PXXXXXX ')
        self.assertEqual(output.escalation_policy_id, 'PXXXXXX')
        self.assertEqual(
            route.calls.last.request.url.params['escalation_policy_ids[]'],
            'PXXXXXX',
        )

    @respx.mock
    async def test_service_from_project_link(self) -> None:
        respx.get(f'{_API}/services/PLINK').mock(
            return_value=httpx.Response(
                200,
                json={'service': {'escalation_policy': {'id': 'PLINKED'}}},
            )
        )
        _oncalls(_entry('PUSER1'))
        link = 'https://acme.pagerduty.com/service-directory/PLINK'
        _, output = await _run(_ctx(links={'pagerduty-service': link}))
        self.assertEqual(output.escalation_policy_id, 'PLINKED')

    @respx.mock
    async def test_team_mapping_fallback(self) -> None:
        _no_service()
        route = _oncalls(_entry('PUSER1'))
        port, output = await _run(_ctx())
        self.assertEqual(port, 'Found')
        self.assertEqual(output.escalation_policy_id, 'PTEAM')
        self.assertEqual(
            route.calls.last.request.url.params['escalation_policy_ids[]'],
            'PTEAM',
        )

    @respx.mock
    async def test_deleted_service_falls_back_to_team(self) -> None:
        respx.get(f'{_API}/services/PGONE').mock(
            return_value=httpx.Response(404, json={})
        )
        _oncalls(_entry('PUSER1'))
        _, output = await _run(_ctx(edge='PGONE'))
        self.assertEqual(output.escalation_policy_id, 'PTEAM')

    @respx.mock
    async def test_default_policy_fallback(self) -> None:
        _no_service()
        _oncalls(_entry('PUSER1'))
        _, output = await _run(_ctx(team_slug='unmapped'))
        self.assertEqual(output.escalation_policy_id, 'PDEFAULT')

    @respx.mock
    async def test_no_policy(self) -> None:
        _no_service()
        route = _oncalls(_entry('PUSER1'))
        port, output = await _run(_ctx(options={}))
        self.assertEqual(port, 'No one on call')
        self.assertEqual(output, steps.OnCallOutput(escalation_level=1))
        self.assertFalse(route.called)

    @respx.mock
    async def test_nobody_on_call(self) -> None:
        _no_service()
        _oncalls({'user': None, 'schedule': None})
        port, output = await _run(_ctx())
        self.assertEqual(port, 'No one on call')
        self.assertIsNone(output.email)
        self.assertEqual(output.escalation_policy_id, 'PTEAM')

    @respx.mock
    async def test_several_on_call(self) -> None:
        _no_service()
        _oncalls(
            _entry('PDIRECT', schedule=False),
            _entry('PSOON', end='2026-12-11T18:00:00Z'),
            _entry('PLATER', end='2026-12-12T18:00:00Z'),
        )
        _, output = await _run(_ctx())
        self.assertEqual(output.user_id, 'PLATER')

    @respx.mock
    async def test_open_ended_entry_wins_then_lowest_user_id(self) -> None:
        _no_service()
        _oncalls(
            _entry('PLATER', end='2026-12-12T18:00:00Z'),
            _entry('PZED'),
            _entry('PABE'),
        )
        _, output = await _run(_ctx())
        self.assertEqual(output.user_id, 'PABE')

    @respx.mock
    async def test_other_levels_and_users_without_email_are_skipped(
        self,
    ) -> None:
        _no_service()
        no_email = _entry('PNOMAIL', end='2026-12-13T18:00:00Z')
        no_email['user'].pop('email')
        _oncalls(
            _entry('PLEVEL2', end='2026-12-14T18:00:00Z', level=2),
            no_email,
            _entry('PLEVEL1', end='2026-12-12T18:00:00Z'),
        )
        _, output = await _run(_ctx())
        self.assertEqual(output.user_id, 'PLEVEL1')

    @respx.mock
    async def test_no_project_uses_default_policy(self) -> None:
        services = respx.get(f'{_API}/services')
        _oncalls(_entry('PUSER1'))
        ctx = base.PluginContext(
            project_id='',
            project_slug='',
            org_slug='org',
            integration_slug='pagerduty',
            integration_options=_OPTIONS,
        )
        _, output = await _run(ctx)
        self.assertEqual(output.escalation_policy_id, 'PDEFAULT')
        self.assertFalse(services.called)

    @respx.mock
    async def test_server_error_raises(self) -> None:
        _no_service()
        respx.get(f'{_API}/oncalls').mock(return_value=httpx.Response(500))
        with self.assertRaises(httpx.HTTPStatusError):
            await _run(_ctx())

    @respx.mock
    async def test_rate_limit_raises(self) -> None:
        _no_service()
        respx.get(f'{_API}/oncalls').mock(
            return_value=httpx.Response(429, headers={'retry-after': '5'})
        )
        with self.assertRaises(errors.PluginRateLimited):
            await _run(_ctx())


class RegistryTestCase(unittest.TestCase):
    def test_step_is_registered(self) -> None:
        result = plugins.load_plugins()
        self.assertIn('pagerduty', result.loaded)
        step = registry.get('pagerduty.on_call')
        assert step is not None
        self.assertEqual(step.ports, ('Found', 'No one on call'))
