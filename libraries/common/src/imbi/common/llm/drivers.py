"""Static catalog of the LLM provider drivers Imbi knows how to talk to.

Drivers are code, not graph nodes: adding one is a release, not a
backfill, and an ``AIProvider`` node exists only when an admin
configures one.  The catalog is what lets the admin UI render an
unconfigured driver as a "Set up" row and hide actions the driver does
not support.
"""

import asyncio
import ipaddress
import os
import re
import socket
import ssl
import typing
import urllib.parse
from collections import abc

import httpcore
import httpx
import pydantic

__all__ = [
    'ALLOW_PRIVATE_ENV',
    'DRIVERS',
    'DRIVERS_BY_SLUG',
    'DriverInfo',
    'UnsafeEndpoint',
    'check_endpoint',
    'check_location',
    'checked_addresses',
    'get_driver',
    'http_client',
    'resolve_base_url',
]


class DriverInfo(pydantic.BaseModel):
    """One entry in the static provider-driver catalog."""

    model_config = pydantic.ConfigDict(frozen=True)

    slug: str
    name: str
    description: str
    #: Endpoint used when a provider leaves ``base_url`` unset. ``None``
    #: for drivers that have no sensible default (``openai_compatible``)
    #: or that do not address a single HTTP endpoint (``bedrock``,
    #: ``vertex``).
    default_base_url: str | None = None
    #: The driver can authenticate from ambient cloud credentials, so a
    #: provider with no API key is still usable.
    supports_iam: bool = False
    #: Imbi can call the driver with the cloud credentials of its own
    #: process (Bedrock: SigV4 with the runtime IAM role).
    ambient_auth: bool = False
    #: ``base_url`` must be supplied when configuring this driver.
    requires_base_url: bool = False
    #: A model list can be pulled from the provider (see the
    #: ``/discover`` endpoint).
    supports_discovery: bool = False
    #: The model types (see ``AIModel.model_type``) this driver serves.
    model_types: tuple[typing.Literal['generative', 'decision'], ...] = (
        'generative',
    )
    #: lucide-react icon name for the admin UI.
    icon: str


#: The driver of the Anthropic API, the only driver that the assistant
#: and the Slack bot can call.
ANTHROPIC = 'anthropic'

DRIVERS: tuple[DriverInfo, ...] = (
    DriverInfo(
        slug='anthropic',
        name='Anthropic',
        description='Claude models served by the Anthropic API.',
        default_base_url='https://api.anthropic.com',
        supports_discovery=True,
        icon='Sparkles',
    ),
    DriverInfo(
        slug='openai',
        name='OpenAI',
        description='GPT models served by the OpenAI API.',
        default_base_url='https://api.openai.com/v1',
        supports_discovery=True,
        icon='Bot',
    ),
    DriverInfo(
        slug='openai_compatible',
        name='OpenAI-compatible',
        description=(
            'Any endpoint that implements the OpenAI chat-completions '
            'API, such as vLLM, Ollama, or a gateway. Agent tasks also '
            'need the Anthropic Messages API at the root of the URL, '
            'for example from LiteLLM.'
        ),
        requires_base_url=True,
        supports_discovery=True,
        icon='Server',
    ),
    DriverInfo(
        slug='bedrock',
        name='AWS Bedrock',
        description=(
            'Models served through AWS Bedrock, authenticated with an '
            'API key or the runtime IAM role.'
        ),
        supports_iam=True,
        ambient_auth=True,
        supports_discovery=True,
        icon='Cloud',
    ),
    DriverInfo(
        slug='vertex',
        name='Google Vertex AI',
        description='Models served through Google Cloud Vertex AI.',
        supports_iam=True,
        supports_discovery=True,
        icon='Cloud',
    ),
    DriverInfo(
        slug='typesafe',
        name='TypeSafe',
        description=(
            'System One decision models, such as Jev, that return typed '
            'judgments and probabilities instead of text.'
        ),
        default_base_url='https://api.typesafe.ai/v1',
        model_types=('decision',),
        icon='Scale',
    ),
)

DRIVERS_BY_SLUG: dict[str, DriverInfo] = {d.slug: d for d in DRIVERS}


def get_driver(slug: str) -> DriverInfo | None:
    """Return the catalog entry for ``slug``, or ``None`` if unknown."""
    return DRIVERS_BY_SLUG.get(slug)


def resolve_base_url(driver: str, base_url: str | None) -> str | None:
    """Return the endpoint a provider should call.

    The provider's own ``base_url`` wins; otherwise the driver default,
    which is ``None`` for drivers that have none.
    """
    if base_url:
        return base_url.rstrip('/')
    info = DRIVERS_BY_SLUG.get(driver)
    return info.default_base_url if info else None


#: The driver defaults: vendor endpoints, not set by an admin.
_DEFAULT_URLS = frozenset(
    d.default_base_url.rstrip('/') for d in DRIVERS if d.default_base_url
)

#: ``region`` and ``project_id`` become part of a host name or a path.
#: Only these shapes are allowed, so that a value cannot send the
#: credential to a different host.
_AWS_REGION = re.compile(r'[a-z]{2}(-gov|-iso[a-z]*)?-[a-z]+-\d+')
_GCP_REGION = re.compile(r'global|[a-z]+-[a-z]+\d+')
_GCP_PROJECT = re.compile(r'[a-z][a-z0-9-]{4,28}[a-z0-9]')


