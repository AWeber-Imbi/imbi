# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportAttributeAccessIssue=false
# pyright: reportOptionalMemberAccess=false
#
# The cyclonedx-python-lib uses py_serializable's
# ``@serializable.serializable_class`` decorator, which causes
# basedpyright to see its model classes as ``_JsonSerializable |
# _XmlSerializable`` rather than their declared interfaces. Field
# accessors (``Component.purl``, ``Component.cpe`` etc.) and the
# dynamic ``from_json`` classmethod are typed at runtime but
# invisible to the static checker. The suppressions above are
# scoped to this module so the rest of the codebase keeps strict
# checking.
"""CycloneDX 1.7 SBoM ingestion.

This module owns the full SBoM ingestion pipeline:

1. :func:`parse` — pure CycloneDX 1.7 deserialization, returns a
   flat list of :class:`NormalizedComponent` records.
2. :func:`replace_release_components` — idempotent upsert that
   drops a release's existing component edges and rebuilds them
   from a normalized list (``Component`` → ``ComponentRelease`` →
   ``ComponentIdentifier``), then records the same set of usage
   facts in the ClickHouse ``release_components`` table.
3. :func:`list_release_components` — reverse lookup used by the
   ``GET .../dependencies`` endpoint.

Cypher templates live as ``typing.LiteralString`` constants below.
The CycloneDX parse path is pure and depends only on stdlib and
``cyclonedx-python-lib``; the graph functions accept a
:class:`graph.Graph` and perform AGE I/O.
"""

import asyncio
import collections.abc
import datetime
import itertools
import json
import logging
import operator
import typing

import cyclonedx.exception.model
import cyclonedx.model
import nanoid
import pydantic
from cyclonedx.model import bom as cdx_bom
from cyclonedx.model import component as cdx_component
from cyclonedx.model import license as cdx_license
from packageurl import PackageURL

from imbi.api import component_facts
from imbi.common import graph, iggy, models, settings

LOGGER = logging.getLogger(__name__)

#: The single CycloneDX spec version we accept on the wire. The
#: producer side (build CI) is expected to emit 1.7 verbatim; we
#: deliberately do not silently coerce earlier versions because the
#: 1.7 schema introduces a handful of fields (e.g. tagged-by) we
#: store, and 1.5/1.6 payloads would arrive with subtle data loss.
SUPPORTED_SPEC_VERSION: typing.Final = '1.7'

#: CycloneDX identifier kinds we project into ``ComponentIdentifier``
#: nodes. ``bom-ref`` is intentionally excluded — it is a per-SBoM
#: internal cross-reference, not a stable global identity for a
#: component, and conflating the two would create spurious matches
#: across unrelated SBoMs that happen to reuse the same string.
_IDENTIFIER_KINDS: typing.Final = ('purl', 'cpe')

#: ``component.properties[].name`` values cdxgen emits to attribute a
#: component to a named dependency group. The list is intentionally
#: short — only ``cdx:pyproject:group`` is in use today and covers
#: both Poetry groups and PEP 735 ``[dependency-groups]``. As cdxgen
#: gains support for similar groupings in other ecosystems (npm
#: workspaces, Maven profiles, etc.) we extend this tuple rather than
#: matching ``cdx:*:group`` with a regex, so that boolean-flag
#: properties like ``cdx:npm:package:development`` never accidentally
#: land in the ``groups`` list.
#:
#: The CycloneDX 1.7 property-taxonomy reference is at
#: https://github.com/CycloneDX/cyclonedx-property-taxonomy.
_GROUP_PROPERTY_NAMES: typing.Final[tuple[str, ...]] = ('cdx:pyproject:group',)

#: CycloneDX 1.7 ``scope`` values we round-trip on the ingest path.
_COMPONENT_SCOPES: typing.Final = ('required', 'optional', 'excluded')

#: Maximum number of component buckets upserted in parallel, per API
#: process, across *all* SBoM PUTs. A typical npm tree is 500-1500
#: components, so serial upserts are too slow; but a per-request
#: limit multiplies with concurrent PUTs (28 PUTs in an hour drove
#: the Postgres primary to ~3.6 of 4 CPUs). Half of the graph pool
#: leaves the other half for normal API traffic. The cost lands on
#: SBoM PUT latency: concurrent PUTs share these slots.
_UPSERT_CONCURRENCY: typing.Final = max(
    1, settings.Postgres().max_pool_size // 2
)
_UPSERT_SEMAPHORE = asyncio.Semaphore(_UPSERT_CONCURRENCY)


