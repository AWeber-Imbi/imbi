import collections.abc
import dataclasses
import datetime
import decimal
import functools
import json
import re
import typing
import urllib.parse
import warnings
import zoneinfo

import nanoid
import pydantic
import pydantic_core
import re2
import slugify
from jsonschema_models import models as schema_models
from pydantic import alias_generators

from imbi.common import labels, versioning
from imbi.common.llm import drivers

__all__ = [
    'AIModel',
    'AIModelType',
    'AIProvider',
    'AIProviderWorkloadIdentity',
    'Advisory',
    'Agent',
    'AgentSettings',
    'AgentVersion',
    'Blueprint',
    'BlueprintAssignment',
    'BlueprintEdge',
    'BlueprintFilter',
    'ChoiceQuestion',
    'Comment',
    'CommentThread',
    'CommitRecord',
    'Component',
    'ComponentIdentifier',
    'ComponentNote',
    'ComponentRelease',
    'ComponentStatus',
    'DecisionQuestion',
    'DecisionQuestionId',
    'DeploymentEvent',
    'Document',
    'DocumentTemplate',
    'Edge',
    'Embeddable',
    'Embedding',
    'Environment',
    'Event',
    'FieldGroup',
    'GraphModel',
    'IdentityConnection',
    'Integration',
    'LinkDefinition',
    'MCPServer',
    'MembershipProperties',
    'Node',
    'NoulCriteria',
    'NoulQuestion',
    'OperationLog',
    'Organization',
    'OrganizationEdge',
    'Project',
    'ProjectRelationships',
    'ProjectType',
    'Prompt',
    'PromptKind',
    'PromptLabel',
    'PromptMessage',
    'PromptParams',
    'PromptVariable',
    'PromptVersion',
    'PullRequestRecord',
    'PullRequestReviewRecord',
    'PullRequestReviewRequestsRecord',
    'RelationshipEdge',
    'RelationshipLink',
    'Release',
    'ReleaseApproval',
    'ReleaseComponentBatch',
    'ReleaseComponentEdge',
    'ReleaseComponentRecord',
    'ReleaseLink',
    'ReleasePeriod',
    'Schema',
    'ScoreQuestion',
    'ServiceAccount',
    'StageTargets',
    'SwarmSettings',
    'Tag',
    'TagFormat',
    'TagRecord',
    'TargetFactors',
    'Team',
    'User',
    'WebhookIntegrationEdge',
    'effective_component_status',
    'parse_duration',
    'parse_scopes',
]

Schema = schema_models.Schema


@dataclasses.dataclass(frozen=True, slots=True)
class Edge:
    """An edge between two nodes in the graph."""

    rel_type: str
    direction: typing.Literal['INCOMING', 'OUTGOING']


@dataclasses.dataclass(frozen=True, slots=True)
class Embeddable:
    """Marks a field for automatic embedding generation.

    Attach via ``typing.Annotated`` metadata, similar to
    ``Edge``.  Fields annotated with ``Embeddable`` are
    automatically embedded when nodes are created or merged.

    """

    model_name: str = 'text'
    chunk: bool = False
    mimetype: str = 'text/plain'


class GraphModel(pydantic.BaseModel):
    """Minimal base for any model stored as a graph vertex.

    Provides identity (``id``), timestamps, and
    ``extra='ignore'`` so AGE metadata is silently dropped.
    Subclass ``Node`` when you also need ``name``/``slug``.

    """

    model_config = pydantic.ConfigDict(extra='ignore')

    id: str = pydantic.Field(
        default_factory=nanoid.generate,
    )
    created_at: datetime.datetime = pydantic.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
    )
    updated_at: datetime.datetime | None = None


class Node(GraphModel):
    """Graph node with business identity fields.

    The ``icon`` attribute can either be a URL or a CSS
    class name.

    """

    name: typing.Annotated[str, Embeddable()]
    slug: str
    description: typing.Annotated[
        str | None,
        Embeddable(chunk=True, mimetype='text/markdown'),
    ] = None
    icon: pydantic.HttpUrl | str | None = None


def _initiative_keys(value: list[str]) -> list[str]:
    """Return the keys as an initiative has them: uppercase, each
    once."""
    keys = (key.strip().upper() for key in value)
    return list(dict.fromkeys(key for key in keys if key))


class BlueprintFilter(pydantic.BaseModel):
    """Filter criteria for blueprint applicability.

    All fields use ``list[str]`` — a blueprint matches when the
    context value is contained in the list.  Multiple fields are
    ANDed together.  Omitted fields match everything.

    """

    model_config = pydantic.ConfigDict(extra='forbid')

    project_type: list[str] = []
    environment: list[str] = []
    #: The ticket fields; only a ``Ticket`` blueprint has them.
    ticket_type: list[str] = []
    priority: list[str] = []
    #: Matches when one or more labels of the ticket are in the list.
    #: The labels are normalized as ticket labels are.
    label: typing.Annotated[
        list[str], pydantic.AfterValidator(labels.normalize_labels)
    ] = []
    #: The keys of initiatives. Matches the tickets in one of them.
    initiative: typing.Annotated[
        list[str], pydantic.AfterValidator(_initiative_keys)
    ] = []


#: The filter fields of each kind of blueprint.
_TICKET_FILTERS = ('ticket_type', 'priority', 'label', 'initiative')
_OTHER_FILTERS = ('project_type', 'environment')


class RelationshipEdge(pydantic.BaseModel):
    """Base model for dynamic edge property models.

    Relationship blueprints extend this via
    ``pydantic.create_model`` to add data-driven fields.
    """

    model_config = pydantic.ConfigDict(extra='ignore')


@functools.lru_cache(maxsize=256)
def pattern_adapter(pattern: str) -> pydantic.TypeAdapter[str] | None:
    """Return an adapter that checks a string against ``pattern`` with
    the regex engine of pydantic; ``None`` when that engine cannot use
    ``pattern``.

    That engine runs in linear time, so a pattern of a blueprint cannot
    make a value check hang. It has no lookarounds and no
    backreferences.
    """
    try:
        return pydantic.TypeAdapter(
            typing.Annotated[str, pydantic.StringConstraints(pattern=pattern)]
        )
    except pydantic_core.SchemaError:
        return None


def pattern_error(pattern: str) -> str | None:
    """Return why the regex engine of pydantic cannot use ``pattern``;
    ``None`` when it can (see :func:`pattern_adapter`)."""
    if pattern_adapter(pattern) is None:
        return (
            'is not a supported regular expression (lookarounds and '
            'backreferences are not supported)'
        )
    return None


#: Keywords whose values are data, not schemas.
_DATA_KEYWORDS = frozenset(
    {'const', 'default', 'dependentRequired', 'enum', 'examples'}
)
#: Keywords whose values map names to schemas.
_NAMED_SCHEMAS = frozenset(
    {
        '$defs',
        'definitions',
        'dependentSchemas',
        'patternProperties',
        'properties',
    }
)


def _has_refs(node: object) -> bool:
    """Return ``True`` when ``node`` has a ``$ref`` or ``$dynamicRef`` at
    any depth. A reference can make data (such as ``default``) or the
    names of ``properties`` a schema, so the walk then reads every
    value."""
    stack: list[object] = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(typing.cast(list[object], item))
        elif isinstance(item, dict):
            item = typing.cast(dict[str, object], item)
            if '$ref' in item or '$dynamicRef' in item:
                return True
            stack.extend(item.values())
    return False


def _schemas(
    node: object, skip_data: bool
) -> collections.abc.Iterator[dict[str, object]]:
    """Yield the schema ``node`` and each subschema in it. With
    ``skip_data``, data (such as ``default``) and ``x-`` annotations
    are not schemas, and the keys of ``properties`` are names; without
    it, every object at every depth is a schema."""
    if isinstance(node, list):
        for item in typing.cast(list[object], node):
            yield from _schemas(item, skip_data)
        return
    if not isinstance(node, dict):
        return
    schema = typing.cast(dict[str, object], node)
    yield schema
    for key, value in schema.items():
        if skip_data and (key in _DATA_KEYWORDS or key.startswith('x-')):
            continue
        if skip_data and key in _NAMED_SCHEMAS and isinstance(value, dict):
            value = list(typing.cast(dict[str, object], value).values())
        yield from _schemas(value, skip_data)


def schema_keys(schema: object) -> set[str]:
    """Return the keywords of the whole JSON ``schema`` and its
    subschemas. A ``$ref`` makes every key count."""
    skip_data = not _has_refs(schema)
    return {key for node in _schemas(schema, skip_data) for key in node}


def unevaluated_re(schema: Schema) -> bool:
    """Return ``True`` when ``schema`` uses ``unevaluatedProperties``
    and ``patternProperties``. jsonschema then matches keys with Python
    ``re``, which can backtrack for a long time."""
    return {'patternProperties', 'unevaluatedProperties'} <= schema_keys(
        schema.model_dump(mode='json', by_alias=True, exclude_none=True)
    )


def _patterns(node: object, skip_data: bool) -> collections.abc.Iterator[str]:
    """Yield each ``pattern`` and ``patternProperties`` key of the schema
    ``node`` and its subschemas (see :func:`_schemas`)."""
    for schema in _schemas(node, skip_data):
        if isinstance(pattern := schema.get('pattern'), str):
            yield pattern
        if isinstance(keys := schema.get('patternProperties'), dict):
            yield from typing.cast(dict[str, object], keys)


def check_patterns(schema: Schema) -> Schema:
    """Return ``schema`` of a new blueprint after a check that the regex
    engine can use each pattern in it, at every depth.

    A stored schema loads without this check, so the API calls it for
    a schema that a request sends as a JSON string.
    """
    dumped = schema.model_dump(mode='json', by_alias=True, exclude_none=True)
    properties = typing.cast(dict[str, object], dumped.get('properties') or {})
    root = {k: v for k, v in dumped.items() if k != 'properties'}
    scopes = [*properties.items(), ('the schema', root)]
    skip_data = not _has_refs(dumped)
    for name, node in scopes:
        for pattern in _patterns(node, skip_data):
            if error := pattern_error(pattern):
                raise ValueError(f'{name}: pattern {pattern!r} {error}')
    if unevaluated_re(schema):
        raise ValueError(
            'unevaluatedProperties cannot be used with patternProperties'
        )
    return schema


def _optional_string(schema: dict[str, typing.Any]) -> None:
    """Show a field as a string that a client can leave out or send as
    null."""
    schema.pop('type', None)
    schema['anyOf'] = [{'type': 'string'}, {'type': 'null'}]
    schema['default'] = None


class Blueprint(Node):
    # Optional on input: ``_default_slug`` makes it from ``name``.
    slug: str = pydantic.Field(default='', json_schema_extra=_optional_string)
    kind: typing.Literal['node', 'relationship'] = 'node'
    type: (
        typing.Literal[
            'Team',
            'Environment',
            'ProjectType',
            'Project',
            'Organization',
            'Integration',
            'Ticket',
            'Deployment',
        ]
        | None
    ) = None
    source: str | None = None
    target: str | None = None
    edge: str | None = None
    enabled: bool = True
    priority: int = 0
    filter: BlueprintFilter | None = None
    json_schema: Schema
    version: int = 0

    @pydantic.model_validator(mode='before')
    @classmethod
    def _default_slug(cls, data: typing.Any) -> typing.Any:
        if isinstance(data, dict):
            values = typing.cast('dict[str, typing.Any]', data)
            name = values.get('name')
            if values.get('slug') is None and isinstance(name, str):
                return {**values, 'slug': slugify.slugify(name)}
        return data

    @pydantic.model_validator(mode='after')
    def validate_kind_fields(self) -> typing.Self:
        """Validate kind-specific required fields."""
        if self.kind == 'node':
            if not self.type:
                raise ValueError('type is required for node blueprints')
            invalid = [
                f
                for f in ('source', 'target', 'edge')
                if getattr(self, f) is not None
            ]
            if invalid:
                raise ValueError(
                    f'{", ".join(invalid)} must be None for node blueprints'
                )
        else:
            if self.type is not None:
                raise ValueError(
                    'type must be None for relationship blueprints'
                )
            missing = [
                f for f in ('source', 'target', 'edge') if not getattr(self, f)
            ]
            if missing:
                raise ValueError(
                    f'{", ".join(missing)} required for '
                    f'relationship blueprints'
                )
        if self.filter is not None:
            wrong = (
                _OTHER_FILTERS if self.type == 'Ticket' else _TICKET_FILTERS
            )
            invalid = [f for f in wrong if getattr(self.filter, f)]
            if invalid:
                raise ValueError(
                    f'filter {", ".join(invalid)} is not valid for '
                    f'{self.type or "relationship"} blueprints'
                )
        return self

    @pydantic.model_validator(mode='after')
    def generate_and_validate_slug(self) -> typing.Self:
        """Generate slug from name if not provided and validate it."""
        self.slug = self.slug.lower()

        # Validate slug format
        if not self.slug:
            raise ValueError('Slug cannot be empty')
        if not all(c.islower() or c.isdigit() or c == '-' for c in self.slug):
            raise ValueError(
                'Slug must contain only lowercase letters, '
                'numbers, and hyphens'
            )
        return self

    @pydantic.field_validator('filter', mode='before')
    @classmethod
    def validate_filter(
        cls,
        value: typing.Any,
    ) -> BlueprintFilter | None:
        if value is None:
            return None
        if isinstance(value, str):
            return BlueprintFilter.model_validate_json(value)
        if isinstance(value, dict):
            return BlueprintFilter.model_validate(value)
        if isinstance(value, BlueprintFilter):
            return value
        raise ValueError('Invalid filter value')

    @pydantic.field_serializer('filter')
    def serialize_filter(
        self,
        value: BlueprintFilter | None,
    ) -> str | None:
        if value is None:
            return None
        # Versions before the initiative filter refuse the key, so only a
        # filter that uses it has it.
        exclude = None if value.initiative else {'initiative'}
        return value.model_dump_json(exclude=exclude)

    # A plain validator keeps the Schema AST out of OpenAPI. Its fields
    # are named ``anyOf`` and ``$ref``, and OpenAPI tools (fastmcp) read
    # them as schema keywords.
    @pydantic.field_validator(
        'json_schema',
        mode='plain',
        json_schema_input_type=dict[str, typing.Any],
    )
    @classmethod
    def validate_json_schema(
        cls,
        value: typing.Any,
    ) -> Schema:
        if isinstance(value, str):
            # A stored schema: a bad pattern in it must not stop the
            # blueprints from loading (the models skip it).
            return Schema.model_validate_json(value)
        elif isinstance(value, dict):
            return check_patterns(Schema.model_validate(value))
        elif isinstance(value, Schema):
            return value
        raise ValueError('Invalid JSON Schema value')

    @pydantic.field_serializer('json_schema')
    def serialize_json_schema(self, value: Schema) -> str:
        return value.model_dump_json(indent=0)


