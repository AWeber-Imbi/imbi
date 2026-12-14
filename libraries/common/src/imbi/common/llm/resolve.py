"""Find the catalog model that a call uses (ADR 0018).

The order is: the explicit model, the team default, the organization
default, then the environment. The first level that names a model wins.
When that model cannot be used, :class:`ModelUnusable` is raised and no
other level is tried. The environment applies only when no level names
a model.

A model with a ``monthly_spend_cap`` cannot be used when its spend of
the calendar month (UTC) is at or over the cap (:func:`month_spend`).

The catalog is per organization: every query reads only the models
that ``BELONGS_TO`` the organizations of the call. The defaults are
``Organization -[:USES_DEFAULT_MODEL]-> AIModel`` and
``Team -[:USES_DEFAULT_MODEL]-> AIModel``, for a team of that
organization.
"""

import collections.abc
import dataclasses
import decimal
import typing

import fastapi
import psycopg

from imbi.common import graph, models
from imbi.common.auth import encryption
from imbi.common.llm import drivers as llm_drivers
from imbi.common.prompts import resolve as prompt_resolve

#: ``unsupported_driver`` is for a consumer that can call only some
#: drivers, ``provider_credentials_unavailable`` for a consumer that has
#: no credential for the provider, and ``not_configured`` for a consumer
#: with no environment level (the agent harness), and
#: ``endpoint_refused`` for a provider base URL that
#: :func:`imbi.common.llm.drivers.check_endpoint` refuses (the agent
#: harness); :func:`resolve_model` raises none of them.
#: :func:`decision_endpoint` raises ``not_decision_model`` and
#: ``provider_credentials_unavailable``.
Reason = typing.Literal[
    'not_found',
    'disabled',
    'provider_disabled',
    'not_allowed',
    'spend_cap',
    'unsupported_driver',
    'provider_credentials_unavailable',
    'not_configured',
    'endpoint_refused',
    'not_decision_model',
]
Source = typing.Literal['explicit', 'team', 'org', 'env']

#: The model by id or by slug, in the organizations ``org_ids``. The
#: same slug can be in more than one organization; the rows are in
#: organization slug order, and the first enabled one is used.
EXPLICIT_QUERY: typing.LiteralString = """
MATCH (m:AIModel)-[:BELONGS_TO]->(o:Organization)
WHERE o.id IN {org_ids} AND (m.id = {model} OR m.slug = {model})
OPTIONAL MATCH (m)-[:SERVED_BY]->(p:AIProvider)
RETURN m, p, o, m.enabled AS enabled
ORDER BY o.slug
"""

#: The model by its row id only, in the organizations ``org_ids``. A
#: stored id never resolves to another row by its slug.
ID_QUERY: typing.LiteralString = """
MATCH (m:AIModel)-[:BELONGS_TO]->(o:Organization)
WHERE o.id IN {org_ids} AND m.id = {model}
OPTIONAL MATCH (m)-[:SERVED_BY]->(p:AIProvider)
RETURN m, p, o, m.enabled AS enabled
ORDER BY o.slug
"""

#: The model by its vendor ``model_id``, in the organizations
#: ``org_ids``, in the order of :data:`EXPLICIT_QUERY`.
MODEL_ID_QUERY: typing.LiteralString = """
MATCH (m:AIModel)-[:BELONGS_TO]->(o:Organization)
WHERE o.id IN {org_ids} AND m.model_id = {model_id}
OPTIONAL MATCH (m)-[:SERVED_BY]->(p:AIProvider)
RETURN m, p, o, m.enabled AS enabled
ORDER BY o.slug
"""

#: The default model of the team ``{team}`` (``tm``, ``tp``) and of the
#: organization (``om``, ``op``). The team must be in the organization.
DEFAULTS_QUERY: typing.LiteralString = """
MATCH (o:Organization {{id: {org}}})
OPTIONAL MATCH (o)<-[:BELONGS_TO]-(:Team {{id: {team}}})
      -[:USES_DEFAULT_MODEL]->(tm:AIModel)-[:BELONGS_TO]->(o)
OPTIONAL MATCH (tm)-[:SERVED_BY]->(tp:AIProvider)
OPTIONAL MATCH (o)-[:USES_DEFAULT_MODEL]->(om:AIModel)-[:BELONGS_TO]->(o)
OPTIONAL MATCH (om)-[:SERVED_BY]->(op:AIProvider)
RETURN o, tm, tp, om, op
"""

