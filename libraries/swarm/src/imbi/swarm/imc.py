# Moved from imbi-automations (ADR 0029): not yet clean under the
# repository lint rules.
# ruff: noqa: PLR1714, TC001, TC003
"""Imbi Metadata Cache for loading and caching Imbi metadata.

Caches per-organization environments, project types, link definitions,
and tags. Blueprint-defined project attributes are no longer cached
here — they vary per project and are resolved against the merged
schema at runtime via :meth:`Imbi.get_project_schema`.
"""

import asyncio
import datetime
import json
import logging
import os
import pathlib

import pydantic

from imbi.swarm import clients
from imbi.swarm.models import configuration, imbi

LOGGER = logging.getLogger(__name__)

CACHE_TTL_MINUTES = 15
CACHE_SCHEMA_VERSION = 2


class CacheData(pydantic.BaseModel):
    """On-disk cache shape.

    ``schema_version`` is bumped whenever the cache layout changes;
    older files are discarded automatically rather than re-keyed.
    """

    schema_version: int = CACHE_SCHEMA_VERSION
    org_slug: str = ''
    last_updated: datetime.datetime = pydantic.Field(
        default_factory=lambda: datetime.datetime.now(tz=datetime.UTC)
    )
    environments: list[imbi.ImbiEnvironment] = []
    project_types: list[imbi.ImbiProjectType] = []
    link_definitions: list[imbi.ImbiLinkDefinition] = []


class ImbiMetadataCache:
    """Cache for Imbi metadata with TTL-based refresh."""

    def __init__(self) -> None:
        self.cache_data: CacheData = CacheData()
        self.cache_file: pathlib.Path | None = None
        self.config: configuration.Configuration | None = None

    def is_cache_expired(self) -> bool:
        """Return True if the cache has aged past the TTL."""
        age = (
            datetime.datetime.now(tz=datetime.UTC)
            - self.cache_data.last_updated
        )
        return age > datetime.timedelta(minutes=CACHE_TTL_MINUTES)

    @property
    def environments(self) -> set[str]:
        return self.environment_slugs.union(self.environment_names)

    @property
    def environment_names(self) -> set[str]:
        return {env.name for env in self.cache_data.environments}

    @property
    def environment_slugs(self) -> set[str]:
        return {env.slug for env in self.cache_data.environments}

    @property
    def project_types(self) -> set[str]:
        return self.project_type_names.union(self.project_type_slugs)

    @property
    def project_type_names(self) -> set[str]:
        return {pt.name for pt in self.cache_data.project_types}

    @property
    def project_type_slugs(self) -> set[str]:
        return {pt.slug for pt in self.cache_data.project_types}

    @property
    def link_definition_slugs(self) -> set[str]:
        return {ld.slug for ld in self.cache_data.link_definitions}

    def translate_environments(self, values: list[str]) -> list[str]:
        """Map environment identifiers (slug or name) to canonical slugs.

        The API addresses environments by slug on JSON Patch paths
        (``/environments/<slug>``), so we normalize names → slugs here.

        Raises:
            ValueError: If any environment is not found in the cache.

        """
        result: list[str] = []
        for value in values:
            env = next(
                (
                    e
                    for e in self.cache_data.environments
                    if e.slug == value or e.name == value
                ),
                None,
            )
            if not env:
                raise ValueError(f'Environment not found in cache: {value}')
            result.append(env.slug)
        return result

    async def refresh_from_cache(
        self, cache_file: pathlib.Path, config: configuration.Configuration
    ) -> None:
        """Initialize and refresh cache from file or API."""
        self.cache_file = cache_file
        self.config = config

        if self.cache_file.exists():
            data = self._load_cache_file()
            if data is not None and self._cache_matches(data):
                self.cache_data = data
                if not self.is_cache_expired():
                    LOGGER.debug('Using cached Imbi metadata')
                    return

        # Get the client for each refresh: the run closes the clients
        # when it ends, so a client kept from an earlier run is closed.
        imbi_client = clients.Imbi.get_instance(config=self.config)

        LOGGER.info(
            'Fetching fresh Imbi metadata from API for org %s',
            config.imbi.organization,
        )
        # A TaskGroup cancels and awaits the other requests when one
        # fails, so none outlives the client that the run closes.
        try:
            async with asyncio.TaskGroup() as group:
                environments = group.create_task(
                    imbi_client.get_environments()
                )
                project_types = group.create_task(
                    imbi_client.get_project_types()
                )
                link_definitions = group.create_task(
                    imbi_client.get_link_definitions()
                )
        except ExceptionGroup as error:
            # Raise the first error itself, as asyncio.gather did.
            raise error.exceptions[0] from None
        self.cache_data = CacheData(
            org_slug=config.imbi.organization,
            environments=environments.result(),
            project_types=project_types.result(),
            link_definitions=link_definitions.result(),
        )
        self.cache_file.parent.mkdir(parents=True, exist_ok=True)
        # Write a temporary file and rename it, so that a concurrent
        # reader never sees a partial file.
        temporary = self.cache_file.with_name(
            f'{self.cache_file.name}.{os.getpid()}.tmp'
        )
        temporary.write_text(
            self.cache_data.model_dump_json(), encoding='utf-8'
        )
        temporary.replace(self.cache_file)
        LOGGER.debug('Cached Imbi metadata to %s', self.cache_file)

    def _load_cache_file(self) -> CacheData | None:
        if self.cache_file is None:
            return None
        with self.cache_file.open('r', encoding='utf-8') as file:
            # Read the mtime of the open file: a later stat() can see a
            # file that another process put in its place.
            mtime = os.fstat(file.fileno()).st_mtime
            try:
                payload = json.load(file)
            except (json.JSONDecodeError, UnicodeDecodeError) as err:
                LOGGER.warning('Cache file corrupted, regenerating: %s', err)
                self.cache_file.unlink(missing_ok=True)
                return None
        if not isinstance(payload, dict):
            LOGGER.warning('Cache file is not a JSON object, regenerating')
            self.cache_file.unlink(missing_ok=True)
            return None
        if payload.get('schema_version') != CACHE_SCHEMA_VERSION:
            LOGGER.info(
                'Discarding cache with schema version %s != %d',
                payload.get('schema_version'),
                CACHE_SCHEMA_VERSION,
            )
            self.cache_file.unlink(missing_ok=True)
            return None
        payload['last_updated'] = datetime.datetime.fromtimestamp(
            mtime, tz=datetime.UTC
        )
        try:
            return CacheData.model_validate(payload)
        except pydantic.ValidationError as err:
            LOGGER.warning('Cache file corrupted, regenerating: %s', err)
            self.cache_file.unlink(missing_ok=True)
            return None

    def _cache_matches(self, data: CacheData) -> bool:
        return (
            self.config is not None
            and data.org_slug == self.config.imbi.organization
        )