class BlueprintAssignment(pydantic.BaseModel):
    priority: int = 0


class BlueprintEdge(typing.NamedTuple):
    node: Blueprint
    properties: BlueprintAssignment


class RelationshipLink(pydantic.BaseModel):
    """A hypermedia-style link to related resources."""

    href: str
    count: int


class TagFormat(pydantic.BaseModel):
    """A named release/deploy tag-format policy.

    ``label`` is the human-facing name shown in the UI (e.g. ``Semver``
    or ``CalVer``); ``pattern`` is a regular expression a tag must match.
    A tag is accepted when it matches *any* configured ``TagFormat`` --
    see ``imbi.common.versioning.matches_tag_formats``.

    Patterns are matched with RE2 (no backreferences or lookarounds; see
    ``imbi.common.versioning.compile_tag_pattern``) and validated as
    compilable at assignment time, so an invalid expression is rejected
    at the API boundary rather than at deploy/release time.  An earlier
    spelling of a built-in pattern is rewritten to the current one.

    ``scheme`` is an optional calver.org scheme such as ``YY.0M.MICRO``.
    When it is set, ``pattern`` is derived from it (any ``pattern`` sent
    with it is replaced), and the next tag is suggested from the scheme
    (see ``imbi.common.versioning.next_scheme_tag``).
    """

    model_config = pydantic.ConfigDict(frozen=True)

    label: str = pydantic.Field(min_length=1, max_length=64)
    pattern: str = pydantic.Field(min_length=1, max_length=512)
    # Left out when not set, so a format with no scheme is stored and
    # returned as it was before schemes existed.
    scheme: str | None = pydantic.Field(
        default=None, max_length=64, exclude_if=lambda v: v is None
    )

    @pydantic.model_validator(mode='before')
    @classmethod
    def _derive_pattern(cls, data: typing.Any) -> typing.Any:
        if not isinstance(data, dict):
            return data
        values = typing.cast(dict[str, typing.Any], data)
        legacy = versioning.LEGACY_TAG_PATTERNS.get(
            str(values.get('pattern') or '')
        )
        if legacy:
            values = {**values, 'pattern': legacy}
        if not values.get('scheme'):
            return values
        scheme = str(values['scheme']).strip()
        return {
            **values,
            'scheme': scheme,
            'pattern': versioning.calver_scheme_pattern(scheme),
        }

    @pydantic.field_validator('pattern')
    @classmethod
    def _validate_pattern(cls, value: str) -> str:
        try:
            versioning.compile_tag_pattern(value)
        except re2.error as exc:
            raise ValueError(
                f'Invalid regular expression: {exc}. Backreferences and'
                ' lookaround assertions are not supported.'
            ) from exc
        return value


# Convenience constant for seeding the common-case semver policy (e.g.
# ``1.2.3`` / ``v1.2.3``); unconfigured orgs/types impose no restriction.
SEMVER_TAG_FORMAT: typing.Final[TagFormat] = TagFormat(
    label='Semver',
    pattern=versioning.SEMVER_TAG_PATTERN,
)


#: Who may see *which people* read a document, as opposed to how many.
#: Aggregate readership is an operational signal; a named list of who
#: read what and for how long is surveillance-shaped, so it is gated
#: separately from the aggregate and defaults to the narrowest setting
#: that still lets an author learn who reads their own work.
DocumentAnalyticsIdentities = typing.Literal[
    'enabled',  # anyone holding document:analytics:read_identities
    'authors_only',  # that, plus the document's own author
    'disabled',  # nobody; aggregate counts only
]


class SwarmSettings(pydantic.BaseModel):
    """The swarm settings of an organization (ADR 0029, D11). They
    replace the ``config.toml`` of the ``imbi-automations`` CLI."""

    #: The most projects that one run can select.
    max_projects_per_run: int = pydantic.Field(default=500, ge=1)
    #: The most project runs that run at one time, in all runs.
    max_concurrent_project_runs: int = pydantic.Field(default=5, ge=1)
    #: The most that one run can cost, in USD. A starter can set a lower
    #: limit, not a higher one. ``None``: no organization limit.
    max_cost_per_run: decimal.Decimal | None = pydantic.Field(
        default=None, ge=0, max_digits=14, decimal_places=6
    )
    #: Commit messages written by the AI model.
    ai_commits: bool = False
    git_user_name: str = pydantic.Field(
        default='Imbi Automations', min_length=1
    )
    git_user_email: pydantic.EmailStr = 'automations@imbi.ai'
    #: The project link slugs that the engine reads, by service.
    links: dict[str, str] = pydantic.Field(
        default_factory=lambda: {
            'github': 'github-repository',
            'grafana': 'grafana-dashboard',
            'pagerduty': 'pagerduty',
            'sentry': 'sentry',
            'sonarqube': 'sonarqube',
        }
    )

    @pydantic.model_validator(mode='before')
    @classmethod
    def _parse_json(cls, value: object) -> object:
        # The graph stores a dict property as a JSON string.
        if isinstance(value, str):
            return json.loads(value)
        return value


class FieldGroup(pydantic.BaseModel):
    """A named group of project fields, as shown on the project page.

    Blueprint properties name a group with ``x-ui.group``.
    """

    slug: str = pydantic.Field(
        min_length=1, max_length=63, pattern=r'^[a-z0-9][a-z0-9-]*$'
    )
    label: str = pydantic.Field(min_length=1, max_length=64)


#: A factor of an initiative level on the To do targets.
TargetFactor = typing.Annotated[
    float, pydantic.Field(gt=0, le=100, allow_inf_nan=False)
]


class TargetFactors(pydantic.BaseModel):
    """The number that multiplies a To do target for a ticket in an
    initiative of each level. A ticket in no initiative keeps the
    target."""

    low: TargetFactor = 2
    medium: TargetFactor = 1
    high: TargetFactor = 0.5


class ActionTargets(pydantic.BaseModel):
    """The hours for each To do action."""

    answer: int = pydantic.Field(default=4, ge=1)
    review: int = pydantic.Field(default=24, ge=1)
    ship: int = pydantic.Field(default=24, ge=1)
    go_no_go: int = pydantic.Field(default=168, ge=1)


class StageTargets(ActionTargets):
    """The hours that a ticket can wait on a person for each To do action
    before it is late."""

    by_level: TargetFactors = pydantic.Field(default_factory=TargetFactors)

    @pydantic.model_validator(mode='before')
    @classmethod
    def _parse_json(cls, value: object) -> object:
        # The graph stores a dict property as a JSON string.
        if isinstance(value, str):
            return json.loads(value)
        return value


InitiativeLevel = typing.Literal['low', 'medium', 'high']

#: A weight of an initiative level.
InitiativeWeight = typing.Annotated[
    float, pydantic.Field(gt=0, le=1000, allow_inf_nan=False)
]


class InitiativeWeights(pydantic.BaseModel):
    """The weight of each initiative level (ADR 0038). The share of an
    initiative is its weight divided by the weights of all the
    initiatives that have ready work."""

    low: InitiativeWeight = 1
    medium: InitiativeWeight = 2
    high: InitiativeWeight = 4
    #: The level of the tickets that have no initiative.
    no_initiative: InitiativeLevel = 'medium'

    @pydantic.model_validator(mode='before')
    @classmethod
    def _parse_json(cls, value: object) -> object:
        return _parse_json(value)


class PromotionPolicy(pydantic.BaseModel):
    """Which projects Imbi promotes for the stages of a process
    (ADR 0039). The controls of ADR 0017 apply as well."""

    #: The slugs of the project types that Imbi promotes. Empty: all.
    project_types: list[str] = pydantic.Field(
        default_factory=list[str], max_length=100
    )
    #: A project fact. A project whose value of it is ``false`` opted out.
    opt_out_fact: str | None = pydantic.Field(
        default=None, max_length=100, pattern=r'^[A-Za-z_][A-Za-z0-9_]*$'
    )
    #: The principals that deploy for Imbi. A deployment by another
    #: principal after the source was deployed holds the promotion: it can
    #: be a rollback. ``imbi-workflows`` holds it too, unless Imbi promoted
    #: that commit.
    principals: list[str] = pydantic.Field(
        default_factory=list[str], max_length=20
    )

    @pydantic.model_validator(mode='before')
    @classmethod
    def _parse_json(cls, value: object) -> object:
        return _parse_json(value)


OPSLOG_ENTRY_TYPES = typing.Literal[
    'Configured',
    'Decommissioned',
    'Deployed',
    'Migrated',
    'Provisioned',
    'Released',
    'Restarted',
    'Rolled Back',
    'Scaled',
    'Upgraded',
]


class Organization(Node):
    # The slug goes into URLs, claims, and agent prompts.
    slug: str = pydantic.Field(
        min_length=1, max_length=63, pattern=r'^[a-z0-9][a-z0-9-]*$'
    )
    tag_formats: list[TagFormat] = []

    document_analytics_identities: DocumentAnalyticsIdentities = 'authors_only'
    #: The team id of the Slack workspace of the organization (for
    #: example ``T012AB3CD``). imbi-slackbot serves only the members of
    #: the organization whose id is the id of its workspace.
    slack_team_id: str | None = pydantic.Field(
        default=None, pattern=r'^[A-Z0-9]+$'
    )
    #: The IANA time zone that gives the dates of the organization
    #: (for example the days of a release period) one meaning.
    timezone: str = 'UTC'
    #: The swarm settings (ADR 0029).
    swarm: SwarmSettings = pydantic.Field(default_factory=SwarmSettings)
    #: The project field groups, in display order.
    field_groups: list[FieldGroup] = []
    #: The To do targets of the organization, by action.
    stage_targets: StageTargets = pydantic.Field(default_factory=StageTargets)
    #: The weights of the initiative levels.
    initiative_weights: InitiativeWeights = pydantic.Field(
        default_factory=InitiativeWeights
    )
    #: Which projects Imbi promotes for a process.
    promotion: PromotionPolicy = pydantic.Field(
        default_factory=PromotionPolicy
    )
    #: The operations log entry types that need a ticket.
    opslog_ticket_required: list[OPSLOG_ENTRY_TYPES] = []

    @pydantic.field_validator('field_groups', mode='before')
    @classmethod
    def _parse_field_groups(cls, value: object) -> object:
        # AGE can return a nested list as a JSON string.
        if isinstance(value, str):
            return json.loads(value)
        return value

    @pydantic.field_validator('field_groups')
    @classmethod
    def _unique_field_groups(cls, value: list[FieldGroup]) -> list[FieldGroup]:
        slugs = [group.slug for group in value]
        if len(slugs) != len(set(slugs)):
            raise ValueError('Field group slugs must be unique')
        return value

    @pydantic.field_validator('timezone')
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            zoneinfo.ZoneInfo(value)
        except (zoneinfo.ZoneInfoNotFoundError, ValueError) as err:
            raise ValueError(f'Unknown time zone: {value!r}') from err
        return value


BelongsToOrganization = typing.Annotated[
    Organization, Edge(rel_type='BELONGS_TO', direction='OUTGOING')
]


class Team(Node):
    organization: BelongsToOrganization
    #: The Slack channel (id or name) that gets the ticket requests of the
    #: team after the agent's response SLA; ``None`` uses the team slug.
    #: A workflow ``slack`` step with ``team_of`` posts here too, and has
    #: no slug default.
    slack_channel: str | None = None


class Environment(Node):
    sort_order: int = 0

    label_color: typing.Annotated[
        str | None,
        pydantic.Field(
            default=None,
            pattern=r'^#[0-9A-Fa-f]{6}$',
            description='Hex color for environment labels (e.g. #3B82F6)',
        ),
    ]

    # Surface "Deploy" on the release train when true. Defaults true so
    # existing envs (which were all deployable before this flag landed)
    # keep their direct-deploy affordances without an explicit migration.
    can_deploy: bool = True

    # Surface "Promote" on the release train when true. Opt-in per env
    # so a new env doesn't accidentally accept promotes (which cut tags
    # / create GitHub Releases) before an operator has wired one up.
    can_promote: bool = False

    # Ends the promotion pipeline: no promotion step is derived from
    # this environment to the next one by ``sort_order``; that next
    # environment starts a new, independent pipeline. Lets one flat
    # environment list hold several pipelines without inventing steps
    # across the seam between them (#285).
    terminal: bool = False

    # Lets a *userless* principal (a service account acting with an
    # Integration's own credential, per the autonomous-deployment
    # principals design) deploy or promote into this environment.
    # Default false: shipping the flag grants nothing until an operator
    # opts an environment in, so a rollback daemon reaches staging only
    # once somebody said it may. Human callers are unaffected -- their
    # authority in an environment is `can_deploy` / `can_promote` alone.
    allow_autonomous: bool = False

    # The slug of the team whose members approve each deploy to this
    # environment (J24). Only a person can set it.
    approval_team: str | None = None
    # When a person last set ``approval_team``. Only approvals made since
    # then count, so a team that is set again needs new approvals.
    approval_team_since: datetime.datetime | None = None

    organization: BelongsToOrganization