def check_location(
    driver: str, region: str | None, project_id: str | None
) -> None:
    """Make sure that ``region`` and ``project_id`` are safe in a URL.

    Raises:
        ValueError: A value has an incorrect shape for ``driver``.

    """
    if driver == 'bedrock' and region and not _AWS_REGION.fullmatch(region):
        raise ValueError(f'{region!r} is not a valid AWS region')
    if driver != 'vertex':
        return
    if region and not _GCP_REGION.fullmatch(region):
        raise ValueError(f'{region!r} is not a valid Google Cloud region')
    if project_id and not _GCP_PROJECT.fullmatch(project_id):
        raise ValueError(
            f'{project_id!r} is not a valid Google Cloud project ID'
        )


#: ``true`` lets a provider base URL resolve to an address that is not
#: public, for example an in-cluster gateway.
ALLOW_PRIVATE_ENV = 'IMBI_AI_ALLOW_PRIVATE_ENDPOINTS'


#: IPv6 prefixes that carry an IPv4 address to a translator or a
#: tunnel (NAT64, 6to4, Teredo). The IPv4 address inside can be
#: private, so they are refused whatever it is.
_TRANSLATED = tuple(
    ipaddress.IPv6Network(prefix)
    for prefix in ('64:ff9b::/96', '64:ff9b:1::/48', '2002::/16', '2001::/32')
)


class UnsafeEndpoint(ValueError):
    """Imbi does not call this base URL. The message is safe to show."""


def _allow_private() -> bool:
    return os.environ.get(ALLOW_PRIVATE_ENV, '').lower() == 'true'


async def checked_addresses(host: str) -> list[str]:
    """Resolve ``host`` one time and return its addresses, after the
    SSRF check of each one.

    An address that is private, loopback, link-local (cloud metadata),
    unique-local, multicast, or not global for another reason, or that
    is in an IPv6 prefix that carries an IPv4 address, is refused.

    Raises:
        UnsafeEndpoint: An address is refused, or the host does not
            resolve.

    """
    try:
        found = await asyncio.get_running_loop().getaddrinfo(
            host, None, type=socket.SOCK_STREAM
        )
    except OSError:
        raise UnsafeEndpoint(f'Cannot resolve {host}') from None
    addresses: list[str] = []
    for *_, sockaddr in found:
        text = str(sockaddr[0]).partition('%')[0]
        address = ipaddress.ip_address(text)
        if isinstance(address, ipaddress.IPv6Address):
            if any(address in prefix for prefix in _TRANSLATED):
                raise UnsafeEndpoint(
                    f'{host} is an IPv6 address that carries an IPv4 '
                    'address (NAT64, 6to4, or Teredo)'
                )
            if address.ipv4_mapped:
                address = address.ipv4_mapped
        if not address.is_global or address.is_multicast:
            raise UnsafeEndpoint(
                f'{host} is not a public address. Set {ALLOW_PRIVATE_ENV}='
                'true to call private addresses'
            )
        if text not in addresses:
            addresses.append(text)
    return addresses


class _PinnedBackend(httpcore.AsyncNetworkBackend):
    """Connect to an address that :func:`checked_addresses` gave for
    the host, from the same lookup (no DNS rebinding).

    The connection keeps the host name: httpcore sends it as the TLS
    server name and checks the certificate against it, and the
    request keeps its ``Host`` header.
    """

    def __init__(self) -> None:
        self._backend = httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 - httpcore API
        local_address: str | None = None,
        socket_options: abc.Iterable[typing.Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        addresses = (
            [host] if _allow_private() else await checked_addresses(host)
        )
        error: Exception | None = None
        for address in addresses:
            try:
                return await self._backend.connect_tcp(
                    address, port, timeout, local_address, socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                error = exc
        raise error or httpcore.ConnectError(f'No address for {host}')

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109 - httpcore API
        socket_options: abc.Iterable[typing.Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError('A provider call uses no Unix socket')

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


class _PinnedTransport(httpx.AsyncHTTPTransport):
    """An httpx transport with :class:`_PinnedBackend`. httpx takes no
    network backend, so the pool is made again with one (httpx 0.28)."""

    def __init__(self, verify: ssl.SSLContext | bool = True) -> None:
        super().__init__()
        limits = httpx.Limits()
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(verify=verify),
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            network_backend=_PinnedBackend(),
        )


def http_client(
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    verify: ssl.SSLContext | bool = True,
    **kwargs: typing.Any,
) -> httpx.AsyncClient:
    """The HTTP client of a call to a provider.

    Each connection resolves its host one time, checks each address
    (:func:`checked_addresses`), and connects to a checked address. It
    follows no redirect. It uses no proxy from the environment: a proxy
    would resolve the host itself. ``transport`` replaces all of this
    (a test seam).
    """
    return httpx.AsyncClient(
        follow_redirects=False,
        trust_env=False,
        transport=transport or _PinnedTransport(verify),
        **kwargs,
    )


async def check_endpoint(base_url: str | None) -> None:
    """Refuse a base URL whose host is not a public address (SSRF),
    before a call: :func:`checked_addresses`. A driver default is not
    checked, and :data:`ALLOW_PRIVATE_ENV` turns the check off.

    A provider call itself needs no check first: :func:`http_client`
    checks the address that it connects to. This is for a call that
    imbi-api does not make itself, such as the model calls of an agent
    runner.

    Raises:
        UnsafeEndpoint: The host is not public, or does not resolve.

    """
    if not base_url or base_url.rstrip('/') in _DEFAULT_URLS:
        return
    if _allow_private():
        return
    host = urllib.parse.urlsplit(base_url).hostname
    if not host:
        raise UnsafeEndpoint('The base URL has no host')
    await checked_addresses(host)