class SBomError(Exception):
    """Base class for SBoM parsing failures.

    Subclasses map to specific HTTP responses on the endpoint side
    so the API can return precise status codes without inspecting
    error messages.
    """


class UnsupportedSpecVersionError(SBomError):
    """Raised when ``specVersion`` is not :data:`SUPPORTED_SPEC_VERSION`.

    Mapped to ``415 Unsupported Media Type`` at the endpoint.
    """

    def __init__(self, received: object) -> None:
        super().__init__(
            f'CycloneDX specVersion {received!r} is not supported; '
            f'expected {SUPPORTED_SPEC_VERSION!r}.'
        )
        self.received = received


class MalformedSBomError(SBomError):
    """Raised when the payload is not a valid CycloneDX document.

    Mapped to ``400 Bad Request`` at the endpoint.
    """


class ComponentIdentity(pydantic.BaseModel):
    """A single ``(kind, value)`` pair attached to a component."""

    model_config = pydantic.ConfigDict(frozen=True)

    kind: typing.Literal['purl', 'cpe']
    value: str


class NormalizedComponent(pydantic.BaseModel):
    """Graph-ready projection of a single CycloneDX component.

    ``purl_name`` is the version-stripped package URL and is the
    canonical key for the upstream ``Component`` node. ``version``
    keys the ``ComponentRelease``. ``identifiers`` carry the
    version-stripped identifier values used to MERGE
    ``ComponentIdentifier`` nodes — the version-bearing purl/cpe
    direct from the SBoM is intentionally not persisted as a node.

    ``scope`` and ``groups`` are *usage* facts — they describe how
    the component is used by *this* release. They land on the
    ``Release-[:USES_COMPONENT_RELEASE]->ComponentRelease`` edge,
    not on the ``ComponentRelease`` node, because the same package
    version can be required by one project and a dev-only
    dependency in another.
    """

    model_config = pydantic.ConfigDict(frozen=True)

    purl_name: str
    name: str
    ecosystem: str
    version: str
    license: str | None = None
    supplier: str | None = None
    hashes: dict[str, str] = pydantic.Field(default_factory=dict)
    description: str | None = None
    identifiers: list[ComponentIdentity] = pydantic.Field(
        default_factory=list,
    )
    scope: typing.Literal['required', 'optional', 'excluded'] | None = None
    groups: list[str] = pydantic.Field(default_factory=list)


def parse(payload: object) -> list[NormalizedComponent]:
    """Validate and normalize a CycloneDX 1.7 payload.

    :param payload: The decoded JSON body (already a ``dict``).
    :returns: A deduplicated list of ``NormalizedComponent`` records,
        one per unique ``(purl_name, version)`` pair encountered in
        ``components[]``. Components without enough information to
        derive a ``purl_name`` are silently skipped — the SBoM
        producer is responsible for emitting a purl for everything
        we care about; skipping is preferable to inventing a
        synthetic identity that may collide.
    :raises UnsupportedSpecVersionError: if ``specVersion`` is not
        ``"1.7"``.
    :raises MalformedSBomError: if the payload is not a CycloneDX
        document the library can parse.
    """
    if not isinstance(payload, dict):
        raise MalformedSBomError('CycloneDX payload must be a JSON object')
    spec_version = payload.get('specVersion')
    if spec_version != SUPPORTED_SPEC_VERSION:
        raise UnsupportedSpecVersionError(spec_version)

    try:
        # ``from_json`` is dynamically injected by py_serializable and
        # is therefore invisible to mypy / basedpyright.
        bom = cdx_bom.Bom.from_json(  # type: ignore[attr-defined]
            typing.cast(typing.Any, payload)
        )
    except (
        cyclonedx.exception.model.CycloneDxModelException,
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
    ) as exc:
        raise MalformedSBomError(f'Invalid CycloneDX document: {exc}') from exc

    seen: dict[tuple[str, str], NormalizedComponent] = {}
    for component in bom.components:
        normalized = _normalize(component)
        if normalized is None:
            continue
        key = (normalized.purl_name, normalized.version)
        if key in seen:
            continue
        seen[key] = normalized
    return list(seen.values())