#: How a project is delivered. ``project-type`` (the default) defers to
#: the ``deployable`` / ``releasable`` flags of the project's types; the
#: other three override them per project. ``disabled`` turns release and
#: deployment processing off entirely -- for a project whose releases are
#: governed outside Imbi -- so neither tab shows and the API refuses to
#: deploy, promote, or cut a release for it.
DeliveryMode = typing.Literal[
    'project-type', 'deployable', 'releasable', 'disabled'
]


class Delivery(typing.NamedTuple):
    """The resolved delivery flags of one project.

    Both false covers an explicit ``disabled`` and a project whose types
    carry neither flag. Both true is only reachable through
    ``project-type`` on a project that carries one type of each kind;
    callers that need a single answer treat that as deployable, as the
    Deployments / Releases tab choice always has.
    """

    deployable: bool
    releasable: bool

    @property
    def releases_only(self) -> bool:
        """True for a project that releases and does not deploy (a
        library): the one kind that records release actions."""
        return self.releasable and not self.deployable


def resolve_delivery(
    mode: DeliveryMode | str | None, *, deployable: bool, releasable: bool
) -> Delivery:
    """Resolve a project's delivery flags from its mode and type flags.

    ``deployable`` / ``releasable`` aggregate the project's types: true
    when *any* type carries the flag. ``project-type`` passes them
    through unchanged; the other modes replace them. A missing or
    unknown ``mode`` (a node written before the property existed) reads
    as ``project-type``.
    """
    if mode == 'disabled':
        return Delivery(deployable=False, releasable=False)
    if mode == 'deployable':
        return Delivery(deployable=True, releasable=False)
    if mode == 'releasable':
        return Delivery(deployable=False, releasable=True)
    return Delivery(deployable=deployable, releasable=releasable)


class ProjectType(Node):
    # ``deployable`` projects deploy into environments (Deployments tab);
    # ``releasable`` projects publish an artifact via tag + release with no
    # deploy step (Releases tab). The two are mutually exclusive: a type is
    # one or the other, or neither.
    deployable: bool = False
    releasable: bool = False
    organization: BelongsToOrganization

    # Overrides the organization's ``tag_formats`` when non-empty (see
    # ``imbi.common.versioning.matches_tag_formats``); empty falls back to
    # the organization policy.
    tag_formats: list[TagFormat] = []

    @pydantic.model_validator(mode='after')
    def validate_deployable_releasable_exclusive(self) -> typing.Self:
        """Reject a type marked both deployable and releasable."""
        if self.deployable and self.releasable:
            raise ValueError(
                'deployable and releasable are mutually exclusive'
            )
        return self


class Integration(Node):
    """A configuration instance of a plugin.

    An Integration is not a generic external-service record — it is one
    configured instance of an installed plugin (identified by
    :attr:`plugin`). One plugin (``github``) backs many Integrations
    (``GitHub.com``, ``GHEC``), each with its own credentials, options,
    and per-capability toggles.

    ``encrypted_credentials`` is the ONLY credential store: a mapping of
    credential field name to its Fernet-encrypted value (see
    :mod:`imbi.common.auth.encryption`). Plaintext must never be assigned;
    callers encrypt before persistence and decrypt on read via
    :func:`imbi.common.plugins.credentials.decrypt_integration_credentials`.
    """

    #: Owning organization. Optional: login-provider Integrations are
    #: global/system-owned (login happens before any org context exists)
    #: and carry no ``BELONGS_TO`` edge; service Integrations set it.
    organization: typing.Annotated[
        Organization | None,
        Edge(rel_type='BELONGS_TO', direction='OUTGOING'),
    ] = None
    team: typing.Annotated[
        Team | None,
        Edge(rel_type='MANAGED_BY', direction='OUTGOING'),
    ] = None
    #: Slug of the installed plugin that backs this Integration.
    plugin: str
    #: Integration-level option values (host, flavor, region, …).
    options: dict[str, typing.Any] = {}
    #: Fernet-encrypted credential blob, keyed by credential field name.
    encrypted_credentials: dict[str, str] = {}
    #: Per-capability state keyed by ``CapabilityKind``:
    #: ``{kind: {'enabled': bool, 'options': {…}}}``.
    capabilities: dict[str, dict[str, typing.Any]] = {}
    # Domain fields carried over from the v2 ThirdPartyService model.
    vendor: str | None = None
    service_url: str | None = None
    category: str | None = None
    status: typing.Literal[
        'active', 'deprecated', 'evaluating', 'inactive'
    ] = 'active'
    links: dict[str, str] = {}
    identifiers: dict[str, int | str] = {}


class IdentityConnection(GraphModel):
    """Per-user, per-Integration identity connection.

    Encrypted-token fields store the *ciphertext* (Fernet via
    :class:`imbi.common.auth.encryption.TokenEncryption`); decryption
    happens in the API repository layer, never on the model.  ``status``
    is one of ``'active' | 'revoked' | 'expired'``.
    """

    integration_id: str
    user_id: str
    subject: str
    access_token_encrypted: str
    refresh_token_encrypted: str | None = None
    id_token_claims_encrypted: str | None = None
    expires_at: datetime.datetime | None = None
    scopes: list[str] = []
    status: typing.Literal['active', 'revoked', 'expired'] = 'active'
    last_used_at: datetime.datetime | None = None
    metadata: dict[str, typing.Any] = {}


class MCPServer(Node):
    """An external MCP server reachable over streamable HTTP.

    The ``*_encrypted`` fields store the *ciphertext* (Fernet via
    :mod:`imbi.common.auth.encryption`, keyed off
    ``IMBI_CONFIG_ENCRYPTION_KEY``). Plaintext secrets must never be
    assigned to these fields; encryption and decryption happen in the
    repository/consumer layer, never on the model.

    A server ``BELONGS_TO`` one organization. ``org_id`` is a copy of
    the organization id, so ``(org_id, slug)`` can carry a unique index.
    ``None`` only on a server stored before servers had an organization
    and not linked yet (see ``imbi.api.mcp_server_orgs``).
    """

    url: pydantic.HttpUrl
    org_id: str | None = None
    enabled: bool = True
    tool_prefix: str | None = None
    timeout: int = 30
    verify_ssl: bool = True
    ignored_tools: list[str] = []
    #: Extra HTTP headers sent on every request. Values are stored and
    #: returned as plaintext; put secrets in the auth fields instead.
    extra_headers: dict[str, str] = {}
    auth_type: typing.Literal['none', 'static', 'oauth_client_credentials'] = (
        'none'
    )
    static_header: str | None = None
    static_value_encrypted: str | None = None
    #: A secret reference (``secret://...``) in place of
    #: ``static_value_encrypted``. The binding must list this server in
    #: its ``mcp_server_usage``.
    static_value_ref: str | None = None
    oauth_token_url: pydantic.HttpUrl | None = None
    oauth_client_id: str | None = None
    oauth_client_secret_encrypted: str | None = None
    #: A secret reference in place of ``oauth_client_secret_encrypted``.
    oauth_client_secret_ref: str | None = None
    oauth_scope: str | None = None
    # Runtime health, written by the connection-test endpoint and by the
    # assistant when a tool call against this server fails. ``unknown``
    # means it has never been tested or reported on. Add a new health
    # field to ``external_mcp._RUNTIME_FIELDS`` too.
    status: typing.Literal['unknown', 'healthy', 'degraded', 'unreachable'] = (
        'unknown'
    )
    last_tested_at: datetime.datetime | None = None
    last_tested_latency_ms: int | None = pydantic.Field(default=None, ge=0)
    tools_discovered: int | None = pydantic.Field(default=None, ge=0)
    last_error: str | None = None

    @pydantic.field_validator('ignored_tools', 'extra_headers', mode='before')
    @classmethod
    def _parse_json_fields(cls, value: object) -> object:
        return _parse_json(value)

    def request_headers(
        self, auth_headers: dict[str, str] | None
    ) -> dict[str, str]:
        """Merge the extra headers with the auth headers.

        The auth header wins over an extra header with the same name.
        Header names are case-insensitive, so the match ignores case.
        """
        auth_headers = auth_headers or {}
        auth_names = {name.lower() for name in auth_headers}
        return {
            **{
                name: value
                for name, value in self.extra_headers.items()
                if name.lower() not in auth_names
            },
            **auth_headers,
        }

    @pydantic.model_validator(mode='after')
    def _validate_auth_fields(self) -> typing.Self:
        """Require the fields each ``auth_type`` depends on.

        Validates the persisted shape: secret presence is checked via the
        ``*_encrypted`` fields, so this holds equally for a freshly built
        node and for a node assembled by merging a partial update onto an
        existing one. A secret is either a stored value or a reference,
        never both.
        """
        for name, value, ref in (
            (
                'static_value',
                self.static_value_encrypted,
                self.static_value_ref,
            ),
            (
                'oauth_client_secret',
                self.oauth_client_secret_encrypted,
                self.oauth_client_secret_ref,
            ),
        ):
            if value and ref:
                raise ValueError(f'{name} has a value and a reference')
        if self.auth_type == 'static':
            missing = [
                name
                for name, value in (
                    ('static_header', self.static_header),
                    (
                        'static_value',
                        self.static_value_encrypted or self.static_value_ref,
                    ),
                )
                if not value
            ]
            if missing:
                raise ValueError(
                    "auth_type 'static' requires: " + ', '.join(missing)
                )
        elif self.auth_type == 'oauth_client_credentials':
            missing = [
                name
                for name, value in (
                    ('oauth_token_url', self.oauth_token_url),
                    ('oauth_client_id', self.oauth_client_id),
                    (
                        'oauth_client_secret',
                        self.oauth_client_secret_encrypted
                        or self.oauth_client_secret_ref,
                    ),
                )
                if not value
            ]
            if missing:
                raise ValueError(
                    "auth_type 'oauth_client_credentials' requires: "
                    + ', '.join(missing)
                )
        return self


AIProviderDriver = typing.Literal[
    'anthropic',
    'openai',
    'openai_compatible',
    'bedrock',
    'vertex',
    'typesafe',
]

#: ``generative`` models produce text (chat or completion).
#: ``decision`` models, such as TypeSafe's Jev, return typed judgments
#: and probabilities instead of text.
AIModelType = typing.Literal['generative', 'decision']


def validate_provider_base_url(value: str) -> str:
    """Reject a provider base URL that is not a plain ``http(s)`` URL.

    An admin supplies this for ``openai_compatible`` providers and it is
    used verbatim as the target of an outbound call carrying the org's
    stored credential.  Requiring ``http``/``https`` with a host and no
    embedded userinfo keeps the obviously-wrong shapes (``file:``,
    ``https://key@host``) out of the graph.  The runtime SSRF check is
    :func:`imbi.common.llm.drivers.check_endpoint`, which each outbound
    provider call runs.
    """
    parsed = urllib.parse.urlsplit(value.strip())
    if parsed.scheme.lower() not in ('http', 'https'):
        raise ValueError('base_url must use the http or https scheme')
    if not parsed.hostname:
        raise ValueError('base_url must include a host')
    if parsed.username or parsed.password:
        raise ValueError('base_url must not embed credentials')
    return value.strip()


class AIProviderWorkloadIdentity(pydantic.BaseModel):
    """How an AI Provider gets a vendor token (WIF plan 4.6, O7).

    ``organization_id`` names the organization whose identity source
    signs the JWT. ``target`` holds the vendor ids, validated by the
    token exchanger of the vendor.
    """

    model_config = pydantic.ConfigDict(extra='forbid')

    organization_id: str = pydantic.Field(min_length=1)
    target: dict[str, typing.Any]


class AIProvider(Node):
    """A configured instance of an LLM provider.

    A provider belongs to one organization, and ``slug`` is unique in
    the organization: the ``(org_id, slug)`` unique index enforces it.
    The driver catalog
    (:mod:`imbi.common.llm.drivers`) is static code; an ``AIProvider``
    node exists only once an admin configures one.

    ``credentials_encrypted`` holds Fernet *ciphertext* (see
    :mod:`imbi.common.auth.encryption`); plaintext must never be
    assigned to it.  ``credential_hint`` is the last four characters of
    the key, stored in the clear so an admin can tell two keys apart.
    """

    organization: BelongsToOrganization
    #: Denormalised so ``(org_id, slug)`` can carry a unique index.
    org_id: str | None = None
    driver: AIProviderDriver
    #: ``None`` means "use the driver's default endpoint".
    base_url: str | None = None
    enabled: bool = True
    credentials_encrypted: str | None = None
    credential_hint: str | None = None
    credential_updated_at: datetime.datetime | None = None
    #: bedrock / vertex
    region: str | None = None
    #: vertex
    project_id: str | None = None
    #: Set for the ``workload_identity`` auth kind. Exclusive with a
    #: stored key.
    workload_identity: AIProviderWorkloadIdentity | None = None
    #: Let the agent runner send the key to an ``http://`` base URL, for
    #: a protected in-cluster gateway only (``openai_compatible``). It
    #: controls where the key goes, so only a holder of
    #: ``ai_model:credentials`` can change it.
    allow_insecure_http: bool = False
    #: Let a ``bedrock`` provider with no key and no workload identity
    #: sign its calls with the AWS credentials of the Imbi process
    #: (SigV4). Those credentials are the installation's, so only a
    #: platform administrator can change it.
    use_platform_credentials: bool = False

    @pydantic.field_validator('workload_identity', mode='before')
    @classmethod
    def _parse_workload_identity(cls, value: object) -> object:
        # The graph stores a dict property as a JSON string.
        if isinstance(value, str):
            return json.loads(value)
        return value

    @pydantic.field_validator('base_url')
    @classmethod
    def _validate_base_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return validate_provider_base_url(value)

    @pydantic.model_validator(mode='after')
    def _validate_driver_requirements(self) -> typing.Self:
        """Store the driver default as ``None`` and check the driver.

        The driver default is the same as no ``base_url``, so workload
        identity (which needs the default endpoint) also accepts a
        provider that names it. ``openai_compatible`` has no default
        endpoint to fall back on.
        """
        info = drivers.get_driver(self.driver)
        default = info.default_base_url if info else None
        if (
            self.base_url
            and default
            and self.base_url.rstrip('/') == default.rstrip('/')
        ):
            self.base_url = None
        if self.driver == 'openai_compatible' and not self.base_url:
            raise ValueError("driver 'openai_compatible' requires a base_url")
        if self.allow_insecure_http and self.driver != 'openai_compatible':
            raise ValueError(
                "allow_insecure_http needs driver 'openai_compatible'"
            )
        if self.use_platform_credentials and not (
            info is not None and info.ambient_auth
        ):
            raise ValueError("use_platform_credentials needs driver 'bedrock'")
        if self.workload_identity is not None:
            # D8: the token goes only to the default vendor endpoint.
            # The driver check is in imbi-api: it needs the installed
            # token exchangers.
            if self.base_url:
                raise ValueError(
                    'a workload identity provider uses the default endpoint;'
                    ' remove base_url'
                )
        return self


