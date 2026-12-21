"""Tests for internal service account seeding."""

import typing
import unittest
from unittest import mock

import psycopg

from imbi.api.auth import internal_services

SCHEDULER = internal_services.INTERNAL_SERVICES[0]
GATEWAY = internal_services.INTERNAL_SERVICES[1]


class FakeGraph:
    """A ``graph.Graph`` stand-in that answers queries by substring.

    The seeding path issues several distinct queries per service, so a
    single ``return_value`` cannot express "the membership edge is
    missing but the role exists". Responses are matched against the
    Cypher text in insertion order, and every query is recorded so a
    test can assert what was *not* issued.
    """

    def __init__(self, responses: dict[str, list[dict[str, object]]]) -> None:
        self._responses = responses
        self.queries: list[str] = []
        self.created: list[object] = []
        self.matched: list[dict[str, typing.Any] | None] = []
        self.match_result: list[object] = []

    async def execute(
        self,
        query: str,
        params: dict[str, typing.Any] | None = None,
        columns: list[str] | None = None,
    ) -> list[dict[str, object]]:
        self.queries.append(query)
        for fragment, response in self._responses.items():
            if fragment in query:
                return response
        if 'CREATE (n:' in query:
            # A CREATE against an existing account always returns its
            # row; an empty result there means "account not found",
            # which is a different test's business.
            return [{'n': 'created'}]
        return []

    async def match(
        self,
        node_type: type,
        params: dict[str, typing.Any] | None = None,
        order_by: str | None = None,
    ) -> list[object]:
        self.matched.append(params)
        return self.match_result

    async def create(self, node: object) -> object:
        self.created.append(node)
        return node

    def issued(self, fragment: str) -> list[str]:
        """Return the recorded queries containing *fragment*."""
        return [query for query in self.queries if fragment in query]


class RacingGraph(FakeGraph):
    """A graph where a concurrent writer wins the ``CREATE``.

    Two ``all``-mode replicas booting together both run
    ``setup-service-accounts``, so both can pass the foreign-owner check
    before either writes. The identifier is uniquely indexed, so the
    loser's ``CREATE`` raises rather than duplicating: the re-point finds
    nothing on the first pass, the ``CREATE`` raises the way a lost race
    does, and the re-point then finds what the winner created.
    """

    def __init__(self, repoint: str, create: str) -> None:
        super().__init__({})
        self._repoint = repoint
        self._create = create
        self.lost_race = False

    async def execute(
        self,
        query: str,
        params: dict[str, typing.Any] | None = None,
        columns: list[str] | None = None,
    ) -> list[dict[str, object]]:
        self.queries.append(query)
        if self._create in query:
            self.lost_race = True
            raise psycopg.errors.UniqueViolation('duplicate key value')
        if self._repoint in query:
            return [{'c': 'credential'}] if self.lost_race else []
        return []


