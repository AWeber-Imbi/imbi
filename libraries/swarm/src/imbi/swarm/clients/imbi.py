# Moved from imbi-automations (ADR 0029): not yet clean under the
# repository lint rules.
# ruff: noqa: PLR2004, TC002
"""Imbi API client.

Targets the org-scoped Imbi API through the broker, which adds the
agent API token. Project mutations are expressed as RFC 6902 JSON
Patch.
"""

from __future__ import annotations

import functools
import logging
import re
import typing

import httpx
import pydantic

from imbi.swarm import broker, models

from . import http

LOGGER = logging.getLogger(__name__)

URL_SCHEME_PATTERN = re.compile(r'^[a-z][a-z0-9+.-]*://', re.IGNORECASE)


def normalize_repository_url(url: str | pydantic.AnyUrl) -> str:
    """Strip scheme, trailing slash, and ``.git`` and lowercase a URL."""
    stripped = URL_SCHEME_PATTERN.sub('', str(url).strip()).lower()
    return stripped.rstrip('/').removesuffix('.git')


# Mirrors imbi-api's ``projects._RESERVED_FIELDS`` plus the two
# response-only fields (``score``, ``relationships``) the server
# never accepts on a PATCH. Fields with dedicated setters
# (``/team``, ``/project_types``, ``/environments``) live here so
# misuse of the attribute-PATCH path raises locally rather than
# round-tripping a 400.
_DOC_PATH_RESERVED = frozenset(
    [
        '/id',
        '/team',
        '/project_types',
        '/environments',
        '/created_at',
        '/updated_at',
        '/archived',
        '/archived_at',
        '/score',
        '/relationships',
    ]
)


def _patch_op(
    path: str, current: typing.Any, value: typing.Any
) -> dict[str, typing.Any] | None:
    """Return a single JSON Patch op, or ``None`` when no change is needed.

    ``value=None`` means "remove". ``current=None`` (with a non-None
    ``value``) becomes ``add``; otherwise ``replace``.
    """
    if value is None:
        if current is None:
            return None
        return {'op': 'remove', 'path': path}
    if current == value:
        return None
    op = 'replace' if current is not None else 'add'
    return {'op': op, 'path': path, 'value': value}