class AIModel(Node):
    """One model Imbi may call, served by an ``AIProvider``.

    A model belongs to one organization, with the provider that serves
    it. ``slug`` is a stable alias (``default-chat``) so agent
    configuration need not name a vendor model id, while ``model_id`` is
    the identifier actually sent to the provider. ``slug`` is unique in
    the organization by the ``(org_id, slug)`` unique index;
    ``model_id`` is unique per provider, which the endpoint enforces.

    ``access_scope`` is explicit rather than inferred from the presence
    of ``ALLOWED_FOR`` edges, so "every team" and "no team has been
    picked yet" stay distinguishable. The value ``organization`` means
    "available to everyone"; the name is kept for API compatibility.

    ``model_type`` tells generative models from decision models. ``kind``,
    ``default_temperature``, and ``default_top_p`` apply only to
    generative models.
    """

    organization: BelongsToOrganization
    #: Denormalised so ``(org_id, slug)`` can carry a unique index.
    org_id: str | None = None
    provider: typing.Annotated[
        AIProvider, Edge(rel_type='SERVED_BY', direction='OUTGOING')
    ]
    model_id: str
    model_type: AIModelType = 'generative'
    kind: typing.Literal['chat', 'completion'] = 'chat'
    enabled: bool = True
    access_scope: typing.Literal['organization', 'restricted'] = 'organization'
    allowed_teams: typing.Annotated[
        list[Team], Edge(rel_type='ALLOWED_FOR', direction='OUTGOING')
    ] = []
    context_window: int | None = pydantic.Field(default=None, gt=0)
    max_output_tokens: int | None = pydantic.Field(default=None, gt=0)
    #: USD per 1M tokens. ``None`` is unknown or contract pricing;
    #: ``0`` is self-hosted.
    input_cost_per_million: decimal.Decimal | None = pydantic.Field(
        default=None, ge=0
    )
    output_cost_per_million: decimal.Decimal | None = pydantic.Field(
        default=None, ge=0
    )
    #: USD per 1M prompt-cache read and write tokens. ``None`` is
    #: unknown: an agent usage report with such tokens has no cost.
    #: ``cache_write_cost_per_million`` is the 5-minute TTL write price;
    #: ``cache_write_1h_cost_per_million`` is the 1-hour TTL price.
    cache_read_cost_per_million: decimal.Decimal | None = pydantic.Field(
        default=None, ge=0
    )
    cache_write_cost_per_million: decimal.Decimal | None = pydantic.Field(
        default=None, ge=0
    )
    cache_write_1h_cost_per_million: decimal.Decimal | None = pydantic.Field(
        default=None, ge=0
    )
    default_temperature: float | None = pydantic.Field(
        default=None, ge=0, le=2
    )
    default_top_p: float | None = pydantic.Field(default=None, ge=0, le=1)
    #: USD for each calendar month (UTC). At or over it, the model
    #: cannot be used (ADR 0018).
    monthly_spend_cap: decimal.Decimal | None = pydantic.Field(
        default=None, ge=0
    )
    #: Set by an admin. ``False`` means an unknown model: a workflow
    #: ``llm_call`` step with output fields does not use it.
    supports_structured_output: bool = False
    #: ``False`` for a model that refuses a forced tool choice, such as
    #: a Claude model with extended thinking. Structured output then
    #: uses ``tool_choice: auto`` and an instruction to call the tool.
    supports_forced_tool_choice: bool = True


#: Namespaces, prompt slugs, and label names share one shape, so a
#: reference such as ``mender/core@stable`` splits without ambiguity.
PROMPT_NAME_PATTERN = r'^[a-z0-9][a-z0-9._-]*$'

PromptName = typing.Annotated[
    str, pydantic.Field(pattern=PROMPT_NAME_PATTERN, max_length=128)
]


def _parse_json(value: object) -> object:
    """Parse a JSON string; Apache AGE stores nested values as strings."""
    if isinstance(value, str):
        return json.loads(value)
    return value


class PromptLabel(pydantic.BaseModel):
    """A movable pointer from a label name to one prompt version."""

    name: PromptName
    version: int = pydantic.Field(gt=0)
    updated_by: str
    updated_at: datetime.datetime


#: ``generative`` prompts hold a system prompt and messages for a text
#: model; ``decision`` prompts hold a state template and typed questions
#: for a decision model (TypeSafe System One). A prompt's kind is fixed
#: when it is created, so moving a label never changes the shape of the
#: answer a consumer receives.
PromptKind = typing.Literal['generative', 'decision']

#: Question ids are map keys in the decision request; code reads them.
DECISION_QUESTION_ID_PATTERN = r'^[A-Za-z_][A-Za-z0-9_]*$'


class Prompt(Node):
    """A versioned prompt in the prompt CMS.

    A prompt with no organization is a default prompt of the
    installation. An organization's prompt ``BELONGS_TO`` that
    organization, and ``org_id`` is a copy of its id (ADR 0035). A
    prompt does not know who consumes it. ``namespace`` groups prompts
    (``imbi-assistant``, ``mender``) and, with ``slug``, is unique in an
    organization and among the default prompts.
    The body, model, and parameters live on :class:`PromptVersion`.
    """

    namespace: PromptName
    #: ``None`` for a default prompt, and for an organization's prompt
    #: stored before prompts had an organization and not linked yet
    #: (``prompt-org-backfill``).
    org_id: str | None = None
    #: For an override of a default prompt: the version of the default
    #: prompt that version 1 was copied from.
    based_on_version: int | None = None
    kind: PromptKind = 'generative'
    #: Organizing facet only (``core_system``, ``edge_case``).
    type: str | None = None
    #: Resolution falls back to this label when a caller names none,
    #: or names a label the prompt does not have.
    default_label: PromptName = 'stable'
    labels: list[PromptLabel] = []
    #: Set when the owner of the prompt is deleted. An archived prompt
    #: is not listed and gets no new versions or label moves, but each
    #: version still resolves by number.
    archived_at: datetime.datetime | None = None

    @pydantic.field_validator('labels', mode='before')
    @classmethod
    def _parse_labels(cls, value: object) -> object:
        return _parse_json(value)


class PromptMessage(pydantic.BaseModel):
    """One message template that follows the system prompt."""

    role: typing.Literal['user', 'assistant']
    content: str


class PromptParams(pydantic.BaseModel):
    """Model parameters. Unknown keys pass through to the provider."""

    model_config = pydantic.ConfigDict(extra='allow')

    max_tokens: int | None = pydantic.Field(default=None, gt=0)
    temperature: float | None = pydantic.Field(default=None, ge=0, le=2)
    top_p: float | None = pydantic.Field(default=None, ge=0, le=1)
    stop_sequences: list[str] = []


class PromptVariable(pydantic.BaseModel):
    """The declared type of one template variable."""

    #: ``any`` accepts every value, such as a whole workflow reference.
    type: typing.Literal[
        'str', 'int', 'float', 'bool', 'list', 'object', 'any'
    ]
    required: bool = False
    description: str | None = None


class NoulCriteria(pydantic.BaseModel):
    """What a yes and a no mean for a ``noul`` question."""

    true: str
    false: str


class NoulQuestion(pydantic.BaseModel):
    """A yes/no question; the answer is the probability of yes."""

    type: typing.Literal['noul'] = 'noul'
    instructions: str = pydantic.Field(min_length=1)
    criteria: NoulCriteria | None = None


class ChoiceQuestion(pydantic.BaseModel):
    """Pick one of up to 255 named options."""

    type: typing.Literal['choice'] = 'choice'
    instructions: str = pydantic.Field(min_length=1)
    criteria: dict[str, str | None] = pydantic.Field(
        min_length=1, max_length=255
    )


class ScoreQuestion(pydantic.BaseModel):
    """A position on 2 to 10 ordered levels."""

    type: typing.Literal['score'] = 'score'
    instructions: str = pydantic.Field(min_length=1)
    criteria: list[str] = pydantic.Field(min_length=2, max_length=10)


DecisionQuestion = typing.Annotated[
    NoulQuestion | ChoiceQuestion | ScoreQuestion,
    pydantic.Field(discriminator='type'),
]

DecisionQuestionId = typing.Annotated[
    str,
    pydantic.StringConstraints(
        pattern=DECISION_QUESTION_ID_PATTERN, max_length=64
    ),
]


class PromptVersion(GraphModel):
    """One immutable version of a :class:`Prompt`.

    The body, the model, and the parameters version as one unit, so a
    version is reproducible. ``eval_summary`` is the only field that
    changes after the version is written: it caches the latest
    evaluation verdict, which the evaluation system owns.
    """

    prompt: typing.Annotated[
        Prompt, Edge(rel_type='VERSION_OF', direction='OUTGOING')
    ]
    #: Denormalised so ``(prompt_id, n)`` can carry a unique index.
    prompt_id: str
    n: int = pydantic.Field(gt=0)
    #: A short note that tells what changed in this version.
    summary: str | None = None
    system: str = ''
    messages: list[PromptMessage] = []
    tools: list[dict[str, typing.Any]] = []
    #: Decision prompts only: a template for the state the questions are
    #: asked about. It is sent as JSON when it renders to an object or
    #: an array, otherwise as text.
    state: str = ''
    #: Decision prompts only: the typed questions, by id.
    questions: dict[DecisionQuestionId, DecisionQuestion] = {}
    #: ``AIModel.slug`` in the model catalog.
    model: str | None = None
    #: ``AIModel.model_id`` when the version was written.
    model_id: str | None = None
    params: PromptParams = pydantic.Field(default_factory=PromptParams)
    variable_schema: dict[str, PromptVariable] = {}
    content_sha256: str
    eval_summary: dict[str, typing.Any] | None = None
    created_by: str

    @pydantic.field_validator(
        'messages',
        'tools',
        'params',
        'variable_schema',
        'questions',
        'eval_summary',
        mode='before',
    )
    @classmethod
    def _parse_json_fields(cls, value: object) -> object:
        return _parse_json(value)


#: A runner pool label (ADR 0022): a lower-case slug.
RunnerLabel = typing.Annotated[
    str,
    pydantic.StringConstraints(
        pattern=r'^[a-z0-9][a-z0-9_.-]*$', max_length=63
    ),
]


#: The slug of an egress destination: a DNS label, because it is part
#: of a pod label key and a ClusterNetworkPolicy name.
EgressDestinationSlug = typing.Annotated[
    str,
    pydantic.StringConstraints(
        pattern=r'^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$', max_length=63
    ),
]

#: Agent SDK permission modes, from the strictest to the least strict.
AGENT_PERMISSION_MODES: tuple[str, ...] = (
    'plan',
    'default',
    'acceptEdits',
    'bypassPermissions',
)
AgentPermissionMode = typing.Literal[
    'plan', 'default', 'acceptEdits', 'bypassPermissions'
]

#: A name in a Claude Code plugin marketplace: a plugin or a marketplace.
PluginName = typing.Annotated[
    str,
    pydantic.StringConstraints(
        pattern=r'^[A-Za-z0-9][A-Za-z0-9._-]*$', max_length=128
    ),
]


class AgentSandbox(pydantic.BaseModel):
    """The Agent SDK ``sandbox`` settings that Imbi controls."""

    enabled: bool = False
    #: A command can ask to run outside the sandbox.
    allow_unsandboxed_commands: bool = True


class _ClaudeModel(pydantic.BaseModel):
    """A part of the Claude Code settings: camelCase keys, and no key
    that is not on the allowlist (settings plan 4.3)."""

    model_config = pydantic.ConfigDict(
        extra='forbid',
        alias_generator=alias_generators.to_camel,
        validate_by_name=True,
        validate_by_alias=True,
        serialize_by_alias=True,
    )


def _unset(**kwargs: typing.Any) -> typing.Any:
    """An optional settings key: left out of a dump when not set, as
    Claude Code does."""
    return pydantic.Field(
        default=None, exclude_if=lambda value: value is None, **kwargs
    )


#: ``Tool`` or ``Tool(specifier)``, for example ``Bash(git push *)``.
_PERMISSION_RULE = re.compile(r'[A-Za-z0-9_*-]+(\([^\n]+\))?')


def _rules(value: list[str] | None) -> list[str] | None:
    """Strip each permission rule and check its form."""
    if value is None:
        return None
    rules = [rule.strip() for rule in value]
    for rule in rules:
        if not _PERMISSION_RULE.fullmatch(rule):
            raise ValueError(
                f'Invalid permission rule {rule!r}: use Tool or '
                'Tool(specifier)'
            )
    return rules


#: The Claude Code hook events that a settings document can use.
ClaudeHookEvent = typing.Literal[
    'PreToolUse',
    'PostToolUse',
    'PostToolUseFailure',
    'PermissionRequest',
    'UserPromptSubmit',
    'Notification',
    'Stop',
    'SubagentStart',
    'SubagentStop',
    'PreCompact',
    'SessionStart',
    'SessionEnd',
]