class InternalServiceSeedTestCase(unittest.IsolatedAsyncioTestCase):
    """Behavior shared by both internal services."""

    def setUp(self) -> None:
        super().setUp()
        # Argon2 is deliberately slow; the hash's content is irrelevant
        # here, only that it reaches the query.
        self.enterContext(
            mock.patch.object(
                internal_services.password,
                'hash_password',
                side_effect=lambda secret: f'hashed:{secret}',
            )
        )
        self.enterContext(
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda value: value,
            )
        )

    async def test_accounts_and_memberships_created(self) -> None:
        """A fresh install creates every account and membership."""
        db = FakeGraph(
            {
                'MERGE (s)-[m:MEMBER_OF]->(o)': [{'m': 'edge'}],
                'MATCH (r:Role': [{'slug': 'role'}],
            }
        )

        results = await internal_services.seed_internal_services(
            db, 'aweber', {}
        )

        slugs = [
            'imbi-scheduler',
            'imbi-gateway',
            'imbi-workflows',
            'imbi-assistant',
            'imbi-slackbot',
            'imbi-pm',
        ]
        self.assertEqual([result.service.slug for result in results], slugs)
        self.assertTrue(all(result.account_created for result in results))
        self.assertEqual(
            [node.slug for node in db.created],  # pyright: ignore[reportAttributeAccessIssue]
            slugs,
        )
        self.assertEqual(
            len(db.issued('MERGE (s)-[m:MEMBER_OF]->(o)')), len(slugs)
        )

    async def test_existing_membership_is_left_alone(self) -> None:
        """A role an operator widened is not reset to the seeded one."""
        db = FakeGraph({'RETURN m.role AS role': [{'role': 'admin'}]})

        await internal_services.seed_internal_services(db, 'aweber', {})

        self.assertEqual(db.issued('MERGE (s)-[m:MEMBER_OF]->(o)'), [])

    async def test_missing_role_raises(self) -> None:
        """A role the seed has not created yet fails loudly."""
        db = FakeGraph({})

        with self.assertRaises(internal_services.SeedError) as ctx:
            await internal_services.seed_internal_services(db, 'aweber', {})

        self.assertIn('imbi-scheduler', str(ctx.exception))
        self.assertIn('role or organization not found', str(ctx.exception))

    async def test_optional_service_without_role_is_skipped(self) -> None:
        """An upgrade without the new roles still seeds the others."""
        db = FakeGraph({'MERGE (s)-[m:MEMBER_OF]->(o)': [{'m': 'edge'}]})

        with self.assertLogs(internal_services.LOGGER, 'WARNING'):
            results = await internal_services.seed_internal_services(
                db, 'aweber', {}
            )

        self.assertEqual(
            [result.service.slug for result in results],
            ['imbi-scheduler', 'imbi-gateway', 'imbi-workflows'],
        )

    async def test_optional_service_with_a_key_needs_its_role(self) -> None:
        """A key that the environment gives is not left unseeded."""
        db = FakeGraph({'MERGE (s)-[m:MEMBER_OF]->(o)': [{'m': 'edge'}]})

        with self.assertRaises(internal_services.SeedError) as ctx:
            await internal_services.seed_internal_services(
                db, 'aweber', {'IMBI_ASSISTANT_API_TOKEN': 'ik_a_b'}
            )

        self.assertIn('IMBI_ASSISTANT_API_TOKEN', str(ctx.exception))
        self.assertIn('setup-permissions', str(ctx.exception))

    async def test_missing_optional_role_fails_before_any_write(self) -> None:
        """No credential is generated when a later role check fails."""
        db = FakeGraph({'MERGE (s)-[m:MEMBER_OF]->(o)': [{'m': 'edge'}]})

        with self.assertRaises(internal_services.SeedError):
            await internal_services.seed_internal_services(
                db, 'aweber', {'IMBI_SLACKBOT_API_TOKEN': 'ik_a_b'}
            )

        self.assertEqual(db.created, [])
        self.assertEqual(db.issued('CREATE (n:'), [])
        self.assertEqual(db.issued('MERGE (s)-[m:MEMBER_OF]->(o)'), [])

    async def test_half_a_credential_fails_before_any_write(self) -> None:
        """No credential is generated when a later pair is half set."""
        db = FakeGraph({'MERGE (s)-[m:MEMBER_OF]->(o)': [{'m': 'edge'}]})

        with self.assertRaises(internal_services.SeedError) as ctx:
            await internal_services.seed_internal_services(
                db, 'aweber', {'IMBI_WORKFLOWS_SA_CLIENT_ID': 'cc_a'}
            )

        self.assertIn('IMBI_WORKFLOWS_SA_CLIENT_SECRET', str(ctx.exception))
        self.assertEqual(db.created, [])
        self.assertEqual(db.issued('CREATE (n:'), [])

    async def test_existing_account_is_not_recreated(self) -> None:
        """An account already present is not written again."""
        db = FakeGraph({'MERGE (s)-[m:MEMBER_OF]->(o)': [{'m': 'edge'}]})
        db.match_result = [object()]

        results = await internal_services.seed_internal_services(
            db, 'aweber', {}
        )

        self.assertFalse(any(result.account_created for result in results))
        self.assertEqual(db.created, [])

    async def test_taken_client_id_fails_before_any_write(self) -> None:
        """No credential is generated when a later client id is taken."""
        db = FakeGraph(
            {
                'MATCH (r:Role': [{'slug': 'role'}],
                'RETURN s.slug AS owner': [{'owner': 'someone-else'}],
            }
        )

        with self.assertRaises(internal_services.SeedError):
            await internal_services.seed_internal_services(
                db,
                'aweber',
                {
                    'IMBI_PM_SA_CLIENT_ID': 'cc_taken',
                    'IMBI_PM_SA_CLIENT_SECRET': 'shhh',
                },
            )

        self.assertEqual(db.created, [])
        self.assertEqual(db.issued('CREATE (n:'), [])

    async def test_shared_client_id_fails_before_any_write(self) -> None:
        db = FakeGraph({'MATCH (r:Role': [{'slug': 'role'}]})

        with self.assertRaisesRegex(
            internal_services.SeedError, 'same ClientCredential'
        ):
            await internal_services.seed_internal_services(
                db,
                'aweber',
                {
                    'IMBI_WORKFLOWS_SA_CLIENT_ID': 'cc_shared',
                    'IMBI_WORKFLOWS_SA_CLIENT_SECRET': 'shhh',
                    'IMBI_PM_SA_CLIENT_ID': 'cc_shared',
                    'IMBI_PM_SA_CLIENT_SECRET': 'shhh',
                },
            )

        self.assertEqual(db.created, [])
        self.assertEqual(db.issued('CREATE (n:'), [])

    async def test_org_account_of_optional_service_is_skipped(self) -> None:
        """An organization account at imbi-pm stops only imbi-pm."""

        class OrgPmGraph(FakeGraph):
            async def match(
                self,
                node_type: type,
                params: dict[str, typing.Any] | None = None,
                order_by: str | None = None,
            ) -> list[object]:
                if params == {'slug': 'imbi-pm'}:
                    return [mock.Mock(org_id='org-1')]
                return []

        responses: dict[str, list[dict[str, object]]] = {
            'MERGE (s)-[m:MEMBER_OF]->(o)': [{'m': 'edge'}],
            'MATCH (r:Role': [{'slug': 'role'}],
        }

        with self.assertLogs(internal_services.LOGGER, 'WARNING'):
            results = await internal_services.seed_internal_services(
                OrgPmGraph(responses), 'aweber', {}
            )

        slugs = [result.service.slug for result in results]
        self.assertIn('imbi-scheduler', slugs)
        self.assertNotIn('imbi-pm', slugs)

        with self.assertRaises(internal_services.SeedError):
            await internal_services.seed_internal_services(
                OrgPmGraph(responses),
                'aweber',
                {'IMBI_PM_SA_CLIENT_SECRET': 'shhh'},
            )

    async def test_an_account_of_an_organization_is_refused(self) -> None:
        """An org admin's account with a service slug gets no role."""
        db = FakeGraph({'MERGE (s)-[m:MEMBER_OF]->(o)': [{'m': 'edge'}]})
        db.match_result = [mock.Mock(org_id='org-1')]

        with self.assertRaises(internal_services.SeedError):
            await internal_services.seed_internal_services(db, 'aweber', {})

        self.assertEqual(db.issued('MERGE (s)-[m:MEMBER_OF]->(o)'), [])


