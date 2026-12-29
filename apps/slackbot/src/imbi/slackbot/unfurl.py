"""Unfurl Imbi ticket, project, and initiative links that people post in Slack.

Slack sends ``link_shared`` when a message holds a URL on a domain of
the app's ``unfurl_domains``. The bot reads each item from imbi-api as
the Slack user who posted the link, so the card shows only what that
person can read, and answers with ``chat.unfurl``: a Slack Work
Object (a task for a ticket, an item for a project or an initiative). No
card is made in a Slack Connect channel or from the composer
(docs/slackbot/index.md).

"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
import logging
import re
import typing
import urllib.parse

import httpx
from slack_sdk import errors

from imbi.common import api, environments
from imbi.common.workflows.registry import slack
from imbi.slackbot import identity, links, settings
from imbi.slackbot.home import render

SlackClient = typing.Any
#: A JSON payload from Slack or imbi-api.
Json = typing.Any

LOGGER = logging.getLogger(__name__)

_TICKET = re.compile(
    rf'^/tickets/(?P<org>[^/]+)/(?P<short_id>(?i:{slack.SHORT_ID}))'
)
#: ``/projects/<slug>/<id>/...`` or the legacy ``/projects/<id>/...``.
#: Project IDs are 21-character nanoids and no tab name has that length,
#: so a 21-character second segment means the slug form (as in the UI's
#: ``parseProjectPath``).
_PROJECT = re.compile(
    r'^/projects/(?:[^/]+/(?=[\w-]{21}(?:/|$)))?(?P<project_id>[^/]+)'
)
_INITIATIVE = re.compile(
    r'^/initiatives/(?P<key>[A-Za-z][A-Za-z0-9]{1,9})(?=/|$)'
)

#: The prefix of the card buttons' ``action_id``.  The buttons open a
#: URL; Slack still sends ``block_actions``, which the bot only acks.
ACTION_PREFIX = 'unfurl_'
#: ``tag_color`` of each ticket status (Slack allows red, yellow,
#: green, gray, blue).
STATUS_COLORS = {
    'open': 'blue',
    'in_progress': 'yellow',
    'needs_review': 'yellow',
    'blocked': 'red',
    'closed': 'green',
}


@dataclasses.dataclass(frozen=True)
class Ticket:
    org: str
    short_id: str


@dataclasses.dataclass(frozen=True)
class Project:
    project_id: str


@dataclasses.dataclass(frozen=True)
class Initiative:
    key: str


Item = Ticket | Project | Initiative


def parse(url: str) -> Item | None:
    """Return the Imbi item that ``url`` links to, or ``None``."""
    ui_url = settings.get_slackbot_settings().ui_url
    if not ui_url:
        return None
    parsed = urllib.parse.urlsplit(url)
    if parsed.netloc.lower() != urllib.parse.urlsplit(ui_url).netloc.lower():
        return None
    if match := _TICKET.match(parsed.path):
        return Ticket(match['org'], match['short_id'])
    if match := _PROJECT.match(parsed.path):
        return Project(match['project_id'])
    if match := _INITIATIVE.match(parsed.path):
        return Initiative(match['key'])
    return None


def ticket_entity(ticket: Json, url: str, org: str) -> Json:
    """Build the Work Object (a Slack task) for a ticket of ``org``."""
    status = ticket.get('status')
    fields: Json = {
        'status': {
            'value': _title_case(status),
            'tag_color': STATUS_COLORS.get(status or '', 'gray'),
        },
        'priority': {'value': _title_case(ticket.get('priority'))},
    }
    if assignee := ticket.get('assignee'):
        user: Json = {'text': assignee}
        if '@' in assignee:  # Slack shows the matching Slack user.
            user['email'] = assignee
        fields['assignee'] = {'type': 'slack#/types/user', 'user': user}
    short_id = ticket.get('short_id') or ''
    return _entity(
        url,
        {'id': f'{org}/{short_id}', 'type': 'ticket'},
        f'{settings.get_slackbot_settings().ui_url}/tickets/{org}/{short_id}',
        'slack#/entities/task',
        {'fields': fields},
        title=ticket.get('title') or short_id,
        display_type=_title_case(ticket.get('type')) or 'Ticket',
        display_id=short_id,
        buttons=[_button('Open in Imbi', url, primary=True)],
    )


def _title_case(value: str | None) -> str:
    """``in_progress`` -> ``In Progress``; ``''`` when there is no value."""
    return value.replace('_', ' ').title() if value else ''


def project_entity(project: Json, url: str) -> Json:
    """Build the Work Object for a ``ProjectListItem`` (``slim=true``)."""
    team: Json = project.get('team') or {}
    types: list[Json] = project.get('project_types') or []
    fields = [
        _string(
            'description', 'Description', project.get('description'), long=True
        ),
        _string('team', 'Team', team.get('name')),
        _string('type', 'Type', ', '.join(t['name'] for t in types)),
        _health(project.get('score')),
    ]
    if chips := drift_chips(project):
        fields.append(
            {
                'key': 'drift',
                'label': 'Drift',
                'type': 'array',
                'item_type': 'string',
                'value': chips,
            }
        )
    fields.extend(_current_release(project))
    canonical = settings.get_slackbot_settings().ui_url + links.project_path(
        project
    )
    buttons = [_button('Open in Imbi', url, primary=True)]
    if project.get('has_deployment_plugin'):
        buttons.append(_button('Deployments', f'{canonical}/deployments'))
    return _entity(
        url,
        {'id': project['id'], 'type': 'project'},
        canonical,
        'slack#/entities/item',
        {'custom_fields': [f for f in fields if f]},
        title=project.get('name') or '',
        display_type='Project',
        display_id=project.get('slug') or '',
        buttons=buttons,
    )


def initiative_entity(initiative: Json, url: str, org: str) -> Json:
    """Build the Work Object for an initiative of ``org``."""
    key: str = initiative['key']
    health = initiative.get('health')
    counts = (
        f'{initiative.get("open_tickets", 0)} open of '
        f'{initiative.get("tickets", 0)}'
    )
    fields = [
        _string(
            'description',
            'Description',
            initiative.get('description'),
            long=True,
        ),
        _string('status', 'Status', _title_case(initiative.get('status'))),
        _string(
            'health',
            'Health',
            _title_case(health),
            'green' if health == 'on_track' else 'red',
        ),
        _string('level', 'Level', _title_case(initiative.get('level'))),
        _string('target', 'Target date', initiative.get('target_date')),
        _string('tickets', 'Tickets', counts),
    ]
    return _entity(
        url,
        {'id': f'{org}/{key}', 'type': 'initiative'},
        f'{settings.get_slackbot_settings().ui_url}/initiatives/{key}',
        'slack#/entities/item',
        {'custom_fields': [f for f in fields if f]},
        title=initiative.get('name') or key,
        display_type='Initiative',
        display_id=key,
        buttons=[_button('Open in Imbi', url, primary=True)],
    )


def _string(
    key: str,
    label: str,
    value: str | None,
    color: str | None = None,
    *,
    long: bool = False,
) -> Json | None:
    value = (value or '').strip()
    if not value:
        return None
    field: Json = {
        'key': key,
        'label': label,
        'type': 'string',
        'value': value,
    }
    if color:
        field['tag_color'] = color
    if long:
        field['long'] = True
    return field


def _health(score: float | None) -> Json | None:
    """The score, colored by ``scoreBucket`` of the projects list.

    healthy is green, fair and at-risk are yellow, unhealthy is red.

    """
    if score is None:
        return None
    color = 'green' if score >= 85 else 'yellow' if score >= 50 else 'red'
    return _string('health', 'Health', str(round(score)), color)


def drift_chips(project: Json) -> list[Json]:
    """One chip per environment, in pipeline order.

    imbi-api computes the verdict (``drift_pairs`` and
    ``release_drifted``); the card only draws it.  An environment that
    is behind the one before it is red, with the days since the oldest
    commit that waits; the others are green.

    """
    pairs: list[Json] = project.get('drift_pairs') or []
    behind: dict[str, Json] = {p['base']['slug']: p for p in pairs}
    chips: list[Json] = []
    if project.get('release_drifted'):
        chips.append(_chip('Release', 'red'))
    for env in _pipeline(project):
        initial = env['name'][:1].upper()
        pair = behind.get(env['slug'])
        days = pair and _days_since(pair.get('oldest'))
        chips.append(
            _chip(
                f'{initial} {days}' if days else initial,
                'red' if pair else 'green',
            )
        )
    return chips


def _pipeline(project: Json) -> list[Json]:
    """The environments in pipeline order, as the projects list sorts."""
    return sorted(project.get('environments') or [], key=environments.sort_key)


def _chip(value: str, color: str) -> Json:
    return {'type': 'string', 'value': value, 'tag_color': color}


def _days_since(value: str | None) -> int | None:
    then = render.parse_when(value)
    return (datetime.datetime.now(datetime.UTC) - then).days if then else None


def _current_release(project: Json) -> list[Json]:
    """The release of the last environment in the pipeline."""
    envs = _pipeline(project)
    if not envs:
        return []
    last = envs[-1]
    releases: dict[str, Json] = project.get('current_releases') or {}
    release: Json = releases.get(last['slug']) or {}
    version: str | None = release.get('tag') or release.get('committish')
    deployed = render.parse_when(release.get('deployed_at'))
    if not version or not deployed:
        return []
    return [
        _string('release', last['name'], version),
        {
            'key': 'deployed',
            'label': 'Deployed',
            'type': 'slack#/types/timestamp',
            'value': int(deployed.timestamp()),
        },
    ]


def _button(text: str, url: str, *, primary: bool = False) -> Json:
    button: Json = {
        'text': text,
        'action_id': f'{ACTION_PREFIX}{text.lower().replace(" ", "_")}',
        'url': url,
    }
    if primary:
        button['style'] = 'primary'
    return button


def _entity(
    url: str,
    ref: Json,
    canonical: str,
    entity_type: str,
    payload: Json,
    *,
    title: str,
    display_type: str,
    display_id: str,
    buttons: list[Json],
) -> Json:
    return {
        'app_unfurl_url': url,
        'url': canonical,
        # The same item for every link to it (a tab, a query string).
        'external_ref': ref,
        'entity_type': entity_type,
        'entity_payload': {
            'attributes': {
                'title': {'text': title},
                'display_type': display_type,
                'display_id': display_id,
                # No product_icon: Slack shows the app icon, and a
                # product_icon adds a second logo with the app badge.
                'product_name': 'Imbi',
            },
            **payload,
            'actions': {'primary_actions': buttons},
        },
    }


def register(app: typing.Any) -> None:
    """Add the unfurl listeners to a Bolt app."""
    app.event('link_shared')(handle)
    # The card buttons open a URL; Slack still sends their clicks.
    app.action(re.compile(f'^{ACTION_PREFIX}'))(_ack)


async def _ack(ack: typing.Any) -> None:
    await ack()


async def handle(event: Json, client: SlackClient) -> None:
    """Answer a ``link_shared`` event with cards for the Imbi links."""
    links: list[Json] = event.get('links') or []
    urls: list[tuple[str, Item]] = [
        (link['url'], item)
        for link in links
        if (item := parse(link.get('url') or '')) is not None
    ]
    if not urls or event.get('source') == 'composer':
        return
    if await _external(client, event.get('channel') or ''):
        return
    user = await identity.resolve(client, event.get('user') or '')
    if user is None:
        return
    # Only links of the workspace's organization unfurl.
    async with identity.api_client(user) as imbi:
        cards = await asyncio.gather(
            *(_card(imbi, item, url, user.org_slug) for url, item in urls)
        )
    entities = [card for card in cards if card]
    if not entities:
        return
    # Enterprise Grid events have no unfurl_id/source; use channel + ts.
    target = (
        {'unfurl_id': event['unfurl_id'], 'source': event['source']}
        if event.get('unfurl_id') and event.get('source')
        else {'channel': event.get('channel'), 'ts': event.get('message_ts')}
    )
    try:
        await client.chat_unfurl(metadata={'entities': entities}, **target)
    except errors.SlackApiError:
        LOGGER.warning('chat.unfurl failed', exc_info=True)


async def _external(client: SlackClient, channel: str) -> bool:
    """Return ``True`` unless the channel is known not to be shared
    with another organization. Fail closed."""
    try:
        response = await client.conversations_info(channel=channel)
    except errors.SlackApiError:
        LOGGER.warning('conversations.info failed for %s', channel)
        return True
    info: Json = response.get('channel') or {}
    return bool(info.get('is_ext_shared') or info.get('is_pending_ext_shared'))


async def _card(imbi: api.Imbi, item: Item, url: str, org: str) -> Json | None:
    match item:
        case Ticket():
            return await _ticket_card(imbi, item, url, org)
        case Project():
            return await _project_card(imbi, item, url, org)
        case Initiative():
            return await _initiative_card(imbi, item, url, org)


async def _ticket_card(
    imbi: api.Imbi, item: Ticket, url: str, org: str
) -> Json | None:
    if item.org != org:
        return None
    path = f'/organizations/{item.org}/tickets/{item.short_id}'
    ticket = await _get(imbi, path)
    return ticket_entity(ticket, url, item.org) if ticket else None


async def _project_card(
    imbi: api.Imbi, item: Project, url: str, org: str
) -> Json | None:
    # The project URL carries no org; the workspace's org is the only
    # one that can unfurl. The list endpoint alone carries the PR
    # counts and drift data.
    params = {
        'slim': 'true',
        'include_archived': 'true',
        'project_id': item.project_id,
    }
    found = await _get(imbi, f'/organizations/{org}/projects/', params)
    return project_entity(found[0], url) if found else None


async def _initiative_card(
    imbi: api.Imbi, item: Initiative, url: str, org: str
) -> Json | None:
    # As for projects, the URL carries no org.
    path = f'/organizations/{org}/initiatives/{item.key}'
    found = await _get(imbi, path)
    return initiative_entity(found, url, org) if found else None


async def _get(
    imbi: api.Imbi, path: str, params: dict[str, str] | None = None
) -> Json:
    """GET ``path``; ``None`` for any answer but 200, or no answer."""
    try:
        response = await imbi.get(path, params=params)
    except httpx.HTTPError:
        LOGGER.debug('GET %s failed', path, exc_info=True)
        return None
    return response.json() if response.status_code == 200 else None