class ClaudePermissions(_ClaudeModel):
    allow: list[str] | None = _unset()
    deny: list[str] | None = _unset()
    ask: list[str] | None = _unset()

    _check = pydantic.field_validator('allow', 'deny', 'ask')(_rules)


class ClaudeHookCommand(_ClaudeModel):
    type: typing.Literal['command'] = 'command'
    #: No length limit: an older version stored hooks with no limit,
    #: and the settings document has a size limit.
    command: str = pydantic.Field(min_length=1)
    timeout: int | None = _unset(gt=0, le=3600)


class ClaudeHookMatcher(_ClaudeModel):
    matcher: str | None = _unset()
    hooks: list[ClaudeHookCommand] = pydantic.Field(min_length=1)


class ClaudeAttribution(_ClaudeModel):
    commit: str | None = _unset()
    pr: str | None = _unset()


#: The largest settings document, in bytes of JSON.
CLAUDE_SETTINGS_BYTES = 64 * 1024

#: The settings paths that an organization can enforce. An agent cannot
#: set an enforced path.
ClaudeSettingsPath = typing.Literal[
    'permissions.allow',
    'permissions.deny',
    'permissions.ask',
    'hooks',
    'attribution',
    'includeCoAuthoredBy',
    'respectGitignore',
    'cleanupPeriodDays',
]


class ClaudeSettings(_ClaudeModel):
    """The Claude Code settings that an organization or an agent sets.

    An allowlist, not a list of refused keys: a key that Claude Code
    adds is refused until it is added here. Keys that the harness sets
    itself (``permissions.defaultMode``, ``model``, ``env``,
    ``apiKeyHelper``, ``sandbox``, ``disableAllHooks``, ...) are not on
    it.
    """

    permissions: ClaudePermissions | None = _unset()
    hooks: dict[ClaudeHookEvent, list[ClaudeHookMatcher]] | None = _unset()
    attribution: ClaudeAttribution | None = _unset()
    include_co_authored_by: bool | None = _unset()
    respect_gitignore: bool | None = _unset()
    cleanup_period_days: int | None = _unset(ge=1)

    @pydantic.model_validator(mode='after')
    def _check_size(self) -> typing.Self:
        size = len(self.model_dump_json().encode())
        if size > CLAUDE_SETTINGS_BYTES:
            raise ValueError(
                f'The settings are larger than {CLAUDE_SETTINGS_BYTES} bytes'
            )
        return self

    def paths(self) -> dict[str, typing.Any]:
        """The JSON value of each :data:`ClaudeSettingsPath` that is
        set."""
        document = self.model_dump(mode='json')
        for key, value in document.pop('permissions', {}).items():
            document[f'permissions.{key}'] = value
        return document

    @staticmethod
    def document(paths: dict[str, typing.Any]) -> dict[str, typing.Any]:
        """The settings document of the :meth:`paths` of valid
        settings. Not validated again: two valid documents together can
        be larger than :data:`CLAUDE_SETTINGS_BYTES`."""
        document: dict[str, typing.Any] = {}
        for path, value in paths.items():
            head, _, key = path.partition('.')
            if key:
                document.setdefault(head, {})[key] = value
            else:
                document[path] = value
        return document


class CatalogServer(pydantic.BaseModel):
    """One MCP server of a plugin.

    ``headers`` maps each header name to the ``${VAR}`` names that its
    value uses. A plugin author can commit a literal token in a header
    or a URL, so no header value is stored, and ``url`` has no user
    information, query, or fragment. ``url`` keeps the path, so a token
    in the path is stored.
    """

    name: str
    type: str = 'stdio'
    url: str | None = None
    headers: dict[str, list[str]] = {}


def _server_names(value: object) -> object:
    """Read a server list that the marketplace sync wrote before it
    stored servers: names only."""
    if not isinstance(value, list):
        return value
    return [
        {'name': item} if isinstance(item, str) else item
        for item in typing.cast('list[object]', value)
    ]


CatalogServers = typing.Annotated[
    list[CatalogServer], pydantic.BeforeValidator(_server_names)
]


class ServerSetting(pydantic.BaseModel):
    """An agent's setting for one MCP server of a plugin (ADR 0031).

    ``secrets`` maps each header variable of the server to the
    ``secret://`` reference that fills it. ``origin`` is the origin of
    the server URL that the person saw when they picked the secrets,
    such as ``https://api.example.com``. A server with ``secrets`` is
    relayed by the runner, which sends the credentials only to
    ``origin``. The write endpoint checks the secrets and the origin,
    not a validator, so a stored version still loads.
    """

    enabled: bool = True
    secrets: dict[str, str] = {}
    origin: str | None = None

    def is_default(self) -> bool:
        """Return true when the setting changes nothing: the server is
        on and has no secrets."""
        return self.enabled and not self.secrets


class AgentPlugin(pydantic.BaseModel):
    """A plugin from a registered marketplace (ADR 0022).

    The caller sets ``marketplace``, ``plugin``, and
    ``server_settings``. Imbi sets ``url``, ``sha``, ``path``, and
    ``mcp_servers`` when it writes a version, from the synced catalog,
    so the version pins the plugin and its servers. A pin made before
    Imbi saved the servers has none. ``server_settings`` keeps only the
    settings that differ from the default.
    """

    #: The slug of the marketplace in the organization.
    marketplace: str = pydantic.Field(min_length=1)
    plugin: PluginName
    #: The git URL of the marketplace, or of the plugin's own
    #: repository for a ``url`` or ``github`` source.
    url: str | None = None
    #: The commit of ``url`` that the version pins.
    sha: str | None = None
    #: The plugin directory, relative to the root of ``url``.
    path: str | None = None
    mcp_servers: CatalogServers = []
    server_settings: dict[str, ServerSetting] = {}

    @pydantic.field_validator('server_settings')
    @classmethod
    def _drop_defaults(
        cls, value: dict[str, ServerSetting]
    ) -> dict[str, ServerSetting]:
        return {
            name: setting
            for name, setting in value.items()
            if not setting.is_default()
        }


#: A folder of agent memory, or one file. Not ``agents/``: an agent
#: always uses its own folder there, and never the folder of another.
MemoryFolder = typing.Annotated[
    str,
    pydantic.StringConstraints(
        strip_whitespace=True,
        max_length=500,
        pattern=r'^(people|projects|teams|org)/'
        r"([A-Za-z0-9_@+-][A-Za-z0-9_@+.'-]*/)*"
        r"([A-Za-z0-9_@+-][A-Za-z0-9_@+.'-]*\.md)?$",
    ),
]


class AgentMemory(pydantic.BaseModel):
    """How an agent uses agent memory (ADR 0036).

    An agent with memory on reads the folders of the people, projects,
    and teams of its ticket, of the organization, and its own folder,
    and it writes to its own folder.
    """

    enabled: bool = False
    #: More folders that the agent can read, such as ``projects/``.
    read: list[MemoryFolder] = []
    #: The folders that the agent can write to. It can read them too.
    write: list[MemoryFolder] = []


class AgentSettings(pydantic.BaseModel):
    """Operational limits for an agent. ``None`` means no limit."""

    #: USD per month. Advisory only until spend enforcement exists.
    monthly_cost_cap: decimal.Decimal | None = pydantic.Field(
        default=None, ge=0
    )
    #: USD per task. The default hard budget of a new task. A task can
    #: get a lower budget at creation, never a higher one.
    #: Same precision as the ``tasks.budget`` column, NUMERIC(14, 6).
    task_budget: decimal.Decimal | None = pydantic.Field(
        default=None, ge=0, max_digits=14, decimal_places=6
    )
    max_concurrent_tasks: int | None = pydantic.Field(default=None, gt=0)
    task_timeout_seconds: int | None = pydantic.Field(default=None, gt=0)
    #: How long a request of the agent waits on the person on the ticket
    #: before it goes to a team Slack channel. A duration such as
    #: ``4h``, ``1d`` or ``1h30m`` (:func:`parse_duration`). ``None``:
    #: the request stays with the person.
    response_sla: str | None = None
    #: The labels that a runner needs to run the tasks of the agent
    #: (ADR 0022). Empty means any runner.
    required_labels: list[RunnerLabel] = []
    #: The egress destinations (slugs) that the pod of the agent's
    #: chains may reach, in addition to the global ones. Only the root
    #: agent of a chain sets them.
    egress_destinations: list[EgressDestinationSlug] = []
    # The fields below narrow the organization's agent platform
    # configuration (ADR 0022). An agent can only narrow it.
    #: Plugins in addition to the organization's default plugins.
    plugins: list[AgentPlugin] = []
    #: The ``secret://`` reference of the agent's GitHub App binding.
    github_app_binding: str | None = None
    #: The ``secret://`` references that the agent may request. A grant
    #: is still necessary.
    secrets: list[str] = []
    #: ``None`` uses the mode of the organization. Stricter only.
    permission_mode: AgentPermissionMode | None = None
    #: ``None`` uses the sandbox of the organization. Stricter only.
    sandbox: AgentSandbox | None = None
    #: Built-in tools to deny in addition to the organization's.
    denied_tools: list[str] = []
    #: Tools that need approval when the task origin is an automation,
    #: in addition to the organization's.
    approval_tools: list[str] = []
    #: Claude Code settings. Each path that is set replaces the
    #: organization's value, unless the organization enforces it.
    claude_settings: ClaudeSettings = pydantic.Field(
        default_factory=ClaudeSettings
    )
    #: Off by default.
    memory: AgentMemory = pydantic.Field(default_factory=AgentMemory)

    @pydantic.field_validator(
        'required_labels',
        'egress_destinations',
        'secrets',
        'denied_tools',
        'approval_tools',
    )
    @classmethod
    def _sort_labels(cls, value: list[str]) -> list[str]:
        """Sort and remove duplicates, so equal settings compare equal."""
        return sorted(set(value))

    @pydantic.field_validator('response_sla')
    @classmethod
    def _check_response_sla(cls, value: str | None) -> str | None:
        # ``none`` is a value of the earlier fixed list.
        if value is None or value == 'none':
            return None
        parse_duration(value)
        return value


_DURATION_PART = r'(\d+)([smhdw])'
_DURATION = re.compile(rf'(?:{_DURATION_PART})+')
_DURATION_SECONDS = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400, 'w': 604800}
#: A longer duration is an error, and the limit keeps ``timedelta``
#: and PostgreSQL timestamp arithmetic in range.
_DURATION_MAX_SECONDS = 366 * 86400


def parse_duration(value: str) -> datetime.timedelta:
    """Return the length of a duration such as ``4h``, ``1d`` or ``1h30m``.

    The form is that of Go's ``time.ParseDuration``, with ``d`` (24
    hours) and ``w`` (7 days) added, and whole numbers only.

    Raises:
        ValueError: ``value`` is not a duration, it is zero, or it is
            more than 366 days.

    """
    if not _DURATION.fullmatch(value):
        raise ValueError(f'{value!r} is not a duration such as 4h or 1d')
    seconds = sum(
        int(n) * _DURATION_SECONDS[u]
        for n, u in re.findall(_DURATION_PART, value)
    )
    if not seconds:
        raise ValueError('The duration must be more than zero')
    if seconds > _DURATION_MAX_SECONDS:
        raise ValueError('The duration must be 366 days or less')
    return datetime.timedelta(seconds=seconds)


class AgentRateLimit(pydantic.BaseModel):
    """The maximum number of calls to one tool in one period."""

    count: int = pydantic.Field(gt=0)
    per: typing.Literal['minute', 'hour', 'day']


class AgentToolConfig(pydantic.BaseModel):
    """The configuration of one tool that an agent can use.

    Nothing applies these limits yet, because nothing runs an agent.
    """

    #: A person must approve each call before it runs.
    approval: bool = False
    #: Environment slugs in the organization. ``None`` means all.
    environments: list[str] | None = pydantic.Field(default=None, min_length=1)
    rate_limit: AgentRateLimit | None = None

    @pydantic.field_validator('environments')
    @classmethod
    def _sort_environments(cls, value: list[str] | None) -> list[str] | None:
        """Sort and remove duplicates, so equal configs compare equal."""
        return None if value is None else sorted(set(value))


#: An agent tool key: ``<server slug>.<tool name>``.
AgentToolKey = typing.Annotated[
    str, pydantic.StringConstraints(pattern=r'^[^.\s]+\.\S+$')
]

#: The server slug of a Claude Code built-in tool in an agent's tool
#: map: ``builtin.<tool name>``.
BUILTIN_TOOL_SERVER = 'builtin'


@dataclasses.dataclass(frozen=True)
class OptInBuiltinTool:
    """A Claude Code built-in tool that is off for every agent until
    the agent's tool map has its ``builtin.<name>`` key."""

    #: The CLI tool name.
    name: str
    description: str
    capability: typing.Literal['read', 'write', 'destructive', 'unknown']
    #: Earlier CLI names of the tool. A ``denied_tools`` or
    #: ``allowed_tools`` rule with one of them applies to the tool.
    aliases: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        return f'{BUILTIN_TOOL_SERVER}.{self.name}'

    @property
    def names(self) -> frozenset[str]:
        return frozenset({self.name, *self.aliases})


#: The opt-in built-in tools, by tool map key. The bundled CLI calls
#: the subagent tool ``Agent``; ``Task`` is its earlier name.
OPT_IN_BUILTIN_TOOLS: dict[str, OptInBuiltinTool] = {
    tool.key: tool
    for tool in (
        OptInBuiltinTool(
            name='Agent',
            description=(
                'Start a Claude Code subagent for part of the task. The '
                'subagent has the same tools and the same tool policy.'
            ),
            capability='unknown',
            aliases=('Task',),
        ),
        OptInBuiltinTool(
            name='Skill',
            description=(
                'Load a skill from the plugins of the agent. Each tool '
                'that the skill uses is still checked.'
            ),
            capability='read',
        ),
    )
}


