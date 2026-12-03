import http
import json
import logging
import os
import pathlib
import sys
import typing
import unittest
from unittest import mock

import httpx
import yarl

from imbi.swarm import hooks, models
from imbi.swarm.clients import http as ia_http

LOGGER = logging.getLogger(__name__)

HTTP_HEADERS = {'Content-Type': 'application/json'}


class AsyncTestCase(unittest.IsolatedAsyncioTestCase):
    TEST_DATA = pathlib.Path(__file__).parent / 'data'

    def setUp(self) -> None:
        super().setUp()
        self.http_client_transport = httpx.MockTransport(
            self._handle_mock_request
        )
        self.http_mock_transport_alt_file: pathlib.Path | None = None
        self.http_client_side_effect: httpx.Response | None = None
        self.instance: ia_http.HTTPClient | None = None

    async def asyncTearDown(self) -> None:
        # Ensure no residual mock behaviour leaks into the next test.
        self.http_client_side_effect = None
        self.http_mock_transport_alt_file = None
        await super().asyncTearDown()

    def _handle_mock_request(self, request: httpx.Request) -> httpx.Response:
        if self.http_client_side_effect is not None:
            if isinstance(self.http_client_side_effect, httpx.Response):
                return self.http_client_side_effect
            raise self.http_client_side_effect
        url = request.url
        if isinstance(self.instance, ia_http.HTTPClient):
            url = yarl.URL(self.instance.base_url)
        new_request = httpx.Request(
            method=request.method,
            url=httpx.URL(
                scheme=url.scheme,
                host=url.host,
                port=url.port,
                path=request.url.path,
                query=request.url.query,
                fragment=request.url.fragment,
            ),
            headers=request.headers,
            content=request.content,
            stream=request.stream,
            extensions=request.extensions,
        )
        if (
            self.http_mock_transport_alt_file
            and self.http_mock_transport_alt_file.exists()
        ):
            path = self.http_mock_transport_alt_file
        else:
            path = f'{request.url.path[1:].rstrip("/")}.json'
        file = self.TEST_DATA.joinpath(path)
        if not file.exists():
            LOGGER.debug('No mock data for %s', request.url.path[1:])
            return httpx.Response(
                http.HTTPStatus.NOT_FOUND,
                request=new_request,
                content='',
                headers=HTTP_HEADERS,
            )
        with self.TEST_DATA.joinpath(file).open() as f:
            return httpx.Response(
                http.HTTPStatus.OK,
                content=f.read(),
                request=new_request,
                headers=HTTP_HEADERS,
            )

    def _load_test_data(self, path: str) -> dict[str, typing.Any]:
        with self.TEST_DATA.joinpath(path).open() as f:
            return json.load(f)


def isolated_git_env(
    **variables: str,
) -> mock._patch_dict:
    """Patch ``os.environ`` for real git commands in a test.

    Remove the inherited ``GIT_*`` variables (a git hook sets
    ``GIT_DIR``) and do not read the user and system configuration
    (commit signing, the default branch). Add ``variables``.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env |= {'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}
    return mock.patch.dict(os.environ, env | variables, clear=True)


class TestEnvMixin:
    @classmethod
    def setUpClass(cls) -> None:
        path = pathlib.Path(__file__).parent / '../build/test.env'
        if not path.exists():
            sys.stderr.write('Failed to find test.env file\n')
            return
        with path.open('r') as f:
            for line in f:
                line = line.removeprefix('export ')
                name, _, value = line.strip().partition('=')
                os.environ[name.upper()] = value


class StubBroker:
    """A broker for tests: HTTP goes to a mock transport; git is recorded."""

    def __init__(
        self, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._transport = transport
        self.pushes: list[tuple[pathlib.Path, str, str]] = []
        self.deleted: list[str] = []

    def transport(self) -> httpx.AsyncBaseTransport:
        return self._transport or httpx.MockTransport(
            lambda _request: httpx.Response(http.HTTPStatus.NOT_FOUND)
        )

    async def push(
        self, repository: pathlib.Path, branch: str, commit: str
    ) -> None:
        self.pushes.append((repository, branch, commit))
        await self._report('push')

    async def delete_branch(self, branch: str) -> None:
        self.deleted.append(branch)
        await self._report('delete-branch')

    @staticmethod
    async def _report(operation: str) -> None:
        # As UnixSocketBroker, which reports through broker.report_write.
        await hooks.emit(
            models.ProjectEventKind.external_write,
            method='POST',
            url=f'http://broker/git/{operation}',
        )


def configuration(**kwargs: typing.Any) -> models.Configuration:
    """Return a ``Configuration`` with test defaults for required fields."""
    kwargs.setdefault(
        'model',
        models.ModelConfiguration(
            base_url='http://model-proxy', model='claude-test'
        ),
    )
    kwargs.setdefault('imbi', models.ImbiConfiguration(organization='test'))
    kwargs.setdefault('broker', StubBroker())
    return models.Configuration(**kwargs)
