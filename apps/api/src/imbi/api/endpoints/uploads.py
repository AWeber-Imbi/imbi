"""Upload CRUD endpoints.

Each upload belongs to one organization (``Upload.org_id``). The routes
are at ``/organizations/{org_slug}/uploads``: :data:`uploads_router` is
in ``org_router``, and :data:`upload_files_router`, which serves the
file and the thumbnail, has its own membership check that also accepts
the access cookie (``<img>`` requests send no ``Authorization``
header). An upload of another organization is not found (404).

A ticket attachment is an upload too (``Upload.ticket_id``), but these
routes do not find it: the attachment routes of the ticket, with the
``ticket:*`` permissions, serve it.
"""

import contextlib
import datetime
import logging
import re
import typing
import urllib.parse
import uuid
from collections import abc

import fastapi
from botocore import (  # pyright: ignore[reportMissingTypeStubs]
    exceptions as botocore_exceptions,
)

from imbi.api import models, settings, storage, upload_orgs
from imbi.api.auth import organizations as org_auth
from imbi.api.auth import permissions
from imbi.api.storage import thumbnails, validation
from imbi.common import graph

LOGGER = logging.getLogger(__name__)

# Chars safe to embed in an S3 key path segment without URL-encoding
# surprises or directory-escape tricks. Everything else collapses to a
# single hyphen; a totally empty result falls back to ``'file'`` so the
# upload still resolves through the read endpoints.
_S3_KEY_SAFE_RE = re.compile(r'[^A-Za-z0-9._-]+')


def _safe_s3_basename(filename: str) -> str:
    cleaned = _S3_KEY_SAFE_RE.sub('-', filename).strip('.-') or 'file'
    return cleaned[:128]


uploads_router = fastapi.APIRouter(tags=['Uploads'])
upload_files_router = fastapi.APIRouter(tags=['Uploads'])

CookieMemberOrgId = typing.Annotated[
    str, fastapi.Depends(org_auth.cookie_member_org_id)
]


_SERVE_HEADERS = {
    'Cache-Control': 'private, max-age=3600',
    'X-Content-Type-Options': 'nosniff',
}

# SVG can carry script. The sandbox keeps it inert when the file is
# opened directly in the app's origin; <img> never runs it anyway.
_SVG_CSP = (
    "default-src 'none'; img-src data:; style-src 'unsafe-inline'; sandbox"
)


#: The types of an attachment that the browser can show.
_INLINE_TYPES = frozenset(
    {
        'application/pdf',
        'image/gif',
        'image/jpeg',
        'image/png',
        'image/webp',
    }
)


def _serve_headers(content_type: str) -> dict[str, str]:
    if content_type.split(';')[0].strip().lower() == 'image/svg+xml':
        return {**_SERVE_HEADERS, 'Content-Security-Policy': _SVG_CSP}
    return dict(_SERVE_HEADERS)


@contextlib.contextmanager
def _object_errors(name: str) -> abc.Generator[None]:
    """Map a missing S3 object to a 404 that names it."""
    try:
        yield
    except botocore_exceptions.ClientError as err:  # pyright: ignore[reportMissingTypeStubs]
        resp = typing.cast(
            dict[str, typing.Any],
            err.response,  # pyright: ignore[reportUnknownMemberType]
        )
        if resp.get('Error', {}).get('Code') == 'NoSuchKey':
            raise fastapi.HTTPException(
                status_code=404, detail=f'{name} not found'
            ) from err
        raise


async def find_upload(
    db: graph.Graph, org_id: str, upload_id: str, ticket_id: str | None = None
) -> models.Upload:
    """Return the upload of the organization: an attachment of the ticket
    ``ticket_id``, or, without it, an upload that no ticket has.

    Raises:
        404: No such upload.

    """
    for upload in await db.match(
        models.Upload, {'id': upload_id, 'org_id': org_id}
    ):
        if upload.ticket_id == ticket_id:
            return upload
    raise fastapi.HTTPException(
        status_code=404, detail=f'Upload {upload_id!r} not found'
    )


async def _save_upload(
    db: graph.Graph,
    storage_client: storage.StorageClient,
    upload: models.Upload,
) -> None:
    """Make the node of an upload; delete its S3 objects on a failure."""
    try:
        await db.merge(upload, match_on=['id'])
    except Exception:
        LOGGER.exception(
            'Failed to save upload metadata for %s, rolling back S3 objects',
            upload.id,
        )
        await storage_client.delete_many(
            [key for key in (upload.s3_key, upload.thumbnail_s3_key) if key]
        )
        raise
    LOGGER.info(
        'Upload %s created by %s (%s, %d bytes)',
        upload.id,
        upload.uploaded_by,
        upload.content_type,
        upload.size,
    )