def opt_in_builtin_tools(
    tools: collections.abc.Collection[str],
    allowed_tools: list[str] | None,
    denied_tools: list[str],
) -> list[str]:
    """The CLI names of the opt-in built-in tools that an agent with
    the tool map keys ``tools`` can use, in sort order.

    ``allowed_tools`` of the organization is the ceiling: when it is
    set, a tool that it does not name stays off. A tool that
    ``denied_tools`` names stays off.
    """
    allowed = None if allowed_tools is None else set(allowed_tools)
    denied = set(denied_tools)
    return sorted(
        tool.name
        for key, tool in OPT_IN_BUILTIN_TOOLS.items()
        if key in tools
        and (allowed is None or tool.names & allowed)
        and not tool.names & denied
    )


class AgentSubagent(pydantic.BaseModel):
    """An agent that an agent can delegate a task to.

    Nothing delegates yet, because nothing runs an agent.
    """

    #: The ``id`` of the target agent. The id does not change when
    #: the target gets a new name or slug.
    agent_id: str = pydantic.Field(min_length=1)
    #: Text added to the system prompt of the target when this agent
    #: delegates to it. Empty means the task context only.
    instructions: str = ''


class Agent(Node):
    """The definition of an agent in an organization.

    Only the definition is stored here; nothing runs an agent yet.
    ``slug`` is unique per organization: the ``(org_id, slug)`` unique
    index enforces it. ``prompt_ref`` is a prompt CMS reference
    (``namespace/slug@label``). The prompt CMS owns the model and the
    model parameters, so the agent does not store them.
    ``prompt_version`` is the prompt CMS version that the configuration
    uses. A restore moves the label back to it. ``version`` is
    the ``n`` of the newest :class:`AgentVersion`. Each change to the
    configuration writes a new version; a change to ``enabled`` only
    does not.
    """

    organization: BelongsToOrganization
    #: Denormalised so ``(org_id, slug)`` can carry a unique index.
    org_id: str | None = None
    team: typing.Annotated[
        Team, Edge(rel_type='OWNED_BY', direction='OUTGOING')
    ]
    tags: typing.Annotated[
        list[Tag], Edge(rel_type='TAGGED_WITH', direction='OUTGOING')
    ] = []
    enabled: bool = True
    slack_channel: str | None = None
    prompt_ref: str | None = None
    prompt_version: int | None = pydantic.Field(default=None, gt=0)
    settings: AgentSettings = pydantic.Field(default_factory=AgentSettings)
    #: The tools that the agent can use, by tool key. A tool that is
    #: not in this map is off, except the default tools of
    #: ``imbi.api.agent_tools``, which imbi-api adds for every agent.
    tools: dict[AgentToolKey, AgentToolConfig] = {}
    #: The agents that the agent can delegate to, in order.
    subagents: list[AgentSubagent] = []
    version: int = pydantic.Field(default=1, gt=0)

    @pydantic.field_validator('settings', 'tools', 'subagents', mode='before')
    @classmethod
    def _parse_settings(cls, value: object) -> object:
        return _parse_json(value)


class AgentVersion(GraphModel):
    """One immutable version of an :class:`Agent` configuration.

    ``snapshot`` holds the full configuration that a user can edit:
    name, slug, description, icon, team slug, tag slugs,
    slack_channel, prompt_ref, prompt_version, settings, tools, and
    subagents. It does not hold ``enabled``, the id, or the timestamps.
    """

    agent: typing.Annotated[
        Agent, Edge(rel_type='VERSION_OF', direction='OUTGOING')
    ]
    #: Denormalised so ``(agent_id, n)`` can carry a unique index.
    agent_id: str
    n: int = pydantic.Field(gt=0)
    #: A short note that tells what changed in this version.
    summary: str | None = None
    snapshot: dict[str, typing.Any] = {}
    created_by: str

    @pydantic.field_validator('snapshot', mode='before')
    @classmethod
    def _parse_snapshot(cls, value: object) -> object:
        return _parse_json(value)


class LinkDefinition(Node):
    """Defines available link types for projects in an org.

    Each definition describes one kind of external link
    (e.g. GitHub repository, Grafana dashboard) including
    display metadata and an optional URL template.

    """

    url_template: str | None = None
    # The URL rule defaults restrict nothing: they are what a definition
    # stored before the rules existed reads as. A new definition sets
    # all three explicitly (see ``imbi.api.link_policy.NEW_DEFINITION``).

    #: Whether a link may carry a query string.
    allow_query_parameters: bool = True
    #: Whether a link may carry an authorization segment
    #: (``user:password@``).
    allow_authorization: bool = True
    #: Whether a link must use the ``https`` scheme.
    require_https: bool = False
    organization: BelongsToOrganization


class ProjectRelationships(pydantic.BaseModel):
    """Typed relationship links and counts for a project response.

    Lives in imbi-common (rather than only inside imbi-api) so the
    OpenAPI schema generated for ``ProjectResponse`` matches the runtime
    shape: ``make_response_model`` skips re-injecting ``relationships``
    when the base model already declares it, leaving this typed model
    as the canonical schema.
    """

    team: RelationshipLink
    environments: RelationshipLink
    href: str
    outbound_count: int = 0
    inbound_count: int = 0


class Project(Node):
    team: typing.Annotated[
        Team,
        Edge(
            rel_type='OWNED_BY',
            direction='OUTGOING',
        ),
    ]
    project_types: typing.Annotated[
        list[ProjectType],
        Edge(
            rel_type='TYPE',
            direction='OUTGOING',
        ),
    ] = []
    environments: typing.Annotated[
        list[Environment],
        Edge(
            rel_type='DEPLOYED_IN',
            direction='OUTGOING',
        ),
    ] = []
    links: dict[str, pydantic.AnyUrl] = {}
    identifiers: dict[str, int | str | pydantic.AnyUrl] = {}
    score: float | None = None
    # Per-project override of the types' ``deployable`` / ``releasable``
    # flags; see :data:`DeliveryMode` and :func:`resolve_delivery`.
    delivery_mode: DeliveryMode = 'project-type'
    # Overrides the project types' and the organization's ``tag_formats``
    # when non-empty; empty inherits them.
    tag_formats: list[TagFormat] = []
    # Populated by the API on response build; never read from the graph.
    relationships: ProjectRelationships | None = None

    @pydantic.field_validator('links', 'identifiers', mode='before')
    @classmethod
    def _parse_json_dict(cls, value: object) -> object:
        if isinstance(value, str):
            return json.loads(value)
        return value


class Tag(Node):
    """An org-scoped label for documents and agents.

    ``slug`` is unique per organization: the ``(org_id, slug)`` unique
    index enforces it.
    """

    organization: BelongsToOrganization
    #: Denormalised so ``(org_id, slug)`` can carry a unique index.
    org_id: str | None = None

    color: typing.Annotated[
        str | None,
        pydantic.Field(
            default=None,
            pattern=r'^#[0-9A-Fa-f]{6}$',
            description='Hex color for tag labels (e.g. #3B82F6)',
        ),
    ]


class Document(GraphModel):
    """A free-form, taggable document.

    A document is attached to exactly one owning vertex via an
    ``ATTACHED_TO`` edge — a ``Project``, a ``ProjectType``, or a
    ``User`` (the ``User`` vertex is defined by ``imbi-api``, so only
    the project and project-type edges are typed here).  ``content``
    is markdown and is embedded so future semantic search can surface
    documents alongside other corpus content.

    The ``BELONGS_TO`` edge is the organization of the document. It is
    the organization of the attachment when the document is made. A
    user document stays in its organization when the user leaves it.
    The ``document-org-backfill`` maintenance operation adds the edge
    to documents made before it existed.

    """

    organization: BelongsToOrganization
    project: typing.Annotated[
        Project | None,
        Edge(rel_type='ATTACHED_TO', direction='OUTGOING'),
    ] = None
    project_type: typing.Annotated[
        ProjectType | None,
        Edge(rel_type='ATTACHED_TO', direction='OUTGOING'),
    ] = None
    tags: typing.Annotated[
        list[Tag],
        Edge(rel_type='TAGGED_WITH', direction='OUTGOING'),
    ] = []
    title: typing.Annotated[str, Embeddable()]
    content: typing.Annotated[
        str,
        Embeddable(chunk=True, mimetype='text/markdown'),
    ]
    created_by: str
    updated_by: str | None = None
    is_pinned: bool = False


class CommentThread(GraphModel):
    """A thread of comments anchored to a project ``Document``.

    ``kind`` is ``'page'`` for a whole-document discussion or
    ``'inline'`` for a comment tied to a span of the document's
    text.  The inline anchor is FLATTENED into the four
    ``anchor_*`` scalar properties (rather than a nested model) so
    the stored agtype stays a plain map.  Page-level threads leave
    the anchor fields at their defaults.

    """

    document: typing.Annotated[
        Document,
        Edge(rel_type='ON_DOCUMENT', direction='OUTGOING'),
    ]
    kind: typing.Literal['page', 'inline'] = 'page'
    resolved: bool = False
    resolved_by: str | None = None
    resolved_at: datetime.datetime | None = None
    anchor_quote: str = ''
    anchor_prefix: str = ''
    anchor_suffix: str = ''
    anchor_start: int = 0
    created_by: str


class Comment(GraphModel):
    """A single comment within a ``CommentThread``.

    ``mentions`` and ``acknowledged_by`` hold email addresses and
    round-trip through AGE as agtype arrays.  ``body`` is markdown
    text and is embedded so semantic search can surface comments
    alongside other corpus content.

    """

    thread: typing.Annotated[
        CommentThread,
        Edge(rel_type='IN_THREAD', direction='OUTGOING'),
    ]
    author: str
    body: typing.Annotated[
        str,
        Embeddable(chunk=True, mimetype='text/markdown'),
    ]
    mentions: list[str] = []
    acknowledged_by: list[str] = []
    edited: bool = False

    @pydantic.field_validator(
        'mentions',
        'acknowledged_by',
        mode='before',
    )
    @classmethod
    def _parse_json_list(cls, value: object) -> object:
        if isinstance(value, str):
            return json.loads(value)
        return value


class DocumentTemplate(Node):
    """Reusable starter content for a ``Document``.

    Templates are scoped to an organization and seed a new document's
    title, content, and tag set. ``type`` declares which attachment
    contexts may use the template: ``'project'`` for project
    documents, ``'user'`` for user documents, ``'project_type'`` for
    project-type documents, and ``'global'`` for every context.
    ``project_type_slugs`` further restricts which project types may
    use the template; an empty list means the template applies to
    every project type in the organization.

    """

    organization: BelongsToOrganization
    type: typing.Literal[
        'project',
        'global',
        'user',
        'project_type',
    ] = 'project'
    title: str | None = None
    content: typing.Annotated[
        str,
        Embeddable(chunk=True, mimetype='text/markdown'),
    ] = ''
    tags: typing.Annotated[
        list[Tag],
        Edge(rel_type='TAGGED_WITH', direction='OUTGOING'),
    ] = []
    project_type_slugs: list[str] = []
    sort_order: int = 0


class DeploymentEvent(pydantic.BaseModel):
    """The current state of one release deployment.

    Each ``Deployment`` node renders as one of these, with the status
    and time of its last transition.

    """

    timestamp: datetime.datetime = pydantic.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
    )
    status: typing.Literal[
        'pending',
        'in_progress',
        'success',
        'failed',
        'rolled_back',
    ]
    #: The id of the ``Deployment`` node. ``None`` for an event that a
    #: write returns before it reads the node back.
    id: str | None = None
    note: str | None = None
    external_run_id: str | None = None
    external_run_url: str | None = None
    #: Original deployer when observed from a remote (e.g. the GitHub
    #: ``deployment.creator.login`` for resyncs). ``None`` for events
    #: recorded against an in-product action where the operator is
    #: already captured in the ``operations_log`` audit row.
    performed_by: str | None = None
    #: The Integration credential the action ran on, when it was not the
    #: actor's own -- e.g. ``'github-app installation 12345678'``. A
    #: userless principal acts with an Integration's App installation,
    #: and "which service account asked" does not answer "what authority
    #: carried it out"; ADR 0016 established
    #: ``"{user} on behalf of {actor}"`` for delegation, and this is the
    #: mirror image. ``None`` whenever the principal's own token was
    #: used, which the principal already describes.
    credential: str | None = None


class ReleaseLink(pydantic.BaseModel):
    """A typed external link attached to a ``Release``.

    ``type`` is a free-form discriminator (e.g. ``github_release``
    or ``jira_version``); ``label`` is an optional display string.

    """

    type: str
    url: pydantic.HttpUrl
    label: str | None = None


class ComponentIdentifier(GraphModel):
    """A unique identifier for a software ``Component``.

    Versioned identifier kinds (``purl`` with ``@version``, CPE with
    a version segment) are normalized to their version-agnostic form
    before persistence so a single ``ComponentIdentifier`` resolves
    one ``Component`` regardless of release.  ``(kind, value)`` is
    globally unique.
    """

    kind: typing.Literal['purl', 'cpe', 'bom-ref', 'swid']
    value: str


#: Governance marks a component (or one of its versions) can carry.
#: The absence of a mark is "current" — it is never stored, so a
#: cleared mark is a removed property rather than a third value.
#: ``forbidden`` is stricter than ``deprecated``; see
#: :func:`effective_component_status`.
ComponentStatus = typing.Literal['deprecated', 'forbidden']

#: Strictest-wins ordering for :func:`effective_component_status`.
_COMPONENT_STATUS_SEVERITY: typing.Final[dict[str, int]] = {
    'deprecated': 1,
    'forbidden': 2,
}


