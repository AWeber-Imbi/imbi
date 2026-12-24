"""Plugin base classes and shared data models.

Plugin Architecture v3 (``api_version = 2``): a Python package ships
exactly one :class:`Plugin` whose :class:`PluginManifest` declares the
package's integration-level options and credentials **once**, plus a set
of :class:`Capability` entries. Each capability binds an implementation
(a :class:`CapabilityHandler` subclass) for one enumerated
:data:`CapabilityKind`. There is no per-capability credential
declaration and no ``connection`` plugin — the Integration node *is* the
connection.
"""

import abc
import asyncio
import collections.abc
import datetime
import typing

import pydantic

from imbi.common.plugins.errors import PluginRemediationNotSupported
from imbi.common.plugins.identity import IdentitySource, TokenExchanger
from imbi.common.plugins.secrets import SecretProvider


class PluginOption(pydantic.BaseModel):
    name: str
    label: str
    description: str | None = None
    #: ``mapping`` renders a key/value editor in the admin UI and stores
    #: the resolved value as a ``dict[str, str]`` rather than a scalar.
    type: typing.Literal[
        'string', 'integer', 'boolean', 'secret', 'mapping'
    ] = 'string'
    required: bool = False
    default: str | int | bool | dict[str, str] | None = None
    choices: list[str] | None = None
    #: The keys of a ``mapping`` that the admin UI offers as a list.
    key_choices: typing.Literal['environments'] | None = None

    @pydantic.model_validator(mode='after')
    def _validate_mapping_shape(self) -> PluginOption:
        if self.type == 'mapping':
            if self.choices is not None:
                raise ValueError(
                    "PluginOption.choices is not supported for type='mapping'"
                )
            if self.default is not None and not isinstance(self.default, dict):
                raise ValueError(
                    "PluginOption.default for type='mapping' must be a "
                    'dict[str, str]'
                )
        elif isinstance(self.default, dict):
            raise ValueError(
                "PluginOption.default may only be a dict when type='mapping'"
            )
        return self


class CredentialField(pydantic.BaseModel):
    name: str
    label: str
    description: str | None = None
    required: bool = True
    #: Whether the value is sensitive. Secret fields are masked in the UI
    #: (password input, never echoed back). Set ``False`` for identifiers
    #: that are not sensitive, e.g. an OAuth client id or a GitHub App id;
    #: non-secret values ARE echoed back in the integration response so the
    #: UI can display them.
    secret: bool = True
    #: Whether the value is multi-line (e.g. a PEM private key). The UI
    #: renders a textarea instead of a single-line input.
    multiline: bool = False


class DataType(pydantic.BaseModel):
    name: str
    label: str
    secret: bool = False


