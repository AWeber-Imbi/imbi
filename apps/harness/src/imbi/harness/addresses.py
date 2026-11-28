"""The SSRF address rules of a call to an AI provider (ADR 0018).

Only the standard library. The agent runner (``imbi-harness``) does not
depend on imbi-common, so it keeps a byte-identical copy of this module
(``apps/harness/src/imbi/harness/addresses.py``). A harness test fails
when the two files differ: change both together.
"""

import collections.abc  # noqa: TC003, RUF100 - one copy, two ruff configs
import ipaddress
import socket
import typing

#: IPv6 prefixes that carry an IPv4 address to a translator or a
#: tunnel (NAT64, 6to4, Teredo). The IPv4 address inside can be
#: private, so they are refused whatever it is.
_TRANSLATED = tuple(
    ipaddress.IPv6Network(prefix)
    for prefix in ('64:ff9b::/96', '64:ff9b:1::/48', '2002::/16', '2001::/32')
)


class UnsafeEndpoint(ValueError):
    """Imbi does not call this address. The message is safe to show."""


def checked(
    host: str, found: collections.abc.Iterable[tuple[typing.Any, ...]]
) -> list[str]:
    """Return the addresses of ``found`` (the result of
    ``getaddrinfo(host, ...)``), after the check of each one.

    An address that is private, loopback, link-local (cloud metadata),
    unique-local, site-local, multicast, or not global for another
    reason, or that is in an IPv6 prefix that carries an IPv4 address,
    is refused.

    Raises:
        UnsafeEndpoint: An address is refused.

    """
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
        if (
            not address.is_global
            or address.is_multicast
            # fec0::/10 is global for ipaddress, but it is private.
            or (
                isinstance(address, ipaddress.IPv6Address)
                and address.is_site_local
            )
        ):
            raise UnsafeEndpoint(
                f'{host} is not a public address. Set '
                'IMBI_AI_ALLOW_PRIVATE_ENDPOINTS=true to call private '
                'addresses'
            )
        if text not in addresses:
            addresses.append(text)
    return addresses


def resolve(host: str, port: int) -> list[str]:
    """Resolve ``host`` one time and return its checked addresses
    (:func:`checked`). Blocking.

    Raises:
        UnsafeEndpoint: An address is refused, or the host does not
            resolve.

    """
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        raise UnsafeEndpoint(f'Cannot resolve {host}') from None
    return checked(host, found)