def _normalize(
    component: cdx_component.Component,
) -> NormalizedComponent | None:
    """Project a CycloneDX ``Component`` into a NormalizedComponent.

    Returns ``None`` when the component has no purl — without one
    we have no stable identity to key on. Callers skip such rows.
    """
    purl = component.purl
    if purl is None:
        LOGGER.debug('Skipping component %r — no purl in SBoM', component.name)
        return None

    purl_name = _strip_purl_version(purl)
    version = component.version or purl.version
    if not version:
        LOGGER.debug(
            'Skipping component %r — no version in SBoM',
            component.name,
        )
        return None

    identifiers: list[ComponentIdentity] = [
        ComponentIdentity(kind='purl', value=purl_name),
    ]
    if component.cpe:
        identifiers.append(
            ComponentIdentity(
                kind='cpe', value=_strip_cpe_version(component.cpe)
            ),
        )

    return NormalizedComponent(
        purl_name=purl_name,
        name=component.name,
        ecosystem=purl.type,
        version=version,
        license=_normalize_license(component.licenses),
        supplier=component.supplier.name if component.supplier else None,
        hashes={hash_.alg.value: hash_.content for hash_ in component.hashes},
        description=component.description,
        scope=_normalize_scope(component.scope),
        groups=_collect_groups(component.properties),
        identifiers=identifiers,
    )


def _strip_purl_version(purl: PackageURL) -> str:
    """Return the purl string with any ``@version`` segment removed."""
    return str(
        PackageURL(
            type=purl.type,
            namespace=purl.namespace,
            name=purl.name,
            qualifiers=purl.qualifiers,
            subpath=purl.subpath,
        )
    )


def _strip_cpe_version(cpe: str) -> str:
    """Return a CPE 2.3 string with the version segment masked to ``*``.

    CPE 2.3 URIs are colon-delimited with version at index 5
    (``cpe:2.3:<part>:<vendor>:<product>:<version>:<update>:…``).
    Replacing the version with ``*`` collapses every per-version CPE
    a producer might emit to a single component-level identifier.
    Inputs that don't look like CPE 2.3 are returned unchanged —
    that's an SBoM producer issue, not ours to silently rewrite.
    """
    parts = cpe.split(':')
    if len(parts) >= 6 and parts[0] == 'cpe' and parts[1] == '2.3':
        parts[5] = '*'
        return ':'.join(parts)
    return cpe


def _normalize_license(
    licenses: collections.abc.Iterable[cdx_license.License],
) -> str | None:
    """Reduce CycloneDX license records to a single SPDX-ish string.

    Producers emit licenses in three shapes:
    - ``LicenseExpression`` (the SPDX expression form, preferred)
    - ``License`` with an ``id`` (SPDX identifier like ``MIT``)
    - ``License`` with a free-form ``name``

    We return the first hit in that priority order, joined with
    ``" AND "`` when multiple records co-exist. ``None`` means the
    component declared no license metadata.
    """
    expressions: list[str] = []
    for record in licenses:
        if isinstance(record, cdx_license.LicenseExpression):
            expressions.append(str(record.value))
            continue
        if record.id:
            expressions.append(record.id)
            continue
        if record.name:
            expressions.append(record.name)
    if not expressions:
        return None
    return ' AND '.join(expressions)


def _normalize_scope(
    scope: cdx_component.ComponentScope | None,
) -> typing.Literal['required', 'optional', 'excluded'] | None:
    """Coerce ``cyclonedx.model.component.ComponentScope`` to a literal.

    CycloneDX 1.7 defines three scopes; we round-trip exactly those.
    A ``None`` input — the producer did not declare ``scope`` — is
    surfaced as ``None`` rather than defaulted to ``"required"``,
    so the UI can distinguish "explicitly required" from "unstated".
    """
    if scope is None:
        return None
    value = scope.value
    if value == 'required':
        return 'required'
    if value == 'optional':
        return 'optional'
    if value == 'excluded':
        return 'excluded'
    return None


def _collect_groups(
    properties: collections.abc.Iterable[cyclonedx.model.Property],
) -> list[str]:
    """Read dependency-group names off of the curated property allow-list.

    Returns a sorted, de-duplicated list. Properties with empty
    values are skipped — they appear in some pipelines as placeholder
    rows when the producer cannot determine the group.
    """
    groups: set[str] = set()
    for prop in properties:
        if prop.name in _GROUP_PROPERTY_NAMES and prop.value:
            groups.add(prop.value)
    return sorted(groups)


# ----- Graph upsert / lookup ----------------------------------------