async def store_attachment(
    file: fastapi.UploadFile,
    storage_client: storage.StorageClient,
    db: graph.Graph,
    org_id: str,
    ticket_id: str,
    short_id: str,
    uploaded_by: str,
) -> models.Upload:
    """Put a file of any type in S3 and make its ``Upload`` node.

    The type is not checked: :func:`serve_attachment` keeps the browser
    from running the file.

    Raises:
        400: The file is too large.

    """
    size = file.size or 0
    limit = settings.get_storage_settings().max_file_size
    if size > limit:
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'File size {size} bytes exceeds maximum of {limit} bytes',
        )
    upload_id = str(uuid.uuid4())
    filename = file.filename or 'unnamed'
    upload = models.Upload(
        id=upload_id,
        org_id=org_id,
        ticket_id=ticket_id,
        filename=filename,
        content_type=file.content_type or 'application/octet-stream',
        size=size,
        s3_key=(
            f'organizations/{org_id}/tickets/{short_id}/attachments/'
            f'{upload_id}/{_safe_s3_basename(filename)}'
        ),
        uploaded_by=uploaded_by,
        created_at=datetime.datetime.now(datetime.UTC),
    )
    await storage_client.upload(upload.s3_key, file.file, upload.content_type)
    await _save_upload(db, storage_client, upload)
    return upload


async def serve_attachment(
    storage_client: storage.StorageClient, upload: models.Upload
) -> fastapi.responses.StreamingResponse:
    """Stream an attachment, which can be of any type.

    Only a raster image or a PDF opens in the browser. Every other type
    downloads, and the sandbox keeps it inert, so that an HTML or SVG
    file cannot run script in the app's origin.

    Raises:
        404: S3 does not have the file.

    """
    chunks = storage_client.stream(upload.s3_key)
    # The first read opens the object, so a missing one is still a 404.
    with _object_errors(f'Attachment {upload.id!r} content'):
        first = await anext(chunks, b'')

    async def content() -> abc.AsyncGenerator[bytes]:
        yield first
        async for chunk in chunks:
            yield chunk

    inline = upload.content_type in _INLINE_TYPES
    name = urllib.parse.quote(upload.filename, safe='')
    return fastapi.responses.StreamingResponse(
        content(),
        media_type=upload.content_type,
        headers={
            **_SERVE_HEADERS,
            **({} if inline else {'Content-Security-Policy': _SVG_CSP}),
            'Content-Disposition': (
                f'{"inline" if inline else "attachment"};'
                f" filename*=UTF-8''{name}"
            ),
            'Content-Length': str(upload.size),
        },
    )


class UploadResponse(typing.TypedDict):
    """Response body for upload metadata."""

    id: str
    filename: str
    content_type: str
    size: int
    has_thumbnail: bool
    uploaded_by: str
    created_at: str


def _upload_response(upload: models.Upload) -> UploadResponse:
    """Convert an Upload model to a response dict."""
    return UploadResponse(
        id=upload.id,
        filename=upload.filename,
        content_type=upload.content_type,
        size=upload.size,
        has_thumbnail=upload.has_thumbnail,
        uploaded_by=upload.uploaded_by,
        created_at=upload.created_at.isoformat(),
    )


@uploads_router.post('/', status_code=201)
async def create_upload(
    file: fastapi.UploadFile,
    storage_client: storage.InjectStorageClient,
    db: graph.Pool,
    org_id: org_auth.MemberOrgId,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('upload:create')),
    ],
) -> UploadResponse:
    """Upload a file.

    Accepts a multipart file upload, validates the content type and
    size, stores the file in S3, generates a thumbnail for raster
    images, and creates an Upload node in the graph.

    Returns:
        Upload metadata including the generated ID.

    Raises:
        400: If the file fails validation.
        401: Not authenticated.
        403: Missing ``upload:create`` permission.

    """
    data = await file.read()
    content_type = file.content_type or 'application/octet-stream'
    filename = file.filename or 'unnamed'

    storage_settings = settings.get_storage_settings()

    try:
        validation.validate_upload(
            data,
            content_type,
            storage_settings,
        )
    except validation.UploadValidationError as err:
        raise fastapi.HTTPException(
            status_code=400,
            detail=str(err),
        ) from err

    upload_id = str(uuid.uuid4())
    prefix = f'organizations/{org_id}/uploads/{upload_id}'
    s3_key = f'{prefix}/{_safe_s3_basename(filename)}'

    # Upload original file
    await storage_client.upload(s3_key, data, content_type)

    # Generate thumbnail if applicable
    has_thumbnail = False
    thumbnail_s3_key: str | None = None
    if thumbnails.can_thumbnail(content_type):
        try:
            thumb_data = await thumbnails.generate_thumbnail(
                data,
                storage_settings,
            )
            thumbnail_s3_key = f'{prefix}/thumbnail.webp'
            await storage_client.upload(
                thumbnail_s3_key,
                thumb_data,
                'image/webp',
            )
            has_thumbnail = True
        except Exception:
            LOGGER.exception(
                'Failed to generate thumbnail for %s',
                upload_id,
            )

    # Create graph node
    upload_model = models.Upload(
        id=upload_id,
        org_id=org_id,
        filename=filename,
        content_type=content_type,
        size=len(data),
        s3_key=s3_key,
        has_thumbnail=has_thumbnail,
        thumbnail_s3_key=thumbnail_s3_key,
        uploaded_by=auth.principal_name,
        created_at=datetime.datetime.now(datetime.UTC),
    )

    await _save_upload(db, storage_client, upload_model)
    return _upload_response(upload_model)


