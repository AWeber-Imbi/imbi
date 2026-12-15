"""Tests for ticket attachments: files in S3, ``Upload`` nodes in the
graph, and events on the ticket."""

import typing
from collections import abc
from unittest import mock

import httpx
from botocore import (  # pyright: ignore[reportMissingTypeStubs]
    exceptions as botocore_exceptions,
)

from apps.api.tests.endpoints import test_agent_task_relations
from imbi.api import models, orphan_purge, settings
from imbi.api.auth import permissions
from imbi.api.storage.dependencies import _get_storage_client
from imbi.api.tickets import Actor


class MemoryStorage:
    """The S3 calls of the routes, in memory."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    async def upload(
        self, key: str, data: typing.BinaryIO, _content_type: str
    ) -> None:
        self.objects[key] = data.read()

    async def stream(self, key: str) -> abc.AsyncGenerator[bytes]:
        if key not in self.objects:
            raise botocore_exceptions.ClientError(
                {'Error': {'Code': 'NoSuchKey'}}, 'GetObject'
            )
        for byte in self.objects[key]:
            yield bytes([byte])

    async def delete_many(self, keys: abc.Sequence[str]) -> None:
        for key in keys:
            self.objects.pop(key, None)


class AttachmentTests(test_agent_task_relations.RelationTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.storage = MemoryStorage()
        overrides = self.test_app.dependency_overrides
        overrides[_get_storage_client] = lambda: self.storage
        # The file route also accepts the access cookie.
        overrides[permissions.get_current_user_cookie_fallback] = overrides[
            permissions.get_current_user
        ]
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (u:Upload) WHERE u.org_id = {org} DELETE u RETURN 1 AS ok',
            {'org': self.org},
            ['ok'],
        )

    async def attach(
        self,
        name: str = 'app.log',
        data: bytes = b'boom',
        content_type: str = 'text/plain',
        short_id: str = 'T-1',
    ) -> httpx.Response:
        return await self.client.post(
            self.url(f'{short_id}/attachments'),
            files={'file': (name, data, content_type)},
        )

    async def attached(self, **kwargs: typing.Any) -> str:
        response = await self.attach(**kwargs)
        self.assertEqual(response.status_code, 201, response.text)
        return str(response.json()['id'])

    async def names(self, short_id: str = 'T-1') -> list[str]:
        response = await self.client.get(self.url(f'{short_id}/attachments'))
        self.assertEqual(response.status_code, 200, response.text)
        return [a['filename'] for a in response.json()]

    async def set_owner(self, owner: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET owner = %s'
                " WHERE organization_id = %s AND short_id = 'T-1'",
                (owner, self.org),
            )

    async def test_attach_read_and_remove(self) -> None:
        first = await self.attached()
        await self.attached(name='b.txt')
        self.assertEqual(await self.names(), ['app.log', 'b.txt'])
        self.assertIn(
            f'organizations/{self.org}/tickets/T-1/attachments/{first}/app.log',
            self.storage.objects,
        )
        self.assertEqual(await self.names('T-2'), [])
        response = await self.client.get(self.url(f'T-1/attachments/{first}'))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.content, b'boom')
        # Another ticket does not serve it or remove it.
        for method in ('GET', 'DELETE'):
            response = await self.client.request(
                method, self.url(f'T-2/attachments/{first}')
            )
            self.assertEqual(response.status_code, 404, response.text)
        response = await self.delete(f'T-1/attachments/{first}')
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(await self.names(), ['b.txt'])
        self.assertEqual(len(self.storage.objects), 1)
        events = [
            (e['type'], e['payload']['filename'], e['actor_id'])
            for e in await self.events('T-1')
            if e['type'].startswith('attachment.')
        ]
        self.assertEqual(
            events,
            [
                ('attachment.added', 'app.log', self.email),
                ('attachment.added', 'b.txt', self.email),
                ('attachment.removed', 'app.log', self.email),
            ],
        )

    async def test_only_safe_types_open_in_the_browser(self) -> None:
        for content_type, disposition in (
            ('image/png', 'inline'),
            ('application/pdf', 'inline'),
            ('image/svg+xml', 'attachment'),
            ('text/html', 'attachment'),
            ('application/octet-stream', 'attachment'),
        ):
            with self.subTest(content_type=content_type):
                upload = await self.attached(
                    name='a; b=é.x', content_type=content_type
                )
                response = await self.client.get(
                    self.url(f'T-1/attachments/{upload}')
                )
                headers = response.headers
                self.assertEqual(
                    headers['content-disposition'],
                    f"{disposition}; filename*=UTF-8''a%3B%20b%3D%C3%A9.x",
                )
                self.assertEqual(headers['x-content-type-options'], 'nosniff')
                self.assertEqual(
                    'sandbox' in headers.get('content-security-policy', ''),
                    disposition == 'attachment',
                )

    async def test_upload_routes_do_not_find_it(self) -> None:
        self.permissions |= {'upload:read', 'upload:delete'}
        upload = await self.attached()
        base = f'/organizations/{self.org}/uploads/'
        response = await self.client.get(base)
        self.assertEqual(response.json(), [])
        for method, path in (
            ('GET', upload),
            ('GET', f'{upload}/meta'),
            ('DELETE', upload),
        ):
            with self.subTest(method=method, path=path):
                response = await self.client.request(method, base + path)
                self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(await self.names(), ['app.log'])

    async def test_who_can_attach(self) -> None:
        upload = await self.attached()
        self.permissions -= {'ticket:manage', 'agent_task:manage'}
        await self.attached()  # the owner
        await self.set_owner('other@example.com')
        self.assertEqual((await self.attach()).status_code, 403)
        response = await self.delete(f'T-1/attachments/{upload}')
        self.assertEqual(response.status_code, 403, response.text)
        # Reading needs ticket:read only.
        path = self.url(f'T-1/attachments/{upload}')
        self.assertEqual((await self.client.get(path)).status_code, 200)
        self.permissions -= {'ticket:read', 'agent_task:read'}
        self.assertEqual((await self.client.get(path)).status_code, 403)

    async def test_empty_and_missing_content(self) -> None:
        path = self.url(f'T-1/attachments/{await self.attached(data=b"")}')
        response = await self.client.get(path)
        self.assertEqual((response.status_code, response.content), (200, b''))
        self.storage.objects.clear()
        self.assertEqual((await self.client.get(path)).status_code, 404)

    async def test_not_in_the_activity_of_the_user(self) -> None:
        self.permissions.add('user:read')
        await self.attached()
        response = await self.client.get(f'/users/{self.email}/activity')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn('app.log', response.text)

    async def test_refusals(self) -> None:
        response = await self.attach(short_id='T-99')
        self.assertEqual(response.status_code, 404, response.text)
        with mock.patch.object(
            settings.get_storage_settings(), 'max_file_size', 3
        ):
            response = await self.attach()
        self.assertEqual(response.status_code, 400, response.text)
        await self.archive('T-1')
        response = await self.attach()
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'task_archived')
        self.assertEqual(self.storage.objects, {})

    async def test_ticket_gone_during_the_upload_leaves_no_file(self) -> None:
        async def gone(*args: typing.Any) -> None:
            await self.archive('T-1')
            await real(*args)

        real = self.store.attachment_event
        with mock.patch.object(self.store, 'attachment_event', gone):
            response = await self.attach()
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.storage.objects, {})
        self.assertEqual(await self.names(), [])

    async def test_archive_during_a_removal_keeps_the_file(self) -> None:
        async def archived(*args: typing.Any) -> None:
            await self.archive('T-1')
            await real(*args)

        path = self.url(f'T-1/attachments/{await self.attached()}')
        real = self.store.attachment_event
        with mock.patch.object(self.store, 'attachment_event', archived):
            response = await self.client.delete(path)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(len(self.storage.objects), 1)
        self.assertEqual(await self.names(), ['app.log'])

    async def test_orphan_purge_finds_files_of_a_deleted_ticket(self) -> None:
        gone = await self.attached()
        kept = await self.attached(short_id='T-2')
        found = await orphan_purge._unlinked_uploads(self.graph)
        self.assertFalse({gone, kept} & found.keys())
        await self.archive('T-1')
        await self.store.delete(
            self.org, 'T-1', Actor('human', self.email, 'web')
        )
        found = await orphan_purge._unlinked_uploads(self.graph)
        self.assertIn(gone, found)
        self.assertNotIn(kept, found)
        self.assertIsInstance(found[gone], models.Upload)