#: The cost of each AI model in the calendar month (UTC), from the
#: prompt runs and decision calls (``ai_runtime``) and the agent usage
#: reports (``tickets``). Both schemas are in the graph database; imbi-api
#: creates them. A row with an unknown cost adds nothing.
MONTH_SPEND_QUERY: typing.LiteralString = """
WITH month AS (
    SELECT date_trunc('month', NOW() AT TIME ZONE 'UTC')
           AT TIME ZONE 'UTC' AS start
)
SELECT ai_model_id, SUM(cost) FROM (
    SELECT ai_model_id, cost_usd AS cost FROM ai_runtime.ai_model_calls
     WHERE ai_model_id = ANY(%(ids)s)
       AND started_at >= (SELECT start FROM month)
    UNION ALL
    SELECT ai_model_id, cost FROM tickets.budget_ledger
     WHERE ai_model_id = ANY(%(ids)s)
       AND recorded_at >= (SELECT start FROM month)
    UNION ALL
    SELECT ai_model_id, cost FROM ai_runtime.decision_spend
     WHERE ai_model_id = ANY(%(ids)s)
       AND recorded_at >= (SELECT start FROM month)
    UNION ALL
    SELECT ai_model_id, cost FROM tickets.deleted_model_spend
     WHERE ai_model_id = ANY(%(ids)s)
       AND recorded_at >= (SELECT start FROM month)
) AS spend
GROUP BY ai_model_id
"""


class ModelUnusable(Exception):
    """The model that a level names cannot be used."""

    def __init__(self, reason: Reason, model: str, message: str) -> None:
        super().__init__(message)
        self.reason: Reason = reason
        self.model = model
        self.message = message


def http_error(error: ModelUnusable) -> fastapi.HTTPException:
    """The HTTP error of an endpoint for ``error``: ``403``
    (``model_not_allowed``) for ``not_allowed``, else ``422``."""
    if error.reason == 'not_allowed':
        return prompt_resolve.ModelNotAllowed(error.message)
    return fastapi.HTTPException(status_code=422, detail=error.message)


@dataclasses.dataclass(frozen=True)
class ResolvedModel:
    """The model a call uses, and the level that named it."""

    source: Source
    #: ``None`` for ``env``: the caller uses its configured model.
    model: models.AIModel | None = None


async def resolve_model(
    db: graph.Graph,
    org_ids: prompt_resolve.OrgIds,
    *,
    model: str | None = None,
    model_id: str | None = None,
    ai_model_id: str | None = None,
    team_id: str | None = None,
    email: str | None = None,
    admin: bool = False,
    drivers: collections.abc.Collection[str] | None = None,
) -> ResolvedModel:
    """Return the model for a call in the organizations ``org_ids``.

    Parameters:
        org_ids: The organization of the call. A consumer with no
            organization (a global system prompt) passes each
            organization of the user; then only the explicit model is
            read.
        model: The explicit model, by id or slug.
        model_id: The explicit model, by its vendor model id (a caller
            that names a model as the provider does).
        ai_model_id: The explicit model, by its row id only (an id that
            a consumer stored).
        team_id: The team of the call. Its default is the second level,
            and a ``restricted`` model must allow it.
        email: The user of the call. A ``restricted`` model must allow
            one of the user's teams.
        admin: An admin may use a ``restricted`` model.
        drivers: The drivers that the consumer can call; ``None`` for
            every driver.

    Raises:
        ModelUnusable: The model that the first level names is missing,
            disabled, served by a disabled provider or by a driver not
            in ``drivers``, not allowed, or at its spend cap.

    """
    source: Source = 'explicit'
    if ai_model_id is not None or model is not None or model_id is not None:
        name = str(ai_model_id or model or model_id)
        query, key = (
            (ID_QUERY, 'model')
            if ai_model_id is not None
            else (EXPLICIT_QUERY, 'model')
            if model is not None
            else (MODEL_ID_QUERY, 'model_id')
        )
        records = await db.execute(
            query,
            {key: name, 'org_ids': list(org_ids)},
            ['m', 'p', 'o', 'enabled'],
        )
        if not records:
            raise ModelUnusable(
                'not_found', name, f'AI model {name!r} is not in the catalog'
            )
        record = prompt_resolve.first_enabled(records)
    elif len(org_ids) == 1:
        records = await db.execute(
            DEFAULTS_QUERY,
            {'org': org_ids[0], 'team': team_id},
            ['o', 'tm', 'tp', 'om', 'op'],
        )
        row = records[0] if records else {}
        if prompt_resolve.vertex_props(row.get('tm')) is not None:
            source, record = 'team', {'m': row['tm'], 'p': row['tp']}
        elif prompt_resolve.vertex_props(row.get('om')) is not None:
            source, record = 'org', {'m': row['om'], 'p': row['op']}
        else:
            return ResolvedModel(source='env')
        record['o'] = row['o']
        name = ''
    else:
        return ResolvedModel(source='env')
    found = _parse(record, name)
    await _check(db, found, team_id, email, admin=admin, drivers=drivers)
    return ResolvedModel(source=source, model=found)