# Drops every USES_COMPONENT_RELEASE edge from a project release.
# Re-running an SBoM PUT replaces the dependency set wholesale —
# this query is the "replace" half of that contract. ``Component``
# and ``ComponentRelease`` nodes are intentionally left alone; they
# may still be referenced by other projects.
_CLEAR_RELEASE_COMPONENTS: typing.LiteralString = """
MATCH (r:Release)-[edge:USES_COMPONENT_RELEASE]->()
WHERE r.id = {release_id}
DELETE edge
"""

#: Components per upsert statement. Each statement costs one
#: round trip and one plan whatever its size, so batching is what
#: keeps a 2,000-component SBoM from becoming thousands of
#: statements. Kept modest because a chunk holds its row locks until
#: it commits.
_CHUNK_SIZE: typing.Final = 100

# The upserts below find nodes with ``WHERE n.key = row.key`` rather
# than a ``MERGE (n:Label {key: ...})`` map: AGE compiles the map
# form to ``properties @> ...``, which cannot use the vlabel btree
# indexes (it falls back to the label's GIN index or a scan). So a
# chunk first creates the nodes it lacks, then matches all of them
# through the btree. ``COALESCE`` lets the plain ``SET`` clauses
# serve both new and existing nodes -- AGE has no ``ON CREATE SET``.
#
# Rows passed to a create statement must be unique on the node's
# key: every row sees the same "absent" state, so a duplicate would
# be created twice and fail on the unique index.
#
# The Release MATCH gates the create: a release deleted after the
# PUT looked it up must not leave new Components with no versions.
_CREATE_MISSING_COMPONENTS: typing.LiteralString = """
MATCH (r:Release) WHERE r.id = {release_id}
UNWIND {rows} AS row
OPTIONAL MATCH (c:Component) WHERE c.purl_name = row.purl_name
WITH row, c WHERE c IS NULL
CREATE (:Component {{purl_name: row.purl_name,
                     id: row.component_id,
                     name: row.name,
                     ecosystem: row.ecosystem,
                     created_at: {now},
                     updated_at: {now}}})
"""

# Upsert each row's Component and ComponentRelease and link the
# ComponentRelease to the project Release. The
# ``USES_COMPONENT_RELEASE`` edge carries the *usage* facts
# (``scope`` and ``groups``) -- see ``ReleaseComponentEdge`` and ADR
# 0015. ``groups`` is JSON-encoded because AGE stores list-of-string
# properties as JSON strings the same way it stores dicts.
_UPSERT_COMPONENTS_AND_LINK: typing.LiteralString = """
MATCH (r:Release) WHERE r.id = {release_id}
UNWIND {rows} AS row
MATCH (c:Component) WHERE c.purl_name = row.purl_name
SET c.id = COALESCE(c.id, row.component_id),
    c.name = row.name,
    c.ecosystem = row.ecosystem,
    c.description = row.description,
    c.created_at = COALESCE(c.created_at, {now}),
    c.updated_at = {now}
MERGE (c)-[:HAS_RELEASE]->(cr:ComponentRelease {{version: row.version}})
SET cr.id = COALESCE(cr.id, row.component_release_id),
    cr.license = row.license,
    cr.supplier = row.supplier,
    cr.hashes = row.hashes,
    cr.created_at = COALESCE(cr.created_at, {now}),
    cr.updated_at = {now}
MERGE (r)-[e:USES_COMPONENT_RELEASE]->(cr)
SET e.scope = row.scope,
    e.groups = row.groups
RETURN row.purl_name AS purl_name,
       row.version AS version,
       c.id AS component_id,
       cr.id AS component_release_id
"""

# Identifiers are globally unique on ``(kind, value)``, so the same
# purl shared by two components is impossible by construction.
_CREATE_MISSING_IDENTIFIERS: typing.LiteralString = """
UNWIND {rows} AS row
OPTIONAL MATCH (ci:ComponentIdentifier)
WHERE ci.kind = row.kind AND ci.value = row.value
WITH row, ci WHERE ci IS NULL
CREATE (:ComponentIdentifier {{kind: row.kind,
                               value: row.value,
                               id: row.identifier_id,
                               created_at: {now},
                               updated_at: {now}}})
"""

_LINK_COMPONENT_IDENTIFIERS: typing.LiteralString = """
UNWIND {rows} AS row
MATCH (c:Component) WHERE c.purl_name = row.purl_name
MATCH (ci:ComponentIdentifier)
WHERE ci.kind = row.kind AND ci.value = row.value
SET ci.id = COALESCE(ci.id, row.identifier_id),
    ci.created_at = COALESCE(ci.created_at, {now}),
    ci.updated_at = {now}
MERGE (c)-[:IDENTIFIED_BY]->(ci)
"""

