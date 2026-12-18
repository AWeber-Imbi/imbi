"""Tests for organization CRUD endpoints."""

import asyncio
import datetime
import json
import os
import typing
import uuid
from collections import abc
from unittest import mock

import fastapi
import httpx
import psycopg.errors
from fastapi import testclient
from psycopg import sql

from apps.api.tests import support
from imbi.api import (
    harness,
    initiatives,
    memory,
    model_calls,
    models,
    secret_broker,
    swarms,
    tickets,
    workflows,
)
from imbi.api.endpoints import operations_log
from imbi.api.endpoints.initiatives import InitiativeWrite
from imbi.api.tickets import order
from imbi.common import graph, relational
from imbi.common import models as common_models


class OrganizationEndpointsTestCase(support.SharedAppTestCase):
    """Test cases for organization CRUD endpoints."""

    def setUp(self) -> None:
        """Set up test app with admin authentication context."""
        from imbi.api.auth import permissions

        self.admin_user = models.User(
            email='admin@example.com',
            display_name='Admin User',
            password_hash='$argon2id$hashed',
            is_active=True,
            is_admin=True,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )

        self.auth_context = permissions.AuthContext(
            user=self.admin_user,
            session_id='test-session',
            auth_method='jwt',
            permissions={
                'organization:create',
                'organization:read',
                'organization:update',
                'organization:delete',
            },
        )

        async def mock_get_current_user():
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )

        self.mock_db = mock.AsyncMock(spec=graph.Graph)
        self.test_app.dependency_overrides[graph._inject_graph] = lambda: (
            self.mock_db
        )
        # The delete transaction: Cypher goes to mock_db.execute, and
        # each relational count is 0.
        self.cursor = mock.AsyncMock()
        self.cursor.fetchone.return_value = (0,)
        self.mock_conn = mock.AsyncMock()
        self.mock_conn.execute.return_value = self.cursor
        self.mock_conn.transaction = mock.MagicMock()

        async def locked_with_connection(
            _key: str, work: typing.Any
        ) -> typing.Any:
            return await work(self.mock_db.execute, self.mock_conn)

        self.mock_db.locked_with_connection.side_effect = (
            locked_with_connection
        )

        self.client = testclient.TestClient(self.test_app)

        self.test_org = models.Organization(
            name='Engineering',
            slug='engineering',
            description='Engineering organization',
        )

    def test_create_organization_success(self) -> None:
        """Test successful organization creation."""
        self.mock_db.create.return_value = self.test_org

        response = self.client.post(
            '/organizations/',
            json={
                'name': 'Engineering',
                'slug': 'engineering',
                'description': 'Engineering organization',
            },
        )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data['slug'], 'engineering')
        self.assertEqual(data['name'], 'Engineering')
        self.assertIn('relationships', data)
        rels = data['relationships']
        self.assertIn('teams', rels)
        self.assertIn('members', rels)
        self.assertIn('projects', rels)
        self.assertEqual(
            rels['teams']['count'],
            0,
        )
        self.assertEqual(
            rels['members']['count'],
            0,
        )
        self.assertEqual(
            rels['projects']['count'],
            0,
        )

    def test_create_organization_validation_error(self) -> None:
        """Test creating organization with invalid data."""
        response = self.client.post(
            '/organizations/',
            json={
                'name': 'Engineering',
                # Missing required 'slug' field
            },
        )

        self.assertEqual(response.status_code, 422)

    def test_create_organization_duplicate_slug(self) -> None:
        """Test creating organization with duplicate slug."""
        self.mock_db.create.side_effect = psycopg.errors.UniqueViolation(
            'Duplicate'
        )

        response = self.client.post(
            '/organizations/',
            json={
                'name': 'Engineering',
                'slug': 'engineering',
                'description': 'Engineering organization',
            },
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn(
            'already exists',
            response.json()['detail'],
        )

    def test_create_organization_invalid_slug(self) -> None:
        """Slugs that are not identifiers are rejected with 422."""
        for value in ('Engineering', 'eng_ops', 'eng ops', '-eng', 'a' * 64):
            with self.subTest(value=value):
                response = self.client.post(
                    '/organizations/',
                    json={'name': 'Engineering', 'slug': value},
                )
                self.assertEqual(response.status_code, 422)
        self.mock_db.create.assert_not_called()

    def test_create_organization_accepts_identifier_slug(self) -> None:
        """Lower-case letters, digits, and hyphens are accepted."""
        self.mock_db.create.return_value = models.Organization(
            name='Engineering', slug='0-eng-2'
        )

        response = self.client.post(
            '/organizations/',
            json={'name': 'Engineering', 'slug': '0-eng-2'},
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['slug'], '0-eng-2')

    def test_list_organizations(self) -> None:
        """Test listing all organizations.

        ``parse_agtype`` is left unmocked: the helper already returns
        non-string values unchanged, so the mocked ``execute`` returning
        Python dicts/ints round-trips through the real parser the same
        way it does in production — making this an actual exercise of
        the endpoint plus parser instead of an identity-mock no-op.
        """
        self.mock_db.execute.return_value = [
            {
                'o': {
                    'name': 'Engineering',
                    'slug': 'engineering',
                    'description': 'Engineering organization',
                },
                'team_count': 3,
                'member_count': 10,
                'project_count': 25,
            },
        ]

        response = self.client.get('/organizations/')

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIsInstance(data, list)
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['slug'], 'engineering')
        rels = data[0]['relationships']
        self.assertEqual(
            rels['teams']['count'],
            3,
        )
        self.assertEqual(
            rels['teams']['href'],
            '/organizations/engineering/teams',
        )
        self.assertEqual(
            rels['members']['count'],
            10,
        )
        self.assertEqual(
            rels['members']['href'],
            '/organizations/engineering/members',
        )
        self.assertEqual(
            rels['projects']['count'],
            25,
        )
        self.assertEqual(
            rels['projects']['href'],
            '/organizations/engineering/projects',
        )

    def test_get_organization(self) -> None:
        """Test retrieving single organization."""
        self.mock_db.execute.return_value = [
            {
                'o': {
                    'name': 'Engineering',
                    'slug': 'engineering',
                    'description': 'Engineering organization',
                },
                'team_count': 2,
                'member_count': 5,
                'project_count': 12,
            },
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.get(
                '/organizations/engineering',
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['slug'], 'engineering')
        self.assertEqual(data['name'], 'Engineering')
        rels = data['relationships']
        self.assertEqual(
            rels['teams']['count'],
            2,
        )

    def test_get_organization_not_found(self) -> None:
        """Test retrieving non-existent organization."""
        self.mock_db.execute.return_value = []

        response = self.client.get(
            '/organizations/nonexistent',
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn(
            'not found',
            response.json()['detail'],
        )

    def test_list_organization_members(self) -> None:
        """Members carry their id and active state."""
        member = {
            'id': 'u1',
            'email': 'ada@example.com',
            'display_name': 'Ada',
            'role': 'admin',
            'is_active': True,
        }
        self.mock_db.execute.return_value = [
            {'o': {'slug': 'engineering'}, 'members': [member]},
        ]

        response = self.client.get('/organizations/engineering/members')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [member])

    def test_list_organization_members_without_members(self) -> None:
        """The null row an organization with no members yields is dropped."""
        self.mock_db.execute.return_value = [
            {
                'o': {'slug': 'engineering'},
                'members': [
                    {
                        'id': None,
                        'email': None,
                        'display_name': None,
                        'role': None,
                        'is_active': False,
                    },
                ],
            },
        ]

        response = self.client.get('/organizations/engineering/members')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_delete_organization(self) -> None:
        """An empty organization is deleted."""
        # org id, contents, initiatives, prompt versions, prompts, delete
        self.mock_db.execute.side_effect = [
            [{'id': 'org-1'}],
            [],
            [],
            [],
            [],
            # A rename since the lookup: the purge uses this slug.
            [{'deleted': '"renamed"'}],
        ]

        with mock.patch(
            'imbi.api.auth.organizations.forget_member_cache'
        ) as forget:
            response = self.client.delete(
                '/organizations/engineering',
            )

        self.assertEqual(response.status_code, 204)
        forget.assert_awaited_once_with('renamed')
        self.mock_db.locked_with_connection.assert_awaited_once_with(
            'organization-delete:org-1', mock.ANY
        )
        self.assertIn(
            'DETACH DELETE o', self.mock_db.execute.await_args.args[0]
        )
        self.assertEqual(
            self.mock_db.execute.await_args.args[1], {'org_id': 'org-1'}
        )
        # The organization's prompts go with it, so that a later
        # organization with the same slug does not get them.
        prompt_calls = self.mock_db.execute.await_args_list[3:5]
        for call, needle in zip(
            prompt_calls, ('DETACH DELETE v', 'DETACH DELETE p'), strict=True
        ):
            self.assertIn(needle, call.args[0])
            self.assertIn("p.slug STARTS WITH (o.slug + '.')", call.args[0])
            # Only unlinked prompts match by prefix.
            self.assertIn('p.org_id IS NULL', call.args[0])
            self.assertEqual(
                call.args[1],
                {'org_id': 'org-1', 'namespaces': ['agents', 'workflows']},
            )

    def test_delete_organization_changed_during_delete(self) -> None:
        """A delete that matches no node is refused, not reported done."""
        self.mock_db.execute.side_effect = [
            [{'id': 'org-1'}],
            [],
            [],
            [],
            [],
            [],
        ]

        response = self.client.delete('/organizations/engineering')

        self.assertEqual(response.status_code, 409)
        self.assertIn('changed during the delete', response.json()['detail'])

    def test_delete_organization_not_empty(self) -> None:
        """Nodes or secret providers in the organization block the delete."""
        # workflows, trigger bindings, providers, identity sources,
        # unsettled resolutions, scheduled jobs
        self.cursor.fetchone.side_effect = [(0,), (0,), (2,), (0,), (0,), (0,)]
        self.mock_db.execute.side_effect = [
            [{'id': 'org-1'}],
            [{'label': 'Team', 'n': 3}, {'label': 'Agent', 'n': 1}],
        ]

        response = self.client.delete(
            '/organizations/engineering',
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json()['detail'],
            "Organization 'engineering' is not empty: Agent (1), Team (3), "
            'secret providers (2). Delete these first.',
        )
        self.assertEqual(self.mock_db.execute.await_count, 2)

    def test_delete_organization_with_secrets_only(self) -> None:
        """An identity source alone blocks the delete."""
        self.cursor.fetchone.side_effect = [(0,), (0,), (0,), (1,), (0,), (0,)]
        self.mock_db.execute.side_effect = [[{'id': 'org-1'}], []]

        response = self.client.delete(
            '/organizations/engineering',
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn('identity sources (1)', response.json()['detail'])

    def test_delete_organization_not_found(self) -> None:
        """Test deleting non-existent organization."""
        self.mock_db.execute.return_value = []

        response = self.client.delete(
            '/organizations/nonexistent',
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn(
            'not found',
            response.json()['detail'],
        )

    def test_patch_organization_name(self) -> None:
        """Test patching only the organization name."""
        self.mock_db.match.return_value = [self.test_org]
        self.mock_db.execute.side_effect = [
            [{'n': 'true'}],  # SET query
            [
                {'team_count': 1, 'member_count': 2, 'project_count': 3}
            ],  # counts
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            response = self.client.patch(
                '/organizations/engineering',
                json=[{'op': 'replace', 'path': '/name', 'value': 'Eng Dept'}],
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['name'], 'Eng Dept')
        self.assertIn('relationships', data)

    def test_patch_organization_slack_team_id(self) -> None:
        """The Slack team id is saved, and a taken one is a 409."""
        self.mock_db.match.return_value = [self.test_org]
        self.mock_db.execute.side_effect = [
            [{'n': 'true'}],
            [{'team_count': 0, 'member_count': 0, 'project_count': 0}],
        ]
        patch = [{'op': 'add', 'path': '/slack_team_id', 'value': 'T012AB3CD'}]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.patch(
                '/organizations/engineering', json=patch
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['slack_team_id'], 'T012AB3CD')
        query, params = self.mock_db.execute.call_args_list[0].args[:2]
        self.assertIn('ELSE {slack_team_id} END', query)
        self.assertFalse(params['keep_team_id'])
        self.assertEqual(params['slack_team_id'], 'T012AB3CD')

        self.mock_db.execute.side_effect = [
            psycopg.errors.UniqueViolation('Duplicate')
        ]
        response = self.client.patch('/organizations/engineering', json=patch)
        self.assertEqual(response.status_code, 409)

        bad = [{'op': 'add', 'path': '/slack_team_id', 'value': 'not a team'}]
        response = self.client.patch('/organizations/engineering', json=bad)
        self.assertEqual(response.status_code, 400)

    def test_slack_team_id_needs_install_admin(self) -> None:
        """An org-level admin cannot set the Slack team id."""
        self.admin_user.is_admin = False
        self.mock_db.match.return_value = [self.test_org]
        patch = [{'op': 'add', 'path': '/slack_team_id', 'value': 'T012AB3CD'}]
        response = self.client.patch('/organizations/engineering', json=patch)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn('Only an install admin', response.json()['detail'])
        response = self.client.post(
            '/organizations/',
            json={
                'name': 'Other',
                'slug': 'other',
                'slack_team_id': 'T012AB3CD',
            },
        )
        self.assertEqual(response.status_code, 403, response.text)
        # Only the membership check of the patch.
        self.assertEqual(self.mock_db.execute.await_count, 1)
        self.mock_db.create.assert_not_called()

    def test_swarm_settings_at_create_need_swarm_source_write(self) -> None:
        """Create has the same gate as a PATCH of ``swarm``."""
        self.admin_user.is_admin = False
        response = self.client.post(
            '/organizations/',
            json={
                'name': 'Other',
                'slug': 'other',
                'swarm': {'max_projects_per_run': 1},
            },
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.mock_db.create.assert_not_called()

    def test_weights_need_initiative_weights(self) -> None:
        """Create and PATCH have the same gate."""
        self.admin_user.is_admin = False
        response = self.client.post(
            '/organizations/',
            json={
                'name': 'Other',
                'slug': 'other',
                'initiative_weights': {'high': 9},
            },
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.mock_db.create.assert_not_called()
        self.mock_db.match.return_value = [self.test_org]
        response = self.client.patch(
            '/organizations/engineering',
            json=[
                {
                    'op': 'replace',
                    'path': '/initiative_weights/high',
                    'value': 9,
                }
            ],
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn('initiative:weights', response.json()['detail'])

    def test_name_patch_keeps_the_stored_swarm_settings(self) -> None:
        self.mock_db.match.return_value = [self.test_org]
        patch = [{'op': 'replace', 'path': '/name', 'value': 'Renamed'}]
        self.client.patch('/organizations/engineering', json=patch)
        query, params = self.mock_db.execute.call_args_list[0].args[:2]
        self.assertIn('THEN n.swarm ELSE {swarm} END', query)
        self.assertTrue(params['keep_swarm'])

    def test_patch_organization_not_found(self) -> None:
        """Test patching non-existent organization returns 404."""
        self.mock_db.match.return_value = []

        response = self.client.patch(
            '/organizations/nonexistent',
            json=[{'op': 'replace', 'path': '/name', 'value': 'Test'}],
        )

        self.assertEqual(response.status_code, 404)

    def test_patch_organization_readonly_field(self) -> None:
        """Test patching created_at returns 400."""
        self.mock_db.match.return_value = [self.test_org]

        response = self.client.patch(
            '/organizations/engineering',
            json=[
                {
                    'op': 'replace',
                    'path': '/created_at',
                    'value': '2025-01-01T00:00:00Z',
                }
            ],
        )

        self.assertEqual(response.status_code, 400)

    def test_patch_organization_slug_conflict(self) -> None:
        """Test slug rename to conflicting slug returns 409."""
        self.mock_db.match.return_value = [self.test_org]
        # The first two calls fetch previous_slugs (L9), before and
        # under the lock, then the SET raises the unique violation.
        self.mock_db.execute.side_effect = [
            [{'previous_slugs': None, 'id': self.test_org.id}],
            [{'previous_slugs': None, 'id': self.test_org.id}],
            psycopg.errors.UniqueViolation('Duplicate'),
        ]

        response = self.client.patch(
            '/organizations/engineering',
            json=[{'op': 'replace', 'path': '/slug', 'value': 'taken-slug'}],
        )

        self.assertEqual(response.status_code, 409)

    def test_patch_organization_concurrent_delete(self) -> None:
        """Update query returning no rows yields 404."""
        self.mock_db.match.return_value = [self.test_org]
        self.mock_db.execute.side_effect = [[]]

        response = self.client.patch(
            '/organizations/engineering',
            json=[{'op': 'replace', 'path': '/name', 'value': 'Renamed'}],
        )

        self.assertEqual(response.status_code, 404)

    def test_patch_organization_validation_error(self) -> None:
        """Patch that yields invalid model returns 400."""
        self.mock_db.match.return_value = [self.test_org]

        response = self.client.patch(
            '/organizations/engineering',
            json=[{'op': 'replace', 'path': '/name', 'value': None}],
        )

        self.assertEqual(response.status_code, 400)

    def test_patch_organization_invalid_slug(self) -> None:
        """Patch to a slug that is not an identifier returns 400."""
        self.mock_db.match.return_value = [self.test_org]

        for value in ('Bad Slug', '-lead', 'a/b', 'a' * 64, ''):
            with self.subTest(value=value):
                response = self.client.patch(
                    '/organizations/engineering',
                    json=[{'op': 'replace', 'path': '/slug', 'value': value}],
                )
                self.assertEqual(response.status_code, 400)
        self.mock_db.execute.assert_not_called()

    def test_patch_organization_rename_captures_previous_slug(self) -> None:
        """L9: renaming an org appends the old slug to previous_slugs."""
        self.mock_db.match.return_value = [self.test_org]
        # 1st execute = fetch previous_slugs (none yet); 2nd = fetch
        # them again under the lock (a rename to `middle` and back
        # committed since); 3rd = SET; 4th to 6th = the prompt moves
        # (no workflows); 7th to 10th = the upload moves; 11th = the
        # count query.
        self.cursor.fetchall.return_value = []
        renamed_org = {
            'id': self.test_org.id,
            'name': self.test_org.name,
            'slug': 'eng',
            'description': self.test_org.description,
            'icon': self.test_org.icon,
            'created_at': self.test_org.created_at.isoformat(),
            'updated_at': self.test_org.updated_at,
            'previous_slugs': ['engineering'],
        }
        self.mock_db.execute.side_effect = [
            [{'previous_slugs': None, 'id': self.test_org.id}],
            [{'previous_slugs': ['middle'], 'id': self.test_org.id}],
            [{'n': renamed_org}],
            [],
            [],
            [],
            [],
            [],
            [],
            [],
            [
                {
                    'team_count': 0,
                    'member_count': 0,
                    'project_count': 0,
                }
            ],
        ]

        # The purge runs after the rename commits, before the count
        # query, so a failed count query does not skip it.
        with mock.patch(
            'imbi.api.auth.organizations.forget_member_cache',
            side_effect=lambda _: self.assertEqual(
                self.mock_db.execute.await_count, 10
            ),
        ) as forget:
            response = self.client.patch(
                '/organizations/engineering',
                json=[
                    {'op': 'replace', 'path': '/slug', 'value': 'eng'},
                    {
                        'op': 'replace',
                        'path': '/icon',
                        'value': '/organizations/engineering/uploads/U1',
                    },
                ],
            )

        self.assertEqual(response.status_code, 200)
        forget.assert_awaited_once_with('engineering')
        # The response has the icon that the upload move stored.
        self.assertEqual(
            response.json()['icon'], '/organizations/eng/uploads/U1'
        )
        # The SET call gets the history read under the lock, with the
        # original slug added.
        set_call = self.mock_db.execute.call_args_list[2]
        params = set_call.args[1]
        self.assertEqual(params['previous_slugs'], ['middle', 'engineering'])
        self.assertEqual(params['slug'], 'eng')
        self.assertEqual(params['original_slug'], 'engineering')
        # The lookups and the SET match the id that the endpoint read.
        for call in self.mock_db.execute.call_args_list[:3]:
            self.assertIn('id: {org_id}', call.args[0])
            self.assertEqual(call.args[1]['org_id'], self.test_org.id)

    def test_patch_organization_no_rename_skips_previous_slugs(
        self,
    ) -> None:
        """L9: a non-slug update does not touch previous_slugs."""
        self.mock_db.match.return_value = [self.test_org]
        renamed_org = {
            'id': self.test_org.id,
            'name': 'New Name',
            'slug': self.test_org.slug,
            'description': self.test_org.description,
            'icon': self.test_org.icon,
            'created_at': self.test_org.created_at.isoformat(),
            'updated_at': self.test_org.updated_at,
        }
        # No previous_slugs fetch on the non-rename path: just SET then
        # the count query.
        self.mock_db.execute.side_effect = [
            [{'n': renamed_org}],
            [
                {
                    'team_count': 0,
                    'member_count': 0,
                    'project_count': 0,
                }
            ],
        ]

        response = self.client.patch(
            '/organizations/engineering',
            json=[{'op': 'replace', 'path': '/name', 'value': 'New Name'}],
        )

        self.assertEqual(response.status_code, 200)
        set_call = self.mock_db.execute.call_args_list[0]
        params = set_call.args[1]
        self.assertNotIn('previous_slugs', params)
        self.assertEqual(params['org_id'], self.test_org.id)

    def test_patch_organization_tag_formats(self) -> None:
        """Patching tag_formats persists the list in the SET params."""
        self.mock_db.match.return_value = [self.test_org]
        updated_org = {
            'id': self.test_org.id,
            'name': self.test_org.name,
            'slug': self.test_org.slug,
            'description': self.test_org.description,
            'icon': self.test_org.icon,
            'created_at': self.test_org.created_at.isoformat(),
            'updated_at': self.test_org.updated_at,
        }
        self.mock_db.execute.side_effect = [
            [{'n': updated_org}],
            [{'team_count': 0, 'member_count': 0, 'project_count': 0}],
        ]
        formats = [{'label': 'Semver', 'pattern': r'^v?\d+\.\d+\.\d+$'}]

        response = self.client.patch(
            '/organizations/engineering',
            json=[{'op': 'add', 'path': '/tag_formats', 'value': formats}],
        )

        self.assertEqual(response.status_code, 200)
        set_call = self.mock_db.execute.call_args_list[0]
        params = set_call.args[1]
        self.assertEqual(params['tag_formats'], formats)
        # The SET clause must include the tag_formats assignment.
        self.assertIn('n.tag_formats = {tag_formats}', set_call.args[0])

    def test_patch_organization_rejects_invalid_tag_format(self) -> None:
        """An uncompilable regex pattern is rejected with 400."""
        self.mock_db.match.return_value = [self.test_org]

        response = self.client.patch(
            '/organizations/engineering',
            json=[
                {
                    'op': 'add',
                    'path': '/tag_formats',
                    'value': [{'label': 'Bad', 'pattern': '('}],
                }
            ],
        )

        self.assertEqual(response.status_code, 400)


class OrganizationDeleteRelationalTestCase(support.SharedAppAsyncTestCase):
    """The delete against the live Postgres that ``root:services`` boots."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        from imbi.api.auth import permissions

        self.org = f'orgdel-{uuid.uuid4().hex[:10]}'
        await graph.initialize()
        await tickets.initialize()
        await workflows.initialize()
        await swarms.initialize()
        await secret_broker.initialize()
        await harness.initialize()
        await model_calls.initialize()
        await memory.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.pool = tickets.create_pool()
        await self.pool.open()
        self.addAsyncCleanup(self._cleanup)
        await self.graph.execute(
            'CREATE (o:Organization {{id: {org}, slug: {org}, name: {org}}})'
            ' RETURN o.id AS id',
            {'org': self.org},
            ['id'],
        )
        self.admin = models.User(
            email='admin@example.com',
            display_name='Admin',
            is_active=True,
            is_admin=True,
            created_at=datetime.datetime.now(datetime.UTC),
        )

        async def current_user() -> permissions.AuthContext:
            return permissions.AuthContext(
                user=self.admin,
                session_id='test-session',
                auth_method='jwt',
                permissions={'organization:delete', 'organization:update'},
            )

        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = current_user
        overrides[graph._inject_graph] = lambda: self.graph
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.test_app),
            base_url='http://test',
        )

    async def _cleanup(self) -> None:
        await self.client.aclose()
        await self.graph.execute(
            'MATCH (o:Organization {{id: {org}}}) DETACH DELETE o'
            ' RETURN 1 AS ok',
            {'org': self.org},
            ['ok'],
        )
        async with self.pool.connection() as conn:
            for table in (
                'tickets.ticket_dependencies',
                'tickets.ticket_projects',
                'tickets.tickets',
                'tickets.ticket_id_sequences',
                'workflow_runtime.runs',
                'workflows.trigger_bindings',
                'workflows.workflows',
                'secrets.grants',
                'secrets.resolutions',
                'secrets.providers',
                'secrets.identity_sources',
            ):
                await conn.execute(
                    f'DELETE FROM {table} WHERE organization_id = %s',
                    (self.org,),
                )
        await self.pool.close()
        await self.graph.close()

    async def test_opslog_ticket_required_round_trip(self) -> None:
        """PATCH stores the entry types that need a ticket, GET returns
        them, and the operations log check reads them."""
        types = ['Deployed', 'Rolled Back']
        response = await self.client.patch(
            f'/organizations/{self.org}',
            json=[
                {
                    'op': 'replace',
                    'path': '/opslog_ticket_required',
                    'value': types,
                }
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['opslog_ticket_required'], types)
        response = await self.client.get(f'/organizations/{self.org}')
        self.assertEqual(response.json()['opslog_ticket_required'], types)

        entry = common_models.OperationLog(
            id='e',
            recorded_at=datetime.datetime.now(datetime.UTC),
            recorded_by='a',
            project_id='p',
            project_slug='p',
            environment_slug='prod',
            entry_type='Rolled Back',
            description='d',
        )
        with self.assertRaises(fastapi.HTTPException):
            await operations_log._check_ticket(self.graph, self.org, entry)
        entry.entry_type = 'Restarted'
        await operations_log._check_ticket(self.graph, self.org, entry)

        response = await self.client.patch(
            f'/organizations/{self.org}',
            json=[
                {
                    'op': 'add',
                    'path': '/opslog_ticket_required/-',
                    'value': 'Bogus',
                }
            ],
        )
        self.assertEqual(response.status_code, 400, response.text)

    async def test_initiative_weights(self) -> None:
        """A person with ``initiative:weights`` changes them, and a
        weight is more than zero."""

        async def patch(path: str, value: object) -> httpx.Response:
            return await self.client.patch(
                f'/organizations/{self.org}',
                json=[{'op': 'replace', 'path': path, 'value': value}],
            )

        url = f'/organizations/{self.org}'
        self.assertEqual(
            (await self.client.get(url)).json()['initiative_weights'],
            {'low': 1, 'medium': 2, 'high': 4, 'no_initiative': 'medium'},
        )
        response = await patch('/initiative_weights/high', 5.5)
        self.assertEqual(response.status_code, 200, response.text)
        # A write that does not name the weights keeps them.
        response = await patch('/description', 'Other')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            (await self.client.get(url)).json()['initiative_weights'],
            {'low': 1, 'medium': 2, 'high': 5.5, 'no_initiative': 'medium'},
        )
        for value in (0, -1, 1001, 'x'):
            response = await patch('/initiative_weights/low', value)
            self.assertEqual(response.status_code, 400, response.text)

    async def test_initiatives_are_deleted(self) -> None:
        """An initiative has no delete route, so it does not block the
        delete of its organization."""
        values = InitiativeWrite(
            key='LEADS', name='Leads', kind='stream'
        ).model_dump()
        made = await initiatives.create(
            self.graph,
            self.org,
            values,
            initiatives.Actor('human', self.admin.email),
            {},
        )
        async with self.graph.pool.connection() as conn:
            await order.load(conn, [self.org], order.AGENTS)
        response = await self.client.delete(f'/organizations/{self.org}')
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(await initiatives.list_all(self.graph, self.org), [])
        async with self.graph.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT count(*) FROM tickets.share_pools'
                ' WHERE organization_id = %s',
                (self.org,),
            )
            self.assertEqual(await cursor.fetchone(), (0,))
        self.assertEqual(
            await initiatives.events(self.graph, made, 9, None), []
        )
        self.assertEqual(
            await self.graph.execute(
                'MATCH (i:Initiative {{id: {id}}}) RETURN i.id AS id',
                {'id': str(made['id'])},
                ['id'],
            ),
            [],
        )

    async def test_field_groups_round_trip(self) -> None:
        """PATCH stores the field groups in order and GET returns them;
        a duplicate slug is rejected."""
        groups = [
            {'slug': 'ownership', 'label': 'Ownership'},
            {'slug': 'runtime', 'label': 'Runtime'},
        ]
        response = await self.client.patch(
            f'/organizations/{self.org}',
            json=[{'op': 'add', 'path': '/field_groups', 'value': groups}],
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['field_groups'], groups)

        response = await self.client.get(f'/organizations/{self.org}')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['field_groups'], groups)

        response = await self.client.patch(
            f'/organizations/{self.org}',
            json=[
                {
                    'op': 'add',
                    'path': '/field_groups/-',
                    'value': {'slug': 'runtime', 'label': 'Again'},
                }
            ],
        )
        self.assertEqual(response.status_code, 400, response.text)

    async def test_patch_keeps_field_groups_written_after_read(self) -> None:
        """A patch that does not change the field groups keeps the
        groups that another request wrote after the patch read the
        organization."""
        groups = [{'slug': 'runtime', 'label': 'Runtime'}]
        real_match = self.graph.match

        async def match_then_change(*args: typing.Any, **kwargs: typing.Any):
            result = await real_match(*args, **kwargs)
            await self.graph.execute(
                'MATCH (o:Organization {{id: {org}}})'
                ' SET o.field_groups = {groups} RETURN o.id AS id',
                {'org': self.org, 'groups': groups},
                ['id'],
            )
            return result

        with mock.patch.object(
            self.graph, 'match', side_effect=match_then_change
        ):
            response = await self.client.patch(
                f'/organizations/{self.org}',
                json=[{'op': 'replace', 'path': '/description', 'value': 'x'}],
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['field_groups'], groups)
        response = await self.client.get(f'/organizations/{self.org}')
        self.assertEqual(response.json()['field_groups'], groups)

    async def test_patch_keeps_opslog_ticket_required_written_after_read(
        self,
    ) -> None:
        """A patch that does not change the ticket requirement keeps the
        entry types that another request wrote after the patch read the
        organization."""
        types = ['Deployed']
        real_match = self.graph.match

        async def match_then_change(*args: typing.Any, **kwargs: typing.Any):
            result = await real_match(*args, **kwargs)
            await self.graph.execute(
                'MATCH (o:Organization {{id: {org}}})'
                ' SET o.opslog_ticket_required = {types} RETURN o.id AS id',
                {'org': self.org, 'types': types},
                ['id'],
            )
            return result

        with mock.patch.object(
            self.graph, 'match', side_effect=match_then_change
        ):
            response = await self.client.patch(
                f'/organizations/{self.org}',
                json=[{'op': 'replace', 'path': '/description', 'value': 'x'}],
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['opslog_ticket_required'], types)
        response = await self.client.get(f'/organizations/{self.org}')
        self.assertEqual(response.json()['opslog_ticket_required'], types)

    async def test_org_admin_patch_keeps_stored_slack_team_id(self) -> None:
        """An org admin's patch keeps the stored team id, in both the plain
        and the rename update, and returns it. An install admin changes
        the id after the patch reads the organization (a stale read)."""

        def team_id() -> str:
            return 'T' + uuid.uuid4().hex[:10].upper()

        async def set_team(team: str) -> None:
            await self.graph.execute(
                'MATCH (o:Organization {{id: {org}}})'
                ' SET o.slack_team_id = {team} RETURN o.id AS id',
                {'org': self.org, 'team': team},
                ['id'],
            )

        await set_team(team_id())
        real_match = self.graph.match
        stored: list[str] = []

        async def match_then_change(*args: typing.Any, **kwargs: typing.Any):
            result = await real_match(*args, **kwargs)
            stored.append(team_id())
            await set_team(stored[-1])
            return result

        # An org admin is a member of the organization.
        self.admin.is_admin = False
        self.admin.email = f'{self.org}@example.com'
        await self.graph.execute(
            'MATCH (o:Organization {{id: {org}}})'
            ' CREATE (:User {{email: {email}}})-[:MEMBER_OF]->(o)'
            ' RETURN 1 AS ok',
            {'org': self.org, 'email': self.admin.email},
            ['ok'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (u:User {{email: {email}}}) DETACH DELETE u RETURN 1 AS ok',
            {'email': self.admin.email},
            ['ok'],
        )
        for patch in (
            [{'op': 'replace', 'path': '/name', 'value': 'Renamed'}],
            [{'op': 'replace', 'path': '/slug', 'value': f'{self.org}-x'}],
        ):
            slug = (await real_match(models.Organization, {'id': self.org}))[
                0
            ].slug
            with (
                self.subTest(patch=patch),
                mock.patch.object(
                    self.graph, 'match', side_effect=match_then_change
                ),
            ):
                response = await self.client.patch(
                    f'/organizations/{slug}', json=patch
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()['slack_team_id'], stored[-1])
                rows = await self.graph.execute(
                    'MATCH (o:Organization {{id: {org}}})'
                    ' RETURN o.slack_team_id AS team',
                    {'org': self.org},
                    ['team'],
                )
                self.assertEqual(
                    graph.parse_agtype(rows[0]['team']), stored[-1]
                )

    async def _count(self, table: str) -> int:
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                f'SELECT count(*) FROM {table} WHERE organization_id = %s',
                (self.org,),
            )
            row = await cursor.fetchone()
        return row[0] if row else 0

    async def _insert_task(self, conn: typing.Any, short_id: str) -> uuid.UUID:
        task_id = uuid.uuid4()
        await conn.execute(
            'INSERT INTO tickets.tickets (id, organization_id, short_id,'
            ' agent_id, agent_version, service_account_id, title,'
            ' description, origin_kind, origin_id, origin, owner)'
            " VALUES (%s, %s, %s, 'a', 1, 'sa', 't', 'd', 'human', 'u',"
            " '{}', 'o')",
            (task_id, self.org, short_id),
        )
        return task_id

    async def test_task_history_and_runs_are_deleted(self) -> None:
        async with self.pool.connection() as conn:
            first = await self._insert_task(conn, 'T-1')
            second = await self._insert_task(conn, 'T-2')
            await conn.execute(
                'INSERT INTO tickets.ticket_dependencies (organization_id,'
                ' dependent_ticket_id, prerequisite_ticket_id,'
                " created_by_kind, created_by) VALUES (%s, %s, %s, 'human',"
                " 'u')",
                (self.org, second, first),
            )
            await conn.execute(
                'INSERT INTO tickets.ticket_projects (organization_id,'
                ' ticket_id, project_id, project_slug, added_by_kind,'
                " added_by) VALUES (%s, %s, 'p', 'p', 'human', 'u')",
                (self.org, first),
            )
            await conn.execute(
                'INSERT INTO tickets.events (ticket_id, seq, event_id,'
                " type, actor_kind, channel) VALUES (%s, 1, %s, 'x', 'human',"
                " 'c')",
                (first, uuid.uuid4()),
            )
            await conn.execute(
                'INSERT INTO tickets.ticket_id_sequences'
                ' (organization_id, last_value) VALUES (%s, 2)',
                (self.org,),
            )
            await conn.execute(
                'INSERT INTO workflow_runtime.runs (id, organization_id,'
                ' workflow_id, version, trigger_node_id, origin_kind,'
                " origin_id, activated_by) VALUES (%s, %s, %s, 1, 'n',"
                " 'human', 'u', 'u')",
                (uuid.uuid4(), self.org, uuid.uuid4()),
            )

        response = await self.client.delete(f'/organizations/{self.org}')

        self.assertEqual(response.status_code, 204, response.text)
        for table in (
            'tickets.tickets',
            'tickets.ticket_dependencies',
            'tickets.ticket_projects',
            'tickets.ticket_id_sequences',
            'workflow_runtime.runs',
        ):
            self.assertEqual(await self._count(table), 0, table)
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT count(*) FROM tickets.events WHERE ticket_id = %s',
                (first,),
            )
            self.assertEqual(await cursor.fetchone(), (0,))
        records = await self.graph.execute(
            'MATCH (o:Organization {{id: {org}}}) RETURN o.id AS id',
            {'org': self.org},
            ['id'],
        )
        self.assertEqual(records, [])

    async def test_prompts_of_the_organization_are_deleted(self) -> None:
        # A later organization with the same slug must not get them.
        # The prompt of another organization whose slug starts with
        # this slug stays.
        other = f'{self.org}x.wf.step'
        for slug in (f'{self.org}.wf.step', other):
            await self.graph.execute(
                "CREATE (p:Prompt {{id: {slug}, namespace: 'workflows',"
                ' slug: {slug}}})'
                ' CREATE (:PromptVersion {{prompt_id: {slug}, n: 1}})'
                '-[:VERSION_OF]->(p) RETURN p.id AS id',
                {'slug': slug},
                ['id'],
            )
        for label in ('Prompt', 'PromptVersion'):
            self.addAsyncCleanup(
                self.graph.execute,
                f'MATCH (n:{label}) WHERE n.id = {{slug}}'
                ' OR n.prompt_id = {slug} DETACH DELETE n',
                {'slug': other},
                [],
            )

        response = await self.client.delete(f'/organizations/{self.org}')

        self.assertEqual(response.status_code, 204, response.text)
        records = await self.graph.execute(
            'MATCH (p:Prompt) WHERE p.slug STARTS WITH {org}'
            ' RETURN p.slug AS slug',
            {'org': self.org},
            ['slug'],
        )
        self.assertEqual(
            [graph.parse_agtype(r['slug']) for r in records], [other]
        )
        records = await self.graph.execute(
            'MATCH (v:PromptVersion) WHERE v.prompt_id STARTS WITH {org}'
            ' RETURN v.prompt_id AS id',
            {'org': self.org},
            ['id'],
        )
        self.assertEqual(
            [graph.parse_agtype(r['id']) for r in records], [other]
        )

    async def test_rename_moves_the_prompts_and_references(self) -> None:
        """#780: the prompts and their references get the new slug."""
        new = f'{self.org}-new'
        other = f'{self.org}x.bot'
        for namespace, slug in (
            ('agents', f'{self.org}.bot'),
            ('workflows', f'{self.org}.wf.step'),
            ('agents', other),
        ):
            await self.graph.execute(
                'CREATE (:Prompt {{id: {id}, namespace: {namespace},'
                ' slug: {slug}}})',
                {
                    'id': f'{namespace}/{slug}',
                    'namespace': namespace,
                    'slug': slug,
                },
                [],
            )
        snapshot = {'prompt_ref': f'agents/{self.org}.bot@stable'}
        await self.graph.execute(
            'MATCH (o:Organization {{id: {org}}})'
            ' CREATE (a:Agent {{id: {org}, prompt_ref: {ref}}})'
            '-[:BELONGS_TO]->(o)'
            ' CREATE (:AgentVersion {{agent_id: {org}, n: 1,'
            ' snapshot: {snapshot}}})-[:VERSION_OF]->(a)',
            {
                'org': self.org,
                'ref': snapshot['prompt_ref'],
                'snapshot': json.dumps(snapshot),
            },
            [],
        )
        # This reference names no prompt, so the rename must not move
        # it: it could come to name a prompt that has the new slug.
        ghost = f'agents/{self.org}.ghost@1'
        await self.graph.execute(
            'MATCH (o:Organization {{id: {org}}})'
            " CREATE (:Agent {{id: {org} + '-ghost', prompt_ref: {ref}}})"
            '-[:BELONGS_TO]->(o)',
            {'org': self.org, 'ref': ghost},
            [],
        )
        for query in (
            'MATCH (p:Prompt) WHERE p.slug STARTS WITH {org} DETACH DELETE p',
            'MATCH (v:AgentVersion {{agent_id: {org}}}) DETACH DELETE v',
            'MATCH (a:Agent) WHERE a.id STARTS WITH {org} DETACH DELETE a',
        ):
            self.addAsyncCleanup(
                self.graph.execute, query, {'org': self.org}, []
            )
        wf_graph = {
            'nodes': [
                {
                    'id': 'n1',
                    'key': 'step',
                    'type': 'llm_call',
                    'params': {
                        'prompt_ref': f'workflows/{self.org}.wf.step',
                        'prompt_version': 3,
                    },
                }
            ]
        }
        workflow_id = uuid.uuid4()
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO workflows.workflows (id, organization_id, slug,'
                " name, owner_team_id, created_by) VALUES (%s, %s, 'wf',"
                " 'W', 't', 'u')",
                (workflow_id, self.org),
            )
            await conn.execute(
                'INSERT INTO workflows.workflow_versions (workflow_id,'
                ' version, graph, settings, validation, created_by)'
                " VALUES (%s, 1, %s, '{}', '{}', 'u')",
                (workflow_id, json.dumps(wf_graph)),
            )

        response = await self.client.patch(
            f'/organizations/{self.org}',
            json=[{'op': 'replace', 'path': '/slug', 'value': new}],
        )

        self.assertEqual(response.status_code, 200, response.text)
        records = await self.graph.execute(
            'MATCH (p:Prompt) WHERE p.slug STARTS WITH {org}'
            ' RETURN p.namespace AS ns, p.slug AS slug',
            {'org': self.org},
            ['ns', 'slug'],
        )
        self.assertCountEqual(
            [
                (graph.parse_agtype(r['ns']), graph.parse_agtype(r['slug']))
                for r in records
            ],
            [
                ('agents', f'{new}.bot'),
                ('workflows', f'{new}.wf.step'),
                ('agents', other),
            ],
        )
        records = await self.graph.execute(
            'MATCH (v:AgentVersion)-[:VERSION_OF]->(a:Agent {{id: {org}}})'
            ' RETURN a.prompt_ref AS ref, v.snapshot AS snapshot',
            {'org': self.org},
            ['ref', 'snapshot'],
        )
        ref = f'agents/{new}.bot@stable'
        self.assertEqual(graph.parse_agtype(records[0]['ref']), ref)
        self.assertEqual(
            json.loads(graph.parse_agtype(records[0]['snapshot'])),
            {'prompt_ref': ref},
        )
        records = await self.graph.execute(
            "MATCH (a:Agent {{id: {org} + '-ghost'}})"
            ' RETURN a.prompt_ref AS ref',
            {'org': self.org},
            ['ref'],
        )
        self.assertEqual(graph.parse_agtype(records[0]['ref']), ghost)
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT graph FROM workflows.workflow_versions'
                ' WHERE workflow_id = %s',
                (workflow_id,),
            )
            row = await cursor.fetchone()
        assert row is not None
        self.assertEqual(
            row[0]['nodes'][0]['params'],
            {
                'prompt_ref': f'workflows/{new}.wf.step',
                'prompt_version': 3,
            },
        )

    async def test_rename_rejects_a_slug_taken_by_another_org(self) -> None:
        """#829: the locked rename matches the id, not only the slug."""
        other = f'{self.org}-b'
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (o:Organization {{id: {id}}}) DETACH DELETE o',
            {'id': other},
            [],
        )
        response = await self._assert_waits_for_delete(
            lambda: self.client.patch(
                f'/organizations/{self.org}',
                json=[
                    {
                        'op': 'replace',
                        'path': '/slug',
                        'value': f'{self.org}-new',
                    }
                ],
            ),
            # While the rename waits: the organization is renamed, and
            # another organization takes its old slug.
            lambda: self.graph.execute(
                'MATCH (o:Organization {{id: {org}}})'
                " SET o.slug = {org} + '-moved'"
                ' CREATE (:Organization {{id: {other}, slug: {org},'
                ' name: {other}}})',
                {'org': self.org, 'other': other},
                [],
            ),
        )
        self.assertEqual(response.status_code, 404, response.text)
        records = await self.graph.execute(
            'MATCH (o:Organization) WHERE o.id IN [{org}, {other}]'
            ' RETURN o.id AS id, o.slug AS slug',
            {'org': self.org, 'other': other},
            ['id', 'slug'],
        )
        self.assertEqual(
            {
                graph.parse_agtype(r['id']): graph.parse_agtype(r['slug'])
                for r in records
            },
            {self.org: f'{self.org}-moved', other: self.org},
        )

    async def test_workflows_and_bindings_block_the_delete(self) -> None:
        workflow_id = uuid.uuid4()
        async with self.pool.connection() as conn:
            await self._insert_task(conn, 'T-1')
            await conn.execute(
                'INSERT INTO workflows.workflows (id, organization_id, slug,'
                " name, owner_team_id, created_by) VALUES (%s, %s, 'w', 'W',"
                " 't', 'u')",
                (workflow_id, self.org),
            )
            await conn.execute(
                'INSERT INTO workflows.trigger_bindings (id, workflow_id,'
                ' organization_id, node_id, type, params) VALUES (%s, %s, %s,'
                " 'n', 'schedule', '{}')",
                (uuid.uuid4(), workflow_id, self.org),
            )

        response = await self.client.delete(f'/organizations/{self.org}')

        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()['detail'],
            f"Organization '{self.org}' is not empty: workflow trigger"
            ' bindings (1), workflows (1). Delete these first.',
        )
        # Nothing was deleted.
        self.assertEqual(await self._count('tickets.tickets'), 1)

    async def _insert_resolution(
        self, conn: typing.Any, state: str, revocation_state: str
    ) -> uuid.UUID:
        resolution_id = uuid.uuid4()
        await conn.execute(
            'INSERT INTO secrets.resolutions (id, organization_id,'
            ' binding_id, grant_id, provider_id, reference, agent_id,'
            ' task_id, runner_id, purpose, delivery_mode, ttl_seconds,'
            ' state, revocation_state, expires_at) VALUES (%s, %s, %s, %s,'
            " %s, 'secret://r', 'a', %s, 'r', 'p', 'env', 60, %s, %s,"
            " NOW() + INTERVAL '1 minute')",
            (
                resolution_id,
                self.org,
                uuid.uuid4(),
                uuid.uuid4(),
                uuid.uuid4(),
                uuid.uuid4(),
                state,
                revocation_state,
            ),
        )
        return resolution_id

    async def test_grants_and_settled_resolutions_are_deleted(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO secrets.grants (id, organization_id,'
                " max_ttl_seconds, created_by) VALUES (%s, %s, 60, 'u')",
                (uuid.uuid4(), self.org),
            )
            released = await self._insert_resolution(
                conn, 'released', 'revoked'
            )
            await self._insert_resolution(conn, 'expired', 'not_applicable')
            await conn.execute(
                'INSERT INTO secrets.nonces (nonce_hash, resolution_id)'
                ' VALUES (%s, %s)',
                (uuid.uuid4().bytes, released),
            )

        response = await self.client.delete(f'/organizations/{self.org}')

        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(await self._count('secrets.grants'), 0)
        self.assertEqual(await self._count('secrets.resolutions'), 0)
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT count(*) FROM secrets.nonces WHERE resolution_id = %s',
                (released,),
            )
            self.assertEqual(await cursor.fetchone(), (0,))

    async def test_unsettled_resolutions_block_the_delete(self) -> None:
        for state, revocation_state in (
            ('active', 'not_applicable'),
            ('released', 'pending'),
            ('released', 'failed'),
        ):
            with self.subTest(state=state, revocation=revocation_state):
                async with self.pool.connection() as conn:
                    await conn.execute(
                        'INSERT INTO secrets.grants (id, organization_id,'
                        ' max_ttl_seconds, created_by)'
                        " VALUES (%s, %s, 60, 'u')",
                        (uuid.uuid4(), self.org),
                    )
                    await self._insert_resolution(
                        conn, state, revocation_state
                    )

                response = await self.client.delete(
                    f'/organizations/{self.org}'
                )

                self.assertEqual(response.status_code, 409, response.text)
                self.assertIn(
                    'active secret resolutions or unrevoked provider'
                    ' leases (1)',
                    response.json()['detail'],
                )
                # Nothing was deleted.
                self.assertEqual(await self._count('secrets.grants'), 1)
                async with self.pool.connection() as conn:
                    for table in ('secrets.grants', 'secrets.resolutions'):
                        await conn.execute(
                            f'DELETE FROM {table} WHERE organization_id = %s',
                            (self.org,),
                        )

    async def test_delete_waits_for_a_writer(self) -> None:
        """A row that a writer commits during the delete blocks it."""
        async with self.pool.connection() as conn, conn.transaction():
            await relational.lock_organization_shared(conn, self.org)
            # A second writer does not wait for the first.
            async with self.pool.connection() as other:
                await asyncio.wait_for(
                    relational.lock_organization_shared(other, self.org), 5
                )
                await other.commit()
            delete = asyncio.create_task(
                self.client.delete(f'/organizations/{self.org}')
            )
            await asyncio.sleep(0.5)
            self.assertFalse(delete.done())
            await conn.execute(
                'INSERT INTO workflows.workflows (id, organization_id, slug,'
                " name, owner_team_id, created_by) VALUES (%s, %s, 'w', 'W',"
                " 't', 'u')",
                (uuid.uuid4(), self.org),
            )
        response = await asyncio.wait_for(delete, 10)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('workflows (1)', response.json()['detail'])

    async def _scheduler_task(self, *, legacy: bool = False) -> sql.Composed:
        """Make the scheduler tasks table in a schema of this case, as
        ``IMBI_SCHEDULER_SCHEMA`` names it, with one task of the
        organization. A `legacy` task has no organization ID, as before
        the scheduler-org-backfill. Return the query of its organization
        slug."""
        schema = f'sched_{uuid.uuid4().hex[:10]}'
        self.enterContext(
            mock.patch.dict(os.environ, {'IMBI_SCHEDULER_SCHEMA': schema})
        )
        tasks = sql.Identifier(schema, 'tasks')
        async with self.pool.connection() as conn:
            await conn.execute(
                sql.SQL(
                    'CREATE SCHEMA {schema}; CREATE TABLE {tasks}'
                    ' (id UUID, organization TEXT, organization_id TEXT)'
                ).format(schema=sql.Identifier(schema), tasks=tasks)
            )
            await conn.execute(
                sql.SQL('INSERT INTO {} VALUES (%s, %s, %s)').format(tasks),
                (uuid.uuid4(), self.org, None if legacy else self.org),
            )

        async def drop() -> None:
            async with self.pool.connection() as conn:
                await conn.execute(
                    sql.SQL('DROP SCHEMA {} CASCADE').format(
                        sql.Identifier(schema)
                    )
                )

        self.addAsyncCleanup(drop)
        return sql.SQL('SELECT organization FROM {}').format(tasks)

    async def test_a_scheduled_job_blocks_the_delete(self) -> None:
        """SCH-3: a task of the organization would fire forever."""
        await self._scheduler_task()
        response = await self.client.delete(f'/organizations/{self.org}')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('scheduled jobs (1)', response.json()['detail'])

    async def test_a_scheduled_job_before_the_backfill_blocks(self) -> None:
        """SCH-3: a task with no organization ID (made before the
        scheduler-org-backfill) blocks the delete by its slug."""
        await self._scheduler_task(legacy=True)
        response = await self.client.delete(f'/organizations/{self.org}')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('scheduled jobs (1)', response.json()['detail'])

    async def test_rename_moves_the_scheduled_jobs(self) -> None:
        """SCH-3: a task fires under the slug that it stores."""
        query = await self._scheduler_task()
        new = f'{self.org}-new'
        response = await self.client.patch(
            f'/organizations/{self.org}',
            json=[{'op': 'replace', 'path': '/slug', 'value': new}],
        )
        self.assertEqual(response.status_code, 200, response.text)
        async with self.pool.connection() as conn:
            cursor = await conn.execute(query)
            self.assertEqual([(new,)], await cursor.fetchall())

    async def test_rename_moves_the_scheduled_jobs_before_the_backfill(
        self,
    ) -> None:
        """SCH-3: a task with no organization ID moves by its slug, so
        the backfill and the delete blocker find it under the new slug."""
        query = await self._scheduler_task(legacy=True)
        new = f'{self.org}-new'
        response = await self.client.patch(
            f'/organizations/{self.org}',
            json=[{'op': 'replace', 'path': '/slug', 'value': new}],
        )
        self.assertEqual(response.status_code, 200, response.text)
        async with self.pool.connection() as conn:
            cursor = await conn.execute(query)
            self.assertEqual([(new,)], await cursor.fetchall())

    async def test_writers_after_a_delete_do_not_write(self) -> None:
        response = await self.client.delete(f'/organizations/{self.org}')
        self.assertEqual(response.status_code, 204, response.text)
        secrets = secret_broker.store.SecretStore(self.pool)
        with self.assertRaises(relational.OrganizationDeleted):
            await secrets.put_identity_source(self.org, 'fake', {}, 'u')
        with self.assertRaises(relational.OrganizationDeleted):
            await workflows.WorkflowStore(self.pool).activate(
                self.org, 'w', 1, 'u', []
            )
        self.assertIsNone(await secrets.identity_source(self.org))

    async def _assert_waits_for_delete(
        self,
        write: abc.Callable[[], abc.Awaitable[typing.Any]],
        while_locked: abc.Callable[[], abc.Awaitable[typing.Any]]
        | None = None,
    ) -> typing.Any:
        async with self.pool.connection() as conn, conn.transaction():
            await conn.execute(
                'SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
                (relational.organization_delete_lock_key(self.org),),
            )
            task = asyncio.create_task(write())
            await asyncio.sleep(0.5)
            self.assertFalse(task.done())
            if while_locked is not None:
                await while_locked()
        return await asyncio.wait_for(task, 10)

    async def test_writers_wait_for_a_delete(self) -> None:
        store = workflows.WorkflowStore(self.pool)
        definition = workflows.Definition(
            name='W',
            description='',
            owner_team_id='t',
            graph={},
            settings={},
            validation={},
            author='u',
        )
        await self._assert_waits_for_delete(
            lambda: store.create(self.org, 'w', definition)
        )
        await self._assert_waits_for_delete(
            lambda: store.activate(self.org, 'w', 1, 'u', [])
        )
        await self._assert_waits_for_delete(
            lambda: store.delete(self.org, 'w')
        )
        task = tickets.NewTask(
            organization_id=self.org,
            agent_id='a',
            agent_version=1,
            prompt_version=None,
            service_account_id='sa',
            title='t',
            description='d',
            origin_kind='human',
            origin_id='u',
            origin={'kind': 'human'},
            idempotency_key=None,
            owner='o',
            budget=None,
        )
        await self._assert_waits_for_delete(
            lambda: tickets.TicketStore(self.pool).create(
                task, tickets.Actor('human', 'u', 'web'), {}
            )
        )
        secrets = secret_broker.store.SecretStore(self.pool)
        await self._assert_waits_for_delete(
            lambda: secrets.create(
                'providers',
                self.org,
                {
                    'name': 'p',
                    'type': 'fake',
                    'config': {},
                    'capabilities': [],
                    'created_by': 'u',
                },
            )
        )
        await self._assert_waits_for_delete(
            lambda: secrets.put_identity_source(self.org, 'fake', {}, 'u')
        )
