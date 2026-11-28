"""The address pinning of :func:`imbi.common.llm.drivers.http_client`."""

import asyncio
import datetime
import pathlib
import socket
import ssl
import tempfile
import time
import typing
import unittest
from unittest import mock

import httpcore
import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509 import oid

from imbi.common.llm import drivers

HOST = 'gw.example.test'


def _resolver(*answers: str) -> typing.Callable[..., list[typing.Any]]:
    """A ``socket.getaddrinfo`` that gives one answer for each call; the
    last answer repeats."""
    calls = iter(answers)
    last = answers[-1]

    def resolve(*_: object, **__: object) -> list[typing.Any]:
        address = next(calls, last)
        return [(2, 1, 6, '', (address, 0))]

    return resolve


class PinningTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = mock.patch.dict(
            'os.environ', {drivers.ALLOW_PRIVATE_ENV: ''}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.connected: list[str] = []

        async def connect_tcp(
            _backend: object, host: str, *_: object, **__: object
        ) -> typing.NoReturn:
            self.connected.append(host)
            raise httpcore.ConnectError('test: no connection')

        patcher = mock.patch.object(
            httpcore.AnyIOBackend, 'connect_tcp', connect_tcp
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def get(self) -> None:
        url = f'https://{HOST}/v1/models'
        async with drivers.http_client(url=url) as client:
            await client.get(url)

    async def test_connects_to_the_checked_address(self) -> None:
        with (
            mock.patch('socket.getaddrinfo', _resolver('8.8.8.8')),
            self.assertRaises(httpx.ConnectError),
        ):
            await self.get()
        self.assertEqual(self.connected, ['8.8.8.8'])

    async def test_a_rebound_answer_does_not_reach_the_private_address(
        self,
    ) -> None:
        """The check before the call sees a public address. The DNS
        answer then changes to a private address: the connection checks
        the address that it connects to, so it never connects."""
        with mock.patch(
            'socket.getaddrinfo', _resolver('8.8.8.8', '10.0.0.1')
        ):
            await drivers.check_endpoint(f'https://{HOST}/v1')
            with self.assertRaises(drivers.UnsafeEndpoint):
                await self.get()
        self.assertEqual(self.connected, [])

    async def test_a_temporary_dns_failure_can_be_tried_again(self) -> None:
        """EAI_AGAIN is a connection error (retryable), not a refusal."""
        error = socket.gaierror(socket.EAI_AGAIN, 'try again')
        with (
            mock.patch('socket.getaddrinfo', side_effect=error),
            self.assertRaisesRegex(httpx.ConnectError, 'Cannot resolve'),
        ):
            await self.get()
        self.assertEqual(self.connected, [])

    async def test_the_lookup_has_the_connect_timeout(self) -> None:
        def slow(*_: object, **__: object) -> list[typing.Any]:
            time.sleep(1)
            return [(2, 1, 6, '', ('8.8.8.8', 0))]

        url = f'https://{HOST}/v1/models'
        with mock.patch('socket.getaddrinfo', slow):
            async with drivers.http_client(
                url=url, timeout=httpx.Timeout(5, connect=0.05)
            ) as client:
                with self.assertRaises(httpx.ConnectTimeout):
                    await client.get(url)
        self.assertEqual(self.connected, [])


def _certificate(directory: pathlib.Path) -> tuple[str, str]:
    """A self-signed certificate for :data:`HOST`; its files."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(oid.NameOID.COMMON_NAME, HOST)])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(HOST)]), critical=False
        )
        .add_extension(
            x509.BasicConstraints(ca=True, path_length=None), critical=True
        )
        .sign(key, hashes.SHA256())
    )
    cert_file = directory / 'cert.pem'
    key_file = directory / 'key.pem'
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return str(cert_file), str(key_file)


class TlsTestCase(unittest.IsolatedAsyncioTestCase):
    """The connection goes to the pinned address, and TLS still checks
    the certificate against the host name of the URL."""

    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        cert_file, key_file = _certificate(pathlib.Path(directory.name))
        server_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        server_context.load_cert_chain(cert_file, key_file)
        self.trust = ssl.create_default_context(cafile=cert_file)

        async def answer(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            head = await reader.readuntil(b'\r\n\r\n')
            host = next(
                line.split(b':', 1)[1].strip()
                for line in head.split(b'\r\n')
                if line.lower().startswith(b'host:')
            )
            writer.write(
                b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\n'
                b'Connection: close\r\n\r\n%s' % (len(host), host)
            )
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(
            answer, '127.0.0.1', 0, ssl=server_context
        )
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        self.port = server.sockets[0].getsockname()[1]
        # Each host name resolves to the server, and the check passes.
        patcher = mock.patch.object(
            drivers,
            'checked_addresses',
            mock.AsyncMock(return_value=['127.0.0.1']),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_the_certificate_of_the_host_name_is_accepted(
        self,
    ) -> None:
        async with drivers.http_client(
            url=f'https://{HOST}:{self.port}/', verify=self.trust
        ) as client:
            response = await client.get(f'https://{HOST}:{self.port}/')
        self.assertEqual(response.status_code, 200)
        # The request keeps its Host header.
        self.assertEqual(response.text, f'{HOST}:{self.port}')

    async def test_a_certificate_of_another_name_is_refused(self) -> None:
        async with drivers.http_client(
            url=f'https://{HOST}:{self.port}/', verify=self.trust
        ) as client:
            with self.assertRaisesRegex(
                httpx.ConnectError, 'CERTIFICATE_VERIFY_FAILED'
            ):
                await client.get(f'https://other.example.test:{self.port}/')


class VendorHostTestCase(unittest.TestCase):
    """A vendor host keeps the environment proxy; any other host is
    pinned and uses no proxy."""

    def pinned(self, url: str | None) -> bool:
        client = drivers.http_client(url=url)
        transport = client._transport  # pyright: ignore[reportPrivateUsage]
        return isinstance(
            transport,
            drivers._PinnedTransport,  # pyright: ignore[reportPrivateUsage]
        )

    def test_vendor_hosts_are_not_pinned(self) -> None:
        for url in (
            None,
            'https://api.anthropic.com',
            'https://api.openai.com/v1/models',
            'https://bedrock.us-east-1.amazonaws.com/foundation-models',
            'https://bedrock-runtime.eu-west-2.amazonaws.com/model/x',
            'https://aiplatform.googleapis.com/v1beta1/publishers',
            'https://us-central1-aiplatform.googleapis.com/v1/projects',
        ):
            with self.subTest(url=url):
                self.assertFalse(self.pinned(url))

    def test_other_hosts_are_pinned(self) -> None:
        for url in (
            'https://gateway.example.com/v1',
            'https://internal-lb.us-east-1.elb.amazonaws.com',
            'https://bedrock.us-east-1.amazonaws.com.evil.example',
            'https://api.anthropic.com.evil.example',
            'https://evil-aiplatform.googleapis.com.example',
        ):
            with self.subTest(url=url):
                self.assertTrue(self.pinned(url))

    def test_a_vendor_client_uses_the_environment_proxy(self) -> None:
        with mock.patch.dict(
            'os.environ',
            {
                'HTTPS_PROXY': 'http://proxy.example:3128',
                'NO_PROXY': '',
                'no_proxy': '',
            },
        ):
            client = drivers.http_client(url='https://api.anthropic.com')
        self.assertTrue(client._mounts)  # pyright: ignore[reportPrivateUsage]

    def test_the_pinned_transport_holds_the_pinned_backend(self) -> None:
        """An httpx upgrade that drops the pool override must fail here,
        not silently stop the pinning."""
        transport = drivers._PinnedTransport()  # pyright: ignore[reportPrivateUsage]
        pool = transport._pool  # pyright: ignore[reportPrivateUsage]
        self.assertIsInstance(
            pool._network_backend,  # pyright: ignore[reportPrivateUsage]
            drivers._PinnedBackend,  # pyright: ignore[reportPrivateUsage]
        )