# Pull every component the named release uses, with version,
# license, supplier, identifier list, and per-release usage
# attribution off of the ``USES_COMPONENT_RELEASE`` edge.
# ``OPTIONAL MATCH`` on identifiers keeps a component visible even
# when no identifier nodes have been attached yet.
#: Governance attributes for a bounded set of component versions.
#: The usage fact -- which versions a release uses -- now comes from
#: ClickHouse, but ``license``, ``supplier``, ``hashes``, and the
#: identifiers were never copied there: they describe the component
#: version itself, not one release's use of it. Anchored on the ids
#: ClickHouse returned, so this is a bounded ``IN`` over one release's
#: components rather than a traversal.
_HYDRATE_COMPONENT_RELEASES: typing.LiteralString = """
MATCH (c:Component)-[:HAS_RELEASE]->(cr:ComponentRelease)
WHERE cr.id IN {ids}
OPTIONAL MATCH (c)-[:IDENTIFIED_BY]->(ci:ComponentIdentifier)
RETURN cr.id AS component_release_id,
       c.name AS name,
       c.description AS description,
       cr.license AS license,
       cr.supplier AS supplier,
       cr.hashes AS hashes,
       collect(DISTINCT {{kind: ci.kind, value: ci.value}}) AS identifiers
"""


async def replace_release_components(
    db: graph.Graph,
    project_id: str,
    release_id: str,
    components: collections.abc.Sequence[NormalizedComponent],
) -> None:
    """Replace a release's component set with the given one.

    The operation is idempotent: existing
    ``USES_COMPONENT_RELEASE`` edges from ``release_id`` are
    dropped, then re-created from ``components``. Component and
    ComponentRelease nodes are MERGE-ed (created if absent,
    updated if present) so unrelated projects keep their
    references intact.

    Chunking: components are upserted ``_CHUNK_SIZE`` at a time, a
    few statements per chunk rather than per component, and chunks
    run in parallel bounded by :data:`_UPSERT_CONCURRENCY`, which
    all concurrent SBoM PUTs in the process share. Every
    version of one ``purl_name`` goes in the same chunk. Two
    parallel statements writing the same ``Component`` vertex (e.g.
    ``react-is@17`` and ``react-is@18``, which share
    ``pkg:npm/react-is``) trigger AGE's "Entity failed to be
    updated: 3" conflict; one statement updating it twice does not.
    So parallel chunks never share a ``purl_name``. Each chunk
    holds one pool connection at a time for the duration of its
    current ``db.execute``.

    Graph failures are *non-fatal*: a failed chunk is logged and
    retried one component at a time, and a component that still
    fails is logged and skipped while the others continue. Partial
    graph state is more useful than no graph state for deps-listing
    purposes, and the producer side typically re-PUTs on the next
    build anyway.

    The ClickHouse write is different: it raises. Only components
    whose graph upsert succeeded produce a row, so the two stores
    agree about a partial ingest, but a failed write is not partial
    -- it silently drops the entire release from the reports that
    read those tables. The PUT is idempotent, so a 5xx the producer
    retries is the correct outcome.

    That write is two steps, in this order: the fact rows, then the
    batch row publishing them. Rows whose batch was never published
    are inert, so a failure between the two leaves readers on the
    previous complete snapshot rather than a half-written one. It
    does not make the two stores atomic -- the graph write has
    already happened -- but it bounds what ClickHouse can observe.

    An ingest always publishes, even when it found nothing. An
    empty SBoM, or one whose every component failed, still needs a
    newer batch than the ingest before it; writing none would let
    the previous batch stay current and keep reporting components
    the release dropped.

    The function does not own a transaction — callers using the
    Graph pool already run each ``execute`` inside its own
    connection. If atomic replace-set semantics become important
    we should lift the calls into an explicit transaction.
    """
    recorded_at = datetime.datetime.now(datetime.UTC)
    now = recorded_at.isoformat()
    await db.execute(
        _CLEAR_RELEASE_COMPONENTS,
        {'release_id': release_id},
    )
    batch_id = nanoid.generate()
    if not components:
        await publish_batch(
            project_id, release_id, batch_id, recorded_at, [], 0
        )
        return
    # Each request also caps its own waiters, so the shared FIFO
    # queue alternates between requests: a small PUT waits about one
    # round behind a large one, not behind all of its chunks.
    semaphore = asyncio.Semaphore(_UPSERT_CONCURRENCY)
    chunks = _chunks(components)
    results = await asyncio.gather(
        *(
            _upsert_chunk_tolerant(
                db,
                project_id,
                release_id,
                chunk,
                now,
                batch_id,
                recorded_at,
                semaphore,
            )
            for chunk in chunks
        ),
        return_exceptions=True,
    )
    # Chunk-level exceptions (something escaped the per-component
    # try/except -- usually a connection-pool or programming error)
    # land here. Per-component failures were already logged inside
    # the chunk task.
    records: list[models.ReleaseComponentRecord] = []
    for chunk, result in zip(chunks, results, strict=True):
        if isinstance(result, BaseException):
            LOGGER.warning(
                'Chunk of %d components starting at %s failed during '
                'SBoM ingest for release %s: %s: %s',
                len(chunk),
                chunk[0].purl_name,
                release_id,
                type(result).__name__,
                result,
            )
        else:
            records.extend(result)
    await publish_batch(
        project_id,
        release_id,
        batch_id,
        recorded_at,
        records,
        len(components),
    )


