import datetime
import unittest
from unittest import mock

import typer.testing

from imbi.api import entrypoint, models


class SetupTestCase(unittest.TestCase):
    """Test cases for setup command.

    Uses regular TestCase (not IsolatedAsyncioTestCase) because the
    setup command calls asyncio.run() which creates its own event loop.
    That would fail inside an already-running loop.
    """

    def setUp(self) -> None:
        super().setUp()
        self.runner = typer.testing.CliRunner()
        self.admin_user = models.User(
            email='admin@example.com',
            display_name='Administrator',
            password_hash='hashed',
            is_active=True,
            is_admin=True,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.seed_result = {
            'organization': True,
            'permissions': 5,
            'roles': 3,
        }

        # Graph database lifecycle
        self.mock_graph = mock.MagicMock()
        self.mock_graph.open = mock.AsyncMock()
        self.mock_graph.close = mock.AsyncMock()
        self.mock_graph.execute = mock.AsyncMock(return_value=[])
        self.mock_graph.merge = mock.AsyncMock(return_value=[])
        self.mock_graph_cls = self.enterContext(
            mock.patch.object(
                entrypoint.graph,
                'Graph',
                return_value=self.mock_graph,
            )
        )
        self.mock_graph_init = self.enterContext(
            mock.patch.object(
                entrypoint.graph,
                'initialize',
                new_callable=mock.AsyncMock,
            )
        )

        # ClickHouse lifecycle
        self.mock_ch_init = self.enterContext(
            mock.patch.object(
                entrypoint.clickhouse,
                'initialize',
                new_callable=mock.AsyncMock,
            )
        )
        self.mock_ch_close = self.enterContext(
            mock.patch.object(
                entrypoint.clickhouse,
                'aclose',
                new_callable=mock.AsyncMock,
            )
        )
        self.mock_ch_schema = self.enterContext(
            mock.patch.object(
                entrypoint.clickhouse,
                'setup_schema',
                new_callable=mock.AsyncMock,
            )
        )

        # Iggy
        self.mock_iggy_setup = self.enterContext(
            mock.patch.object(
                entrypoint, '_setup_iggy_async', new_callable=mock.AsyncMock
            )
        )

        # Seed and admin checks
        self.mock_check_seeded = self.enterContext(
            mock.patch.object(
                entrypoint.seed,
                'check_if_seeded',
                new_callable=mock.AsyncMock,
                return_value=False,
            )
        )
        self.mock_check_admin = self.enterContext(
            mock.patch.object(
                entrypoint,
                '_check_admin_exists',
                new_callable=mock.AsyncMock,
                return_value=False,
            )
        )
        self.mock_bootstrap = self.enterContext(
            mock.patch.object(
                entrypoint.seed,
                'bootstrap_auth_system',
                new_callable=mock.AsyncMock,
            )
        )
        self.mock_bootstrap.return_value = self.seed_result

        # Admin user creation
        self.mock_create_admin = self.enterContext(
            mock.patch.object(
                entrypoint,
                '_create_admin_user',
                new_callable=mock.AsyncMock,
            )
        )
        self.mock_create_admin.return_value = self.admin_user

        # Internal service accounts
        self.seeded_services = [
            entrypoint.internal_services.SeededService(
                service=service,
                account_created=True,
                outcome='unchanged',
                env={},
            )
            for service in entrypoint.internal_services.INTERNAL_SERVICES
        ]
        self.mock_seed_services = self.enterContext(
            mock.patch.object(
                entrypoint.internal_services,
                'seed_internal_services',
                new_callable=mock.AsyncMock,
            )
        )
        self.mock_seed_services.side_effect = lambda *_a, **_kw: list(
            self.seeded_services
        )

        # Default prompts
        self.mock_seed_prompts = self.enterContext(
            mock.patch.object(
                entrypoint.prompt_seed,
                'seed_default_prompts',
                new_callable=mock.AsyncMock,
                return_value=[
                    entrypoint.prompt_seed.SeedResult(
                        'imbi-assistant/system', created=True
                    )
                ],
            )
        )

        # Password input (getpass reads /dev/tty, not stdin)
        self.mock_getpass = self.enterContext(
            mock.patch.object(
                entrypoint.getpass,
                'getpass',
                return_value='s3cret',
            )
        )

    def test_setup_fresh_install(self) -> None:
        """Test setup on a fresh system with defaults."""
        result = self.runner.invoke(
            entrypoint.main, ['setup'], input='\n\n\n\n'
        )

        self.assertEqual(result.exit_code, 0)
        self.mock_seed_prompts.assert_awaited_once()
        self.assertIn('imbi-assistant/system: created', result.output)
        self.assertIn('Setup complete', result.output)
        self.assertIn('Created organization: AWeber (aweber)', result.output)
        self.assertIn('Created 5 permissions and 3 roles', result.output)
        self.assertIn('Created admin user: admin@example.com', result.output)
        self.assertIn('ClickHouse schema created', result.output)
        self.mock_iggy_setup.assert_awaited_once()

        self.mock_create_admin.assert_awaited_once_with(
            mock.ANY,
            email='admin@example.com',
            display_name='Administrator',
            password='s3cret',
            org_slug='aweber',
        )
        self.mock_graph.close.assert_awaited_once()
        self.mock_ch_close.assert_awaited_once()

    def test_setup_custom_email_and_display_name(self) -> None:
        """Test setup with user-provided email and display name."""
        result = self.runner.invoke(
            entrypoint.main,
            ['setup'],
            input='\n\ndave@example.com\nDave\n',
        )

        self.assertEqual(result.exit_code, 0)
        self.mock_create_admin.assert_awaited_once_with(
            mock.ANY,
            email='dave@example.com',
            display_name='Dave',
            password='s3cret',
            org_slug='aweber',
        )

    def test_setup_already_seeded_continue(self) -> None:
        """Test setup when already seeded and user confirms."""
        self.mock_check_seeded.return_value = True
        self.mock_check_admin.return_value = True

        result = self.runner.invoke(
            entrypoint.main, ['setup'], input='y\n\n\n\n\n'
        )

        self.assertEqual(result.exit_code, 0)
        self.assertIn('already set up', result.output)
        self.assertIn('Setup complete', result.output)
        self.mock_bootstrap.assert_awaited_once()

    def test_setup_already_seeded_cancel(self) -> None:
        """Test setup when already seeded and user declines."""
        self.mock_check_seeded.return_value = True
        self.mock_check_admin.return_value = True

        result = self.runner.invoke(entrypoint.main, ['setup'], input='n\n')

        self.assertEqual(result.exit_code, 0)
        self.assertIn('Setup cancelled', result.output)
        self.mock_bootstrap.assert_not_awaited()
        self.mock_graph.close.assert_awaited_once()
        self.mock_ch_close.assert_awaited_once()

    def test_setup_existing_entities_no_new(self) -> None:
        """Test output when permissions and roles already exist."""
        self.seed_result.update(organization=False, permissions=0, roles=0)

        result = self.runner.invoke(
            entrypoint.main, ['setup'], input='\n\n\n\n'
        )

        self.assertEqual(result.exit_code, 0)
        self.assertIn('Organization already exists: aweber', result.output)
        self.assertIn('already exist', result.output)

    def test_setup_initializes_graph_before_connecting(self) -> None:
        """The pool needs the vector extension, so it must exist first."""
        calls = mock.Mock()
        calls.attach_mock(self.mock_graph_init, 'initialize')
        calls.attach_mock(self.mock_graph.open, 'open')

        result = self.runner.invoke(
            entrypoint.main, ['setup'], input='\n\n\n\n'
        )

        self.assertEqual(result.exit_code, 0)
        self.assertEqual(
            [name for name, *_ in calls.mock_calls], ['initialize', 'open']
        )

    def test_setup_graph_initialize_failure(self) -> None:
        self.mock_graph_init.side_effect = ConnectionError('refused')

        result = self.runner.invoke(entrypoint.main, ['setup'])

        self.assertEqual(result.exit_code, 1)
        self.assertIn(
            'Failed to set up PostgreSQL graph schema', result.output
        )
        self.mock_graph.open.assert_not_awaited()

    def test_setup_graph_connection_failure(self) -> None:
        """Test setup when PostgreSQL/Graph connection fails."""
        self.mock_graph.open.side_effect = ConnectionError('refused')

        result = self.runner.invoke(entrypoint.main, ['setup'])

        self.assertEqual(result.exit_code, 1)
        self.assertIn('Failed to connect to PostgreSQL', result.output)
        self.mock_ch_init.assert_not_awaited()

    def test_setup_clickhouse_connection_failure(self) -> None:
        """Test setup when ClickHouse connection fails."""
        self.mock_ch_init.side_effect = ConnectionError('refused')

        result = self.runner.invoke(entrypoint.main, ['setup'])

        self.assertEqual(result.exit_code, 1)
        self.assertIn('Failed to connect to ClickHouse', result.output)
        self.mock_graph.close.assert_awaited_once()

    def test_setup_clickhouse_connection_attempts_exhausted(self) -> None:
        """Test setup when initialize() returns False without raising."""
        self.mock_ch_init.return_value = False

        result = self.runner.invoke(entrypoint.main, ['setup'])

        self.assertEqual(result.exit_code, 1)
        self.assertIn('Failed to connect to ClickHouse', result.output)
        self.mock_graph.close.assert_awaited_once()

    def test_setup_empty_password(self) -> None:
        """Test setup rejects empty password."""
        self.mock_getpass.return_value = ''

        result = self.runner.invoke(
            entrypoint.main, ['setup'], input='\n\n\n\n'
        )

        self.assertEqual(result.exit_code, 1)
        self.assertIn('Password cannot be empty', result.output)
        self.mock_create_admin.assert_not_awaited()

    def test_setup_password_mismatch(self) -> None:
        """Test setup rejects mismatched passwords."""
        self.mock_getpass.side_effect = ['s3cret', 'different']

        result = self.runner.invoke(
            entrypoint.main, ['setup'], input='\n\n\n\n'
        )

        self.assertEqual(result.exit_code, 1)
        self.assertIn('Passwords do not match', result.output)
        self.mock_create_admin.assert_not_awaited()

    def test_setup_admin_creation_failure(self) -> None:
        """Test setup when admin user creation fails."""
        self.mock_create_admin.side_effect = RuntimeError('db error')

        result = self.runner.invoke(
            entrypoint.main, ['setup'], input='\n\n\n\n'
        )

        self.assertEqual(result.exit_code, 1)
        self.assertIn('Failed to create admin user', result.output)
        self.mock_graph.close.assert_awaited_once()
        self.mock_ch_close.assert_awaited_once()

    def test_setup_clickhouse_schema_failure(self) -> None:
        """Test setup when ClickHouse schema creation fails."""
        self.mock_ch_schema.side_effect = RuntimeError('schema error')

        result = self.runner.invoke(
            entrypoint.main, ['setup'], input='\n\n\n\n'
        )

        self.assertEqual(result.exit_code, 1)
        self.assertIn('Failed to set up ClickHouse schema', result.output)
        self.mock_graph.close.assert_awaited_once()
        self.mock_ch_close.assert_awaited_once()

    def test_setup_seeds_service_accounts_in_the_new_org(self) -> None:
        """Service accounts join the organization setup just created."""
        result = self.runner.invoke(
            entrypoint.main, ['setup'], input='\n\n\n\n'
        )

        self.assertEqual(result.exit_code, 0)
        self.mock_seed_services.assert_awaited_once_with(mock.ANY, 'aweber')
        self.assertIn('imbi-scheduler: created', result.output)
        self.assertIn('imbi-gateway: created', result.output)

    def test_setup_emits_generated_credentials_once(self) -> None:
        """A generated secret is printed as a pasteable assignment."""
        scheduler = entrypoint.internal_services.INTERNAL_SERVICES[0]
        self.seeded_services[0] = entrypoint.internal_services.SeededService(
            service=scheduler,
            account_created=True,
            outcome='generated',
            env={
                'IMBI_SCHEDULER_SA_CLIENT_ID': 'cc_generated',
                'IMBI_SCHEDULER_SA_CLIENT_SECRET': 'sup3rs3cret',
            },
        )

        result = self.runner.invoke(
            entrypoint.main, ['setup'], input='\n\n\n\n'
        )

        self.assertEqual(result.exit_code, 0)
        self.assertIn('cannot be read back', result.output)
        self.assertIn(
            'IMBI_SCHEDULER_SA_CLIENT_ID=cc_generated', result.output
        )
        self.assertIn(
            'IMBI_SCHEDULER_SA_CLIENT_SECRET=sup3rs3cret', result.output
        )

    def test_setup_reports_supplied_credentials(self) -> None:
        """An environment-supplied credential is not printed back."""
        gateway = entrypoint.internal_services.INTERNAL_SERVICES[1]
        self.seeded_services[1] = entrypoint.internal_services.SeededService(
            service=gateway,
            account_created=False,
            outcome='supplied',
            env={},
        )

        result = self.runner.invoke(
            entrypoint.main, ['setup'], input='\n\n\n\n'
        )

        self.assertEqual(result.exit_code, 0)
        self.assertIn(
            'imbi-gateway: already exists, credential matches '
            '$IMBI_GATEWAY_API_TOKEN',
            result.output,
        )
        self.assertNotIn('cannot be read back', result.output)

    def test_setup_service_account_seed_failure(self) -> None:
        """A seed error stops setup before the ClickHouse schema runs."""
        self.mock_seed_services.side_effect = (
            entrypoint.internal_services.SeedError('role not found')
        )

        result = self.runner.invoke(
            entrypoint.main, ['setup'], input='\n\n\n\n'
        )

        self.assertEqual(result.exit_code, 1)
        self.assertIn('role not found', result.output)
        self.mock_ch_schema.assert_not_awaited()

    def test_setup_service_account_unexpected_failure(self) -> None:
        """A non-SeedError reports like every other step, not a traceback."""
        self.mock_seed_services.side_effect = RuntimeError('connection reset')

        result = self.runner.invoke(
            entrypoint.main, ['setup'], input='\n\n\n\n'
        )

        self.assertEqual(result.exit_code, 1)
        self.assertIn('Failed to seed service accounts', result.output)
        self.assertIn('connection reset', result.output)
        self.mock_ch_schema.assert_not_awaited()


class SetupPromptsTestCase(unittest.TestCase):
    """Test cases for the ``setup-prompts`` command."""

    def setUp(self) -> None:
        super().setUp()
        self.runner = typer.testing.CliRunner()
        self.mock_graph = mock.MagicMock()
        self.mock_graph.open = mock.AsyncMock()
        self.mock_graph.close = mock.AsyncMock()
        self.enterContext(
            mock.patch.object(
                entrypoint.graph, 'Graph', return_value=self.mock_graph
            )
        )

    def test_reports_each_prompt(self) -> None:
        with mock.patch.object(
            entrypoint.prompt_seed,
            'seed_default_prompts',
            new_callable=mock.AsyncMock,
            return_value=[
                entrypoint.prompt_seed.SeedResult(
                    'imbi-assistant/system', created=True
                ),
                entrypoint.prompt_seed.SeedResult(
                    'imbi-slackbot/system', created=False
                ),
            ],
        ):
            result = self.runner.invoke(entrypoint.main, ['setup-prompts'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn('imbi-assistant/system: created', result.output)
        self.assertIn(
            'imbi-slackbot/system: already exists, unchanged', result.output
        )
        self.mock_graph.close.assert_awaited_once()

    def test_failure_exits_non_zero(self) -> None:
        with mock.patch.object(
            entrypoint.prompt_seed,
            'seed_default_prompts',
            new_callable=mock.AsyncMock,
            side_effect=RuntimeError('boom'),
        ):
            result = self.runner.invoke(entrypoint.main, ['setup-prompts'])
        self.assertEqual(result.exit_code, 1)
        self.assertIn('Failed to seed prompts: boom', result.output)


class SetupServiceAccountsTestCase(unittest.TestCase):
    """Test cases for the ``setup-service-accounts`` command.

    Uses regular TestCase because the command calls asyncio.run() which
    creates its own event loop.
    """

    def setUp(self) -> None:
        super().setUp()
        self.runner = typer.testing.CliRunner()
        self.mock_graph = mock.MagicMock()
        self.mock_graph.open = mock.AsyncMock()
        self.mock_graph.close = mock.AsyncMock()
        self.mock_graph.execute = mock.AsyncMock(
            return_value=[{'slug': 'aweber'}]
        )
        self.enterContext(
            mock.patch.object(
                entrypoint.graph, 'Graph', return_value=self.mock_graph
            )
        )
        self.enterContext(
            mock.patch.object(
                entrypoint.graph, 'parse_agtype', side_effect=lambda x: x
            )
        )
        self.mock_seed_services = self.enterContext(
            mock.patch.object(
                entrypoint.internal_services,
                'seed_internal_services',
                new_callable=mock.AsyncMock,
                return_value=[
                    entrypoint.internal_services.SeededService(
                        service=service,
                        account_created=False,
                        outcome='unchanged',
                        env={},
                    )
                    for service in (
                        entrypoint.internal_services.INTERNAL_SERVICES
                    )
                ],
            )
        )

    def test_defaults_to_the_sole_organization(self) -> None:
        """One organization needs no --organization."""
        result = self.runner.invoke(
            entrypoint.main, ['setup-service-accounts']
        )

        self.assertEqual(result.exit_code, 0)
        self.mock_seed_services.assert_awaited_once_with(mock.ANY, 'aweber')
        self.assertIn('existing credential left in place', result.output)
        self.mock_graph.close.assert_awaited_once()

    def test_explicit_organization_skips_the_lookup(self) -> None:
        """--organization is used as given."""
        result = self.runner.invoke(
            entrypoint.main,
            ['setup-service-accounts', '--organization', 'other'],
        )

        self.assertEqual(result.exit_code, 0)
        self.mock_seed_services.assert_awaited_once_with(mock.ANY, 'other')
        self.mock_graph.execute.assert_not_awaited()

    def test_multiple_organizations_require_a_choice(self) -> None:
        """Guessing the tenant would put the accounts in the wrong one."""
        self.mock_graph.execute.return_value = [
            {'slug': 'aweber'},
            {'slug': 'other'},
        ]

        result = self.runner.invoke(
            entrypoint.main, ['setup-service-accounts']
        )

        self.assertEqual(result.exit_code, 1)
        self.assertIn('Multiple organizations exist', result.output)
        self.assertIn('aweber, other', result.output)
        self.assertNotIn('Failed to seed service accounts', result.output)
        self.mock_seed_services.assert_not_awaited()

    def test_no_organization_points_at_setup(self) -> None:
        """An un-set-up install is told what to run."""
        self.mock_graph.execute.return_value = []

        result = self.runner.invoke(
            entrypoint.main, ['setup-service-accounts']
        )

        self.assertEqual(result.exit_code, 1)
        self.assertIn('No organization exists yet', result.output)
        self.mock_seed_services.assert_not_awaited()

    def test_seed_error_exits_non_zero(self) -> None:
        """A missing role is reported, not swallowed."""
        self.mock_seed_services.side_effect = (
            entrypoint.internal_services.SeedError('role not found')
        )

        result = self.runner.invoke(
            entrypoint.main, ['setup-service-accounts']
        )

        self.assertEqual(result.exit_code, 1)
        self.assertIn('role not found', result.output)
        self.mock_graph.close.assert_awaited_once()

    def test_graph_connection_failure(self) -> None:
        """A connection failure is reported before anything is seeded."""
        self.mock_graph.open.side_effect = ConnectionError('refused')

        result = self.runner.invoke(
            entrypoint.main, ['setup-service-accounts']
        )

        self.assertEqual(result.exit_code, 1)
        self.assertIn('Failed to connect to PostgreSQL', result.output)
        self.mock_seed_services.assert_not_awaited()


class SetupClickhouseTestCase(unittest.TestCase):
    """Test cases for the ``setup-clickhouse`` command.

    Uses regular TestCase because the command calls asyncio.run() which
    creates its own event loop.
    """

    def setUp(self) -> None:
        super().setUp()
        self.runner = typer.testing.CliRunner()
        self.mock_graph_cls = self.enterContext(
            mock.patch.object(entrypoint.graph, 'Graph')
        )
        self.mock_ch_init = self.enterContext(
            mock.patch.object(
                entrypoint.clickhouse,
                'initialize',
                new_callable=mock.AsyncMock,
            )
        )
        self.mock_ch_close = self.enterContext(
            mock.patch.object(
                entrypoint.clickhouse, 'aclose', new_callable=mock.AsyncMock
            )
        )
        self.mock_ch_schema = self.enterContext(
            mock.patch.object(
                entrypoint.clickhouse,
                'setup_schema',
                new_callable=mock.AsyncMock,
            )
        )

    def test_applies_schema(self) -> None:
        """The schema is applied and the connection closed."""
        result = self.runner.invoke(entrypoint.main, ['setup-clickhouse'])

        self.assertEqual(result.exit_code, 0)
        self.assertIn('ClickHouse schema created', result.output)
        self.mock_ch_schema.assert_awaited_once()
        self.mock_ch_close.assert_awaited_once()

    def test_does_not_touch_postgres_or_prompt(self) -> None:
        """No graph connection is opened and no input is requested."""
        result = self.runner.invoke(entrypoint.main, ['setup-clickhouse'])

        self.assertEqual(result.exit_code, 0)
        self.mock_graph_cls.assert_not_called()

    def test_connection_failure(self) -> None:
        """A ClickHouse connection failure exits non-zero."""
        self.mock_ch_init.side_effect = ConnectionError('refused')

        result = self.runner.invoke(entrypoint.main, ['setup-clickhouse'])

        self.assertEqual(result.exit_code, 1)
        self.assertIn('Failed to connect to ClickHouse', result.output)
        self.mock_ch_schema.assert_not_awaited()

    def test_exhausted_connection_attempts(self) -> None:
        """A falsy initialize() result exits non-zero without the DDL.

        ``initialize()`` returns False rather than raising once the
        connect retries are exhausted, so the boolean has to be checked
        or the schema step reports a misleading error instead.
        """
        self.mock_ch_init.return_value = False

        result = self.runner.invoke(entrypoint.main, ['setup-clickhouse'])

        self.assertEqual(result.exit_code, 1)
        self.assertIn('Failed to connect to ClickHouse', result.output)
        self.mock_ch_schema.assert_not_awaited()

    def test_schema_failure_closes_connection(self) -> None:
        """A schema failure exits non-zero and still closes the client."""
        self.mock_ch_schema.side_effect = RuntimeError('schema error')

        result = self.runner.invoke(entrypoint.main, ['setup-clickhouse'])

        self.assertEqual(result.exit_code, 1)
        self.assertIn('Failed to set up ClickHouse schema', result.output)
        self.mock_ch_close.assert_awaited_once()


class SetupIggyTestCase(unittest.TestCase):
    """Test cases for the ``setup-iggy`` command."""

    def setUp(self) -> None:
        super().setUp()
        self.runner = typer.testing.CliRunner()
        patch = mock.patch.object

        def async_patch(name: str) -> mock.AsyncMock:
            return self.enterContext(
                patch(entrypoint.iggy, name, new_callable=mock.AsyncMock)
            )

        self.mock_init = async_patch('initialize')
        self.mock_init.return_value = True
        self.mock_apply = async_patch('apply_message_expiry')
        self.mock_apply.return_value = [('events', 'gateway')]
        self.mock_close = async_patch('aclose')

    def test_applies_expiry(self) -> None:
        result = self.runner.invoke(entrypoint.main, ['setup-iggy'])

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn('events/gateway', result.output)
        self.mock_apply.assert_awaited_once()
        self.mock_close.assert_awaited_once()

    def test_exhausted_connection_attempts(self) -> None:
        self.mock_init.return_value = False

        result = self.runner.invoke(entrypoint.main, ['setup-iggy'])

        self.assertEqual(result.exit_code, 1)
        self.assertIn('Failed to connect to Iggy', result.output)
        self.mock_apply.assert_not_awaited()
        self.mock_close.assert_awaited_once()

    def test_update_failure_closes_connection(self) -> None:
        self.mock_apply.side_effect = entrypoint.iggy.PublishError('boom')

        result = self.runner.invoke(entrypoint.main, ['setup-iggy'])

        self.assertEqual(result.exit_code, 1)
        self.assertIn('Failed to set up Iggy', result.output)
        self.mock_close.assert_awaited_once()


class SetupPostgresTestCase(unittest.TestCase):
    """Test cases for the ``setup-postgres`` command.

    Uses regular TestCase because the command calls asyncio.run() which
    creates its own event loop.
    """

    def setUp(self) -> None:
        super().setUp()
        self.runner = typer.testing.CliRunner()
        self.mock_graph_cls = self.enterContext(
            mock.patch.object(entrypoint.graph, 'Graph')
        )
        self.mock_ch_init = self.enterContext(
            mock.patch.object(
                entrypoint.clickhouse,
                'initialize',
                new_callable=mock.AsyncMock,
            )
        )
        self.mock_initialize = self.enterContext(
            mock.patch.object(
                entrypoint.graph,
                'initialize',
                new_callable=mock.AsyncMock,
            )
        )

    def test_applies_schema(self) -> None:
        """The graph initializer runs and success is reported."""
        result = self.runner.invoke(entrypoint.main, ['setup-postgres'])

        self.assertEqual(result.exit_code, 0)
        self.assertIn('PostgreSQL graph schema is up to date', result.output)
        self.mock_initialize.assert_awaited_once()

    def test_does_not_touch_clickhouse_or_prompt(self) -> None:
        """No ClickHouse connection is opened and no input is requested."""
        result = self.runner.invoke(entrypoint.main, ['setup-postgres'])

        self.assertEqual(result.exit_code, 0)
        self.mock_ch_init.assert_not_awaited()
        self.mock_graph_cls.assert_not_called()

    def test_initializer_failure(self) -> None:
        """An initializer failure exits non-zero with the error."""
        self.mock_initialize.side_effect = ConnectionError('refused')

        result = self.runner.invoke(entrypoint.main, ['setup-postgres'])

        self.assertEqual(result.exit_code, 1)
        self.assertIn(
            'Failed to set up PostgreSQL graph schema', result.output
        )


class SetupPermissionsTestCase(unittest.TestCase):
    """Test cases for the ``setup-permissions`` command.

    Uses regular TestCase because the command calls asyncio.run() which
    creates its own event loop.
    """

    def setUp(self) -> None:
        super().setUp()
        self.runner = typer.testing.CliRunner()
        self.mock_graph = mock.MagicMock()
        self.mock_graph.open = mock.AsyncMock()
        self.mock_graph.close = mock.AsyncMock()
        self.enterContext(
            mock.patch.object(
                entrypoint.graph, 'Graph', return_value=self.mock_graph
            )
        )
        self.mock_ch_init = self.enterContext(
            mock.patch.object(
                entrypoint.clickhouse,
                'initialize',
                new_callable=mock.AsyncMock,
            )
        )
        self.mock_seed = self.enterContext(
            mock.patch.object(
                entrypoint.seed,
                'seed_permissions_and_roles',
                new_callable=mock.AsyncMock,
                return_value={'retired': 0, 'permissions': 4, 'roles': 3},
            )
        )

    def test_seeds_permissions_and_roles(self) -> None:
        """Permissions and roles are seeded and the connection closed."""
        result = self.runner.invoke(entrypoint.main, ['setup-permissions'])

        self.assertEqual(result.exit_code, 0)
        self.assertIn('Created 4 permission(s) and 3 role(s)', result.output)
        self.assertIn('up to date', result.output)
        self.mock_seed.assert_awaited_once_with(self.mock_graph)
        self.mock_graph.close.assert_awaited_once()

    def test_reports_retired_permissions(self) -> None:
        """Retired permissions are reported when any were removed."""
        self.mock_seed.return_value = {
            'retired': 2,
            'permissions': 0,
            'roles': 0,
        }

        result = self.runner.invoke(entrypoint.main, ['setup-permissions'])

        self.assertEqual(result.exit_code, 0)
        self.assertIn('Removed 2 retired permission(s)', result.output)

    def test_reports_no_new_entities(self) -> None:
        """A no-op re-run says so instead of reporting zero counts."""
        self.mock_seed.return_value = {
            'retired': 0,
            'permissions': 0,
            'roles': 0,
        }

        result = self.runner.invoke(entrypoint.main, ['setup-permissions'])

        self.assertEqual(result.exit_code, 0)
        self.assertIn('already exist', result.output)
        self.assertNotIn('Created 0 permission(s)', result.output)

    def test_does_not_touch_clickhouse_or_prompt(self) -> None:
        """No ClickHouse connection is opened and no input is requested."""
        result = self.runner.invoke(entrypoint.main, ['setup-permissions'])

        self.assertEqual(result.exit_code, 0)
        self.mock_ch_init.assert_not_awaited()

    def test_graph_connection_failure(self) -> None:
        """A PostgreSQL connection failure exits non-zero."""
        self.mock_graph.open.side_effect = ConnectionError('refused')

        result = self.runner.invoke(entrypoint.main, ['setup-permissions'])

        self.assertEqual(result.exit_code, 1)
        self.assertIn('Failed to connect to PostgreSQL', result.output)
        self.mock_seed.assert_not_awaited()

    def test_seed_failure_closes_connection(self) -> None:
        """A seeding failure exits non-zero and still closes the graph."""
        self.mock_seed.side_effect = RuntimeError('boom')

        result = self.runner.invoke(entrypoint.main, ['setup-permissions'])

        self.assertEqual(result.exit_code, 1)
        self.assertIn('Failed to seed permissions and roles', result.output)
        self.mock_graph.close.assert_awaited_once()


class CreateAdminUserTestCase(unittest.IsolatedAsyncioTestCase):
    """Test cases for the _create_admin_user helper."""

    def _make_db(
        self, *, user_rows: list[dict], membership_rows: list[dict]
    ) -> mock.AsyncMock:
        db = mock.AsyncMock()
        db.execute.side_effect = [user_rows, membership_rows]
        return db

    async def test_user_create_failure_raises(self) -> None:
        db = self._make_db(user_rows=[], membership_rows=[])
        with self.assertRaises(RuntimeError) as ctx:
            await entrypoint._create_admin_user(
                db,
                email='admin@example.com',
                display_name='Admin',
                password='s3cret',
                org_slug='default',
            )
        self.assertIn('Failed to create user', str(ctx.exception))
        # MERGE for the user fired, membership query never ran.
        self.assertEqual(db.execute.await_count, 1)

    async def test_membership_failure_raises(self) -> None:
        db = self._make_db(
            user_rows=[{'n': 'user-row'}],
            membership_rows=[],
        )
        with self.assertRaises(RuntimeError) as ctx:
            await entrypoint._create_admin_user(
                db,
                email='admin@example.com',
                display_name='Admin',
                password='s3cret',
                org_slug='missing',
            )
        msg = str(ctx.exception)
        self.assertIn("'admin@example.com'", msg)
        self.assertIn("'missing'", msg)
        self.assertIn('organization not found', msg)
        self.assertEqual(db.execute.await_count, 2)

    async def test_happy_path_returns_user(self) -> None:
        db = self._make_db(
            user_rows=[{'n': 'user-row'}],
            membership_rows=[{'m': 'edge-row'}],
        )
        user = await entrypoint._create_admin_user(
            db,
            email='admin@example.com',
            display_name='Admin',
            password='s3cret',
            org_slug='default',
        )
        self.assertEqual(user.email, 'admin@example.com')
        self.assertTrue(user.is_admin)
        self.assertEqual(db.execute.await_count, 2)

    async def test_user_create_sets_an_id(self) -> None:
        """The MERGE writes the model's id, but never changes one."""
        db = self._make_db(
            user_rows=[{'n': 'user-row'}],
            membership_rows=[{'m': 'edge-row'}],
        )
        user = await entrypoint._create_admin_user(
            db,
            email='admin@example.com',
            display_name='Admin',
            password='s3cret',
            org_slug='default',
        )
        query, params = db.execute.await_args_list[0].args
        self.assertIn('n.id = coalesce(n.id, {id})', query)
        self.assertEqual(user.id, params['id'])
