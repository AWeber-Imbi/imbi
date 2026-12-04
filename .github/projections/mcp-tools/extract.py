"""Extractor for the "mcp-tools" projection.

Lists the MCP tool name of each imbi-api route, as imbi-mcp names it.
Agents store tool names (``imbi.<tool>``), so a renamed route function,
router prefix or operation id breaks every agent that uses the old name;
this projection shows it as a modified route. It builds the app from the
examined revision's sources and lists the tools with fastmcp, so it needs
the workspace's dependencies installed (``uv sync``) in the checkout
that the runner names, which can differ from the examined revision.
"""

import asyncio
import os
import pathlib
import site
import sys
import tomllib

from projections import request, result

ROOT = pathlib.Path(request.root)
CHECKOUT = pathlib.Path(request.checkout or request.root)
SOURCES = ('apps/api/src', 'libraries/common/src', 'libraries/swarm/src')
#: The packages that name the tools; the installed ones name both
#: revisions, so a change of version is shown on its own.
NAMING = ('fastapi', 'fastmcp')

# Deployments mount the API under /api, which is part of every tool name.
os.environ['IMBI_API_URL'] = 'http://localhost/api'

version = f'python{sys.version_info.major}.{sys.version_info.minor}'
site.addsitedir(str(CHECKOUT / '.venv' / 'lib' / version / 'site-packages'))
# The examined revision, not the installed checkout, must supply the code.
sys.path[:0] = [str(ROOT / source) for source in SOURCES]

import fastmcp  # noqa: E402
import httpx2  # noqa: E402

from imbi.api import app  # noqa: E402
from imbi.common.mcp import (  # noqa: E402
    exclude_non_ai_tools,
    excluded_route_maps,
)


async def tools() -> list[fastmcp.tools.Tool]:
    spec = app.create_app().openapi()
    server = fastmcp.FastMCP.from_openapi(
        openapi_spec=spec,
        client=httpx2.AsyncClient(base_url='http://localhost'),
        route_maps=excluded_route_maps(spec),
        route_map_fn=exclude_non_ai_tools,
    )
    return await server.list_tools()


entities = {}
for tool in asyncio.run(tools()):
    route = tool._route
    key = f'{route.method.upper()} {route.path}'
    entities[f'route:{key}'] = {
        'kind': 'route',
        'label': key,
        'data': {'signature': tool.name},
    }

lock = tomllib.loads((ROOT / 'uv.lock').read_text())
for package in lock['package']:
    if package['name'] in NAMING:
        entities[f'package:{package["name"]}'] = {
            'kind': 'package',
            'label': package['name'],
            'data': {'signature': package['version']},
        }

result(entities=entities, schema='api/v0')