async def publish_batch(
    project_id: str,
    release_id: str,
    batch_id: str,
    recorded_at: datetime.datetime,
    records: collections.abc.Sequence[models.ReleaseComponentRecord],
    parsed_count: int,
    source: typing.Literal['ingest', 'backfill'] = 'ingest',
) -> None:
    """Publish a batch's fact rows, then the row publishing them.

    The order is the point. Readers resolve a release to one
    ``batch_id`` through the batch table, so rows published here
    become visible only once the batch row lands. The batch row is
    published only after the fact rows are acknowledged; the two
    streams are drained by separate sinks, so a batch row visible
    before its last fact rows is a window of one poll interval, not
    a permanent state. Raising part way leaves inert rows and a
    reader still on the previous snapshot.

    ``parsed_count`` is what the source held; ``len(records)`` is
    what survived. Recording both is what makes a snapshot that is
    short of components detectable, given that losing one is
    deliberately non-fatal.

    ``source`` decides precedence, not provenance alone: readers
    resolve a release with ``argMax(batch_id, (source = 'ingest',
    recorded_at))``, so an ``ingest`` batch outranks a ``backfill``
    one whatever order they land in. The backfill relies on that to
    run beside live ingests without a check-then-publish race.

    Shared with the backfill rather than reimplemented there,
    because the fact-rows-then-batch-row order is the whole
    correctness argument and one copy of it is easier to keep
    right than two.
    """
    if records:
        await iggy.publish(
            'release_components',
            'sbom',
            typing.cast('list[pydantic.BaseModel]', list(records)),
        )
    await iggy.publish(
        'release_component_batches',
        'sbom',
        [
            models.ReleaseComponentBatch(
                release_id=release_id,
                batch_id=batch_id,
                project_id=project_id,
                source=source,
                component_count=len(records),
                parsed_count=parsed_count,
                recorded_at=recorded_at,
            )
        ],
    )


def _chunks(
    components: collections.abc.Iterable[NormalizedComponent],
) -> list[list[NormalizedComponent]]:
    """Group components into upsert chunks of about ``_CHUNK_SIZE``.

    Every version of a ``purl_name`` lands in the same chunk, so no
    two chunks write the same ``Component`` vertex. One
    ``purl_name`` with more versions than ``_CHUNK_SIZE`` makes an
    oversized chunk rather than being split.

    Each chunk is sorted by ``purl_name``, so concurrent ingests
    that share components lock them in the same order.
    """
    by_purl_name = operator.attrgetter('purl_name')
    chunks: list[list[NormalizedComponent]] = []
    chunk: list[NormalizedComponent] = []
    for _, group in itertools.groupby(
        sorted(components, key=by_purl_name), key=by_purl_name
    ):
        bucket = list(group)
        if chunk and len(chunk) + len(bucket) > _CHUNK_SIZE:
            chunks.append(chunk)
            chunk = []
        chunk.extend(bucket)
    if chunk:
        chunks.append(chunk)
    return chunks


