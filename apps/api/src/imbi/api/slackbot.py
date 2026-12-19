"""Call the internal routes of imbi-slackbot
(:mod:`imbi.common.slack_messages`)."""

import asyncio
import typing

import fastapi
import httpx
import pydantic

from imbi.common.auth import core

#: Seconds that the resolve and the post to imbi-slackbot may take. A
#: post of long text is more than one call to Slack. Together they stay
#: under the engine's 60-second timeout.
RESOLVE_TIMEOUT = 15
POST_TIMEOUT = 40


async def call(
    url: str, path: str, body: pydantic.BaseModel, *, posts: bool
) -> dict[str, typing.Any]:
    """Call a route of imbi-slackbot (:mod:`imbi.common.slack_messages`).

    An error of imbi-slackbot is raised with its status and detail. When
    imbi-slackbot does not answer, a call that ``posts`` is a ``502
    slack_unreachable``: Slack may have the message. Another call is a
    ``503 slackbot_unavailable``, retried: nothing was posted.
    """
    unavailable = (
        fastapi.HTTPException(
            status_code=502, detail={'error': 'slack_unreachable'}
        )
        if posts
        else fastapi.HTTPException(
            status_code=503,
            detail={'error': 'slackbot_unavailable', 'retry': True},
        )
    )
    limit = POST_TIMEOUT if posts else RESOLVE_TIMEOUT
    try:
        # A total limit. The httpx timeout is for each read, and its
        # default of five seconds is shorter than this limit.
        async with (
            asyncio.timeout(limit),
            httpx.AsyncClient(timeout=limit) as client,
        ):
            response = await client.post(
                f'{url}{path}',
                json=body.model_dump(),
                headers={
                    'Authorization': f'Bearer {core.create_slackbot_token()}'
                },
            )
        found: typing.Any = response.json()
    except (httpx.HTTPError, ValueError, TimeoutError):
        raise unavailable from None
    if not response.is_error:
        return typing.cast(dict[str, typing.Any], found)
    detail: typing.Any = (
        typing.cast(dict[str, typing.Any], found).get('detail')
        if isinstance(found, dict)
        else None
    )
    if not isinstance(detail, dict):
        raise unavailable
    raise fastapi.HTTPException(
        status_code=response.status_code, detail=detail
    )