def effective_component_status(
    component_status: str | None,
    release_status: str | None,
) -> ComponentStatus | None:
    """Return the strictest of a component and version status.

    A component marked ``forbidden`` forbids every one of its
    versions, so the component-level mark is inherited by versions
    that carry no mark of their own — and a version may only ever be
    marked *more* strictly than its component, never less. ``None``
    on both sides means current. Unknown values are ignored rather
    than raising, so a hand-edited graph cannot break a report.
    """
    ranked = [
        (_COMPONENT_STATUS_SEVERITY[value], value)
        for value in (component_status, release_status)
        if value in _COMPONENT_STATUS_SEVERITY
    ]
    if not ranked:
        return None
    return typing.cast('ComponentStatus', max(ranked)[1])


class Advisory(GraphModel):
    """A published security advisory affecting component versions.

    One node per ``cve_id`` — the identifier is globally unique and
    MERGEd on, so the same CVE affecting five versions is one node
    with five ``HAS_ADVISORY`` edges rather than five copies. Severity
    is deliberately absent: advisory responses read it from the CVE
    catalog (the ClickHouse ``cves`` table) when they are built, so it
    never goes stale here.
    """

    cve_id: str = pydantic.Field(
        description=(
            'Advisory identifier, upper-cased on the way in '
            '(e.g. CVE-2025-1234 or GHSA-xxxx-xxxx-xxxx).'
        ),
    )
    url: str
    title: str | None = None
    created_by: str

    @pydantic.field_validator('cve_id')
    @classmethod
    def _normalize_cve_id(cls, value: str) -> str:
        """Make the documented upper-casing part of the model.

        ``Advisory.cve_id`` carries a unique index, so a lower-case
        value reaching the graph by any path other than the endpoint
        would MERGE as a second node for the same advisory.
        """
        return value.strip().upper()


class ComponentNote(GraphModel):
    """An append-only note attached to a ``ComponentRelease``.

    Notes are the governance audit trail: why a version was
    deprecated, what the migration path is, who to ask. They are
    visible to every team — a component is a shared identity, not an
    org-private one — and are never edited or deleted, matching the
    designs. Flat scalar properties only, per the AGE constraint the
    comments model documents.
    """

    author: str
    body: typing.Annotated[
        str,
        Embeddable(chunk=True, mimetype='text/markdown'),
    ]


class Component(GraphModel):
    """A piece of third-party software that may appear as a
    dependency of a project ``Release``.

    Identity is the package URL with version stripped — e.g.
    ``pkg:npm/express`` for any version of express. Versions are
    captured as ``ComponentRelease`` nodes linked via
    ``HAS_RELEASE``.

    A component may be marked ``deprecated`` or ``forbidden`` to steer
    projects off of it wholesale — every version inherits the mark.
    ``status`` is the flag; clearing it removes all three ``status_*``
    properties, mirroring the ``blocked_*`` triple on ``Release``. The
    *why* lives in the notes on the affected versions rather than in a
    reason property, per the report designs.
    """

    purl_name: str = pydantic.Field(
        description=(
            'Canonical package URL with version stripped, used as '
            'the component-identity key (e.g. pkg:npm/express).'
        ),
    )
    name: typing.Annotated[str, Embeddable()]
    ecosystem: str = pydantic.Field(
        description=(
            'Package ecosystem derived from the purl type '
            '(e.g. npm, pypi, maven, golang).'
        ),
    )
    description: typing.Annotated[
        str | None,
        Embeddable(chunk=True, mimetype='text/markdown'),
    ] = None
    identifiers: typing.Annotated[
        list[ComponentIdentifier],
        Edge(rel_type='IDENTIFIED_BY', direction='OUTGOING'),
    ] = []
    status: ComponentStatus | None = None
    status_at: datetime.datetime | None = None
    status_by: str | None = None


class ComponentRelease(GraphModel):
    """A specific version of a ``Component``.

    Per-component uniqueness of ``version`` is enforced at the
    application layer via MERGE on
    ``(Component)-[:HAS_RELEASE]->(ComponentRelease {version: ...})``;
    no graph-wide UNIQUE index is possible because two components
    may legitimately ship the same version string.

    ``status`` marks this one version deprecated or forbidden. The
    status a report shows is the strictest of this mark and the
    owning component's — see :func:`effective_component_status`.
    """

    component: typing.Annotated[
        Component,
        Edge(rel_type='HAS_RELEASE', direction='INCOMING'),
    ]
    version: str
    license: str | None = None
    supplier: str | None = None
    hashes: dict[str, str] = pydantic.Field(
        default_factory=dict,
        description=(
            'Content-addressable digests keyed by algorithm '
            '(e.g. {"SHA-256": "abc..."}).'
        ),
    )
    advisories: typing.Annotated[
        list[Advisory],
        Edge(rel_type='HAS_ADVISORY', direction='OUTGOING'),
    ] = []
    notes: typing.Annotated[
        list[ComponentNote],
        Edge(rel_type='HAS_NOTE', direction='OUTGOING'),
    ] = []
    status: ComponentStatus | None = None
    status_at: datetime.datetime | None = None
    status_by: str | None = None


class Release(GraphModel):
    """A versioned release of a ``Project``.

    The ``tag`` string is the optional business identity (e.g.
    ``1.0.0`` or ``v2024.05.18``).  Per-project uniqueness is
    enforced at the application layer (two projects may legitimately
    share a tag like ``1.0.0``).  The active tag format is a runtime
    setting — see ``imbi.common.versioning.validate_version``.

    A release may be blocked to keep it from shipping again — e.g. after
    a rollback exposed a regression.  Block state is not stored here: it
    lives on ``Blocker`` nodes reached through ``BLOCKED_BY``, and any
    one of them left ``open`` refuses a deploy or promote.

    """

    project: typing.Annotated[
        Project,
        Edge(rel_type='HAS_RELEASE', direction='INCOMING'),
    ]
    component_releases: typing.Annotated[
        list[ComponentRelease],
        Edge(rel_type='USES_COMPONENT_RELEASE', direction='OUTGOING'),
    ] = []
    tag: str | None = None
    title: typing.Annotated[str, Embeddable()]
    description: typing.Annotated[
        str | None,
        Embeddable(chunk=True, mimetype='text/markdown'),
    ] = None
    links: list[ReleaseLink] = []
    created_by: str
    committish: typing.Annotated[
        str,
        pydantic.Field(
            pattern=r'^[0-9a-f]{7}$',
            description=(
                'Short commit SHA (7 lowercase hexadecimal chars) '
                'identifying the source revision for this release.'
            ),
        ),
    ]


class Blocker(GraphModel):
    """Something that must be dealt with before a ``Release`` ships.

    Any ``Blocker`` in the ``open`` status refuses every deploy and
    promote of the release it hangs off, and the 409 enumerates them.
    ``type`` is a label only — nothing behaves differently per type.

    ``external_ref`` is the handle a process outside Imbi (a CI job, an
    agent) files its own blocker under, so the same process can find and
    resolve it later without having stored an Imbi id.

    Resolving is the ordinary way a blocker ends: it keeps the record of
    what held the release up, which is the point of tracking blockers at
    all.  Deleting is for mistakes and is admin-only.

    """

    release: typing.Annotated[
        Release,
        Edge(rel_type='BLOCKED_BY', direction='INCOMING'),
    ]
    type: typing.Literal[
        'build-failure',
        'drift',
        'product-review',
        'qa',
        'deploy-order',
        'dependency',
        'manual',
    ] = 'manual'
    description: str
    external_ref: str | None = None
    status: typing.Literal['open', 'resolved'] = 'open'
    #: Which identity of the release the blocker refuses.  ``commit``
    #: also refuses anything shipping the same committish under another
    #: tag — an operator blocking a rolled-back release means "stop
    #: shipping this code".  ``tag`` narrows it to the one version, which
    #: is what a failed release build is: the usual fix is to promote a
    #: bumped version off the same tree, and a commit-wide blocker would
    #: refuse that.
    scope: typing.Literal['commit', 'tag'] = 'commit'
    created_by: str
    resolved_at: datetime.datetime | None = None
    resolved_by: str | None = None
    resolution_note: str | None = None


class ReleasePeriod(Node):
    """A window in which deploys into some environments need approval.

    ``start_date`` and ``end_date`` are inclusive dates in the time zone
    of the organization. ``environments`` holds environment slugs of the
    organization. Periods can overlap: an environment is blocked when
    any active period lists it. ``org_id`` is a copy of the organization
    id, so ``(org_id, slug)`` can carry a unique index.
    """

    organization: BelongsToOrganization
    org_id: str | None = None
    start_date: datetime.date
    end_date: datetime.date
    environments: list[str] = pydantic.Field(min_length=1)
    created_by: str
    updated_by: str | None = None

    @pydantic.model_validator(mode='after')
    def _end_not_before_start(self) -> typing.Self:
        if self.end_date < self.start_date:
            raise ValueError('end_date must not be before start_date')
        # Approvals expire at the start of the day after end_date, which
        # must stay a valid date after conversion to UTC.
        if self.end_date >= datetime.date.max - datetime.timedelta(days=1):
            raise ValueError('end_date is too far in the future')
        return self


class ReleaseApproval(GraphModel):
    """An admin permit for one change into one blocked environment.

    The approval binds to the exact change: the project, the environment
    slug, and the full commit sha. A new commit needs a new approval.
    ``tag``, when set, names the Release that the commit ships as: a
    promote whose build tags a commit on top of it with that tag ships
    on this approval. Revoking keeps the record.
    """

    org_id: str
    project_id: str
    environment: str
    committish: str = pydantic.Field(pattern=r'^[0-9a-f]{40}$')
    tag: str | None = None
    reason: str = pydantic.Field(min_length=1)
    period_ids: list[str] = []
    approved_by: str
    expires_at: datetime.datetime
    revoked_by: str | None = None
    revoked_at: datetime.datetime | None = None


class WebhookIntegrationEdge(RelationshipEdge):
    """Properties on ``Webhook -[:IMPLEMENTED_BY]-> Integration``.

    imbi-api writes these properties and imbi-gateway reads them. Both
    take the property names from this model, so a renamed field cannot
    make the gateway read a key that the API does not write.
    """

    identifier_selector: str | None = pydantic.Field(
        default=None,
        description=(
            'JSON Pointer that extracts the project identifier from the '
            'webhook payload (e.g. /repository/id).'
        ),
    )
    user_subject_selector: str | None = pydantic.Field(
        default=None,
        description=(
            'JSON Pointer that locates the external identity subject '
            '(e.g. /deployment/creator/id) used to resolve the Imbi user.'
        ),
    )
    user_type_selector: str | None = pydantic.Field(
        default=None,
        description=(
            'JSON Pointer that locates the sender account type (e.g. '
            "/sender/type). When it resolves to 'Bot' the identity lookup "
            'is skipped, since bot senders are never Imbi users.'
        ),
    )
    identity_integration_slug: str | None = pydantic.Field(
        default=None,
        description=(
            'Optional override for the identity integration slug used to '
            'resolve the Imbi user; falls back to identity integrations '
            'attached to the integration when unset.'
        ),
    )
    event_type_selector: str | None = pydantic.Field(
        default=None,
        description=(
            'Resolves the activity-feed event type for each webhook. '
            'Values starting with "/" are JSON pointers evaluated against '
            'the request body; otherwise the value is treated as an HTTP '
            'header name (case-insensitive). When the header is absent, '
            'the literal selector value is used as the label.'
        ),
    )


class ReleaseComponentEdge(RelationshipEdge):
    """Edge properties for
    ``Release -[:USES_COMPONENT_RELEASE]-> ComponentRelease``.

    A given ``ComponentRelease`` may be required by one project's
    release and only used in a dev-group by another's. The
    per-release usage facts therefore live on the edge, not on the
    node:

    * ``scope`` mirrors CycloneDX's ``component.scope``
      (``required`` / ``optional`` / ``excluded``); ``None`` means
      the producer did not declare one.
    * ``groups`` is the list of dependency-group names the producer
      attributed the component to (e.g. ``["dev", "test"]``) — for
      now sourced exclusively from cdxgen's ``cdx:pyproject:group``
      property. The list is alphabetically sorted and de-duplicated
      at ingest time so equality comparisons across releases stay
      stable.
    """

    scope: typing.Literal['required', 'optional', 'excluded'] | None = None
    groups: list[str] = []


class Embedding(pydantic.BaseModel):
    """An embedding record from the relational table."""

    node_label: str
    node_id: str
    attribute: str
    chunk_index: int = 0
    model_name: str = 'text'
    chunk_text: str
    embedding: list[float]


class OperationLog(pydantic.BaseModel):
    """An operational event recorded in ClickHouse."""

    model_config = pydantic.ConfigDict(populate_by_name=True)

    id: str = pydantic.Field(default_factory=nanoid.generate)
    occurred_at: datetime.datetime = pydantic.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
    )
    recorded_at: datetime.datetime = pydantic.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
    )
    recorded_by: str
    performed_by: str | None = None
    completed_at: datetime.datetime | None = None
    project_id: str
    project_slug: str
    environment_slug: str
    entry_type: OPSLOG_ENTRY_TYPES
    description: str
    link: str | None = None
    notes: str | None = None
    ticket_slug: str | None = None
    version: str | None = None
    row_version: int = pydantic.Field(
        default=1,
        alias='_row_version',
        ge=0,
        lt=2**64,
    )
    is_deleted: bool = False
    plugin_slug: str = ''
    external_run_id: str | None = None
    #: The id of the organization that owns the project. The
    #: org-scoped routes read only the rows of their organization.
    organization_id: str = ''