async def _upsert_chunk_tolerant(
    db: graph.Graph,
    project_id: str,
    release_id: str,
    chunk: collections.abc.Sequence[NormalizedComponent],
    now: str,
    batch_id: str,
    recorded_at: datetime.datetime,
    semaphore: asyncio.Semaphore,
) -> list[models.ReleaseComponentRecord]:
    """Upsert a chunk, retrying it once, then one component at a time.

    A chunk is several statements, so a failed one may follow ones
    that landed; every statement is idempotent, so re-running is
    safe. The usual failure is a concurrent ingest creating the same
    node first (a unique-index violation), which a single retry
    clears because the node then exists. A chunk that fails twice
    is run per component, confining a bad component to itself.
    Per-component failures are logged here, not raised.

    Returns the ClickHouse row for each component that landed. A
    component that failed contributes nothing, which is what keeps
    the two stores describing the same partial ingest.

    The fallback takes the shared permit once per component, not
    once for the whole loop, so other requests' chunks can run
    between its attempts.
    """
    async with semaphore:
        async with _UPSERT_SEMAPHORE:
            for attempt in (1, 2):
                try:
                    return await _upsert_chunk(
                        db,
                        project_id,
                        release_id,
                        chunk,
                        now,
                        batch_id,
                        recorded_at,
                    )
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning(
                        'Chunk of %d components failed for release %s '
                        '(attempt %d of 2): %s: %s',
                        len(chunk),
                        release_id,
                        attempt,
                        type(exc).__name__,
                        exc,
                    )
        records: list[models.ReleaseComponentRecord] = []
        for component in chunk:
            try:
                async with _UPSERT_SEMAPHORE:
                    records.extend(
                        await _upsert_chunk(
                            db,
                            project_id,
                            release_id,
                            [component],
                            now,
                            batch_id,
                            recorded_at,
                        )
                    )
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning(
                    'Failed to ingest component %s@%s for release %s: %s: %s',
                    component.purl_name,
                    component.version,
                    release_id,
                    type(exc).__name__,
                    exc,
                )
        return records


async def _upsert_chunk(
    db: graph.Graph,
    project_id: str,
    release_id: str,
    chunk: collections.abc.Sequence[NormalizedComponent],
    now: str,
    batch_id: str,
    recorded_at: datetime.datetime,
) -> list[models.ReleaseComponentRecord]:
    """Upsert a chunk's Components, ComponentReleases and identifiers.

    Raises on any AGE failure, and when the release is missing, so
    the caller can fall back to one component at a time.

    Returns the ClickHouse row for each component. The node ids
    come back from the upsert rather than from the nanoids passed
    in, because ``COALESCE`` keeps the existing id when the node
    was already there and the generated one is then discarded.
    """
    rows = [
        {
            'purl_name': component.purl_name,
            'component_id': nanoid.generate(),
            'name': component.name,
            'ecosystem': component.ecosystem,
            'description': component.description,
            'version': component.version,
            'component_release_id': nanoid.generate(),
            'license': component.license,
            'supplier': component.supplier,
            'hashes': json.dumps(component.hashes),
            'scope': component.scope,
            'groups': json.dumps(component.groups),
        }
        for component in chunk
    ]
    # Only the fields the create reads: every parameter is inlined
    # into the Cypher text, so the rest would only add parse work.
    new_components = {
        row['purl_name']: {
            key: row[key]
            for key in ('purl_name', 'component_id', 'name', 'ecosystem')
        }
        for row in rows
    }
    await db.execute(
        _CREATE_MISSING_COMPONENTS,
        {
            'release_id': release_id,
            'rows': list(new_components.values()),
            'now': now,
        },
    )
    upserted = await db.execute(
        _UPSERT_COMPONENTS_AND_LINK,
        {'release_id': release_id, 'rows': rows, 'now': now},
        ['purl_name', 'version', 'component_id', 'component_release_id'],
    )
    if len(upserted) != len(chunk):
        # The release was deleted (or never existed) -- the upsert
        # MATCHed nothing.
        raise RuntimeError(
            f'release {release_id!r} not found during component upsert'
        )
    ids = {
        (
            graph.parse_agtype(row['purl_name']),
            graph.parse_agtype(row['version']),
        ): (
            graph.parse_agtype(row['component_id']),
            graph.parse_agtype(row['component_release_id']),
        )
        for row in upserted
    }
    # Versions of one purl_name carry the same version-stripped
    # identifiers, so collapse them to one row per link.
    identifiers = {
        (component.purl_name, identifier.kind, identifier.value): {
            'purl_name': component.purl_name,
            'kind': identifier.kind,
            'value': identifier.value,
            'identifier_id': nanoid.generate(),
        }
        for component in chunk
        for identifier in component.identifiers
    }
    if identifiers:
        # Two components may share an identifier (e.g. a CPE).
        new_identifiers = {
            (row['kind'], row['value']): row for row in identifiers.values()
        }
        await db.execute(
            _CREATE_MISSING_IDENTIFIERS,
            {'rows': list(new_identifiers.values()), 'now': now},
        )
        await db.execute(
            _LINK_COMPONENT_IDENTIFIERS,
            {'rows': list(identifiers.values()), 'now': now},
        )
    records: list[models.ReleaseComponentRecord] = []
    for component in chunk:
        component_id, component_release_id = ids[
            (component.purl_name, component.version)
        ]
        records.append(
            models.ReleaseComponentRecord(
                batch_id=batch_id,
                release_id=release_id,
                project_id=project_id,
                component_id=component_id,
                component_release_id=component_release_id,
                purl_name=component.purl_name,
                ecosystem=component.ecosystem,
                version=component.version,
                scope=component.scope or '',
                groups=list(component.groups),
                recorded_at=recorded_at,
            )
        )
    return records


