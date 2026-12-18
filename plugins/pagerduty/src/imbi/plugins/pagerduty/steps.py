"""PagerDuty workflow steps: who is on call for a project."""

from __future__ import annotations

import datetime
import math
import typing
import urllib.parse

import httpx
import pydantic

from imbi.common.plugins import base
from imbi.plugins.pagerduty import _client, _provisioning, _services

FOUND = 'Found'
NO_ONE = 'No one on call'


class OnCallParams(pydantic.BaseModel):
    escalation_level: int = pydantic.Field(
        default=1,
        ge=1,
        description='The escalation policy level to look up.',
    )
    escalation_policy_id: str | None = pydantic.Field(
        default='',
        description=(
            'A PagerDuty escalation policy id to look up instead of the '
            "project's. Empty: the project's policy."
        ),
    )


class OnCallOutput(pydantic.BaseModel):
    #: Each person field is ``None`` on the ``No one on call`` port.
    email: str | None = None
    name: str | None = None
    user_id: str | None = None
    escalation_policy_id: str | None = None
    escalation_level: int


async def on_call(
    ctx: base.PluginContext,
    credentials: dict[str, str],
    params: OnCallParams,
    call: base.StepCall,
) -> base.StepResult:
    """Find who is on call at a level of the project's escalation policy."""
    level = params.escalation_level
    async with _client.client(credentials) as client:
        # A template that renders blank or null leaves the override unset.
        override = (params.escalation_policy_id or '').strip()
        policy_id = override or await _policy_id(client, ctx)
        if policy_id is None:
            return _no_one(None, level)
        response = await client.get(
            '/oncalls',
            params={
                'escalation_policy_ids[]': policy_id,
                'escalation_levels[]': str(level),
                'include[]': 'users',
                'limit': '100',
            },
        )
        response.raise_for_status()
        payload: dict[str, typing.Any] = response.json()
    rows: list[object] = payload.get('oncalls') or []
    entries = [
        entry
        for row in rows
        if (entry := _provisioning.as_dict(row))
        and _is_mentionable(entry)
        # PagerDuty may ignore escalation_levels[], so check it here.
        and entry.get('escalation_level') == level
    ]
    if not entries:
        return _no_one(policy_id, level)
    user = _provisioning.as_dict(min(entries, key=_rank).get('user'))
    output = OnCallOutput(
        email=str(user['email']),
        name=user.get('name') or user.get('summary') or None,
        user_id=str(user['id']),
        escalation_policy_id=policy_id,
        escalation_level=level,
    )
    return base.StepResult(output=output.model_dump(), port=FOUND)


def _is_mentionable(entry: dict[str, typing.Any]) -> bool:
    user = _provisioning.as_dict(entry.get('user'))
    return bool(user.get('id') and user.get('email'))


def _no_one(policy_id: str | None, level: int) -> base.StepResult:
    output = OnCallOutput(
        escalation_policy_id=policy_id, escalation_level=level
    )
    return base.StepResult(output=output.model_dump(), port=NO_ONE)


def _rank(entry: dict[str, typing.Any]) -> tuple[bool, float, str]:
    """Sort key: schedule entries first, then the latest ``end``.

    A ``null`` end (on call with no end) ranks before any end time. The
    lowest user id breaks a tie, so the pick does not depend on the
    order PagerDuty returns.
    """
    user_id = str(_provisioning.as_dict(entry.get('user')).get('id'))
    return (not entry.get('schedule'), -_end(entry), user_id)


def _end(entry: dict[str, typing.Any]) -> float:
    end = entry.get('end')
    if not end:
        return math.inf
    try:
        return datetime.datetime.fromisoformat(str(end)).timestamp()
    except ValueError:
        return -math.inf


async def _policy_id(
    client: httpx.AsyncClient, ctx: base.PluginContext
) -> str | None:
    """The project's service policy, else the team's, else the default."""
    service_id = await _service_id(client, ctx)
    if service_id:
        response = await client.get(
            '/services/' + urllib.parse.quote(service_id, safe='')
        )
        # A deleted service falls back to the team mapping.
        if response.status_code != 404:
            response.raise_for_status()
            service = _provisioning.as_dict(response.json().get('service'))
            policy = _provisioning.as_dict(service.get('escalation_policy'))
            if policy.get('id'):
                return str(policy['id'])
    return _provisioning.escalation_policy_id(ctx, ctx.team_slug)


async def _service_id(
    client: httpx.AsyncClient, ctx: base.PluginContext
) -> str | None:
    if ctx.integration_slug:
        edge = _services.find_connection(ctx, ctx.integration_slug)
        if edge is not None and edge.identifier:
            return edge.identifier
    return await _services.resolve_service_id(client, ctx)


class PagerDutySteps(base.WorkflowStepsCapability):
    """Read-only PagerDuty lookups for workflows."""

    @classmethod
    def steps(cls) -> list[base.WorkflowStepDescriptor]:
        return [
            base.WorkflowStepDescriptor.model_validate(
                {
                    'name': 'on_call',
                    'category': 'action',
                    'label': 'PagerDuty on-call',
                    'description': (
                        'Finds who is on call at an escalation level for '
                        "the project's PagerDuty escalation policy, or for "
                        'the escalation policy the step names.'
                    ),
                    'params_model': f'{__name__}:OnCallParams',
                    'output_model': f'{__name__}:OnCallOutput',
                    'sample_output': {
                        'email': 'jane@example.com',
                        'name': 'Jane Doe',
                        'user_id': 'PUSER01',
                        'escalation_policy_id': 'PPOLICY',
                        'escalation_level': 1,
                    },
                    'ports': (FOUND, NO_ONE),
                    'timeout_seconds': 60,
                    'retries': 2,
                    'callable': f'{__name__}:on_call',
                }
            )
        ]
