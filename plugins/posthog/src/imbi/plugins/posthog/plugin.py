"""The PostHog plugin (Plugin Architecture v3).

The ``errors`` capability is in :mod:`imbi.plugins.posthog.errors`.

A PostHog *webhook destination* posts one request for each event that
passes its filters. The destination's body template is::

    {"event": "{event}", "person": "{person}"}

so a delivery is ``{"event": {...}, "person": {...}}``, where ``event``
carries ``uuid``, ``event``, ``distinct_id``, ``properties``,
``timestamp``, and ``url``, and ``person`` carries ``id``, ``name``,
``url``, and ``properties``.

The gateway's built-in event recording captures each delivery, driven by
the Webhook's selectors (identifier, event type, user subject), so this
plugin declares an empty action catalog. It exists so a PostHog webhook
can be bound to an Integration and its deliveries verified: PostHog
signs each request per the `Standard Webhooks
<https://www.standardwebhooks.com/>`_ specification, keyed by the
``Webhook.secret``.
"""

import typing

from imbi.common import plugins
from imbi.common.plugins.base import WebhookSignature
from imbi.plugins.posthog.errors import (
    DEFAULT_FILTERS,
    DEFAULT_HOST,
    PostHogErrors,
)

#: The Standard Webhooks signature header, lower case.
SIGNATURE_HEADER = 'webhook-signature'
#: The prefix of each symmetric (HMAC-SHA256) Standard Webhooks token.
SIGNATURE_PREFIX = 'v1,'

if typing.TYPE_CHECKING:
    from collections import abc


class PostHogWebhookActions(plugins.WebhookActionsCapability):
    """Webhook-actions capability for PostHog; it has no actions."""

    @classmethod
    def actions(cls) -> list[plugins.ActionDescriptor]:
        return []

    @classmethod
    def signature(cls) -> WebhookSignature:
        # Standard Webhooks: base64 HMAC-SHA256 of
        # ``<webhook-id>.<webhook-timestamp>.<body>``, keyed by the
        # ``whsec_`` secret the destination shows, stored as the
        # Webhook.secret.
        return WebhookSignature(
            header=SIGNATURE_HEADER,
            prefix=SIGNATURE_PREFIX,
            secret='webhook',
            scheme='standard-webhooks',
        )

    @classmethod
    def delivery_id(
        cls, headers: abc.Mapping[str, str], body: bytes
    ) -> str | None:
        """Return the Standard Webhooks ``webhook-id`` header.

        PostHog sends it only on a signed delivery, and keeps it the
        same on each retry.
        """
        return headers.get('webhook-id')


class PostHogPlugin(plugins.Plugin):
    """PostHog Integration: webhook deliveries and error tracking."""

    manifest = plugins.PluginManifest(
        slug='posthog',
        name='PostHog',
        icon='si-posthog',
        description=(
            'Receive PostHog webhook destination deliveries, and show the '
            'errors of each project from PostHog error tracking.'
        ),
        auth_type='api_token',
        options=[
            plugins.PluginOption(
                name='host',
                label='Host',
                description=(
                    'PostHog URL. Use https://eu.posthog.com for EU Cloud.'
                ),
                default=DEFAULT_HOST,
            )
        ],
        credentials=[
            # Not required: webhook-only integrations have no key.
            plugins.CredentialField(
                name='api_key',
                label='Personal API key',
                description=(
                    'Only for errors. Needs the error_tracking:read scope.'
                ),
                required=False,
            )
        ],
        capabilities=[
            plugins.Capability(
                kind='webhook-actions',
                label='Webhook actions',
                description=(
                    'Receives PostHog webhook deliveries. The gateway '
                    'records each as an event; the capability advertises '
                    'no actions.'
                ),
                handler=PostHogWebhookActions,
            ),
            plugins.Capability(
                kind='errors',
                label='Errors',
                description=(
                    'Live-query PostHog error tracking for the errors of '
                    'a project.'
                ),
                options=[
                    plugins.PluginOption(
                        name='environment_projects',
                        label='Environment projects',
                        description=(
                            'Imbi environment slug to PostHog project ID.'
                        ),
                        type='mapping',
                        key_choices='environments',
                    ),
                    plugins.PluginOption(
                        name='filters',
                        label='Search filters',
                        description=(
                            'Event property (with an optional :operator) to '
                            'value. All must match. Values can use '
                            '{project_name}, {project_slug} and {team_slug}.'
                        ),
                        type='mapping',
                        default=DEFAULT_FILTERS,
                    ),
                ],
                # It needs a key and a mapping before it can work.
                default_enabled=False,
                hints={'cacheable': True},
                handler=PostHogErrors,
            ),
        ],
    )