@uploads_router.get('/')
async def list_uploads(
    db: graph.Pool,
    org_id: org_auth.MemberOrgId,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('upload:read')),
    ],
    content_type: str | None = None,
    uploaded_by: str | None = None,
) -> list[UploadResponse]:
    """List uploads with optional filters.

    Parameters:
        content_type: Filter by MIME type.
        uploaded_by: Filter by uploader email.

    Returns:
        List of upload metadata records.

    """
    parameters: dict[str, typing.Any] = {'org_id': org_id}
    if content_type is not None:
        parameters['content_type'] = content_type
    if uploaded_by is not None:
        parameters['uploaded_by'] = uploaded_by

    uploads = await db.match(
        models.Upload,
        parameters,
        order_by='created_at',
    )
    return [_upload_response(u) for u in uploads if u.ticket_id is None]


@upload_files_router.get('/{upload_id}')
async def get_upload(
    upload_id: str,
    storage_client: storage.InjectStorageClient,
    db: graph.Pool,
    org_id: CookieMemberOrgId,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('upload:read', allow_cookie=True)
        ),
    ],
) -> fastapi.responses.Response:
    """Serve the uploaded file.

    Pulls the file through from S3 and serves it directly.

    Returns:
        The file content with appropriate content type.

    Raises:
        404: If the upload does not exist.

    """
    upload = await find_upload(db, org_id, upload_id)

    with _object_errors(f'Upload {upload_id!r} content'):
        data = await storage_client.download(upload.s3_key)
    return fastapi.responses.Response(
        content=data,
        media_type=upload.content_type,
        headers=_serve_headers(upload.content_type),
    )


@uploads_router.get('/{upload_id}/meta')
async def get_upload_meta(
    upload_id: str,
    db: graph.Pool,
    org_id: org_auth.MemberOrgId,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('upload:read')),
    ],
) -> UploadResponse:
    """Return upload metadata as JSON.

    Raises:
        404: If the upload does not exist.

    """
    upload = await find_upload(db, org_id, upload_id)
    return _upload_response(upload)


@upload_files_router.get('/{upload_id}/thumbnail')
async def get_upload_thumbnail(
    upload_id: str,
    storage_client: storage.InjectStorageClient,
    db: graph.Pool,
    org_id: CookieMemberOrgId,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('upload:read', allow_cookie=True)
        ),
    ],
) -> fastapi.responses.Response:
    """Serve the upload thumbnail.

    Pulls the thumbnail through from S3 and serves it directly.

    Returns:
        The thumbnail image as image/webp.

    Raises:
        404: If the upload does not exist or has no thumbnail.

    """
    upload = await find_upload(db, org_id, upload_id)
    if not upload.has_thumbnail or not upload.thumbnail_s3_key:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Upload {upload_id!r} has no thumbnail',
        )

    with _object_errors(f'Upload {upload_id!r} thumbnail'):
        data = await storage_client.download(upload.thumbnail_s3_key)
    return fastapi.responses.Response(
        content=data,
        media_type='image/webp',
        headers=_serve_headers('image/webp'),
    )


@uploads_router.delete('/{upload_id}', status_code=204)
async def delete_upload(
    upload_id: str,
    storage_client: storage.InjectStorageClient,
    db: graph.Pool,
    org_id: org_auth.MemberOrgId,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('upload:delete')),
    ],
) -> None:
    """Delete an upload and its S3 objects.

    Deletes the original file and thumbnail (if present) from S3, then
    the graph node.

    Raises:
        404: If the upload does not exist.

    """
    upload = await find_upload(db, org_id, upload_id)

    # The S3 objects first: when that fails, the node stays and a
    # second delete tries again.
    await upload_orgs.delete_uploads(db, storage_client, [upload])

    LOGGER.info(
        'Upload %s deleted by %s',
        upload_id,
        auth.principal_name,
    )
