"""Tests for the list of public Slack channels."""

import datetime
from unittest import mock

from fastapi import testclient

from apps.api.tests import support
from imbi.api import models, settings, slackbot
from imbi.api.auth import permissions
from imbi.common import slack_messages

PATH = '/organizations/engineering/slack/channels'


class SlackChannelsTestCase(support.SharedAppTestCase):
    def setUp(self) -> None:
        self.auth = permissions.AuthContext(
            user=models.User(
                email='editor@example.com',
                display_name='Editor',
                is_active=True,
                is_admin=False,
                is_service_account=False,
                created_at=datetime.datetime.now(datetime.UTC),
            ),
            session_id='test-session',
            auth_method='jwt',
            permissions={'team:update'},
        )
        support.as_org_member(self.test_app)
        self.test_app.dependency_overrides[permissions.get_current_user] = (
            lambda: self.auth
        )
        self.client = testclient.TestClient(self.test_app)
        self.services = mock.Mock(slackbot_url='http://slackbot')
        patcher = mock.patch.object(
            settings, 'get_internal_services', return_value=self.services
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_returns_the_channels_of_slackbot(self) -> None:
        found = {'channels': [{'id': 'C1', 'name': 'ops'}]}
        with mock.patch.object(slackbot, 'call', return_value=found) as call:
            response = self.client.get(PATH)
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual(found, response.json())
        call.assert_awaited_once_with(
            'http://slackbot',
            slack_messages.CHANNELS_PATH,
            slack_messages.ChannelsRequest(organization_id='org-1'),
            posts=False,
        )

    def test_allows_a_viewer(self) -> None:
        self.auth.permissions = {'team:read'}
        found = {'channels': [{'id': 'C1', 'name': 'ops'}]}
        with mock.patch.object(slackbot, 'call', return_value=found):
            response = self.client.get(PATH)
        self.assertEqual(200, response.status_code, response.text)

    def test_refuses_a_reader_of_other_things(self) -> None:
        self.auth.permissions = {'project:read'}
        self.assertEqual(403, self.client.get(PATH).status_code)

    def test_no_slackbot(self) -> None:
        self.services.slackbot_url = ''
        response = self.client.get(PATH)
        self.assertEqual(503, response.status_code)
        self.assertEqual(
            {'error': 'slack_not_configured'}, response.json()['detail']
        )