class ClientCredentialTestCase(unittest.IsolatedAsyncioTestCase):
    """Credential handling for imbi-scheduler."""

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(
            mock.patch.object(
                internal_services.password,
                'hash_password',
                side_effect=lambda secret: f'hashed:{secret}',
            )
        )
        self.enterContext(
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda value: value,
            )
        )

    async def test_environment_value_is_written(self) -> None:
        """A supplied credential is created with the supplied client id."""
        db = FakeGraph({'MERGE (s)-[m:MEMBER_OF]->(o)': [{'m': 'edge'}]})

        outcome, emit = await internal_services._ensure_client_credential(
            db,
            SCHEDULER,
            {
                'IMBI_SCHEDULER_SA_CLIENT_ID': 'cc_supplied',
                'IMBI_SCHEDULER_SA_CLIENT_SECRET': 'shhh',
            },
        )

        self.assertEqual(outcome, 'supplied')
        self.assertEqual(emit, {})
        self.assertEqual(len(db.issued('CREATE (n:ClientCredential')), 1)

    async def test_environment_value_repoints_existing(self) -> None:
        """A credential the environment names has its hash rewritten."""
        db = FakeGraph({'SET c.client_secret_hash': [{'c': 'credential'}]})

        outcome, _emit = await internal_services._ensure_client_credential(
            db,
            SCHEDULER,
            {
                'IMBI_SCHEDULER_SA_CLIENT_ID': 'cc_supplied',
                'IMBI_SCHEDULER_SA_CLIENT_SECRET': 'shhh',
            },
        )

        self.assertEqual(outcome, 'supplied')
        self.assertEqual(db.issued('CREATE (n:ClientCredential'), [])

    async def test_client_id_owned_by_another_account_raises(self) -> None:
        """A supplied client id another account holds is not duplicated.

        The owner-scoped re-point MATCH would not bind, so seeding would
        CREATE a second node with the same client_id. Nothing enforces
        uniqueness and the token grant matches client_id without an owner
        constraint, so which account authenticates would come down to row
        order.
        """
        db = FakeGraph({'RETURN s.slug AS owner': [{'owner': 'someone-else'}]})

        with self.assertRaises(internal_services.SeedError) as ctx:
            await internal_services._ensure_client_credential(
                db,
                SCHEDULER,
                {
                    'IMBI_SCHEDULER_SA_CLIENT_ID': 'cc_taken',
                    'IMBI_SCHEDULER_SA_CLIENT_SECRET': 'shhh',
                },
            )

        self.assertIn('someone-else', str(ctx.exception))
        self.assertIn('cc_taken', str(ctx.exception))
        self.assertEqual(db.issued('CREATE (n:ClientCredential'), [])
        self.assertEqual(db.issued('SET c.client_secret_hash'), [])

    async def test_concurrent_create_repoints_instead_of_failing(
        self,
    ) -> None:
        """Losing the CREATE race re-points the winner's node.

        ``client_id`` is uniquely indexed, so a concurrent seed cannot
        duplicate it -- but without handling, the loser surfaced a raw
        UniqueViolation and setup exited non-zero for a credential that
        by then existed and was correct.
        """
        db = RacingGraph(
            'SET c.client_secret_hash', 'CREATE (n:ClientCredential'
        )

        await internal_services._write_client_credential(
            db, SCHEDULER, 'cc_supplied', 'shhh'
        )

        self.assertTrue(db.lost_race)
        # Once before the CREATE, once after losing the race to it.
        self.assertEqual(len(db.issued('SET c.client_secret_hash')), 2)

    async def test_existing_credential_is_not_rotated(self) -> None:
        """Re-seeding leaves a live credential exactly as it was."""
        db = FakeGraph({'RETURN count(c) AS live': [{'live': 1}]})

        outcome, emit = await internal_services._ensure_client_credential(
            db, SCHEDULER, {}
        )

        self.assertEqual(outcome, 'unchanged')
        self.assertEqual(emit, {})
        self.assertEqual(db.issued('CREATE (n:ClientCredential'), [])
        self.assertEqual(db.issued('SET c.client_secret_hash'), [])

    async def test_revoked_credential_does_not_suppress_seeding(self) -> None:
        """A revoked credential is not a credential."""
        db = FakeGraph({'RETURN count(c) AS live': [{'live': 0}]})

        outcome, _emit = await internal_services._ensure_client_credential(
            db, SCHEDULER, {}
        )

        self.assertEqual(outcome, 'generated')

    async def test_live_check_tolerates_a_missing_revoked_property(
        self,
    ) -> None:
        """The liveness filter coalesces rather than comparing to null.

        ``c.revoked = false`` is null on a node predating the property,
        so a live credential would read as missing and every run would
        mint another one and print another secret.
        """
        db = FakeGraph({'RETURN count(c) AS live': [{'live': 1}]})

        await internal_services._ensure_client_credential(db, SCHEDULER, {})

        self.assertIn(
            'coalesce(c.revoked, false) = false',
            db.issued('RETURN count(c) AS live')[0],
        )

    async def test_generated_credential_is_emitted(self) -> None:
        """Nothing supplied and nothing stored mints a printable pair."""
        db = FakeGraph({})

        outcome, emit = await internal_services._ensure_client_credential(
            db, SCHEDULER, {}
        )

        self.assertEqual(outcome, 'generated')
        self.assertEqual(
            sorted(emit),
            [
                'IMBI_SCHEDULER_SA_CLIENT_ID',
                'IMBI_SCHEDULER_SA_CLIENT_SECRET',
            ],
        )
        self.assertTrue(
            emit['IMBI_SCHEDULER_SA_CLIENT_ID'].startswith('cc_'),
        )
        self.assertEqual(len(db.issued('CREATE (n:ClientCredential')), 1)

    async def test_client_id_without_secret_raises(self) -> None:
        """Half a supplied credential fails loudly, seeding nothing.

        Generating a different pair instead would leave the deployment
        holding a client id whose secret the database has never seen, so
        the service starts and authenticates nobody.
        """
        db = FakeGraph({})

        with self.assertRaises(internal_services.SeedError) as ctx:
            await internal_services._ensure_client_credential(
                db, SCHEDULER, {'IMBI_SCHEDULER_SA_CLIENT_ID': 'cc_supplied'}
            )

        self.assertIn('IMBI_SCHEDULER_SA_CLIENT_SECRET', str(ctx.exception))
        self.assertEqual(db.issued('CREATE (n:ClientCredential'), [])

    async def test_secret_without_client_id_raises(self) -> None:
        """The mirror case: a secret naming nothing to verify it."""
        db = FakeGraph({})

        with self.assertRaises(internal_services.SeedError) as ctx:
            await internal_services._ensure_client_credential(
                db, SCHEDULER, {'IMBI_SCHEDULER_SA_CLIENT_SECRET': 'shhh'}
            )

        self.assertIn('IMBI_SCHEDULER_SA_CLIENT_ID', str(ctx.exception))
        self.assertEqual(db.issued('CREATE (n:ClientCredential'), [])