class Event(pydantic.BaseModel):
    """An Integration event recorded in ClickHouse."""

    id: str = pydantic.Field(default_factory=nanoid.generate)
    project_id: str
    recorded_at: datetime.datetime = pydantic.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
    )
    type: str = ''
    integration: str
    attributed_to: str = ''
    metadata: dict[str, typing.Any] = {}
    payload: dict[str, typing.Any] = {}
    version: int = pydantic.Field(default=0, ge=0, lt=2**8)
    #: The id of the organization that owns the project.
    organization_id: str = ''

    @pydantic.field_validator('attributed_to', mode='before')
    @classmethod
    def _coerce_none_to_empty(cls, value: object) -> object:
        """Coerce ``None`` to ``''`` to match the non-Nullable column.

        The events table stores ``attributed_to`` as ``LowCardinality(String)
        DEFAULT ''`` (non-Nullable); inserting ``None`` raises a clickhouse
        DataError. Webhook callers commonly resolve to no attributed user
        (``user_id is None``) and pass that value through directly.
        """
        return '' if value is None else value


class CommitRecord(pydantic.BaseModel):
    """A VCS commit recorded in the ClickHouse ``commits`` table.

    Generic across version-control providers — a GitHub, GitLab, or
    Bitbucket plugin maps its API response onto these fields and publishes
    them with :func:`imbi.common.iggy.publish` to the ``commits`` stream,
    which the ClickHouse sink drains into the table. The table is a
    ``ReplacingMergeTree`` keyed by ``(project_id, sha)``, so re-syncing an
    overlapping commit range collapses duplicates on merge.
    """

    project_id: str
    sha: str
    short_sha: str
    ref: str
    message: str
    author_name: str = ''
    author_email: str = ''
    author_login: str = ''
    #: Email of the Imbi user the commit author resolves to via identity
    #: attribution (the principal used by ``Release.created_by``); ``''``
    #: when the author maps to no active ``IdentityConnection``.
    author_user: str = ''
    committer_name: str = ''
    #: Rolled-up CI/check state for the commit: ``'pass'`` | ``'fail'`` |
    #: ``'warn'`` | ``'unknown'``. Defaults to ``'unknown'``; providers that
    #: expose check status populate it during sync (see imbi-plugin-github).
    ci_status: typing.Literal['pass', 'fail', 'warn', 'unknown'] = 'unknown'
    authored_at: datetime.datetime
    committed_at: datetime.datetime | None = None
    url: str = ''
    pushed_at: datetime.datetime
    recorded_at: datetime.datetime = pydantic.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
    )
    #: The id of the organization that owns the project.
    organization_id: str = ''


class TagRecord(pydantic.BaseModel):
    """A VCS tag recorded in the ClickHouse ``tags`` table.

    Mirrors :class:`CommitRecord`'s role for tags. The table is a
    ``ReplacingMergeTree`` keyed by ``(project_id, name)``; annotated-tag
    metadata (``message``, ``tagger_*``, ``tagged_at``) is populated when
    the provider exposes it and left at its default otherwise.

    ``sha`` is always the **commit** the tag resolves to. Providers that
    expose annotated tags as their own objects (git, hence GitHub) must
    peel the tag before recording it: consumers join this column against
    ``commits.sha`` and match it against deployment committishes, so a tag
    object hash silently matches nothing. A tag that cannot be peeled to a
    commit must be skipped rather than recorded against the unresolved
    hash -- no row is better than one nothing can join to.
    """

    project_id: str
    name: str
    sha: str
    message: str = ''
    tagger_name: str = ''
    tagger_email: str = ''
    tagged_at: datetime.datetime | None = None
    url: str = ''
    recorded_at: datetime.datetime = pydantic.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
    )
    #: The id of the organization that owns the project.
    organization_id: str = ''


class ReleaseComponentBatch(pydantic.BaseModel):
    """The record that publishes one release's component snapshot.

    Rows land in the ClickHouse ``release_component_batches`` table and
    are written **after** every :class:`ReleaseComponentRecord` of the
    same ``batch_id``. A batch is what readers resolve a release to:

    .. code-block:: sql

        SELECT release_id,
               argMax(batch_id, (source = 'ingest', recorded_at)) AS batch_id
          FROM imbi.release_component_batches
         WHERE release_id IN {release_ids}
         GROUP BY release_id

    Fact rows are then matched on ``(release_id, batch_id)``. Rows whose
    batch was never published are inert, so an interrupted write leaves
    readers on the previous complete snapshot.

    An ingest that found no components still publishes a batch, with
    ``component_count`` 0. Without one the previous batch would stay
    current and the release would keep reporting components it dropped.

    ``component_count`` is the rows actually written and ``parsed_count``
    the components the SBoM held. They differ when the graph upsert
    dropped some component, which is deliberately non-fatal -- recording
    both is what makes an incomplete snapshot detectable rather than
    silently authoritative.

    ``source`` leads the resolver key. A backfill row can never outrank
    an ingest for the same release, whatever order they land in, so
    backfilling alongside live writes needs no check-then-publish race.
    """

    release_id: str
    batch_id: str
    project_id: str
    source: typing.Literal['ingest', 'backfill'] = 'ingest'
    component_count: int = pydantic.Field(ge=0, lt=2**32)
    parsed_count: int = pydantic.Field(ge=0, lt=2**32)
    recorded_at: datetime.datetime

    @pydantic.model_validator(mode='after')
    def _check_counts(self) -> ReleaseComponentBatch:
        """Rows written cannot exceed the components the SBoM held."""
        if self.component_count > self.parsed_count:
            raise ValueError(
                'component_count cannot exceed parsed_count '
                f'({self.component_count} > {self.parsed_count})'
            )
        return self


class ReleaseComponentRecord(pydantic.BaseModel):
    """One component a release depends on, per its SBoM.

    Rows land in the ClickHouse ``release_components`` table. Component
    and release identity live in the graph; this table holds only the
    usage fact joining them, which is what the component reports
    aggregate over.

    Only fields immutable for the life of the release are carried here.
    Team, project type, and environment are deliberately absent: they are
    mutable, and an append-only table would serve stale values for them.
    ``project_id`` is the exception -- it does not change for a release,
    and it is what lets the authorization checks scope to an
    organization without enumerating its releases.

    A row is invisible until :class:`ReleaseComponentBatch` publishes its
    ``batch_id``. Neither ``recorded_at`` nor ``batch_id`` has a default:
    both belong to the batch, not the row, and a per-row default would
    split one snapshot across several.
    """

    batch_id: str
    release_id: str
    project_id: str
    component_id: str
    component_release_id: str
    purl_name: str
    ecosystem: str
    version: str
    scope: str = ''
    groups: list[str] = pydantic.Field(default_factory=list)
    recorded_at: datetime.datetime


class MaintenanceLogRecord(pydantic.BaseModel):
    """One event in the ClickHouse ``maintenance_log`` table.

    The durable history of what a global maintenance operation did.
    ``event_type`` tells the three row kinds apart:

    - ``run`` -- one per finished run, written at finalize with the
      authoritative Valkey counters in ``detail``;
    - ``attempt`` -- one per project per claim, written by the worker
      whatever the outcome, including ``deferred`` for a rate-limit
      requeue;
    - ``activity`` -- what the operation itself chose to record while
      working on that attempt.

    Counting them together would report events rather than outcomes,
    which is why the column exists rather than a single flat stream.

    ``item_id`` is the work item the run enumerated. ``project_id`` is
    set only when that item is a project -- true of every operation but
    ``search-reindex``, whose items are ``Label:node_id``.

    ``project_slug`` is a snapshot of the name at the time the work ran;
    a later rename does not rewrite history.
    """

    id: str = pydantic.Field(default_factory=nanoid.generate)
    occurred_at: datetime.datetime = pydantic.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
    )
    run_id: str
    attempt_id: str = ''
    item_id: str = ''
    slug: str
    event_type: typing.Literal['run', 'attempt', 'activity']
    disposition: str
    action: str = ''
    project_id: str = ''
    project_slug: str = ''
    message: str = ''
    detail: dict[str, typing.Any] = {}
    duration_ms: int = 0
    started_by: str = ''
    #: The id of the organization that owns ``project_id``; ``''``
    #: when the row has no project.
    organization_id: str = ''


class PullRequestRecord(pydantic.BaseModel):
    """A pull request recorded in the ClickHouse ``pull_requests`` table.

    Written directly by the ``github-pr-sync`` webhook-action plugin --
    both on inbound ``pull_request`` webhook events and during on-demand
    backfill. The table uses ``ReplacingMergeTree(recorded_at)`` keyed by
    ``(project_id, pr_id)``, so re-syncing the same PR is safe.

    ``additions``, ``deletions``, and ``changed_files`` default to ``0``
    for backfill rows because GitHub's list-PRs API omits them; they are
    populated accurately from webhook payloads and individual-PR fetches.
    """

    project_id: str
    pr_id: str
    pr_number: int
    title: str
    url: str
    state: str
    author: str
    draft: bool
    merged: bool
    created_at: datetime.datetime
    updated_at: datetime.datetime
    merged_at: datetime.datetime | None = None
    additions: int = 0
    deletions: int = 0
    changed_files: int = 0
    #: The head branch of the PR.
    head_ref: str = ''
    #: The login of the person who merged the PR. Only the webhook and
    #: the single-PR endpoint carry it; a backfill row leaves it empty.
    merged_by: str = ''
    #: The commit that the merge made on the base branch; empty until
    #: the PR is merged.
    merge_commit_sha: str = ''
    #: The newest commit of the head branch. An approval covers it
    #: (ADR 0039).
    head_sha: str = ''
    recorded_at: datetime.datetime = pydantic.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
    )
    #: The id of the organization that owns the project.
    organization_id: str = ''


class PullRequestReviewRequestsRecord(pydantic.BaseModel):
    """A PR's pending review requests, in ``pull_request_review_requests``.

    One row per PR in a ``ReplacingMergeTree(recorded_at)`` keyed by
    ``(project_id, pr_id)``.  Kept apart from ``pull_requests`` because
    ``pull_request_review`` deliveries carry the current request lists
    but not the diff stats, so they can refresh this row without
    touching the PR row.  GitHub drops a user from
    ``requested_reviewers`` when they submit a review.  The GitHub
    plugin sets ``recorded_at`` to the PR's ``updated_at``, so an older
    snapshot never replaces a newer one.
    """

    project_id: str
    pr_id: str
    requested_reviewers: list[str] = pydantic.Field(default_factory=list)
    requested_teams: list[str] = pydantic.Field(default_factory=list)
    recorded_at: datetime.datetime = pydantic.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
    )
    #: The id of the organization that owns the project.
    organization_id: str = ''


class PullRequestReviewRecord(pydantic.BaseModel):
    """A review recorded in the ClickHouse ``pull_request_reviews`` table.

    One row per GitHub review, keyed by ``(project_id, pr_id,
    review_id)`` in a ``ReplacingMergeTree(recorded_at)``, so a review
    that is later dismissed replaces its own row. ``state`` is GitHub's
    review state lower-cased: ``approved``, ``changes_requested``,
    ``commented``, or ``dismissed``.
    """

    project_id: str
    pr_id: str
    review_id: str
    reviewer: str
    state: str
    submitted_at: datetime.datetime
    recorded_at: datetime.datetime = pydantic.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
    )
    #: The id of the organization that owns the project.
    organization_id: str = ''


# Authentication principals. These lived in ``imbi.api.domain.models``
# while imbi-api was the only service that authenticated callers. They
# are here now because three members resolve a bearer token against the
# graph -- api, assistant, and scheduler -- and the shared auth path in
# ``imbi.common.auth.permissions`` needs the principal types. The
# ``imbi.api.domain.models`` names remain as re-exports, so every
# existing ``models.User`` reference resolves to this same class.


class MembershipProperties(pydantic.BaseModel):
    """Properties on User->Organization MEMBER_OF relationships."""

    role: str  # Role slug


class OrganizationEdge(typing.NamedTuple):
    """Edge type for User->Organization MEMBER_OF relationships."""

    node: Organization
    properties: MembershipProperties


class User(GraphModel):
    """User account for authentication and authorization."""

    email: pydantic.EmailStr
    display_name: str
    password_hash: str | None = None
    is_active: bool = True
    is_admin: bool = False
    is_service_account: bool = False
    last_login: datetime.datetime | None = None
    avatar_url: pydantic.HttpUrl | None = None
    email_notifications: bool = True

    organizations: typing.Annotated[
        list[OrganizationEdge],
        Edge(rel_type='MEMBER_OF', direction='OUTGOING'),
    ] = []


class ServiceAccount(GraphModel):
    """Service account for machine-to-machine authentication.

    ``org_id`` is the id of the organization that owns the account. An
    owned account is a member of only that organization, and the admins
    of that organization manage it. An account without ``org_id`` (an
    internal service, or a member of more than one organization) is
    managed only by a platform operator.
    """

    slug: str
    display_name: str
    org_id: str | None = None
    description: str | None = None
    is_active: bool = True
    last_authenticated: datetime.datetime | None = None
    avatar_url: str | None = None

    organizations: typing.Annotated[
        list[OrganizationEdge],
        Edge(rel_type='MEMBER_OF', direction='OUTGOING'),
    ] = []


@warnings.deprecated(
    'parse_scopes is a compatibility shim for legacy AGE rows that '
    "stored list properties as PostgreSQL-array strings (e.g. '{a,b}')."
    ' Cypher writes have stored lists as JSON since the list-'
    'serialization fix; callers should switch to ``graph.parse_agtype``'
    ' once every legacy scope row has been rewritten. Plan to remove '
    'this helper alongside that backfill -- see CODE_REVIEW_PUNCHLIST '
    'L4 for the open migration deadline.'
)
def parse_scopes(value: typing.Any) -> list[str]:
    """Convert AGE scope values to a Python list.

    AGE may store list properties as PostgreSQL array strings
    (e.g. ``'{}'`` or ``'{read,write}'``), or as JSON-serialized
    strings (e.g. ``'["read","write"]'``) when they were written
    before the Cypher list-serialization fix.

    """
    if isinstance(value, list):
        return [str(v) for v in typing.cast(list[object], value)]
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith('['):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, list):
                    return [str(v) for v in typing.cast(list[object], parsed)]
            except json.JSONDecodeError, ValueError:
                pass
        inner = stripped.strip('{}')
        return inner.split(',') if inner else []
    return []