class ListedIdentifier(pydantic.BaseModel):
    """One ``(kind, value)`` pair on a component returned by GET."""

    kind: str
    value: str


class ListedComponent(pydantic.BaseModel):
    """Flattened component row for the ``GET …/dependencies`` body.

    ``scope`` and ``groups`` come off of the
    ``USES_COMPONENT_RELEASE`` edge — they are per-release usage
    facts, not properties of the component-release itself.
    """

    purl_name: str
    name: str
    ecosystem: str
    description: str | None = None
    version: str
    license: str | None = None
    supplier: str | None = None
    hashes: dict[str, str] = pydantic.Field(default_factory=dict)
    identifiers: list[ListedIdentifier] = pydantic.Field(
        default_factory=list,
    )
    scope: str | None = None
    groups: list[str] = pydantic.Field(default_factory=list)


async def list_release_components(
    db: graph.Graph, release_id: str
) -> list[ListedComponent]:
    """Return the dependency set a release was ingested with.

    Components without a recorded SBoM yield an empty list — the
    caller (the GET endpoint) is responsible for distinguishing
    "no SBoM yet" from "unknown release" via a separate
    ``_fetch_release`` precondition check.
    """
    facts = await component_facts.release_components(release_id)
    if not facts:
        return []
    hydrated = {
        str(graph.parse_agtype(row['component_release_id'])): row
        for row in await db.execute(
            _HYDRATE_COMPONENT_RELEASES,
            {'ids': [str(fact['component_release_id']) for fact in facts]},
            [
                'component_release_id',
                'name',
                'description',
                'license',
                'supplier',
                'hashes',
                'identifiers',
            ],
        )
    }
    out: list[ListedComponent] = []
    for fact in facts:
        # A version present in the snapshot but absent from the graph
        # would mean the two stores disagree. Rendering the snapshot's
        # own columns and leaving the governance ones empty keeps the
        # listing honest about what it knows.
        row = hydrated.get(str(fact['component_release_id']), {})
        hashes_raw = graph.parse_agtype(row.get('hashes'))
        if isinstance(hashes_raw, str):
            hashes_decoded = typing.cast(
                dict[str, str], json.loads(hashes_raw)
            )
        elif isinstance(hashes_raw, dict):
            hashes_decoded = typing.cast(dict[str, str], hashes_raw)
        else:
            hashes_decoded = {}
        identifiers_raw = graph.parse_agtype(row.get('identifiers'))
        identifiers: list[ListedIdentifier] = []
        if isinstance(identifiers_raw, list):
            for entry in identifiers_raw:
                if (
                    isinstance(entry, dict)
                    and entry.get('kind') is not None
                    and entry.get('value') is not None
                ):
                    identifiers.append(
                        ListedIdentifier(
                            kind=str(entry['kind']),
                            value=str(entry['value']),
                        ),
                    )
        out.append(
            ListedComponent(
                purl_name=str(fact['purl_name']),
                name=str(graph.parse_agtype(row.get('name')) or ''),
                ecosystem=str(fact['ecosystem']),
                description=_optional_str(row.get('description')),
                version=str(fact['version']),
                license=_optional_str(row.get('license')),
                supplier=_optional_str(row.get('supplier')),
                hashes=hashes_decoded,
                identifiers=identifiers,
                scope=str(fact['scope']) or None,
                groups=[str(group) for group in fact['groups']],
            ),
        )
    return out


def _optional_str(raw: typing.Any) -> str | None:
    """Return ``str(value)`` for present scalars, else ``None``."""
    value = graph.parse_agtype(raw) if raw is not None else None
    if value is None:
        return None
    return str(value)