class Imbi(http.BaseURLHTTPClient):
    """Imbi API client.

    All requests are scoped to a single organization. Path prefix
    ``/api/organizations/{org_slug}`` is added automatically; only
    auth endpoints (``/api/auth/...``) bypass the org scope.
    """

    def __init__(self, config: models.Configuration) -> None:
        super().__init__(config)
        # The broker adds the agent API token and the accountable header,
        # and sends the request to the Imbi API.
        self._base_url = f'{broker.BASE_URL}/imbi'
        self._org_slug = config.imbi.organization
        self._config = config.imbi

    @property
    def org_slug(self) -> str:
        """Return the org slug this client is bound to."""
        return self._org_slug

    @property
    def org_base(self) -> str:
        """Return the URL prefix for every org-scoped endpoint."""
        return f'{self._base_url}/api/organizations/{self._org_slug}'

    async def _request(
        self, method: str, path: str, **kwargs: typing.Any
    ) -> httpx.Response:
        """Issue an HTTP request through the broker, with the shared retry."""
        return await self._retry_on_rate_limit(
            functools.partial(self.http_client.request, method),
            self._url_for(path),
            idempotent=method.upper() not in http.NOT_IDEMPOTENT_METHODS,
            **kwargs,
        )

    def _url_for(self, path: str) -> str:
        if path.startswith(('http://', 'https://')):
            return path
        if path.startswith('/api/'):
            return f'{self._base_url}{path}'
        return f'{self.org_base}/{path.lstrip("/")}'

    async def request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, typing.Any] | None = None,
        json: typing.Any = None,
    ) -> typing.Any:
        """Issue a generic request and return parsed JSON (or ``None``).

        Powers the workflow ``request`` escape-hatch action. Path
        resolution and auth follow the same rules as every other client
        call (see :meth:`_url_for` and :meth:`_request`): a bare path is
        org-scoped and an ``/api/`` path hits the host root. Absolute
        URLs are rejected. In a dry run the broker does not do a write,
        and the answer is a ``broker.DryRunValue``.
        """
        if path.startswith(('http://', 'https://')):
            raise ValueError(
                'request_json only supports Imbi-relative paths, not '
                f'absolute URLs: {path}'
            )
        response = await self._request(method, path, params=params, json=json)
        response.raise_for_status()
        return http.answer(response)

    # -- Reads ----------------------------------------------------------

    async def _list(
        self, path: str, model: type[pydantic.BaseModel]
    ) -> list[typing.Any]:
        response = await self._request('GET', path)
        response.raise_for_status()
        return [model.model_validate(entry) for entry in response.json()]

    async def get_environments(self) -> list[models.ImbiEnvironment]:
        """List environments defined for the organization."""
        return await self._cached(
            'environments/',
            lambda: self._list('environments/', models.ImbiEnvironment),
        )

    async def get_project_types(self) -> list[models.ImbiProjectType]:
        """List project types defined for the organization."""
        return await self._cached(
            'project-types/',
            lambda: self._list('project-types/', models.ImbiProjectType),
        )

    async def get_link_definitions(self) -> list[models.ImbiLinkDefinition]:
        """List link definitions defined for the organization."""
        return await self._cached(
            'link-definitions/',
            lambda: self._list('link-definitions/', models.ImbiLinkDefinition),
        )

    async def get_project(self, project_id: str) -> models.ImbiProject | None:
        """Fetch a single project by Nano-ID."""
        response = await self._request('GET', f'projects/{project_id}')
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return models.ImbiProject.model_validate(response.json())

    async def get_projects(
        self, include_archived: bool = False
    ) -> list[models.ImbiProject]:
        """List every project in the organization."""
        params: dict[str, typing.Any] = {}
        if include_archived:
            params['include_archived'] = 'true'
        response = await self._request(
            'GET', 'projects/', params=params or None
        )
        response.raise_for_status()
        projects = [
            models.ImbiProject.model_validate(entry)
            for entry in response.json()
        ]
        projects.sort(key=lambda p: p.slug)
        return projects

    async def get_projects_by_type(
        self, project_type_slug: str, include_archived: bool = False
    ) -> list[models.ImbiProject]:
        """List every project of a specific type slug in the organization."""
        params: dict[str, typing.Any] = {'project_type': project_type_slug}
        if include_archived:
            params['include_archived'] = 'true'
        response = await self._request('GET', 'projects/', params=params)
        response.raise_for_status()
        projects = [
            models.ImbiProject.model_validate(entry)
            for entry in response.json()
        ]
        projects.sort(key=lambda p: p.slug)
        return projects

    async def get_project_schema(
        self, project_id: str
    ) -> models.ImbiProjectSchema:
        """Return the merged blueprint schema for a project."""
        response = await self._request('GET', f'projects/{project_id}/schema')
        response.raise_for_status()
        return models.ImbiProjectSchema.model_validate(response.json())

    async def search_projects_by_github_url(
        self, github_url: str, include_archived: bool = False
    ) -> list[models.ImbiProject]:
        """Find projects whose ``github_link`` link matches ``github_url``.

        Comparison ignores scheme, case, trailing slashes, and a ``.git``
        suffix. Imbi has no server-side search endpoint, so this lists
        every project in the org and filters client-side. Cost is O(N)
        per call; cache results in the workflow when scanning many URLs.
        """
        normalized = normalize_repository_url(github_url)
        projects = await self.get_projects(include_archived=include_archived)
        return [
            project
            for project in projects
            if (link := project.links.get(self._config.github_link))
            and normalize_repository_url(link) == normalized
        ]

    # -- Project attribute writes ---------------------------------------

    async def get_project_attribute(
        self, project_id: str, name: str
    ) -> typing.Any:
        """Return the value of a blueprint-defined attribute, or None."""
        project = await self.get_project(project_id)
        if project is None:
            return None
        extras = project.model_extra or {}
        if name in extras:
            return extras[name]
        return getattr(project, name, None)

    async def set_project_attribute(
        self, project_id: str, name: str, value: typing.Any
    ) -> bool:
        """Set a blueprint-defined attribute via JSON Patch.

        Returns ``True`` when a PATCH was issued, ``False`` when the
        value already matched. ``value=None`` removes the attribute.
        """
        return await self.set_project_attributes(project_id, {name: value})

    async def set_project_attributes(
        self, project_id: str, attributes: dict[str, typing.Any]
    ) -> bool:
        """Patch one or more attributes in a single request."""
        if not attributes:
            return False
        project = await self.get_project(project_id)
        if project is None:
            raise ValueError(f'Project not found: {project_id}')
        extras = project.model_extra or {}

        ops: list[dict[str, typing.Any]] = []
        for name, value in attributes.items():
            path = f'/{name}'
            if path in _DOC_PATH_RESERVED:
                raise ValueError(
                    f'Attribute {name!r} is read-only on a project'
                )
            current = extras.get(name, getattr(project, name, None))
            op = _patch_op(path, current, value)
            if op is not None:
                ops.append(op)

        if not ops:
            return False
        await self._patch_project(project_id, ops)
        return True

    async def delete_project_attribute(
        self, project_id: str, name: str
    ) -> bool:
        """Remove a blueprint-defined attribute.

        Returns ``True`` if the attribute existed and was removed,
        ``False`` if it was already absent.
        """
        path = f'/{name}'
        if path in _DOC_PATH_RESERVED:
            raise ValueError(f'Attribute {name!r} is read-only on a project')
        project = await self.get_project(project_id)
        if project is None:
            raise ValueError(f'Project not found: {project_id}')
        extras = project.model_extra or {}
        if name not in extras and getattr(project, name, None) is None:
            return False
        await self._patch_project(project_id, [{'op': 'remove', 'path': path}])
        return True

    # -- Project relationship writes ------------------------------------

    async def add_project_document(
        self,
        project_id: str,
        title: str,
        content: str,
        tags: list[str] | None = None,
    ) -> models.ImbiDocument | broker.DryRunValue:
        """Attach a document to a project."""
        payload: dict[str, typing.Any] = {
            'title': title,
            'content': content,
            'tags': list(tags or []),
        }
        response = await self._request(
            'POST', f'projects/{project_id}/documents/', json=payload
        )
        response.raise_for_status()
        return http.answer(response, models.ImbiDocument)

    async def add_project_link(
        self, project_id: str, link_definition_slug: str, url: str
    ) -> bool:
        """Attach an external link to a project."""
        definitions = await self.get_link_definitions()
        slugs = {d.slug for d in definitions}
        if link_definition_slug not in slugs:
            raise ValueError(
                f'Unknown link definition slug: {link_definition_slug}'
            )
        project = await self.get_project(project_id)
        if project is None:
            raise ValueError(f'Project not found: {project_id}')
        current = project.links.get(link_definition_slug)
        normalized_current = (
            str(current).rstrip('/') if current is not None else None
        )
        op = _patch_op(
            f'/links/{link_definition_slug}',
            normalized_current,
            url.rstrip('/'),
        )
        if op is None:
            return False
        if op['op'] != 'remove':
            op['value'] = url
        await self._patch_project(project_id, [op])
        return True

    async def remove_project_link(
        self, project_id: str, link_definition_slug: str
    ) -> bool:
        """Remove an external link from a project."""
        project = await self.get_project(project_id)
        if project is None:
            raise ValueError(f'Project not found: {project_id}')
        if link_definition_slug not in project.links:
            return False
        await self._patch_project(
            project_id,
            [{'op': 'remove', 'path': f'/links/{link_definition_slug}'}],
        )
        return True

    async def set_project_types(
        self, project_id: str, slugs: list[str]
    ) -> bool:
        """Replace the project's type slugs.

        The PATCH document exposes types as ``project_type_slugs``
        (a deduplicated list of slugs); ``project_types`` on
        ``ProjectResponse`` is the materialized list of types.
        """
        if not slugs:
            raise ValueError('project must have at least one type slug')
        deduped = list(dict.fromkeys(slugs))
        project = await self.get_project(project_id)
        if project is None:
            raise ValueError(f'Project not found: {project_id}')
        current = [pt.slug for pt in project.project_types]
        if current == deduped:
            return False
        await self._patch_project(
            project_id,
            [
                {
                    'op': 'replace',
                    'path': '/project_type_slugs',
                    'value': deduped,
                }
            ],
        )
        return True

    async def set_project_environments(
        self, project_id: str, env_slugs: list[str]
    ) -> bool:
        """Replace the project's environments.

        Emits one PATCH op per env added or removed (vs the project's
        current set). Edge properties on existing environments are
        preserved by the API because we only touch the slugs that
        actually changed.
        """
        project = await self.get_project(project_id)
        if project is None:
            raise ValueError(f'Project not found: {project_id}')
        current = {env.slug for env in project.environments}
        desired = set(env_slugs)
        if current == desired:
            return False
        ops: list[dict[str, typing.Any]] = []
        for slug in sorted(desired - current):
            ops.append(
                {'op': 'add', 'path': f'/environments/{slug}', 'value': {}}
            )
        for slug in sorted(current - desired):
            ops.append({'op': 'remove', 'path': f'/environments/{slug}'})
        await self._patch_project(project_id, ops)
        return True

    # -- Low-level patch -------------------------------------------------

    async def _patch_project(
        self, project_id: str, operations: list[dict[str, typing.Any]]
    ) -> None:
        """Apply RFC 6902 operations to a project."""
        safe_ops = [
            {'op': op.get('op'), 'path': op.get('path')} for op in operations
        ]
        LOGGER.debug(
            'PATCH project %s with %d op(s): %s',
            project_id,
            len(operations),
            safe_ops,
        )
        response = await self._request(
            'PATCH', f'projects/{project_id}', json=operations
        )
        if response.status_code == 304:
            return
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError:
            LOGGER.error(
                'PATCH failed for project %s: HTTP %d',
                project_id,
                response.status_code,
            )
            raise