class ApiKeyTestCase(unittest.IsolatedAsyncioTestCase):
    """Credential handling for imbi-gateway."""

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(
            mock.patch.object(
                internal_services.password,
                'hash_password',
                side_effect=lambda secret: f'hashed:{secret}',
            )
        )
        self.enterContext(
            mock.patch(
                'imbi.common.graph.parse_agtype',
                side_effect=lambda value: value,
            )
        )

    async def test_supplied_key_is_written(self) -> None:
        """The ik_<id>_<secret> form is split the way auth splits it."""
        db = FakeGraph({})

        outcome, emit = await internal_services._ensure_api_key(
            db, GATEWAY, {'IMBI_GATEWAY_API_TOKEN': 'ik_abc123_s3cret_value'}
        )

        self.assertEqual(outcome, 'supplied')
        self.assertEqual(emit, {})
        created = db.issued('CREATE (n:APIKey')
        self.assertEqual(len(created), 1)

    async def test_key_id_owned_by_another_account_raises(self) -> None:
        """A supplied key id another account holds is not duplicated."""
        db = FakeGraph({'RETURN s.slug AS owner': [{'owner': 'someone-else'}]})

        with self.assertRaises(internal_services.SeedError) as ctx:
            await internal_services._ensure_api_key(
                db, GATEWAY, {'IMBI_GATEWAY_API_TOKEN': 'ik_taken_s3cret'}
            )

        self.assertIn('someone-else', str(ctx.exception))
        self.assertIn('ik_taken', str(ctx.exception))
        self.assertEqual(db.issued('CREATE (n:APIKey'), [])
        self.assertEqual(db.issued('SET k.key_hash'), [])

    async def test_concurrent_create_repoints_instead_of_failing(
        self,
    ) -> None:
        """Same lost-race handling as the client credential path."""
        db = RacingGraph('SET k.key_hash', 'CREATE (n:APIKey')

        await internal_services._write_api_key(
            db, GATEWAY, 'ik_abc123', 's3cret'
        )

        self.assertTrue(db.lost_race)
        self.assertEqual(len(db.issued('SET k.key_hash')), 2)

    async def test_malformed_key_raises(self) -> None:
        """A token no request could authenticate is refused at seed time."""
        db = FakeGraph({})

        with self.assertRaises(internal_services.SeedError) as ctx:
            await internal_services._ensure_api_key(
                db, GATEWAY, {'IMBI_GATEWAY_API_TOKEN': 'not-an-imbi-key'}
            )

        self.assertIn('IMBI_GATEWAY_API_TOKEN', str(ctx.exception))

    async def test_generated_key_is_emitted_whole(self) -> None:
        """The emitted value is the full key, not just its secret half."""
        db = FakeGraph({})

        outcome, emit = await internal_services._ensure_api_key(
            db, GATEWAY, {}
        )

        self.assertEqual(outcome, 'generated')
        self.assertTrue(emit['IMBI_GATEWAY_API_TOKEN'].startswith('ik_'))
        self.assertIsNotNone(
            internal_services._parse_api_key(emit['IMBI_GATEWAY_API_TOKEN']),
        )

    async def test_supplied_key_repoints_existing(self) -> None:
        """A key the environment names has its hash rewritten."""
        db = FakeGraph({'SET k.key_hash': [{'k': 'key'}]})

        outcome, _emit = await internal_services._ensure_api_key(
            db, GATEWAY, {'IMBI_GATEWAY_API_TOKEN': 'ik_abc123_s3cret'}
        )

        self.assertEqual(outcome, 'supplied')
        self.assertEqual(db.issued('CREATE (n:APIKey'), [])

    async def test_missing_account_raises(self) -> None:
        """A credential cannot be wired to an account that is not there."""
        db = FakeGraph({'CREATE (n:APIKey': []})

        with self.assertRaises(internal_services.SeedError) as ctx:
            await internal_services._ensure_api_key(
                db, GATEWAY, {'IMBI_GATEWAY_API_TOKEN': 'ik_abc123_s3cret'}
            )

        self.assertIn('imbi-gateway', str(ctx.exception))

    async def test_existing_key_is_not_rotated(self) -> None:
        """Re-seeding leaves a live API key exactly as it was."""
        db = FakeGraph({'RETURN count(c) AS live': [{'live': 1}]})

        outcome, emit = await internal_services._ensure_api_key(
            db, GATEWAY, {}
        )

        self.assertEqual(outcome, 'unchanged')
        self.assertEqual(emit, {})
        self.assertEqual(db.issued('CREATE (n:APIKey'), [])


