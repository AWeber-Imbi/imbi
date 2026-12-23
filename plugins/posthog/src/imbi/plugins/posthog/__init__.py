"""Imbi PostHog plugin: webhook deliveries and error tracking."""

from importlib import metadata

from imbi.plugins.posthog.errors import PostHogErrors
from imbi.plugins.posthog.plugin import PostHogPlugin, PostHogWebhookActions

#: Discovered by the imbi-common registry's convention scan.
PLUGIN = PostHogPlugin

version = metadata.version('imbi-plugin-posthog')
__all__ = [
    'PLUGIN',
    'PostHogErrors',
    'PostHogPlugin',
    'PostHogWebhookActions',
    'version',
]