class PluginIndex(pydantic.BaseModel):
    fields: list[str]
    unique: bool = False

    @pydantic.field_validator('fields')
    @classmethod
    def _validate_fields(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError(
                'PluginIndex.fields must contain at least one field name'
            )
        for field in value:
            if not field or not field.strip():
                raise ValueError(
                    'PluginIndex.fields entries must be non-empty and '
                    'non-whitespace'
                )
        return value


class PluginVertexLabel(pydantic.BaseModel):
    name: str
    indexes: list[PluginIndex] = []
    model_ref: str
    # Operator-facing display fields.  ``name`` stays the canonical
    # graph-label identifier; these provide friendlier UI text and can
    # be overridden per-installation via ``PluginRegistration``.
    #
    # * ``display_name``  — page header / detail card title
    #                       (e.g. "AWS Accounts")
    # * ``description``   — sentence-or-two operator help text
    # * ``nav_label``     — sidebar entry text (defaults to display_name
    #                        when unset, then to ``name``)
    display_name: str | None = None
    description: str | None = None
    nav_label: str | None = None


class PluginEdgeLabel(pydantic.BaseModel):
    name: str
    from_labels: list[str]
    to_labels: list[str]
    properties: dict[str, str] = {}


class OpsLogTemplate(pydantic.BaseModel):
    """Plugin-supplied formatter for an operations-log entry.

    Keyed off the ``action`` value the API writes into the ops-log
    ``description`` payload (e.g. ``promote`` / ``deploy`` for
    deployment capabilities, ``set_value`` / ``delete_key`` for config
    capabilities).  The UI substitutes ``{{name}}`` placeholders against
    the payload merged with row-level fields (``version``,
    ``environment``, ``project``, ``performer``).
    """

    label: str
    summary: str | None = None


# ---------------------------------------------------------------------------
# Capability kinds and surfaces
# ---------------------------------------------------------------------------

#: The surface a capability presents to the platform.
CapabilitySurface = typing.Literal[
    'ui',  # renders in imbi-ui (project tab, panel, admin card)
    'api',  # host-invoked behavior (lifecycle hooks, deploy actions)
    'webhook',  # dispatched by imbi-gateway from inbound deliveries
    'tools',  # exposes agent-consumable tools (imbi-assistant / imbi-mcp)
]

#: Enumerated capability kinds. Each maps to exactly one contract ABC
#: (:data:`CAPABILITY_CONTRACTS`) and a fixed surface classification
#: (:data:`CAPABILITY_SURFACES`). Adding a kind is a base-model change,
#: deliberately — the platform must know how to host it.
CapabilityKind = typing.Literal[
    'configuration',  # project config store        → ui, api
    'logs',  # log search                  → ui, api
    'identity',  # per-user auth to the remote → api
    'deployment',  # refs/commits/deploys        → ui, api
    'lifecycle',  # project state mirroring     → api
    'webhook-actions',  # gateway action catalog      → webhook
    'analysis',  # project doctor findings     → ui, api
    'incidents',  # incidents tab               → ui, api
    'errors',  # errors tab                  → ui, api
    'commit-sync',  # commit history ingestion    → api, webhook
    'pr-sync',  # pull-request ingestion      → api, webhook
    'release-tracking',  # record releases remotely → api
    'tools',  # agent tools (reserved)      → tools
    'workflow-steps',  # workflow step types     → api
]

CAPABILITY_SURFACES: dict[str, frozenset[str]] = {
    'configuration': frozenset({'ui', 'api'}),
    'logs': frozenset({'ui', 'api'}),
    'identity': frozenset({'api'}),
    'deployment': frozenset({'ui', 'api'}),
    'lifecycle': frozenset({'api'}),
    'webhook-actions': frozenset({'webhook'}),
    'analysis': frozenset({'ui', 'api'}),
    'incidents': frozenset({'ui', 'api'}),
    'errors': frozenset({'ui', 'api'}),
    'commit-sync': frozenset({'api', 'webhook'}),
    'pr-sync': frozenset({'api', 'webhook'}),
    'release-tracking': frozenset({'api'}),
    'tools': frozenset({'tools'}),
    'workflow-steps': frozenset({'api'}),
}

#: ``cacheable`` is accepted for every kind (v1 default ``True`` carries
#: over — a hint the host may consult to cache a capability's reads).
_COMMON_HINTS: frozenset[str] = frozenset({'cacheable'})

#: Per-kind allowlist of accepted :attr:`Capability.hints` keys. Kind
#: hints that were manifest booleans in v1 move here; an unknown key
#: fails at manifest construction so typos surface at load.
HINT_ALLOWLIST: dict[str, frozenset[str]] = {
    'configuration': _COMMON_HINTS | frozenset({'supports_history'}),
    'logs': _COMMON_HINTS
    | frozenset({'supports_histogram', 'supports_adhoc', 'query_help'}),
    'identity': _COMMON_HINTS
    | frozenset({'login_capable', 'default_scopes', 'widget_text'}),
    'deployment': _COMMON_HINTS | frozenset({'supports_deployment_sync'}),
    'lifecycle': _COMMON_HINTS
    | frozenset({'supports_lifecycle_sync', 'lifecycle_events'}),
    'webhook-actions': _COMMON_HINTS,
    'analysis': _COMMON_HINTS,
    'incidents': _COMMON_HINTS,
    'errors': _COMMON_HINTS,
    'commit-sync': _COMMON_HINTS,
    'pr-sync': _COMMON_HINTS,
    'release-tracking': _COMMON_HINTS,
    'tools': _COMMON_HINTS,
    'workflow-steps': _COMMON_HINTS,
}


class Capability(pydantic.BaseModel):
    """One capability of a plugin — declaration plus handler binding.

    A ``Capability`` both **declares** operator-facing metadata (label,
    options, defaults) and **binds** the implementation via
    :attr:`handler`, mirroring how :class:`ActionDescriptor` binds a
    webhook action's ``callable``. It is validated at construction: the
    handler must subclass the contract ABC for :attr:`kind`
    (:data:`CAPABILITY_CONTRACTS`) and every :attr:`hints` key must be in
    the per-kind allowlist (:data:`HINT_ALLOWLIST`).
    """

    kind: CapabilityKind
    label: str
    description: str | None = None
    #: Capability-scoped options, rendered under the capability's toggle
    #: in the Integration form. Values live in
    #: ``Integration.capabilities[kind].options``.
    options: list[PluginOption] = []
    #: Initial toggle state when an Integration is created.
    default_enabled: bool = True
    #: Whether the capability participates in per-project-type /
    #: per-project ``USES`` assignment (identity, for example, does not —
    #: it is Integration-wide).
    project_scoped: bool = True
    #: Capability wants ``ctx.identity`` populated when available.
    requires_identity: bool = False
    #: Kind-specific hints (validated against :data:`HINT_ALLOWLIST`):
    #: ``supports_history`` (configuration),
    #: ``supports_histogram`` + ``supports_adhoc`` + ``query_help``
    #: (logs; ``supports_adhoc`` is ``True`` or the name of a capability
    #: option that must be set for ad-hoc search),
    #: ``supports_deployment_sync`` (deployment),
    #: ``supports_lifecycle_sync`` + ``lifecycle_events``
    #: (lifecycle), ``login_capable`` + ``default_scopes`` +
    #: ``widget_text`` (identity), ``cacheable`` (any kind).
    hints: dict[str, typing.Any] = {}
    #: RESERVED: package-relative path to a built ESM module the UI can
    #: load for this capability. ``None`` = use built-in UI.
    ui_module: str | None = None
    #: The implementation — a class subclassing the contract ABC for
    #: :attr:`kind`. Excluded from serialization: the manifest that
    #: reaches the API/UI is pure data.
    handler: typing.Annotated[
        type,
        pydantic.Field(exclude=True, repr=False),
    ]

    @property
    def surfaces(self) -> frozenset[str]:
        """The surfaces this capability presents (per its kind)."""
        return CAPABILITY_SURFACES[self.kind]

    @pydantic.model_validator(mode='after')
    def _validate_handler_and_hints(self) -> Capability:
        contract = CAPABILITY_CONTRACTS[self.kind]
        if not (
            isinstance(self.handler, type)
            and issubclass(self.handler, contract)
        ):
            raise ValueError(
                f'Capability kind {self.kind!r} requires a handler '
                f'subclassing {contract.__name__}, got {self.handler!r}'
            )
        allowed = HINT_ALLOWLIST[self.kind]
        unknown = sorted(set(self.hints) - allowed)
        if unknown:
            raise ValueError(
                f'Capability kind {self.kind!r} got unknown hint keys '
                f'{unknown}; allowed: {sorted(allowed)}'
            )
        adhoc = self.hints.get('supports_adhoc', True)
        if adhoc is not True and not (isinstance(adhoc, str) and adhoc):
            raise ValueError(
                'The supports_adhoc hint must be True or the name of a '
                f'capability option, got {adhoc!r}'
            )
        return self


class PluginManifest(pydantic.BaseModel):
    """The complete declaration of a plugin package.

    Integration-level options and credentials are declared **once**;
    capabilities are enabled/configured per Integration.
    """

    slug: str
    name: str
    description: str | None = None
    #: Brand/display icon in Imbi's ``library-icon-name`` form, e.g.
    #: ``si-github`` (Simple Icons), ``tabler-aws`` (Tabler), or a bare
    #: Lucide name like ``key-round``. Surfaced to the UI so it can show
    #: the provider's logo instead of a generic glyph. ``None`` falls back
    #: to a default icon in the UI.
    icon: str | None = None
    api_version: int = 2
    auth_type: typing.Literal[
        'api_token', 'oauth2', 'oidc', 'aws-iam-ic', 'none'
    ] = 'api_token'
    #: Whether several projects in an organization can share one
    #: ``EXISTS_IN`` identifier for the same Integration. ``True`` suits
    #: a monorepo where several projects map to one GitHub repository.
    #: ``False`` makes the host refuse a :class:`ServiceWriteback` whose
    #: identifier another project already holds, because a lookup by
    #: identifier (for example a gateway delivery) must find one project.
    shareable_service_identifier: bool = True
    #: Integration-level options — asked ONCE per Integration
    #: (e.g. github: flavor, host; aws: region, default_role_name).
    options: list[PluginOption] = []
    #: Integration-level credentials — the ONLY credential declaration in
    #: the package. Capabilities cannot declare credentials. OAuth
    #: ``client_id`` / ``client_secret`` are ordinary named fields here.
    credentials: list[CredentialField] = []
    capabilities: list[Capability]
    #: Package-level extension points, unchanged in shape from v1.
    data_types: list[DataType] = []
    vertex_labels: list[PluginVertexLabel] = []
    edge_labels: list[PluginEdgeLabel] = []
    ops_log_templates: dict[str, OpsLogTemplate] = {}
    #: Secret provider classes (:class:`SecretProvider` subclasses) for
    #: imbi-api's secrets broker. They are not Integration capabilities:
    #: an organization configures a provider in the secrets admin, not
    #: in an Integration. Excluded from serialization, as
    #: :attr:`Capability.handler` is.
    secret_providers: list[type[SecretProvider]] = pydantic.Field(
        default_factory=list[type[SecretProvider]], exclude=True, repr=False
    )
    #: Identity source classes (:class:`IdentitySource` subclasses) for
    #: workload identity federation. An organization selects one in its
    #: ``workload_identity`` setting. Excluded from serialization.
    identity_sources: list[type[IdentitySource]] = pydantic.Field(
        default_factory=list[type[IdentitySource]], exclude=True, repr=False
    )
    #: Token exchanger classes (:class:`TokenExchanger` subclasses), one
    #: for each vendor. imbi-api uses them for the AI Providers of that
    #: vendor. Excluded from serialization.
    token_exchangers: list[type[TokenExchanger]] = pydantic.Field(
        default_factory=list[type[TokenExchanger]], exclude=True, repr=False
    )

    @pydantic.model_validator(mode='after')
    def _validate_typed_classes(self) -> PluginManifest:
        for kind, types in (
            ('secret provider', [c.type for c in self.secret_providers]),
            ('identity source', [c.type for c in self.identity_sources]),
            ('token exchanger', [c.vendor for c in self.token_exchangers]),
        ):
            seen: set[str] = set()
            for item_type in types:
                if item_type in seen:
                    raise ValueError(
                        f'PluginManifest declares {kind} type '
                        f'{item_type!r} twice'
                    )
                seen.add(item_type)
        return self

    @pydantic.model_validator(mode='after')
    def _validate_capabilities(self) -> PluginManifest:
        # A plugin that only adds secret providers or identity sources
        # (for example a model vendor's token exchange) has no
        # Integration capability.
        if not (
            self.capabilities
            or self.secret_providers
            or self.identity_sources
            or self.token_exchangers
        ):
            raise ValueError(
                'PluginManifest.capabilities must declare at least one '
                'capability'
            )
        seen: set[str] = set()
        duplicates: set[str] = set()
        for capability in self.capabilities:
            if capability.kind in seen:
                duplicates.add(capability.kind)
            seen.add(capability.kind)
        if duplicates:
            raise ValueError(
                f'PluginManifest declares duplicate capability kinds: '
                f'{sorted(duplicates)}'
            )
        return self

    def get_capability(self, kind: str) -> Capability | None:
        """Return the capability of ``kind``, or ``None`` when absent."""
        for capability in self.capabilities:
            if capability.kind == kind:
                return capability
        return None


class IdentityProfile(pydantic.BaseModel):
    """Normalized profile returned after a successful identity flow."""

    subject: str
    email: str | None = None
    email_verified: bool = False
    name: str | None = None
    avatar_url: str | None = None
    groups: list[str] = []
    raw_claims: dict[str, typing.Any] = {}


class IdentityCredentials(pydantic.BaseModel):
    """Materialized credentials handed to other capabilities.

    Capabilities receive this in :class:`PluginContext.identity` when the
    assignment declares an identity Integration.  The shape is close to
    the OAuth 2.0 RFC 6749 token response so most backends consume it
    directly.  ``extra`` carries backend-specific keys (e.g. STS temp
    credentials for AWS IAM IC).
    """

    access_token: str
    token_type: str = 'Bearer'
    expires_at: datetime.datetime | None = None
    refresh_token: str | None = None
    scopes: list[str] = []
    extra: dict[str, typing.Any] = {}

    def __repr__(self) -> str:
        return '<IdentityCredentials redacted>'

    def __str__(self) -> str:
        return '<IdentityCredentials redacted>'


class PollingDescriptor(pydantic.BaseModel):
    """Descriptor for device-flow style polling.

    Returned by identity capabilities whose authorization flow is not a
    redirect (e.g. AWS IAM Identity Center device authorization).  The
    UI polls ``/me/identities/{integration_id}/poll`` every ``interval``
    seconds, surfacing ``user_code`` to the user.
    """

    user_code: str
    verification_uri: str
    verification_uri_complete: str | None = None
    interval: int = 5
    expires_in: int


class AuthorizationRequest(pydantic.BaseModel):
    """What the API needs to redirect the browser to start a flow."""

    authorization_url: str
    state: str
    code_verifier: str | None = None
    polling: PollingDescriptor | None = None
    # Credentials the capability minted on the fly during this call (e.g.
    # an OIDC dynamic-client registration for AWS IAM IC).  The host
    # persists them to the Integration's encrypted credential blob so that
    # the matching ``exchange_code`` / ``refresh`` calls -- which receive
    # ``credentials`` from storage, not from this object — see the same
    # client identity.  ``None`` means "nothing new to persist".
    registered_credentials: dict[str, str] | None = None


class LinkWriteback(pydantic.BaseModel):
    """A project-link URL the host should persist on the project node.

    Set by a deployment / lifecycle capability on :class:`PluginContext`
    when the call mutated, created, or discovered the canonical URL for
    one of the project's external links.  Covers four cases:

    * **Create** -- a new repository was provisioned and the
      ``github-repository`` (or equivalent) link must be stored for the
      first time.
    * **Rename / 301** -- the remote answered a request to a renamed
      repo with a ``301`` to the canonical ``/repositories/{id}``
      location; the host self-heals the stored link so later calls skip
      the redirect and the UI shows the current name.
    * **Relocate / transfer** -- the repository moved to a new owner
      (e.g. ``POST /repos/{owner}/{repo}/transfer``) and the stored
      link must be rewritten to the new canonical URL.
    * **Discovery** -- the capability resolved a link the host had not
      yet stored (e.g. by following a redirect chain).

    Capabilities only ever *write* this field; it is not part of the
    inbound context the host populates.
    """

    #: Which ``PluginContext.project_links`` key the host should write.
    link_key: str
    #: Canonical URL (e.g. GitHub ``html_url``) to store under ``link_key``.
    new_url: str
    #: ``<owner>/<repo>`` the call started from -- informational / logging.
    old_owner_repo: str | None = None
    #: ``<owner>/<repo>`` the remote ended at -- informational.
    new_owner_repo: str | None = None


class ServiceConnection(pydantic.BaseModel):
    """A project's ``EXISTS_IN`` edge to an Integration.

    Populated by the host on the inbound :class:`PluginContext` so
    capabilities can read the canonical relationship a project has with
    an Integration without re-querying the graph.  Each connection
    mirrors one ``(:Project)-[:EXISTS_IN]->(:Integration)`` edge.

    Capabilities only ever *read* these; the canonical relationship is
    maintained through :class:`ServiceWriteback`.
    """

    #: Slug of the ``Integration`` the project exists in.
    integration_slug: str
    #: Opaque, stable identifier the remote uses for the project (e.g.
    #: a GitHub repository id or a SonarQube project key).
    identifier: str
    #: Canonical API URL (returns JSON) for the project in the remote.
    #: ``None`` when the edge predates canonical-URL maintenance.
    canonical_url: str | None = None
    #: The identifier a :class:`ServiceWriteback` last wrote. ``None``
    #: when no plugin has written the edge (a manual edit only).
    verified_identifier: str | None = None


class ProjectDependency(pydantic.BaseModel):
    """One ``DEPENDS_ON`` neighbour of the project in the context.

    ``outbound`` means the context project depends on this project;
    ``inbound`` means this project depends on the context project.
    ``service_connections`` mirrors the neighbour's own ``EXISTS_IN``
    edges so a capability can map the dependency onto the remote (e.g. a
    PagerDuty service dependency) without re-querying the graph.
    """

    direction: typing.Literal['inbound', 'outbound']
    project_id: str
    project_slug: str
    service_connections: list[ServiceConnection] = []


class ServiceWriteback(pydantic.BaseModel):
    """A project's Integration relationship the host should persist.

    Set by a lifecycle capability on :class:`PluginContext` when a call
    created, moved, or tore down the project's relationship with the
    Integration the capability is bound to.  The host persists it as the
    ``(:Project)-[:EXISTS_IN]->(:Integration)`` edge -- writing
    ``identifier`` and the canonical API URL -- and merges any
    ``dashboard_links`` into ``Project.links``.

    The host owns the capability-to-Integration binding: the writeback
    targets the Integration the capability is attached to (surfaced as
    :attr:`PluginContext.integration_slug`), so it carries no slug of its
    own and a capability cannot write an edge to an arbitrary Integration.

    Capabilities only ever *write* this field; it is ``None`` on every
    inbound context.
    """

    #: Opaque, stable identifier for the project in the remote (e.g. a
    #: GitHub repository id).  Stored on the ``EXISTS_IN`` edge.
    identifier: str
    #: Canonical API URL (returns JSON) for the project in the remote.
    #: Stored on the ``EXISTS_IN`` edge.  For id-based URLs (e.g. GitHub
    #: ``/repositories/{id}``) this is rename-stable.
    canonical_url: str
    #: Human-facing dashboard URLs to merge into ``Project.links``,
    #: keyed by the ``Project.links`` key (typically the Integration slug).
    dashboard_links: dict[str, str] = {}
    #: Optional encrypted secret to store on the ``EXISTS_IN`` edge
    #: alongside ``identifier`` -- e.g. a per-subscription webhook signing
    #: secret a gateway later reads to verify inbound deliveries.  The
    #: capability is responsible for encrypting it (the host persists the
    #: value verbatim and never decrypts it); ``None`` leaves any existing
    #: edge secret untouched.
    webhook_secret_enc: str | None = None
    #: When ``True`` the host removes the ``EXISTS_IN`` edge and the
    #: ``dashboard_links`` keys instead of upserting them -- e.g. on
    #: project delete or relocation away from this Integration.
    remove: bool = False


class PluginContext(pydantic.BaseModel):
    project_id: str
    project_slug: str
    org_slug: str
    # The id of the organization. A capability that writes ClickHouse
    # rows records it as ``organization_id``. ``''`` when the host does
    # not populate it.
    org_id: str = ''
    team_slug: str | None = None
    environment: str | None = None
    assignment_options: dict[str, typing.Any] = {}
    # The Integration's resolved integration-level option values (e.g.
    # github host/flavor, aws region). Populated by the host so a
    # capability can read connection-level config without re-declaring it.
    integration_options: dict[str, typing.Any] = {}
    # The invoked capability's own option values (from
    # ``Integration.capabilities[kind].options``, layered with any
    # ``USES``-edge overrides). Empty when the capability declares none.
    capability_options: dict[str, typing.Any] = {}
    # Project's external links (e.g. ``{"github-repository": "https://..."}``).
    # Populated by the host so capabilities can derive per-project state
    # (e.g. the GitHub owner/repo) from the link map instead of
    # duplicating it as options on every assignment.
    project_links: dict[str, str] = {}
    # Slugs of every ``ProjectType`` the project is tagged with.
    # Capabilities may use these as a discovery hint (e.g. trying each as
    # a candidate GitHub owner) when an explicit link or option isn't
    # supplied.
    project_type_slugs: list[str] = []
    # Per-environment payload resolved by the host from the ``USES``
    # edge's ``env_payloads`` map (project edge layered over project-type
    # edge, mirroring how ``assignment_options`` is merged).  Empty when
    # no per-env payload is configured for ``environment``.  Capabilities
    # typically merge this into workflow inputs at trigger time; absent
    # keys should fall back to defaults rather than raise.
    environment_config: dict[str, typing.Any] = {}
    actor_user_id: str | None = None
    identity: IdentityCredentials | None = None
    # Project slug as it stood *before* the in-flight update.  Populated
    # by the host on ``on_project_updated`` / ``on_project_relocated``
    # so capabilities can locate the remote when the stored link is stale
    # or absent and only the slug just changed.  ``None`` for all other
    # events; ``project_slug`` continues to carry the current slug.
    previous_project_slug: str | None = None
    # Project-type slugs as they stood *before* the in-flight update.
    # Populated by the host on ``on_project_relocated`` (and optionally
    # on ``on_project_updated``) so capabilities comparing prior vs
    # current type-driven targets can decide what to do.  Empty list for
    # events where the host has no prior snapshot.
    previous_project_type_slugs: list[str] = []
    # Team slug as it stood *before* an in-flight ``on_project_relocated``
    # (i.e. before the team-assignment change).  ``None`` for all other
    # events; ``team_slug`` continues to carry the current team.  Lets
    # team-keyed lifecycle capabilities map the old team to its old
    # routing target and the new team to the new one (e.g. PagerDuty
    # escalation policy).
    previous_team_slug: str | None = None
    # Project display name, populated by the host on create / update
    # events.  Capabilities use this for human-facing artifacts (e.g. PR
    # bodies); GitHub repos do not expose a separate display-name field,
    # so it is intentionally not synced to the repo by the bundled GitHub
    # plugin.
    project_name: str | None = None
    # Project description, populated by the host on create / update
    # events.  Capabilities write it through to the remote's description
    # field (e.g. GitHub repo ``description``).
    project_description: str | None = None
    # Canonical Imbi UI deep link for the project (built from the
    # configured public UI base URL + project route).  Populated by the
    # host on create / update events; capabilities write it through to the
    # remote's homepage-style field (e.g. GitHub repo ``homepage``).
    project_ui_url: str | None = None
    # Output side-channel: a deployment / lifecycle capability sets this
    # when the project's stored link should be rewritten -- e.g. after
    # creating a new repo, after a rename that returned a 301, or after
    # a transfer to a new owner.  The host reads it after the call and
    # self-heals the stored link.  ``None`` on every inbound context.
    link_writeback: LinkWriteback | None = None
    # Output side-channel: a lifecycle capability sets this when the
    # project's relationship with the Integration it is bound to should be
    # created, updated, or torn down.  The host persists it as the
    # ``EXISTS_IN`` edge (identifier + canonical API URL) against
    # ``integration_slug`` and merges any dashboard links into
    # ``Project.links``.  ``None`` on every inbound context.
    service_writeback: ServiceWriteback | None = None
    # The project node's current properties, blueprint facts included
    # (e.g. ``{"sentry_open_issues": 4}``).  Populated by the host for
    # analysis so a doctor can compare a fact against the remote value.
    # Empty when the host does not populate it.
    project_facts: dict[str, typing.Any] = {}
    # Output side-channel: an analysis remediation sets this to the
    # project facts it wants written, by fact name.  The host sets each
    # value on the project node.  ``None`` on every inbound context.
    fact_writeback: dict[str, typing.Any] | None = None
    # Output side-channel: the credential the capability actually acted
    # with, when that was the Integration's own rather than the actor's
    # identity -- e.g. ``'github-app installation 12345678'``.  Set by
    # the capability; the host records it on the audit trail so a
    # deployment made by an autonomous principal says which App
    # installation carried it out, not merely which service account
    # asked.  ``None`` means the actor's own token was used, which is
    # already fully described by the principal.
    credential_note: str | None = None
    # ``True`` for an ad-hoc call: an organization log search with no
    # project.  Only the organization logs routes set it.
    adhoc: bool = False
    # Slug of the ``Integration`` the running capability is bound to,
    # resolved by the host.  Tells the capability which Integration its
    # ``service_writeback`` targets and which ``service_connections``
    # entry is its own.  ``None`` for capabilities not bound to an
    # Integration.
    integration_slug: str | None = None
    # The project's ``EXISTS_IN`` connections, populated by the host so
    # capabilities (e.g. an analysis "doctor") can read the canonical
    # relationship without re-querying the graph.  Empty when the project
    # exists in no Integrations.
    service_connections: list[ServiceConnection] = []
    # The project's ``DEPENDS_ON`` neighbours in both directions, each
    # with its own ``EXISTS_IN`` connections.  Populated by the host on
    # lifecycle dispatch and analysis; empty when the project has no
    # dependencies or the host does not populate it.
    dependencies: list[ProjectDependency] = []
    # Host-injected resolver that takes remote identifiers for
    # ``integration_slug`` and returns the subset bound to *some* Imbi
    # project in the same organization by an ``EXISTS_IN`` edge.  Lets a
    # capability tell an Imbi-managed remote resource from one created
    # outside Imbi before it removes anything.  ``None`` when the host
    # wires no resolver; capabilities must then not remove remote state
    # they cannot attribute.  Excluded from serialization like
    # ``resolve_user_by_identity``.
    resolve_linked_identifiers: typing.Annotated[
        collections.abc.Callable[
            [list[str]], collections.abc.Awaitable[set[str]]
        ]
        | None,
        pydantic.Field(default=None, exclude=True, repr=False),
    ] = None
    # Host-injected resolver that takes one remote identifier for
    # ``integration_slug`` and returns the slug of a *different* Imbi
    # project in the organization whose ``EXISTS_IN`` edge holds it, or
    # ``None``.  Lets a capability refuse to remove a remote resource
    # that another project also links.  ``None`` when the host wires no
    # resolver; capabilities must then not remove remote state.
    resolve_identifier_holder: typing.Annotated[
        collections.abc.Callable[[str], collections.abc.Awaitable[str | None]]
        | None,
        pydantic.Field(default=None, exclude=True, repr=False),
    ] = None
    # Host-injected resolver mapping an external identity *subject* (e.g.
    # a GitHub numeric user id) to the matching Imbi user's email, or
    # ``None`` when no active ``IdentityConnection`` matches.  Lets a
    # capability attribute external actors (e.g. commit authors) to Imbi
    # users without knowing how the host reaches the identity store --
    # the gateway wires an HTTP ``/users/by-identity`` lookup, the
    # imbi-api worker a direct graph query.  ``None`` when the host wires
    # no resolver.  It is a live callable, not data, so it is excluded
    # from serialization and never set on a deserialized context.
    resolve_user_by_identity: typing.Annotated[
        collections.abc.Callable[[str], collections.abc.Awaitable[str | None]]
        | None,
        pydantic.Field(default=None, exclude=True, repr=False),
    ] = None


class ConfigValue(pydantic.BaseModel):
    data_type: str
    value: str
    secret: bool = False


class ConfigKey(pydantic.BaseModel):
    key: str
    data_type: str
    last_modified: datetime.datetime | None = None
    secret: bool = False


class ConfigKeyWithValue(ConfigKey):
    value: str


class ConfigVersion(pydantic.BaseModel):
    """One earlier (or the current) version of a configuration key."""

    # A string, so a backend with non-integer version ids also fits.
    version: str
    data_type: str
    secret: bool = False
    last_modified: datetime.datetime | None = None
    modified_by: str | None = None
    # None when the caller did not ask for values.
    value: str | None = None


class LogFilter(pydantic.BaseModel):
    field: str
    op: typing.Literal['eq', 'ne', 'contains', 'starts_with', 'regex']
    value: str


class LogQuery(pydantic.BaseModel):
    start_time: datetime.datetime
    end_time: datetime.datetime
    filters: list[LogFilter] = []
    limit: int = 100
    cursor: str | None = None
    # Canonical level names to include (e.g. ['ERROR', 'WARN']). Empty
    # list means no level filter — return all levels. Capabilities
    # translate this into the underlying log source's level field at
    # query time so matching events can be returned even when the
    # requested levels are rare in the time window.
    levels: list[str] = []
    # A native query that the plugin applies as an extra AND clause.
    # None: no change.
    query: str | None = None

    @pydantic.field_validator('query')
    @classmethod
    def _blank_query_is_none(cls, value: str | None) -> str | None:
        return (value or '').strip() or None


class LogEntry(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra='allow')

    timestamp: datetime.datetime
    message: str
    level: str | None = None
    #: The service or log group that wrote the entry, if the plugin
    #: knows it.
    service: str | None = None
    raw: dict[str, typing.Any] = {}


class LogHistogramBucket(pydantic.BaseModel):
    """A single time bucket in a log histogram response."""

    timestamp: datetime.datetime
    count: int
    levels: dict[str, int] = {}


class LogResult(pydantic.BaseModel):
    entries: list[LogEntry]
    next_cursor: str | None = None
    total: int | None = None
    warnings: list[str] = []


class IncidentView(pydantic.BaseModel):
    """A single incident row in an :class:`IncidentResult`."""

    id: str
    title: str
    status: str
    # ``None`` because some incident payloads omit urgency (e.g.
    # maintenance-window or low-signal sources); callers should not
    # assume it is always present.
    urgency: str | None = None
    created_at: datetime.datetime
    resolved_at: datetime.datetime | None = None
    url: str
    service: str | None = None


class IncidentResult(pydantic.BaseModel):
    incidents: list[IncidentView] = []
    next_cursor: str | None = None
    # ``None`` when the source does not report a total without a full
    # scan (live-query sources typically cannot).
    total: int | None = None


# ---------------------------------------------------------------------------
# Error tracking data models
# ---------------------------------------------------------------------------

ErrorStatus = typing.Literal['unresolved', 'resolved', 'muted']
ErrorSeverity = typing.Literal['low', 'medium', 'high', 'critical']
ErrorRange = typing.Literal['24h', '7d', '14d', '30d']
ErrorSort = typing.Literal['last_seen', 'first_seen', 'events', 'users']
ErrorDirection = typing.Literal['asc', 'desc']
ERROR_RANGES: dict[ErrorRange, datetime.timedelta] = {
    '24h': datetime.timedelta(hours=24),
    '7d': datetime.timedelta(days=7),
    '14d': datetime.timedelta(days=14),
    '30d': datetime.timedelta(days=30),
}


class ErrorQuery(pydantic.BaseModel):
    """The list filters that a provider applies itself."""

    range: ErrorRange = '7d'
    #: ``None`` means every status.
    status: ErrorStatus | None = 'unresolved'
    #: Imbi environment slug. ``None`` means every environment.
    environment: str | None = None
    text: str | None = None
    sort: ErrorSort = 'last_seen'
    #: A provider that cannot sort ascending ignores this.
    direction: ErrorDirection = 'desc'
    limit: int = 100


class ErrorRow(pydantic.BaseModel):
    """One grouped error (a Sentry or PostHog issue)."""

    id: str
    short_id: str | None = None
    title: str
    location: str | None = None
    status: ErrorStatus
    substatus: str | None = None
    severity: ErrorSeverity | None = None
    #: The environment that the row was read from, when the provider
    #: splits them (PostHog). ``None`` when the row covers all of them.
    environment: str | None = None
    events: int = 0
    users: int | None = None
    sessions: int | None = None
    first_seen: datetime.datetime | None = None
    last_seen: datetime.datetime | None = None
    first_release: str | None = None
    #: Event counts for equal intervals of the range, oldest first.
    trend: list[int] = []
    assignee: str | None = None
    url: str


class ErrorList(pydantic.BaseModel):
    errors: list[ErrorRow] = []
    #: Matching errors at the provider, when it reports the number.
    total: int | None = None
    #: The provider has more errors than ``errors`` holds.
    truncated: bool = False


class ErrorTrendBucket(pydantic.BaseModel):
    time: datetime.datetime
    count: int


class ErrorBreakdownValue(pydantic.BaseModel):
    value: str
    count: int


class ErrorBreakdown(pydantic.BaseModel):
    title: str
    #: Events that the counts are a share of.
    total: int | None = None
    values: list[ErrorBreakdownValue]
    #: Can hold personal data or secrets. The host removes a private
    #: breakdown without permission.
    private: bool = False


class ErrorSummary(pydantic.BaseModel):
    """AI text from the provider. It is a guess, not a fact."""

    what_happened: str | None = None
    likely_cause: str | None = None
    who_is_affected: str | None = None
    next_step: str | None = None


class ErrorLink(pydantic.BaseModel):
    title: str
    url: str


class ErrorActivity(pydantic.BaseModel):
    time: datetime.datetime
    text: str
    actor: str | None = None


class ErrorDetail(ErrorRow):
    """One error with its aggregates for a range."""

    message: str | None = None
    level: str | None = None
    handled: bool | None = None
    latest_release: str | None = None
    commit: str | None = None
    #: The host sets it from the links of the project.
    repository_url: str | None = None
    buckets: list[ErrorTrendBucket] = []
    breakdowns: list[ErrorBreakdown] = []
    summary: ErrorSummary | None = None
    linked_issues: list[ErrorLink] = []
    activity: list[ErrorActivity] = []
    #: Facts that the reader needs to interpret the numbers.
    notes: list[str] = []


class ErrorFrame(pydantic.BaseModel):
    function: str | None = None
    file: str | None = None
    line: int | None = None
    column: int | None = None
    in_app: bool = False
    #: ``(line number, text)`` around ``line``.
    source_lines: list[tuple[int, str]] = []
    #: Private data. The host removes it without permission.
    variables: dict[str, str] = {}


class ErrorException(pydantic.BaseModel):
    type: str
    value: str = ''
    #: ``frames[0]`` is where the exception was raised.
    frames: list[ErrorFrame] = []


class ErrorField(pydantic.BaseModel):
    name: str
    value: str
    #: The host removes a private event tag without permission.
    private: bool = False


class ErrorSection(pydantic.BaseModel):
    """A titled block of name and value pairs in an event."""

    title: str
    fields: list[ErrorField]
    #: Can hold personal data or secrets. The host removes a private
    #: section without permission.
    private: bool = False


class ErrorBreadcrumb(pydantic.BaseModel):
    time: datetime.datetime | None = None
    category: str | None = None
    level: str | None = None
    message: str = ''
    data: str | None = None


class ErrorReplay(pydantic.BaseModel):
    id: str
    url: str


class ErrorEvent(pydantic.BaseModel):
    """One occurrence of an error."""

    id: str
    time: datetime.datetime | None = None
    #: ``exceptions[0]`` is the one that reached the handler; each later
    #: one is the exception that was being handled.
    exceptions: list[ErrorException] = []
    sections: list[ErrorSection] = []
    tags: list[ErrorField] = []
    breadcrumbs: list[ErrorBreadcrumb] = []
    replays: list[ErrorReplay] = []
    #: Why frames are minified or have no source.
    missing_symbols: str | None = None
    #: The host removed private data.
    redacted: bool = False


class ProviderProject(pydantic.BaseModel):
    id: str
    name: str


# ---------------------------------------------------------------------------
# Deployment data models
# ---------------------------------------------------------------------------


class Ref(pydantic.BaseModel):
    """A branch, tag, or default-ref pointer on a deployable repo."""

    name: str
    kind: typing.Literal['branch', 'tag', 'default']
    sha: str
    is_default: bool = False
    ahead: int | None = None
    behind: int | None = None
    pr_number: int | None = None
    pr_title: str | None = None
    pr_state: typing.Literal['open', 'closed', 'merged'] | None = None


class TreeEntry(pydantic.BaseModel):
    """One entry of a recursive git tree listing."""

    path: str
    type: typing.Literal['blob', 'tree']
    sha: str
    #: The bytes of a blob; ``None`` for a tree.
    size: int | None = None
    #: The git file mode, for example ``120000`` for a symbolic link.
    mode: str | None = None


CheckStatus = typing.Literal['pass', 'fail', 'warn', 'unknown']


class Commit(pydantic.BaseModel):
    """A commit on a deployable repo, hydrated for UI display."""

    sha: str
    short_sha: str
    #: Subject line only -- what list UIs render.
    message: str
    #: Everything after the subject line, when the commit has one. Release
    #: notes are drafted from this: a squashed PR keeps its summary here.
    body: str | None = None
    author: str | None = None
    authored_at: datetime.datetime | None = None
    url: str | None = None
    ci_status: CheckStatus = 'unknown'
    pr_number: int | None = None
    is_head: bool = False
    #: Per-commit drift verdict.  Plugins never set it: the API enriches
    #: commit lists from the ClickHouse ``commit_drift`` table after the
    #: plugin answers.  ``None`` means no verdict was recorded, which
    #: readers fail closed on (rendered as drifted).
    drift_detected: bool | None = None
    #: Name of the tag pointing directly at this commit, if any.  Like
    #: ``drift_detected``, plugins never set it: the API enriches commit
    #: lists from the ClickHouse ``tags`` table after the plugin answers.
    tag: str | None = None


class CompareFile(pydantic.BaseModel):
    """One file a comparison changed, with its diff when the host sends
    one."""

    path: str
    #: The path before a rename or copy; ``None`` otherwise.
    previous_path: str | None = None
    status: str = 'modified'
    additions: int = 0
    deletions: int = 0
    #: The unified diff hunk.  ``None`` when the host leaves it out,
    #: for example for a binary or a very large file.
    patch: str | None = None


class CompareResult(pydantic.BaseModel):
    """Result of comparing two commit-ish refs (``base..head``)."""

    base_sha: str
    head_sha: str
    ahead: int
    behind: int
    commits: list[Commit] = []
    files_changed: int = 0
    additions: int = 0
    deletions: int = 0
    pr_numbers: list[int] = []
    #: The changed files with their diffs, for server-side readers such
    #: as the drift classifier.  Left out of the API response: the
    #: patches can be large and no client reads them.
    files: list[CompareFile] = pydantic.Field(default=[], exclude=True)
    #: ``True`` when the host may have left files out of :attr:`files`.
    files_truncated: bool = pydantic.Field(default=False, exclude=True)


class RefInfo(pydantic.BaseModel):
    """Metadata returned after creating a ref (e.g. an annotated tag)."""

    name: str
    sha: str
    url: str | None = None


class ReleaseInfo(pydantic.BaseModel):
    """Metadata returned after creating a release on the remote."""

    id: str
    tag: str
    name: str | None = None
    url: str | None = None
    html_url: str | None = None
    prerelease: bool = False


class TrackedRelease(pydantic.BaseModel):
    """An Imbi ``Release`` node, as sent to a release-tracking capability."""

    id: str
    tag: str | None = None
    committish: str
    created_by: str | None = None


class RemoteRelease(pydantic.BaseModel):
    """A release observed on the remote, keyed by tag.

    Returned by :meth:`DeploymentCapability.get_release` so the host can
    attribute a release to whoever cut it *on the remote* rather than to
    whichever Imbi process happened to record the node.  ``author`` is the
    remote's own handle (a GitHub login); ``author_subject`` is the
    identity-plugin subject (GitHub's numeric user id) the host resolves
    through its identity connections to reach an Imbi user.
    """

    tag: str
    name: str | None = None
    body_markdown: str | None = None
    author: str | None = None
    author_subject: str | None = None
    html_url: str | None = None
    published_at: datetime.datetime | None = None


class WorkflowFile(pydantic.BaseModel):
    """A CI workflow file discoverable in the project's remote repo.

    Returned by :meth:`DeploymentCapability.list_workflows` so the UI can
    populate a workflow dropdown when an operator wires up the
    per-environment dispatch edge.  ``id`` is the remote's stable
    identifier (e.g. the GitHub workflow id); ``path`` is the repo-
    relative file path; ``name`` is the human label from the workflow
    file's ``name:`` field.
    """

    id: str
    path: str
    name: str
    state: str = 'active'


class DeploymentRun(pydantic.BaseModel):
    """A workflow / pipeline run triggered by ``trigger_deployment``."""

    run_id: str
    run_url: str | None = None
    status: typing.Literal[
        'queued',
        'in_progress',
        'success',
        'failure',
        'cancelled',
        'unknown',
    ] = 'queued'
    started_at: datetime.datetime | None = None
    completed_at: datetime.datetime | None = None


class ArtifactRun(pydantic.BaseModel):
    """A build/release run started by ``create_deployment_artifact``.

    Deliberately *not* a :class:`DeploymentRun`: the two carry different
    identifier spaces on the same remote (a GitHub *workflow run* id here
    versus a GitHub *Deployment* id there), resolved through different
    endpoints.  Keeping them apart is what lets the host poll each with
    the right call instead of guessing from the id alone.

    ``run_id`` is ``None`` when the remote accepted the request but did
    not report which run it started -- GitHub's
    ``workflow_dispatch`` answers ``204 No Content`` on API versions
    before ``2026-03-10``.  That is a success, not an error: the artifact
    build *is* running.  Hosts that need to watch it must resolve the id
    separately (e.g. by listing recent runs filtered on the dispatch
    time) rather than treating the dispatch as failed.
    """

    run_id: str | None = None
    run_url: str | None = None
    status: typing.Literal[
        'queued',
        'in_progress',
        'success',
        'failure',
        'cancelled',
        'unknown',
    ] = 'queued'
    started_at: datetime.datetime | None = None
    completed_at: datetime.datetime | None = None


#: Status values used on persisted ``DeploymentEvent`` rows.  This is
#: the host's canonical vocabulary -- capabilities normalize their
#: remote's native states to one of these before returning a
#: :class:`RemoteDeployment`.
DeploymentEventStatus = typing.Literal[
    'pending', 'in_progress', 'success', 'failed', 'rolled_back'
]


class RemoteDeployment(pydantic.BaseModel):
    """A deployment observed on the remote for resync.

    Returned by :meth:`DeploymentCapability.list_recent_deployments` so
    the host can backfill ``Release`` and ``Deployment`` nodes when
    webhook delivery has lapsed or when bringing a project online for
    the first time.  ``environment`` is the remote's environment name as
    reported (callers map it to the project's local environment slug).
    ``sha`` is the commit the deployment was created against;
    ``ref`` is the human-facing label the deploy was triggered with
    (branch / tag / SHA prefix) and may be ``None`` for older deploys.
    ``external_run_id`` MUST be a stable identifier (e.g. the GitHub
    deployment id) so the host can dedupe re-runs of resync without
    appending duplicate events.
    """

    environment: str
    sha: str
    ref: str | None = None
    status: DeploymentEventStatus
    created_at: datetime.datetime
    external_run_id: str
    run_url: str | None = None
    deployment_url: str | None = None
    description: str | None = None
    #: The remote release's notes body (e.g. a GitHub release's
    #: "What's Changed" markdown) when the deployment targets a tagged
    #: release the capability can resolve one for.  Distinct from
    #: ``description`` (a short deploy note): the host persists this as the
    #: ``Release`` node's notes.  ``None`` when the remote has no release
    #: body for the deployed ref.
    release_notes: str | None = None
    #: Identifier (typically a username/login) of whoever originated the
    #: deployment on the remote. ``None`` when the remote doesn't expose
    #: the creator or the capability can't determine one.
    creator: str | None = None
    #: The remote provider's stable unique id for the creator (the
    #: identity *subject* — e.g. the numeric GitHub user id as a string),
    #: used to resolve the deployer to an Imbi user via identity
    #: attribution. ``None`` when the remote doesn't expose it.
    creator_subject: str | None = None
    #: The provider says this deployment has been retired -- GitHub's
    #: ``inactive`` status on top of whatever the deployment itself last
    #: reported.  ``status`` deliberately looks *past* that notice to the
    #: deployment's own outcome, so a superseded rollout still reads as
    #: the ``success`` it was; this flag is how a caller asking "what is
    #: serving *now*" tells the two apart.  ``False`` also means "the
    #: capability does not report retirement", so no caller may read it
    #: as positive evidence of currency.
    superseded: bool = False
    #: The provider's status history for this deployment could not be
    #: read (transport error, throttling, an unparseable body), so
    #: ``status`` is a fallback rather than an observation.  A caller
    #: deciding what an environment serves MUST treat a row carrying
    #: this as unresolved: reading the fallback as fact is how a
    #: throttled scan concludes "nothing is deployed" and clears a
    #: pointer that was right.
    status_unknown: bool = False


class EnvironmentDeploymentState(pydantic.BaseModel):
    """What the remote says is deployed to one environment *now*.

    Returned by :meth:`DeploymentCapability.get_environment_state` so the
    host can reconcile its "current release" pointer against the provider
    instead of inferring currency from the newest deployment attempt it
    happens to have observed.

    ``active_resolution`` is what makes the answer actionable, and its
    four outcomes are deliberately distinct:

    * ``found`` -- ``active`` is not ``None``: the provider reports this
      deployment as the one serving the environment.
    * ``none`` -- the provider's result set was exhausted and no
      deployment qualifies; ``active`` is ``None``.  The host may clear
      its pointer.
    * ``unknown`` -- the bounded scan stopped before exhausting the
      result set, so an older active deployment may exist unseen;
      ``active`` is ``None`` but the host MUST retain its pointer.
    * ``error`` -- the provider call failed.  Also "retain the pointer",
      but it needs a different operational response than ``unknown``:
      "we scanned the cap" and "the remote returned 503" are not the
      same problem.

    ``latest`` -- the newest attempt of any status -- may be populated
    for every outcome, ``error`` included when the failure happened after
    the listing was read.  It is never a substitute for ``active``: an
    in-flight or failed attempt is activity, not currency.
    """

    environment: str
    active: RemoteDeployment | None = None
    latest: RemoteDeployment | None = None
    active_resolution: typing.Literal['found', 'none', 'unknown', 'error']

    @pydantic.model_validator(mode='after')
    def _check_active_matches_resolution(self) -> EnvironmentDeploymentState:
        """Hold the ``active``/``active_resolution`` pair to the contract.

        The pairing is what makes the host's decision safe, so it is
        enforced here rather than left to each plugin's care: a ``found``
        with no ``active`` would have the host write a pointer it has no
        deployment for, and an ``active`` attached to ``none`` would
        offer a deployment on the one resolution that authorizes
        *clearing* the pointer.  Third-party capabilities get the check
        for free.
        """
        if self.active_resolution == 'found' and self.active is None:
            raise ValueError(
                f'active_resolution={self.active_resolution!r} requires '
                'an active deployment'
            )
        if self.active_resolution != 'found' and self.active is not None:
            raise ValueError(
                f'active_resolution={self.active_resolution!r} requires '
                'active to be None'
            )
        return self


# ---------------------------------------------------------------------------
# Lifecycle data models
# ---------------------------------------------------------------------------


class LifecycleResult(pydantic.BaseModel):
    """Outcome of a lifecycle capability invocation.

    Returned by :class:`LifecycleCapability` hooks so the host can record
    per-capability status alongside the entity state change and surface
    it to the operator without rolling back the Imbi-side write.
    """

    status: typing.Literal['ok', 'skipped', 'failed']
    message: str | None = None
    artifacts: dict[str, str] = {}


class RelocationTarget(pydantic.BaseModel):
    """Where a lifecycle capability would route a project's external link.

    Returned by :meth:`LifecycleCapability.resolve_relocation_target` so
    the host can answer "would changing this project's types move its
    repository?" without inlining plugin-specific resolution (e.g.
    GitHub org mapping, GitLab namespace) into the API layer.

    The host treats ``identifier`` as opaque -- it compares two
    :class:`RelocationTarget` instances by ``link_key`` + ``identifier``
    and surfaces ``display`` to the operator for confirmation.
    Capabilities typically use ``"<owner>/<repo>"`` or an equivalent
    stable handle for ``identifier`` and the same string for ``display``
    unless a nicer label is available.
    """

    #: Which ``PluginContext.project_links`` key this target governs.
    link_key: str
    #: Stable identifier the host compares for equality (e.g.
    #: ``"aweber-imbi/my-project"``).
    identifier: str
    #: Operator-facing label for confirmation dialogs.  Defaults to
    #: ``identifier`` when ``None``.
    display: str | None = None


# ---------------------------------------------------------------------------
# Webhook action data models
# ---------------------------------------------------------------------------


#: Action callable contract. Webhook action implementations are
#: ``async`` functions invoked by the host with a uniform keyword-only
#: signature: ``ctx`` (standard :class:`PluginContext`),
#: ``credentials`` (decrypted Integration credential blob, ``{}`` when
#: the plugin declares none), ``external_identifier`` (the value resolved
#: by the gateway from ``IMPLEMENTED_BY.identifier_selector`` --
#: pass-through as an empty string when not in play), ``action_config``
#: (a **pre-validated** instance of the action's
#: :attr:`ActionDescriptor.config_model`, never a raw JSON string), and
#: ``event`` (the event context).
#:
#: ``event`` mirrors the project-independent fields of the
#: :class:`~imbi.common.models.Event` row the host records for the
#: delivery, so an action reads the same data a ``WebhookRule`` filter
#: matches on:
#:
#: - ``type`` -- resolved event type (e.g. a GitHub ``X-GitHub-Event``)
#: - ``integration`` -- Integration slug
#: - ``attributed_to`` -- resolved Imbi user (``''`` when unattributed)
#: - ``metadata.headers`` -- request headers, keys lower-cased and
#:   sensitive values redacted
#: - ``payload`` -- the raw webhook body
#:
#: ``config_model`` JSON-Pointer selectors therefore resolve against the
#: event (the body lives under ``/payload``), and CEL expressions read
#: ``payload.<field>`` (plus ``type`` / ``metadata`` / etc.).
WebhookActionCallable = collections.abc.Callable[
    ...,
    collections.abc.Awaitable[None],
]


class ActionDescriptor(pydantic.BaseModel):
    """Describes a single action exposed by a webhook-actions capability.

    A :class:`WebhookActionsCapability` returns a list of these from
    :meth:`~WebhookActionsCapability.actions` so the host can:

    1. Look the action up by ``name`` after parsing ``WebhookRule.handler``
       as ``"<plugin_slug>#<action_name>"``.
    2. Resolve :attr:`callable` lazily via ``pydantic.ImportString`` and
       invoke it with the uniform :data:`WebhookActionCallable` signature.
    3. Resolve :attr:`config_model` to validate the rule's
       ``handler_config`` JSON blob *before* dispatching, and to surface
       :meth:`pydantic.BaseModel.model_json_schema` to the rule editor UI.

    ``label`` and ``description`` are operator-facing text. The UI pairs
    them with the JSON Schema derived from ``config_model`` to render
    the rule editor; no additional per-field metadata is needed on the
    descriptor itself because pydantic ``Field(...)`` annotations on
    the config model fields already flow through to the schema.
    """

    name: str = pydantic.Field(
        pattern=r'^[a-z][a-z0-9_]*$',
        min_length=1,
        description=(
            'Stable action key used in WebhookRule.handler after the '
            "'#' separator. Must be unique within a single plugin."
        ),
    )
    label: str = pydantic.Field(
        min_length=1,
        description='Short operator-facing title shown in the rule editor.',
    )
    description: str | None = pydantic.Field(
        default=None,
        description='Optional operator-facing help text.',
    )
    callable: pydantic.ImportString[WebhookActionCallable]
    config_model: pydantic.ImportString[type[pydantic.BaseModel]]
    #: Whether the action needs a project. A webhook with no integration
    #: matches no project, and the host skips such actions for it.
    project_scoped: bool = True


class ToolDescriptor(pydantic.BaseModel):
    """Describes a single agent-consumable tool. **PROVISIONAL.**

    Reserved for the ``tools`` capability kind so agents (imbi-assistant /
    imbi-mcp) can enumerate a plugin's tools without a future base-model
    change. The shape is intentionally minimal and **provisional** — it
    will be finalized with the agents work; do not build against it yet.
    """

    name: str = pydantic.Field(
        pattern=r'^[a-z][a-z0-9_]*$',
        min_length=1,
        description='Stable tool name; unique within a single plugin.',
    )
    description: str = pydantic.Field(min_length=1)
    #: JSON Schema for the tool's input arguments.
    input_schema: dict[str, typing.Any] = {}
    callable: pydantic.ImportString[collections.abc.Callable[..., typing.Any]]


# ---------------------------------------------------------------------------
# Capability handler contracts
# ---------------------------------------------------------------------------


class CapabilityHandler(abc.ABC):  # noqa: B024 - intentional marker base
    """Base for all capability implementations.

    Stateless; a new instance is created per request. Every method
    receives ``(ctx: PluginContext, credentials: dict[str, str], ...)``
    where ``credentials`` is the Integration's decrypted blob — always
    the same blob for every capability of the Integration.
    """


class ConfigurationCapability(CapabilityHandler):
    @abc.abstractmethod
    async def list_keys(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
    ) -> list[ConfigKey]: ...

    @abc.abstractmethod
    async def get_values(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        keys: list[str] | None = None,
    ) -> list[ConfigKeyWithValue]: ...

    @abc.abstractmethod
    async def set_value(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        key: str,
        value: ConfigValue,
    ) -> ConfigKey: ...

    @abc.abstractmethod
    async def delete_key(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        key: str,
    ) -> None: ...

    async def get_history(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        key: str,
        *,
        with_values: bool,
    ) -> list[ConfigVersion]:
        """The versions of ``key``, newest first.

        Returns an empty list for a key that does not exist. Capabilities
        that support history override this and set the
        ``supports_history`` hint.
        """
        raise NotImplementedError

    def describe_prefix(self, ctx: PluginContext) -> str | None:
        """The resolved key prefix the capability reads and writes under.

        Keys are returned with this prefix stripped, so the UI has no way
        to reconstruct it — capability options may reference variables
        (e.g. ``${project_type_slug}``) that only the plugin can expand.
        Returns ``None`` for capabilities that have no prefix.
        """
        return None


class LogsCapability(CapabilityHandler):
    @abc.abstractmethod
    async def search(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        query: LogQuery,
    ) -> LogResult: ...

    @abc.abstractmethod
    async def schema(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
    ) -> list[dict[str, typing.Any]]: ...

    async def histogram(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        query: LogQuery,
        bucket_count: int = 60,
    ) -> list[LogHistogramBucket]:
        """Return time-bucketed event counts for the histogram view.

        Capabilities that support histograms should override this method
        and set the ``supports_histogram`` hint.  The default returns an
        empty list, which causes the API to signal that histograms are
        unavailable for this source.
        """
        return []


class IdentityCapability(CapabilityHandler):
    """Authenticate a specific user to a remote via OIDC, OAuth 2.0, or
    an OIDC-shaped device-code flow (e.g. AWS IAM Identity Center)."""

    @abc.abstractmethod
    async def authorization_request(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        redirect_uri: str,
        scopes: list[str] | None = None,
    ) -> AuthorizationRequest: ...

    @abc.abstractmethod
    async def exchange_code(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        code: str,
        redirect_uri: str,
        code_verifier: str | None = None,
    ) -> tuple[IdentityProfile, IdentityCredentials]: ...

    @abc.abstractmethod
    async def refresh(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        refresh_token: str,
    ) -> IdentityCredentials: ...

    async def revoke(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        token: str,
    ) -> None:
        """Best-effort revocation. Default no-op for IdPs without revoke."""
        return None

    async def materialize(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        connection: IdentityCredentials,
        *,
        db: typing.Any | None = None,
        identity_options: dict[str, typing.Any] | None = None,
    ) -> IdentityCredentials:
        """Exchange the IdP token for a backend-specific credential.

        Default: return ``connection`` unchanged.  AWS IAM IC overrides
        this to call ``GetRoleCredentials`` and return STS keys in
        ``IdentityCredentials.extra``.

        ``db`` is the host's :class:`graph.Graph` (typed loosely to keep
        this base module independent of the graph package).
        ``identity_options`` is the identity capability's own resolved
        option values.
        """
        return connection


class RepositoryReader(typing.Protocol):
    """The repository reads that a host does without a project.

    A :class:`DeploymentCapability` handler is one. So is the reader
    that :meth:`DeploymentCapability.public_reader` returns, which
    ignores ``ctx`` and ``credentials``.
    """

    async def list_refs(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        /,
        kind: typing.Literal['default', 'branch', 'tag', 'all'] = 'all',
    ) -> list[Ref]: ...

    async def resolve_committish(
        self, ctx: PluginContext, credentials: dict[str, str], ref: str, /
    ) -> Ref | Commit: ...

    async def get_file(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        path: str,
        ref: str,
        /,
    ) -> str | None: ...

    async def get_file_bytes(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        path: str,
        ref: str,
        /,
    ) -> bytes | None: ...

    async def list_tree(
        self, ctx: PluginContext, credentials: dict[str, str], sha: str, /
    ) -> list[TreeEntry]: ...


class DeploymentCapability(CapabilityHandler):
    """Act on a repo: enumerate refs/commits, compare them, create
    tags/releases, and trigger CI workflow runs."""

    @classmethod
    def public_reader(cls, url: str) -> RepositoryReader | None:
        """Return a reader of the public repository at ``url``.

        The reader needs no Integration and no credentials. The host
        uses it when no Integration of the organization can read the
        repository. ``None``: the plugin cannot read ``url`` without
        credentials (the default).
        """
        del url
        return None

    @abc.abstractmethod
    async def list_refs(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        kind: typing.Literal['default', 'branch', 'tag', 'all'] = 'all',
        query: str | None = None,
    ) -> list[Ref]: ...

    @abc.abstractmethod
    async def list_commits(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        ref: str,
        limit: int = 25,
    ) -> list[Commit]: ...

    @abc.abstractmethod
    async def resolve_committish(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        committish: str,
    ) -> Commit: ...

    @abc.abstractmethod
    async def compare(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        base: str,
        head: str,
    ) -> CompareResult: ...

    @abc.abstractmethod
    async def trigger_deployment(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        ref_or_sha: str,
        inputs: dict[str, str] | None = None,
    ) -> DeploymentRun: ...

    async def create_deployment_artifact(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        ref: str,
        version: str,
        inputs: dict[str, str] | None = None,
    ) -> ArtifactRun:
        """Start the build that *produces* the deployable artifact.

        The step :meth:`trigger_deployment` currently assumes has already
        happened.  ``ref`` is the committish to build from and ``version``
        the release identity the build is expected to publish under -- the
        remote build is what cuts the tag and pushes any version-bump
        commits, so neither exists yet when this returns.

        Optional and deliberately separate from
        :meth:`trigger_deployment`: the two are distinct stages with host
        handling between them, not two halves of one call.  Returns as
        soon as the build is *accepted*; the host observes completion via
        :meth:`get_artifact_run_status` (or a webhook) and only then
        proceeds to deploy.

        Capabilities whose remote has no build concept raise
        :class:`NotImplementedError`.
        """
        del ctx, credentials, ref, version, inputs
        raise NotImplementedError

    async def get_artifact_run_status(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        run_id: str,
    ) -> ArtifactRun:
        """Report a build run's status.

        The :class:`ArtifactRun` counterpart to
        :meth:`get_deployment_status`; ``run_id`` is what
        :meth:`create_deployment_artifact` returned, resolved against the
        remote's *build* endpoint rather than its deployment one.

        Optional -- paired with :meth:`create_deployment_artifact`.
        """
        del ctx, credentials, run_id
        raise NotImplementedError

    @abc.abstractmethod
    async def get_deployment_status(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        run_id: str,
    ) -> DeploymentRun: ...

    async def get_check_status(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        committish: str,
    ) -> CheckStatus:
        """Aggregate CI check-runs status for a ref / SHA / tag.

        Optional — used by the release-train read path to surface a
        green/red dot per env's currently-deployed version.  Capabilities
        without a CI concept return ``'unknown'`` (the default).
        """
        del ctx, credentials, committish
        return 'unknown'

    async def create_tag(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        sha: str,
        tag: str,
        message: str,
    ) -> RefInfo:
        """Create an annotated tag on the remote.

        Optional — only required for the Promote flow.  Capabilities that
        cannot mint tags raise :class:`NotImplementedError`; the host
        surfaces the error to the caller.
        """
        raise NotImplementedError

    async def create_release(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        tag: str,
        name: str,
        body_markdown: str,
        prerelease: bool = False,
    ) -> ReleaseInfo:
        """Create a release on the remote (e.g. a GitHub Release).

        Optional — paired with :meth:`create_tag`.  Capabilities without a
        release concept raise :class:`NotImplementedError`.
        """
        raise NotImplementedError

    async def request_reviewers(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        number: int,
        reviewers: list[str],
    ) -> None:
        """Ask ``reviewers`` (logins on the remote) to review the pull
        request ``number`` of the project's repository.

        Optional. Capabilities without pull requests raise
        :class:`NotImplementedError`; a credential without the write
        permission raises
        :class:`~imbi.common.plugins.errors.PluginPermissionMissing`.
        """
        del ctx, credentials, number, reviewers
        raise NotImplementedError

    async def set_commit_status(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        sha: str,
        *,
        state: typing.Literal['pending', 'success'],
        context: str,
        description: str,
        target_url: str | None = None,
    ) -> None:
        """Set the status ``context`` of a commit on the remote, with a
        link to ``target_url``.

        Optional, with the same errors as :meth:`request_reviewers`.
        """
        del ctx, credentials, sha, state, context, description, target_url
        raise NotImplementedError

    async def requires_status(
        self, ctx: PluginContext, credentials: dict[str, str], context: str
    ) -> typing.Literal['required', 'any_source', 'not_required']:
        """Whether a merge to the default branch waits for the status
        ``context``. ``required``: only from the credentials of the plugin.
        ``any_source``: from each token that can write statuses. Optional.
        """
        del ctx, credentials, context
        raise NotImplementedError

    async def list_workflows(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
    ) -> list[WorkflowFile]:
        """List CI workflow files defined in the project's remote repo.

        Optional — used by the UI to populate a workflow dropdown when an
        operator configures assignment ``env_payloads``.  Capabilities
        without a workflow concept raise :class:`NotImplementedError`.
        """
        del ctx, credentials
        raise NotImplementedError

    async def list_recent_deployments(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        environments: list[str],
        limit: int = 1,
    ) -> list[RemoteDeployment]:
        """Return the most recent ``limit`` deployments per environment.

        Optional -- powers the deployment resync flow that backfills
        ``Release`` and ``Deployment`` nodes when webhook delivery
        has lapsed.  Capabilities that advertise the
        ``supports_deployment_sync`` hint MUST implement this; others
        raise :class:`NotImplementedError` (the host treats that as
        "skip resync").

        ``environments`` is the remote-facing list of environment names
        the host wants populated, in the project's preferred order.
        Capabilities should ignore environments their remote does not know
        about (rather than raising) so a partial resync still succeeds.
        Returned events MUST carry a stable ``external_run_id`` so the
        host can dedupe.  When a deployment targets a tagged release,
        populate ``release_notes`` with the release's notes body (distinct
        from the short ``description`` deploy note) so the host can persist
        it as the ``Release`` node's notes.
        """
        del ctx, credentials, environments, limit
        raise NotImplementedError

    async def get_environment_state(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        environments: list[str],
    ) -> list[EnvironmentDeploymentState]:
        """Report which deployment is *active* per environment.

        The currency counterpart to :meth:`list_recent_deployments`: that
        method answers "what happened recently", this one answers "what is
        serving the environment now", which an attempt list cannot -- the
        newest attempt may have failed, still be in flight, or have been
        superseded, leaving an older deployment as the live one.

        Optional even for capabilities that advertise
        ``supports_deployment_sync``: hosts probe by calling it and
        treating :class:`NotImplementedError` as "this provider cannot
        report currency", falling back to the attempt list alone.  Returns
        one :class:`EnvironmentDeploymentState` per requested environment,
        never dropping one, because the host has to distinguish "not
        answered" from "nothing deployed".

        An environment the remote does not recognise resolves ``unknown``,
        NOT ``none``.  The host passes its own environment slugs through
        unmapped, so a slug the provider has never heard of is
        indistinguishable from one with no deployments -- and ``none``
        tells the host that nothing serves the environment.  Only
        positive evidence earns it: deployments read, none of them
        serving.

        Implementations walk the provider newest-first under a bounded
        cap.  Reaching the cap without an answer is ``unknown``; a read
        that *failed* -- the listing errored, or a row's status would not
        load -- is ``error``.  Both retain the host's pointer, so the
        distinction is not about safety but about diagnosis: reporting a
        provider outage as ``unknown`` files it as a scan-limit result
        and hides it from the operator, and only ``error`` reaches
        ``summary.errors``.  Neither may be reported as ``none``.  See
        :class:`EnvironmentDeploymentState` for the invariants each
        resolution carries.
        """
        del ctx, credentials, environments
        raise NotImplementedError

    async def find_deployments(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        ref_or_sha: str,
        since: datetime.datetime,
    ) -> list[DeploymentRun]:
        """Return the deployments of ``ref_or_sha`` to ``ctx.environment``
        that the remote made at or after ``since``.

        Optional -- the host uses it to find the deployment of a workflow
        call with an unknown outcome (ADR 0021). Each ``run_id`` is the id
        that :meth:`get_deployment_status` takes. Another deploy of the
        same ref and environment in the same time also matches, so the
        host stores a result only after an operator confirms it.
        """
        del ctx, credentials, ref_or_sha, since
        raise NotImplementedError

    async def get_release_notes(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        tag: str,
    ) -> str | None:
        """Return the remote release's notes body for ``tag``.

        Optional -- lets the host enrich a ``Release`` node's notes with
        the remote release body (e.g. a GitHub release's "What's Changed"
        markdown) on paths that only know the tag, such as a webhook that
        created the release from a deployment event (which carries no
        body) or a resync whose deployment ``ref`` was a raw SHA.  This is
        the tag-keyed counterpart to the ``release_notes`` field
        :meth:`list_recent_deployments` populates from a deployment's ref.

        Best-effort: capabilities without a release concept, or that
        cannot resolve one for ``tag``, return ``None`` (the default) so
        the host never fails a write on a missing or unreadable release.
        """
        del ctx, credentials, tag
        return None

    async def get_release(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        tag: str,
    ) -> RemoteRelease | None:
        """Return the remote release for ``tag``, metadata included.

        The richer counterpart to :meth:`get_release_notes`: same lookup,
        but it also carries who cut the release on the remote, its title,
        and its URL, so the host can attribute a release it only observed
        to a person instead of to the process that recorded it.

        Optional. Capabilities without a release concept, or that cannot
        resolve one for ``tag``, return ``None`` (the default); hosts fall
        back to :meth:`get_release_notes` for the body alone.
        """
        del ctx, credentials, tag
        return None

    async def get_commit_note(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        namespace: str,
        committish: str,
    ) -> str | None:
        """Return the git note on ``committish`` in ``namespace``.

        ``namespace`` names the notes ref without its ``refs/notes/``
        prefix (e.g. ``imbi-drift`` for ``refs/notes/imbi-drift``).
        ``committish`` may be short; the notes tree is keyed by the full
        SHA, so implementations resolve it first.  Returns the note's
        raw body, or ``None`` when the ref does not exist or carries no
        note for the commit -- both mean "no note", which is a real
        answer, not a failure.

        Optional -- capabilities without a git-notes concept raise
        :class:`NotImplementedError` so hosts can tell "no note" apart
        from "cannot answer".
        """
        del ctx, credentials, namespace, committish
        raise NotImplementedError

    async def get_file(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        path: str,
        ref: str,
    ) -> str | None:
        """Return the text of the file ``path`` at ``ref``.

        Returns ``None`` when the file does not exist at ``ref``.

        Optional -- capabilities that cannot read files raise
        :class:`NotImplementedError`.
        """
        del ctx, credentials, path, ref
        raise NotImplementedError

    async def get_file_bytes(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        path: str,
        ref: str,
    ) -> bytes | None:
        """Return the bytes of the file ``path`` at ``ref``, or ``None``
        when the file does not exist at ``ref``.

        Default: the text of :meth:`get_file`, encoded as UTF-8. A
        capability that can read bytes overrides it, so that a binary
        file stays correct.
        """
        text = await self.get_file(ctx, credentials, path, ref)
        return None if text is None else text.encode()

    async def list_tree(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        sha: str,
    ) -> list[TreeEntry]:
        """Return every blob and tree of the commit ``sha``, recursively.

        Raises:
            imbi.common.plugins.errors.TreeTruncatedError: The listing
                is not complete (the host truncated it).

        Optional -- capabilities that cannot list a tree raise
        :class:`NotImplementedError`.
        """
        del ctx, credentials, sha
        raise NotImplementedError

    async def list_commit_notes(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        namespace: str,
        skip_shas: collections.abc.Collection[str] = (),
    ) -> NotesListing:
        """Return every note in ``namespace``, keyed by annotated SHA.

        The whole-ref counterpart to :meth:`diff_commit_notes`, for a
        host backfilling notes it never saw a push for.  Keys are full
        SHAs with fan-out subtrees flattened, exactly as
        :meth:`diff_commit_notes` returns them; a missing ref is an empty
        listing, not an error, because "no notes" is a real answer.

        ``skip_shas`` names annotated commits the host already holds an
        answer for.  Enumerating the ref is a call or two; reading the
        bodies is one *per note*, so a host repairing a gap would pay for
        the whole history to learn about the handful of notes it is
        missing.  Implementations must still enumerate the ref -- the
        skip applies to reading bodies, and skipped notes are absent from
        the map rather than present with a ``None`` body, which means
        "removed".

        ``complete`` says whether every note the ref holds is either in
        the map or was skipped on request.  It has to be reported rather
        than inferred: a host cannot tell a ref with three notes from a
        ref with four whose fourth could not be read, and treating the
        second as the whole truth would record a partial backfill as a
        finished one.

        Optional -- same contract as :meth:`get_commit_note`.
        """
        del ctx, credentials, namespace, skip_shas
        raise NotImplementedError

    async def diff_commit_notes(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        namespace: str,
        before: str,
        after: str,
    ) -> dict[str, str | None]:
        """Diff a notes ref between two of its own commits.

        ``before`` and ``after`` are commits *of the notes ref* (what a
        push event to ``refs/notes/<namespace>`` reports), not annotated
        commits.  Returns a map of annotated commit SHA (full, fan-out
        subtrees flattened) to the note's new body -- ``None`` for a
        note the push removed.  An all-zero ``before`` means the ref was
        just created; implementations return every note in ``after``.

        Optional -- same contract as :meth:`get_commit_note`.
        """
        del ctx, credentials, namespace, before, after
        raise NotImplementedError


class NotesListing(typing.NamedTuple):
    """Every git note on one ref, and whether that is all of them.

    ``notes`` maps annotated full SHA to note body.  ``complete`` is
    ``False`` when the ref holds notes this listing could not read, so a
    caller persisting the result knows not to call the job done.
    """

    notes: dict[str, str | None]
    complete: bool


class LifecycleCapability(CapabilityHandler):
    """React to project state changes -- create, update, archive,
    unarchive, delete, relocate -- by mirroring the change to a backing
    remote (e.g. creating, renaming, transferring, or deleting a GitHub
    repository).  The host invokes the hooks *after* the authoritative
    Imbi state change has succeeded so a third-party failure does not
    roll back the operator's intent; failures are captured on
    :class:`LifecycleResult` and surfaced without aborting the write.

    Only :meth:`on_project_archived` is required.  The remaining hooks
    default to raising :class:`NotImplementedError`, which the host
    dispatcher maps to ``LifecycleResult(status='skipped')``.
    Capabilities advertise the events they actually handle via the
    ``lifecycle_events`` hint so the UI can gate the matching affordances.
    """

    @abc.abstractmethod
    async def on_project_archived(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
    ) -> LifecycleResult: ...

    async def check_archive_access(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
    ) -> str | None:
        """Return why the remote would refuse to archive or restore.

        Optional.  The host calls it *before* the Imbi write of an
        archive or unarchive, with the credentials the matching hook
        gets.  A returned message refuses the request with ``403`` and
        leaves Imbi unchanged; ``None`` (the default) allows it.
        """
        del ctx, credentials
        return None

    async def on_project_unarchived(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
    ) -> LifecycleResult:
        """React to a project being unarchived. Optional."""
        del ctx, credentials
        raise NotImplementedError

    async def on_project_created(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
    ) -> LifecycleResult:
        """React to a project being created in Imbi. Optional -- typical
        capabilities provision the backing remote and set
        ``ctx.link_writeback``."""
        del ctx, credentials
        raise NotImplementedError

    async def on_project_updated(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
    ) -> LifecycleResult:
        """React to a sync-relevant project field changing. Optional --
        ``ctx.previous_project_slug`` carries the prior slug for locating
        the remote when the stored link is stale."""
        del ctx, credentials
        raise NotImplementedError

    async def on_project_deleted(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
    ) -> LifecycleResult:
        """React to a project being deleted in Imbi. Optional -- invoked
        *after* the project node has been removed, with a context bundle
        captured *before* ``DETACH DELETE``.  ``404`` should be treated
        as ``LifecycleResult(status='skipped')``."""
        del ctx, credentials
        raise NotImplementedError

    async def on_project_relocated(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
    ) -> LifecycleResult:
        """React to a project being routed to a different remote target.
        Optional -- ``ctx.project_type_slugs`` is the post-change set;
        ``ctx.previous_project_type_slugs`` is the pre-change set."""
        del ctx, credentials
        raise NotImplementedError

    async def on_project_dependencies_changed(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
    ) -> LifecycleResult:
        """React to a ``DEPENDS_ON`` edge being added to or removed from
        the project.  Optional -- ``ctx.dependencies`` carries the
        post-change neighbour set in both directions."""
        del ctx, credentials
        raise NotImplementedError

    async def resolve_relocation_target(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
    ) -> RelocationTarget | None:
        """Resolve the remote target this capability would route ``ctx``
        to.  Optional -- returning ``None`` (the default) signals no
        relocate concept.  Implementations resolve deterministically from
        ``ctx`` and MUST NOT call out to the remote."""
        del ctx, credentials
        return None


class WebhookActionsCapability(CapabilityHandler):
    """Declares a static catalog of gateway-dispatched actions.

    The host (``imbi-gateway``) parses ``WebhookRule.handler`` as
    ``"<plugin_slug>#<action_name>"``, looks the plugin up in the
    registry, picks the matching :class:`ActionDescriptor`, validates the
    rule's ``handler_config`` against
    :attr:`ActionDescriptor.config_model`, and calls
    :attr:`ActionDescriptor.callable` with the uniform signature captured
    in :data:`WebhookActionCallable`. The capability itself carries no
    runtime dispatch logic — the callable lives wherever the descriptor
    points.
    """

    @classmethod
    @abc.abstractmethod
    def actions(cls) -> list[ActionDescriptor]:
        """Return the static catalog of actions this capability exposes.

        Implementations should return a fresh list each call so callers
        can mutate the result safely. The host validates each descriptor's
        ``callable`` and ``config_model`` ImportStrings at registry load,
        so misconfigured paths fail loud there rather than at request time.
        """

    @classmethod
    def signature(cls) -> WebhookSignature | None:
        """Return how the remote signs its deliveries.

        ``None`` (the default): the remote does not sign deliveries.
        Then the gateway verifies nothing, and a delivery to a project
        edge that has a signing secret is dropped (fail closed).
        """
        return None

    @classmethod
    def delivery_id(
        cls, headers: collections.abc.Mapping[str, str], body: bytes
    ) -> str | None:
        """Return the id of a delivery from its request.

        ``headers`` holds the request headers; look a header up by its
        lower-case name. ``body`` is the raw request body. A retry of
        a delivery must give the same id, and a new delivery a new id.
        The gateway puts the id at ``metadata.delivery_id``, and the
        actions that must not run twice for one delivery read it from
        there. The id must match ``[A-Za-z0-9._:-]{1,128}``.

        ``None`` (the default): the remote sends no id. Then those
        actions skip the delivery, unless the rule names another
        delivery id with its ``delivery_id_selector``.
        """
        return None


class WebhookSignature(pydantic.BaseModel):
    """How a remote signs a webhook delivery.

    With the default ``hmac-hex`` scheme, the signature header holds one
    or more comma-separated ``<prefix><token>`` tokens. Each is the HMAC
    of the raw request body, keyed by the signing secret, with the hash
    ``algorithm`` and the token ``encoding`` of the fields of those names
    (by default SHA-256 and hex).

    With the ``standard-webhooks`` scheme, the remote follows the
    `Standard Webhooks <https://www.standardwebhooks.com/>`_
    specification: the header holds space-separated ``<prefix><base64>``
    tokens, each the HMAC-SHA256 of ``<webhook-id>.<webhook-timestamp>.``
    followed by the raw body, where the id and timestamp come from the
    ``webhook-id`` and ``webhook-timestamp`` request headers. The secret
    is the base64 key, with or without its ``whsec_`` prefix, and the
    gateway drops a delivery whose timestamp is too far from now.

    The gateway accepts the delivery when one token matches.
    """

    model_config = pydantic.ConfigDict(frozen=True)

    #: The request header, lower case (``x-hub-signature-256``, or
    #: ``webhook-signature`` for Standard Webhooks).
    header: str = pydantic.Field(pattern=r'^[a-z0-9-]+$')
    #: The prefix of each token (``sha256=``, ``v1=``, or ``v1,`` for
    #: Standard Webhooks).
    prefix: str
    #: How the token is computed: ``hmac-hex`` (the default) or
    #: ``standard-webhooks``.
    scheme: typing.Literal['hmac-hex', 'standard-webhooks'] = 'hmac-hex'
    #: The hash of the ``hmac-hex`` scheme.
    algorithm: typing.Literal['sha1', 'sha256', 'sha512'] = 'sha256'
    #: The token encoding of the ``hmac-hex`` scheme.
    encoding: typing.Literal['hex', 'base64'] = 'hex'
    #: Where the signing secret is. ``webhook``: the ``Webhook.secret``,
    #: one for the webhook. ``edge``: the ``webhook_secret_enc`` of each
    #: project's ``EXISTS_IN`` edge, which the plugin writes with a
    #: :class:`ServiceWriteback`.
    secret: typing.Literal['webhook', 'edge']


# ---------------------------------------------------------------------------
# Analysis data models
# ---------------------------------------------------------------------------


#: Possible statuses for a single ``AnalysisResultItem``. ``fail`` is
#: the worst, ``warn`` is intermediate, ``pass`` is healthy — the
#: Doctor panel groups results in that order and the report's
#: ``overall_status`` is the worst observed across all items.
AnalysisResultStatus = typing.Literal['pass', 'warn', 'fail']


class RemediationOffer(pydantic.BaseModel):
    """An offer to fix the finding it is attached to.

    A finding is *fixable* iff it carries a ``RemediationOffer``.  The
    Doctor panel renders a button labelled ``label``; clicking it asks
    the host to call the emitting capability's
    :meth:`AnalysisCapability.remediate` with this offer's ``id``.  The
    ``id`` is opaque and plugin-defined (it only has to be unique within
    the capability's own findings) — it round-trips back unchanged so the
    capability knows which fix to perform.
    """

    id: str
    label: str
    #: Optional confirmation prompt shown before the fix runs.
    confirm: str | None = None
    #: When ``True`` the UI requires explicit confirmation — set it for
    #: fixes that create/remove an edge or delete a value rather than
    #: simply reconciling Imbi state to an external source of truth.
    destructive: bool = False
    #: When ``True`` the ``sync-fixes`` maintenance sweep may apply this
    #: fix unattended across every project.  Set it only for idempotent
    #: fixes that bring a remote back in line with Imbi (e.g. repoint a
    #: routing target), or an existing edge back in line with the
    #: integration options -- never for a fix that creates or deletes a
    #: remote resource.
    sweepable: bool = False


class RemediationResult(pydantic.BaseModel):
    """Outcome of an :meth:`AnalysisCapability.remediate` call.

    ``status`` is ``fixed`` when the capability changed state, ``noop``
    when the finding was already resolved (so a double-click or a bulk
    "fix all" pass is safe), and ``failed`` when the fix could not be
    applied.  ``message`` is human-facing and rendered as Markdown.
    """

    status: typing.Literal['fixed', 'noop', 'failed']
    message: str


class AnalysisResultItem(pydantic.BaseModel):
    """A single finding emitted by an :class:`AnalysisCapability`.

    Stable per-capability ``slug`` lets scoring policies and the UI refer
    to a result across runs. ``description`` is rendered as Markdown by
    the Project Doctor panel.  When ``remediation`` is set the finding
    is fixable — see :class:`RemediationOffer`.
    """

    slug: str
    title: str
    description: str
    status: AnalysisResultStatus
    remediation: RemediationOffer | None = None


class AnalysisCapability(CapabilityHandler):
    """Inspect a project (via its links, Integration connections, and the
    Integration credentials) and return pass/warn/fail findings that
    surface in the Project Doctor panel and feed the ``analysis_result``
    scoring-policy category.

    A capability that attaches a :class:`RemediationOffer` to any finding
    must also override :meth:`remediate` to apply that fix.  Like every
    other capability method, ``remediate`` has no database handle: it
    effects graph changes by setting ``ctx.service_writeback`` /
    ``ctx.link_writeback``, which the host captures and persists.
    """

    @abc.abstractmethod
    async def analyze(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
    ) -> list[AnalysisResultItem]: ...

    async def remediate(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        remediation_id: str,
    ) -> RemediationResult:
        """Apply the fix identified by ``remediation_id``.

        ``remediation_id`` is the ``id`` of a :class:`RemediationOffer`
        this capability previously emitted on a finding.  Implementations
        should re-verify the discrepancy against fresh state and return a
        ``noop`` :class:`RemediationResult` when it is already resolved,
        so the call is idempotent.

        Report the outcome by **returning** a :class:`RemediationResult`:
        ``fixed`` when state changed, ``noop`` when already resolved, and
        ``failed`` (with a user-facing ``message``) when the fix could not
        be applied.  Implementations should catch their own errors and
        translate them rather than letting exceptions escape.

        The default raises :class:`PluginRemediationNotSupported`; only
        capabilities that emit remediation offers need override it.
        """
        raise PluginRemediationNotSupported(
            type(self).__name__, remediation_id
        )


class IncidentsCapability(CapabilityHandler):
    """Live-query a remote incident-management system (e.g. PagerDuty) for
    the incidents tied to a project's Integration and return them for the
    project-detail Incidents tab.  There is no local incident store; the
    source of record stays authoritative and the tab is read-only.
    """

    @abc.abstractmethod
    async def list_incidents(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        *,
        start_time: datetime.datetime,
        end_time: datetime.datetime,
        statuses: list[str] | None = None,
        cursor: str | None = None,
        limit: int = 100,
    ) -> IncidentResult: ...


ErrorResultCallback = collections.abc.Callable[
    [str, ErrorList | Exception], collections.abc.Awaitable[None]
]


class ErrorsCapability(CapabilityHandler):
    """Live-query an error tracking system (Sentry, PostHog) for the
    errors of a project. There is no local store and no write.

    A method raises ``PluginProjectNotMapped`` when the project has no
    mapping to the provider, ``PluginResourceNotFound`` when the error
    or event does not exist, ``PluginAuthenticationFailed`` when the
    credentials are rejected and ``PluginRateLimited`` on a rate limit.
    """

    @abc.abstractmethod
    async def list_errors(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        query: ErrorQuery,
    ) -> ErrorList: ...

    async def list_errors_bulk(
        self,
        contexts: list[PluginContext],
        credentials: dict[str, str],
        query: ErrorQuery,
        *,
        concurrency: int = 4,
        call_timeout: float | None = None,
        on_result: ErrorResultCallback | None = None,
    ) -> dict[str, ErrorList | Exception]:
        """List the errors of many projects, keyed by project id.

        A project that fails or takes more than ``call_timeout``
        seconds gets its exception as the value, so that the others
        still return. ``on_result`` gets each result as it arrives, so
        that the host keeps it when a later one is too slow. Override
        this when the provider can answer for many projects in one call.
        """
        limit = asyncio.Semaphore(concurrency)

        async def one(ctx: PluginContext) -> ErrorList | Exception:
            async with limit:
                result: ErrorList | Exception
                try:
                    result = await asyncio.wait_for(
                        self.list_errors(ctx, credentials, query),
                        call_timeout,
                    )
                except Exception as exc:  # noqa: BLE001
                    result = exc
            if on_result:
                await on_result(ctx.project_id, result)
            return result

        results = await asyncio.gather(*(one(ctx) for ctx in contexts))
        return {
            ctx.project_id: result
            for ctx, result in zip(contexts, results, strict=True)
        }

    @abc.abstractmethod
    async def get_error(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        error_id: str,
        range: ErrorRange = '7d',
    ) -> ErrorDetail: ...

    @abc.abstractmethod
    async def get_event(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        error_id: str,
        selector: str = 'recommended',
    ) -> ErrorEvent:
        """``selector``: ``recommended``, ``latest``, ``oldest`` or an
        event id."""

    async def list_provider_projects(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
    ) -> list[ProviderProject]:
        """Projects that an Imbi project can be linked to. Empty when
        the provider does not link projects one to one."""
        return []


class CommitSyncCapability(CapabilityHandler):
    """Ingest a project's commit (and tag) history into ClickHouse.

    Addressed directly by the host (manual sync endpoints, availability
    checks) and independently permissioned (``project:commits:write``).
    The gateway-side webhook delivery for incremental sync still flows
    through the plugin's ``webhook-actions`` catalog; this kind exists so
    the host can resolve/enable/assign commit-sync on its own.
    """

    @abc.abstractmethod
    async def sync_all_history(
        self,
        *,
        ctx: PluginContext,
        credentials: dict[str, str],
    ) -> tuple[int, int]:
        """Record the project's full commit and tag history.

        Host-invoked (no webhook payload). Returns
        ``(commits_recorded, tags_recorded)``. Re-running is safe: the
        ClickHouse ``commits`` / ``tags`` tables are ``ReplacingMergeTree``
        and dedupe against rows the webhook already recorded.
        """

    async def sync_tag(
        self,
        *,
        ctx: PluginContext,
        credentials: dict[str, str],
        tag: str,
    ) -> int:
        """Record the single tag named *tag*. Returns rows written (0/1).

        The bounded counterpart to :meth:`sync_all_history`, for the case
        where the host already knows which tag appeared -- it supplied the
        version to the build that created it.  Cost is constant in the
        repo's age, where a full resync grows with it, so this is what a
        per-release sync should call.

        Returns ``0`` rather than raising when the tag does not exist on
        the remote: a build that failed before tagging is an expected
        outcome, not an error.  Re-running is safe (``ReplacingMergeTree``).
        """
        del ctx, credentials, tag
        raise NotImplementedError

    async def sync_new_commits(
        self,
        *,
        ctx: PluginContext,
        credentials: dict[str, str],
        since: datetime.datetime | None = None,
    ) -> int:
        """Record commits not yet stored. Returns rows written.

        The bounded counterpart to :meth:`sync_all_history` for commits --
        for picking up, say, the version-bump commits a release build
        pushed.  Implementations should bound the walk by what they
        already hold (the newest stored commit) and fall back to *since*
        only when they hold nothing, so cost tracks new commits rather
        than total history.

        Re-running is safe (``ReplacingMergeTree``).

        Reserved: no host code calls this method yet.
        """
        del ctx, credentials, since
        raise NotImplementedError

    async def check_available(
        self,
        *,
        ctx: PluginContext,
        credentials: dict[str, str],
    ) -> bool:
        """Whether an on-demand sync can run for ``ctx`` right now.

        Default ``True``; override to report ``False`` when the remote /
        repository can't be resolved so the host can hide the affordance.
        """
        del ctx, credentials
        return True


class PullRequestSyncCapability(CapabilityHandler):
    """Ingest a project's pull-request history into ClickHouse.

    Addressed directly by the host (manual sync endpoints, availability
    checks) and independently permissioned
    (``project:pull-requests:write``). The gateway-side webhook delivery
    still flows through the plugin's ``webhook-actions`` catalog.
    """

    @abc.abstractmethod
    async def sync_all_history(
        self,
        *,
        ctx: PluginContext,
        credentials: dict[str, str],
    ) -> int:
        """Record the project's full pull-request history.

        Host-invoked (no webhook payload). Returns the number of PRs
        recorded. Re-running is safe: the ClickHouse ``pull_requests``
        table is ``ReplacingMergeTree``.
        """

    async def check_available(
        self,
        *,
        ctx: PluginContext,
        credentials: dict[str, str],
    ) -> bool:
        """Whether an on-demand sync can run for ``ctx`` right now.

        Default ``True``; override to report ``False`` when the remote /
        repository can't be resolved.
        """
        del ctx, credentials
        return True


class ReleaseTrackingCapability(CapabilityHandler):
    """Record each new Imbi release in a remote system (e.g. Sentry).

    The host calls :meth:`on_release_created` once, after it creates a
    ``Release`` node, for every Integration bound to the project for this
    kind. The call is best-effort: a failure is recorded as an event and
    never undoes the release.
    """

    @abc.abstractmethod
    async def on_release_created(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        release: TrackedRelease,
    ) -> LifecycleResult: ...


class ToolsCapability(CapabilityHandler):
    """Reserved. Returns tool descriptors for imbi-assistant / imbi-mcp.

    The contract will be finalized with the agents work; declaring it now
    reserves the kind and surface. **PROVISIONAL** — do not build against
    :class:`ToolDescriptor` yet.
    """

    @classmethod
    @abc.abstractmethod
    def tools(cls) -> list[ToolDescriptor]:
        """Return the static catalog of tools this capability exposes."""


class StepCall(pydantic.BaseModel):
    """The workflow context of one call of a plugin step."""

    run_id: str
    workflow_slug: str
    node_id: str
    attempt: int
    #: Unique for each call: ``<run_id>:<node_id>:<attempt>:<poll>``.
    idempotency_key: str
    #: The ``state`` of the :class:`StepResult` of the last poll, else
    #: empty.
    state: dict[str, typing.Any] = {}


class StepResult(pydantic.BaseModel):
    """What one call of a plugin step returns."""

    #: Validated against :attr:`WorkflowStepDescriptor.output_model`.
    #: Ignored when :attr:`poll` is true.
    output: dict[str, typing.Any] | None = None
    #: A name in :attr:`WorkflowStepDescriptor.ports`.
    port: str = ''
    #: Call the step again after
    #: :attr:`WorkflowStepDescriptor.poll_seconds`. The step timeout
    #: limits the polls in total.
    poll: bool = False
    #: Given back in :attr:`StepCall.state` on the next poll.
    state: dict[str, typing.Any] = {}


class Choice(pydantic.BaseModel):
    """One value that a workflow step form field can take."""

    value: str
    label: str
    description: str | None = None


#: ``async def run(ctx, credentials, params, call) -> StepResult``.
#: ``params`` is an instance of the descriptor's ``params_model``.
WorkflowStepCallable = collections.abc.Callable[
    ..., collections.abc.Awaitable[StepResult]
]

#: ``async def choices(ctx, credentials, field, params) -> list[Choice]``.
#: ``params`` holds the values typed so far and is untrusted: take hosts
#: and URLs from the Integration options only, never from ``params``.
WorkflowChoicesCallable = collections.abc.Callable[
    ..., collections.abc.Awaitable[list[Choice]]
]

#: The ``json_schema_extra`` key that marks a params field whose choices
#: the descriptor's ``choices`` callable gives.
CHOICES_KEY = 'x-imbi-choices'


class WorkflowStepDescriptor(pydantic.BaseModel):
    """One workflow step type of a ``workflow-steps`` capability.

    The workflow type is ``<plugin_slug>.<name>``. The step gets an
    ``integration`` param and a ``project_id`` param (required when
    :attr:`project_scoped`, else optional) from the host, so
    :attr:`params_model` must not declare ``integration`` or
    ``project_id``. When the call has a project, the context carries
    its slugs and its ``EXISTS_IN`` edges. imbi-api calls
    :attr:`callable` with the credentials of the Integration that the
    node selects.
    """

    name: str = pydantic.Field(pattern=r'^[a-z][a-z0-9_]*$')
    category: typing.Literal['action', 'logic']
    label: str = pydantic.Field(min_length=1)
    description: str = pydantic.Field(min_length=1)
    params_model: pydantic.ImportString[type[pydantic.BaseModel]]
    output_model: pydantic.ImportString[type[pydantic.BaseModel]]
    sample_output: dict[str, typing.Any]
    #: The output ports. A gate names one port per result, for example
    #: ``('Pass', 'Fail')``. A port named ``Failed`` also takes the
    #: errors of the step.
    ports: tuple[str, ...] = ('',)
    side_effect: bool = False
    idempotent: bool = True
    #: The time limit of the step, all polls included.
    timeout_seconds: int = pydantic.Field(default=300, ge=1)
    retries: int = pydantic.Field(default=0, ge=0, le=10)
    #: Set when the step can return ``StepResult(poll=True)``.
    poll_seconds: int | None = pydantic.Field(default=None, ge=30)
    project_scoped: bool = False
    #: The permissions the person who activates the workflow must have,
    #: in addition to ``integration:read``.
    permissions: frozenset[str] = frozenset()
    callable: pydantic.ImportString[WorkflowStepCallable]
    choices: pydantic.ImportString[WorkflowChoicesCallable] | None = None

    @property
    def choice_fields(self) -> list[str]:
        """The params fields whose choices :attr:`choices` gives.

        Each field has its name in the JSON schema (its alias, if it has
        one): the workflow builder and :attr:`choices` use that name.
        """
        return [
            field.alias or name
            for name, field in self.params_model.model_fields.items()
            if isinstance(field.json_schema_extra, dict)
            and field.json_schema_extra.get(CHOICES_KEY)
        ]

    @pydantic.model_validator(mode='after')
    def _validate(self) -> typing.Self:
        if not self.ports or len(set(self.ports)) != len(self.ports):
            raise ValueError('ports must be non-empty and unique')
        # The workflows engine takes both out of the params of every
        # plugin step, project-scoped or not.
        names = {
            key
            for name, field in self.params_model.model_fields.items()
            for key in (name, field.alias)
            if key
        }
        taken = sorted({'integration', 'project_id'} & names)
        if taken:
            raise ValueError(f'params_model must not declare {taken}')
        if self.side_effect and not self.permissions:
            # The run uses the imbi-workflows service account: without a
            # permission, anyone who can read the Integration could make
            # it act.
            raise ValueError('a side_effect step must declare permissions')
        if self.choice_fields and self.choices is None:
            raise ValueError(
                f'fields {self.choice_fields} need a choices callable'
            )
        return self


class WorkflowStepsCapability(CapabilityHandler):
    """Declares a static catalog of workflow step types.

    imbi-api runs each step and loads the choices of its form fields;
    the workflows engine and the builder read the catalog only.
    """

    @classmethod
    @abc.abstractmethod
    def steps(cls) -> list[WorkflowStepDescriptor]:
        """Return the step types of this capability."""


#: One contract ABC per :data:`CapabilityKind`. The registry validates a
#: capability's ``handler`` against the entry for its kind.
CAPABILITY_CONTRACTS: dict[str, type[CapabilityHandler]] = {
    'configuration': ConfigurationCapability,
    'logs': LogsCapability,
    'identity': IdentityCapability,
    'deployment': DeploymentCapability,
    'lifecycle': LifecycleCapability,
    'webhook-actions': WebhookActionsCapability,
    'analysis': AnalysisCapability,
    'incidents': IncidentsCapability,
    'errors': ErrorsCapability,
    'commit-sync': CommitSyncCapability,
    'pr-sync': PullRequestSyncCapability,
    'release-tracking': ReleaseTrackingCapability,
    'tools': ToolsCapability,
    'workflow-steps': WorkflowStepsCapability,
}


class Plugin(abc.ABC):
    """One per package. The :attr:`manifest` — including each capability's
    handler binding — is the complete declaration; the class itself holds
    no behavior and no separate capability map.
    """

    manifest: typing.ClassVar[PluginManifest]
