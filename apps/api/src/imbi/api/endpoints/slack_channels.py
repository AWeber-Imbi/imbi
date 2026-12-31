"""The public Slack channels, for the channel fields of the UI.

Only imbi-slackbot talks to Slack, so this route calls it.
"""

import typing

import fastapi

from imbi.api import settings, slackbot
from imbi.api.auth import organizations, permissions
from imbi.common import slack_messages

slack_channels_router = fastapi.APIRouter(tags=['Slack'])

#: A holder of a permission that shows or edits a Slack channel field.
#: A viewer sees channel names, so the read permissions are accepted.
#: ``team:read`` is first: it is the stamped ``x-imbi-permission``.
ChannelListAuth = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(
        permissions.require_any_permission(
            'team:read',
            'agent:read',
            'initiative:read',
            'swarm:read',
            'workflow:read',
            'team:create',
            'team:update',
            'agent:create',
            'agent:write',
            'initiative:process',
            'initiative:write',
            'swarm:write',
            'workflow:create',
            'workflow:write',
        )
    ),
]


@slack_channels_router.get('/channels')
async def list_slack_channels(
    org_id: organizations.MemberOrgId,
    auth: ChannelListAuth,
) -> slack_messages.Channels:
    """List the public channels of the Slack workspace of the
    organization.

    Raises:
        429: ``slack_ratelimited``.
        503: ``slack_not_configured``, ``slack_lookup_failed``, or
            ``slackbot_unavailable``.

    """
    url = settings.get_internal_services().slackbot_url
    if not url:
        raise fastapi.HTTPException(
            status_code=503, detail={'error': 'slack_not_configured'}
        )
    found = await slackbot.call(
        url,
        slack_messages.CHANNELS_PATH,
        slack_messages.ChannelsRequest(organization_id=org_id),
        posts=False,
    )
    return slack_messages.Channels.model_validate(found)
