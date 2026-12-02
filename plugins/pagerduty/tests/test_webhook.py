"""Tests for the PagerDuty webhook-actions capability (v1 stub)."""

import unittest

from imbi.plugins.pagerduty.webhook import PagerDutyWebhookActions


class WebhookActionsTestCase(unittest.TestCase):
    def test_actions_empty(self) -> None:
        self.assertEqual(PagerDutyWebhookActions.actions(), [])

    def test_instantiable(self) -> None:
        self.assertIsInstance(
            PagerDutyWebhookActions(), PagerDutyWebhookActions
        )

    def test_signature_is_on_the_edge(self) -> None:
        signature = PagerDutyWebhookActions.signature()
        self.assertEqual(
            (signature.header, signature.prefix, signature.secret),
            ('x-pagerduty-signature', 'v1=', 'edge'),
        )

    def test_delivery_id_from_header(self) -> None:
        delivery_id = PagerDutyWebhookActions.delivery_id
        self.assertEqual(
            'a9ba8d68-4f73-4a2f-8f7b-1c6e2b8f0c11',
            delivery_id(
                {'x-webhook-id': 'a9ba8d68-4f73-4a2f-8f7b-1c6e2b8f0c11'}, b''
            ),
        )

    def test_delivery_id_missing(self) -> None:
        self.assertIsNone(PagerDutyWebhookActions.delivery_id({}, b'{}'))
