"""Tests for the PostHog plugin: manifest and webhook signature."""

import unittest

import imbi.plugins.posthog
from imbi.plugins.posthog import plugin


class ManifestTestCase(unittest.TestCase):
    def test_manifest(self) -> None:
        manifest = imbi.plugins.posthog.PLUGIN.manifest
        self.assertEqual('posthog', manifest.slug)
        self.assertEqual('api_token', manifest.auth_type)
        self.assertEqual(
            [('api_key', False)],
            [(c.name, c.required) for c in manifest.credentials],
        )
        self.assertEqual(['host'], [o.name for o in manifest.options])
        capability = manifest.get_capability('webhook-actions')
        self.assertIsNotNone(capability)
        assert capability is not None
        self.assertIs(capability.handler, plugin.PostHogWebhookActions)
        self.assertEqual(
            ['webhook-actions', 'errors'],
            [c.kind for c in manifest.capabilities],
        )
        errors = manifest.get_capability('errors')
        assert errors is not None
        self.assertFalse(errors.default_enabled)
        self.assertEqual(
            {'application': '{project_name}'}, errors.options[1].default
        )

    def test_version(self) -> None:
        self.assertTrue(imbi.plugins.posthog.version)


class WebhookActionsTestCase(unittest.TestCase):
    def test_actions_empty(self) -> None:
        self.assertEqual(plugin.PostHogWebhookActions.actions(), [])

    def test_instantiable(self) -> None:
        self.assertIsInstance(
            plugin.PostHogWebhookActions(), plugin.PostHogWebhookActions
        )

    def test_signature_is_standard_webhooks(self) -> None:
        signature = plugin.PostHogWebhookActions.signature()
        self.assertEqual(
            (
                signature.header,
                signature.prefix,
                signature.secret,
                signature.scheme,
            ),
            ('webhook-signature', 'v1,', 'webhook', 'standard-webhooks'),
        )

    def test_delivery_id_from_header(self) -> None:
        delivery_id = plugin.PostHogWebhookActions.delivery_id
        self.assertEqual(
            'msg_2KWPBgLlAfxdpx2AI54pPJ85f4W',
            delivery_id(
                {'webhook-id': 'msg_2KWPBgLlAfxdpx2AI54pPJ85f4W'}, b''
            ),
        )

    def test_delivery_id_missing(self) -> None:
        self.assertIsNone(plugin.PostHogWebhookActions.delivery_id({}, b'{}'))