class ParseApiKeyTestCase(unittest.TestCase):
    """``_parse_api_key`` accepts exactly what authentication accepts."""

    def test_valid_key(self) -> None:
        self.assertEqual(
            internal_services._parse_api_key('ik_abcd_secret_with_underscore'),
            ('ik_abcd', 'secret_with_underscore'),
        )

    def test_rejected_forms(self) -> None:
        for value in ('', 'ik', 'ik_abcd', 'xx_abcd_secret', 'ik__secret'):
            with self.subTest(value=value):
                self.assertIsNone(internal_services._parse_api_key(value))


class InternalServiceTableTestCase(unittest.TestCase):
    """Invariants of the :data:`INTERNAL_SERVICES` table."""

    def test_client_id_var_present_for_client_credentials(self) -> None:
        """Only API keys may omit ``client_id_var``.

        ``_ensure_client_credential`` reads it unconditionally, so a
        client-credential entry without one would fail at seed time.
        """
        for service in internal_services.INTERNAL_SERVICES:
            with self.subTest(service=service.slug):
                if service.credential == 'client_credential':
                    self.assertIsNotNone(service.client_id_var)
                else:
                    self.assertIsNone(service.client_id_var)

    def test_roles_are_seeded(self) -> None:
        """Every role named here is one ``seed_default_roles`` creates."""
        from imbi.api.auth import seed

        seeded = {role[0] for role in seed.DEFAULT_ROLES}
        for service in internal_services.INTERNAL_SERVICES:
            with self.subTest(service=service.slug):
                self.assertIn(service.role_slug, seeded)