def decision_endpoint(model: models.AIModel) -> tuple[str, str]:
    """Return the API key and the base URL of the TypeSafe decision
    ``model``.

    Raises:
        ModelUnusable: ``not_decision_model`` for a model that is not a
            decision model, ``provider_credentials_unavailable`` for a
            provider with no stored key.

    """
    if model.model_type != 'decision':
        raise ModelUnusable(
            'not_decision_model',
            model.slug,
            f'AI model {model.slug!r} is not a TypeSafe decision model',
        )
    provider = model.provider
    api_key = encryption.decrypt_config_value(provider.credentials_encrypted)
    if not api_key:
        raise ModelUnusable(
            'provider_credentials_unavailable',
            model.slug,
            'provider_credentials_unavailable: AI provider '
            f'{provider.slug!r} has no stored credentials',
        )
    base_url = llm_drivers.resolve_base_url(provider.driver, provider.base_url)
    return api_key, base_url or ''


async def over_cap(
    conn: psycopg.AsyncConnection[typing.Any],
    ai_model_id: str | None,
    cap: decimal.Decimal | None,
) -> decimal.Decimal | None:
    """Return the month-to-date spend of the AIModel ``ai_model_id`` when
    it is at or over ``cap``; ``None`` when it is under, or there is no
    model or no cap."""
    if ai_model_id is None or cap is None:
        return None
    spend = (await month_spend(conn, [ai_model_id])).get(
        ai_model_id, decimal.Decimal(0)
    )
    return spend if spend >= cap else None


PROVIDER_QUERY: typing.LiteralString = """
MATCH (p:AIProvider {{id: {id}}})
      -[:BELONGS_TO]->(o:Organization {{id: {org_id}}})
RETURN p, o
"""


def parse_provider(record: dict[str, typing.Any]) -> models.AIProvider:
    """Parse a ``p, o`` row into an ``AIProvider``."""
    return models.AIProvider.model_validate(
        {
            **graph.parse_agtype(record['p']),
            'organization': graph.parse_agtype(record['o']),
        }
    )


async def find_provider(
    db: graph.Graph, org_id: str, provider_id: str
) -> models.AIProvider | None:
    """Return the AI provider ``provider_id`` of the organization
    ``org_id``; ``None`` when it has none with that id."""
    records = await db.execute(
        PROVIDER_QUERY, {'id': provider_id, 'org_id': org_id}, ['p', 'o']
    )
    return parse_provider(records[0]) if records else None


async def month_spend(
    conn: psycopg.AsyncConnection[typing.Any], ids: list[str]
) -> dict[str, decimal.Decimal]:
    """Return the USD spend of each AI model id of ``ids`` in the
    calendar month (UTC); a model with no spend is not in the result."""
    cursor = await conn.execute(MONTH_SPEND_QUERY, {'ids': ids})
    return {
        model_id: spend
        for model_id, spend in await cursor.fetchall()
        if spend is not None
    }


def _parse(record: dict[str, typing.Any], name: str) -> models.AIModel:
    props = prompt_resolve.vertex_props(record['m']) or {}
    provider = prompt_resolve.vertex_props(record['p'])
    if provider is None:
        name = str(props.get('slug', name))
        # Not ``not_found``: a caller can treat that as "not in the
        # catalog" and use another model.
        raise ModelUnusable(
            'provider_disabled', name, f'AI model {name!r} has no provider'
        )
    org = prompt_resolve.vertex_props(record['o']) or {}
    return models.AIModel.model_validate(
        {
            **props,
            'organization': org,
            'provider': {**provider, 'organization': org},
        }
    )


async def _check(
    db: graph.Graph,
    model: models.AIModel,
    team_id: str | None,
    email: str | None,
    *,
    admin: bool,
    drivers: collections.abc.Collection[str] | None,
) -> None:
    slug = model.slug
    if not model.enabled:
        raise ModelUnusable('disabled', slug, f'AI model {slug!r} is disabled')
    if not model.provider.enabled:
        raise ModelUnusable(
            'provider_disabled',
            slug,
            f'AI provider {model.provider.slug!r} of AI model {slug!r} '
            'is disabled',
        )
    if drivers is not None and model.provider.driver not in drivers:
        raise ModelUnusable(
            'unsupported_driver',
            slug,
            f'AI model {slug!r} is served by driver '
            f'{model.provider.driver!r}; only {", ".join(sorted(drivers))} '
            'can be used here',
        )
    if not admin and model.access_scope == 'restricted':
        try:
            await prompt_resolve.check_model_teams(
                db,
                slug,
                f'The model {slug!r} is restricted to teams that do not '
                'include the caller',
                org_ids=[model.organization.id],
                email=email,
                team_id=team_id,
            )
        except prompt_resolve.ModelNotAllowed as e:
            detail = typing.cast('dict[str, str]', e.detail)
            raise ModelUnusable(
                'not_allowed', slug, detail['message']
            ) from None
    cap = model.monthly_spend_cap
    if cap is None:
        return
    # ponytail: the calls in flight are not counted, so concurrent
    # calls can go over the cap by their cost. Reserve the cost before
    # the call if that overshoot is too large.
    async with db.pool.connection() as conn:
        spend = await over_cap(conn, model.id, cap)
    if spend is not None:
        raise ModelUnusable(
            'spend_cap',
            slug,
            f'AI model {slug!r} reached its monthly spend cap of '
            f'{cap} USD (spend this month: {spend} USD)',
        )
