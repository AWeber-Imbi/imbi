"""Tests for the GitHub-native project-doctor analysis plugin."""

import json
import unittest

import httpx
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from imbi.common.plugins.base import (
    AnalysisResultItem,
    PluginContext,
    ServiceConnection,
)
from imbi.common.plugins.errors import (
    PluginAuthenticationFailed,
    PluginRemediationNotSupported,
)
from imbi.plugins.github import _app_auth
from imbi.plugins.github.doctor import (
    _REPAIR_EDGE,
    _REPAIR_GITHUB_LINK,
    _REPAIR_HOMEPAGE,
    GitHubDoctor,
)

_HOST = 'aweber.ghe.com'
_API_BASE = 'https://api.aweber.ghe.com'
_CANONICAL = f'{_API_BASE}/repositories/134741'
_DASHBOARD = f'https://{_HOST}/aweber/demo'
_UI_URL = 'https://imbi.example.com/projects/p'
_REPO_PAYLOAD = {
    'id': 134741,
    'html_url': _DASHBOARD,
    'name': 'demo',
    'full_name': 'aweber/demo',
    'homepage': _UI_URL,
}
_PATCH_URL = f'{_API_BASE}/repos/aweber/demo'

_TPS_SLUG = 'aweber-github'
_CREDS = {'access_token': 'gho_test'}


def _gen_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


# Generated once for the module; signing only needs a valid RSA key.
_APP_KEY_PEM = _gen_pem()
_FAR_FUTURE = '2099-01-01T00:00:00Z'


def _ctx(
    *,
    service_slug: str | None = _TPS_SLUG,
    connections: list[ServiceConnection] | None = None,
    links: dict[str, str] | None = None,
    options: dict[str, str] | None = None,
    project_ui_url: str | None = _UI_URL,
) -> PluginContext:
    if connections is None:
        connections = [
            ServiceConnection(
                integration_slug=_TPS_SLUG,
                identifier='134741',
                canonical_url=_CANONICAL,
                verified_identifier='134741',
            )
        ]
    default_links: dict[str, str] = {
        _TPS_SLUG: _DASHBOARD,
        'github-repository': _DASHBOARD,
    }
    return PluginContext(
        project_id='p',
        project_slug='demo',
        org_slug='aweber',
        integration_slug=service_slug,
        integration_options=(
            options
            if options is not None
            else {'flavor': 'ghec', 'host': _HOST}
        ),
        service_connections=connections,
        project_links=links if links is not None else default_links,
        project_ui_url=project_ui_url,
    )


def _by_slug(
    items: list[AnalysisResultItem],
) -> dict[str, AnalysisResultItem]:
    return {i.slug: i for i in items}


class CapabilityWiringTestCase(unittest.TestCase):
    def test_analysis_capability_bound_to_doctor(self) -> None:
        # The doctor is exposed as the GitHub plugin's ``analysis``
        # capability; host + credentials come from the Integration.
        from imbi.plugins.github.plugin import GitHubPlugin

        analysis = next(
            c
            for c in GitHubPlugin.manifest.capabilities
            if c.kind == 'analysis'
        )
        self.assertIs(analysis.handler, GitHubDoctor)


class AnalyzeTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_warns_without_service_binding(self) -> None:
        plugin = GitHubDoctor()
        results = await plugin.analyze(_ctx(service_slug=None), {})
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].slug, 'exists-in')
        self.assertEqual(results[0].status, 'warn')

    async def test_warns_when_no_connection(self) -> None:
        plugin = GitHubDoctor()
        results = await plugin.analyze(_ctx(connections=[]), {})
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].slug, 'exists-in')
        self.assertEqual(results[0].status, 'warn')
        # The no-edge warning offers a Fix action to create the edge.
        offer = results[0].remediation
        self.assertIsNotNone(offer)
        assert offer is not None
        self.assertEqual(offer.id, _REPAIR_EDGE)

    async def test_warns_when_no_integration_flavor(self) -> None:
        # Without a valid integration flavor the host cannot be resolved.
        plugin = GitHubDoctor()
        results = await plugin.analyze(_ctx(options={}), _CREDS)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].slug, 'connection')
        self.assertEqual(results[0].status, 'warn')

    def tearDown(self) -> None:
        # App installation tokens are cached process-wide; reset so an
        # App-cred test doesn't leak a minted token into later tests.
        _app_auth.reset_cache()

    @respx.mock
    async def test_happy_path(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        plugin = GitHubDoctor()
        results = await plugin.analyze(_ctx(), _CREDS)
        by = _by_slug(results)
        self.assertEqual(len(results), 9)
        self.assertEqual(by['exists-in'].status, 'pass')
        self.assertEqual(by['identifier-verified'].status, 'pass')
        self.assertEqual(by['canonical-url'].status, 'pass')
        self.assertEqual(by['identifier-type'].status, 'pass')
        self.assertEqual(by['identifier-match'].status, 'pass')
        self.assertEqual(by['canonical-url-shape'].status, 'pass')
        self.assertEqual(by['dashboard-url-match'].status, 'pass')
        self.assertEqual(by['github-repository-link-match'].status, 'pass')
        self.assertEqual(by['homepage-url-match'].status, 'pass')

    @respx.mock
    async def test_identifier_not_integer(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        plugin = GitHubDoctor()
        results = await plugin.analyze(
            _ctx(
                connections=[
                    ServiceConnection(
                        integration_slug=_TPS_SLUG,
                        identifier='abc',
                        canonical_url=_CANONICAL,
                    )
                ]
            ),
            _CREDS,
        )
        self.assertEqual(_by_slug(results)['identifier-type'].status, 'fail')

    @respx.mock
    async def test_identifier_mismatch(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json={**_REPO_PAYLOAD, 'id': 999})
        )
        plugin = GitHubDoctor()
        results = await plugin.analyze(_ctx(), _CREDS)
        self.assertEqual(_by_slug(results)['identifier-match'].status, 'fail')

    @respx.mock
    async def test_canonical_url_wrong_shape(self) -> None:
        # Canonical URL uses /repos/owner/repo instead of /repositories/{id}
        bad_canonical = f'{_API_BASE}/repos/aweber/demo'
        respx.get(bad_canonical).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        plugin = GitHubDoctor()
        results = await plugin.analyze(
            _ctx(
                connections=[
                    ServiceConnection(
                        integration_slug=_TPS_SLUG,
                        identifier='134741',
                        canonical_url=bad_canonical,
                    )
                ]
            ),
            _CREDS,
        )
        self.assertEqual(
            _by_slug(results)['canonical-url-shape'].status,
            'fail',
        )

    @respx.mock
    async def test_canonical_url_wrong_host(self) -> None:
        # Canonical URL points at api.github.com instead of
        # api.aweber.ghe.com. The Bearer token must never be sent to that
        # smuggled host: the fetch is rebuilt through the resolved
        # api_base (api.aweber.ghe.com) from the trusted repo id, so the
        # request lands on _CANONICAL. The shape check still fails because
        # it inspects the raw stored URL.
        wrong_host_canonical = 'https://api.github.com/repositories/134741'
        github_route = respx.get(wrong_host_canonical).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        plugin = GitHubDoctor()
        results = await plugin.analyze(
            _ctx(
                connections=[
                    ServiceConnection(
                        integration_slug=_TPS_SLUG,
                        identifier='134741',
                        canonical_url=wrong_host_canonical,
                    )
                ]
            ),
            _CREDS,
        )
        self.assertFalse(github_route.called)
        self.assertEqual(
            _by_slug(results)['canonical-url-shape'].status,
            'fail',
        )

    @respx.mock
    async def test_dashboard_url_missing(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        plugin = GitHubDoctor()
        # No TPS-slug key in project_links
        results = await plugin.analyze(
            _ctx(links={'github-repository': _DASHBOARD}),
            _CREDS,
        )
        self.assertEqual(
            _by_slug(results)['dashboard-url-match'].status,
            'warn',
        )

    @respx.mock
    async def test_dashboard_url_mismatch(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        plugin = GitHubDoctor()
        results = await plugin.analyze(
            _ctx(
                links={
                    _TPS_SLUG: f'https://{_HOST}/aweber/other',
                    'github-repository': _DASHBOARD,
                }
            ),
            _CREDS,
        )
        self.assertEqual(
            _by_slug(results)['dashboard-url-match'].status,
            'fail',
        )

    @respx.mock
    async def test_github_repository_link_missing(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        plugin = GitHubDoctor()
        results = await plugin.analyze(
            _ctx(links={_TPS_SLUG: _DASHBOARD}),
            _CREDS,
        )
        self.assertEqual(
            _by_slug(results)['github-repository-link-match'].status,
            'warn',
        )

    @respx.mock
    async def test_github_repository_link_mismatch(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        plugin = GitHubDoctor()
        results = await plugin.analyze(
            _ctx(
                links={
                    _TPS_SLUG: _DASHBOARD,
                    'github-repository': f'https://{_HOST}/aweber/other',
                }
            ),
            _CREDS,
        )
        self.assertEqual(
            _by_slug(results)['github-repository-link-match'].status,
            'fail',
        )

    @respx.mock
    async def test_github_repository_link_matches(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        plugin = GitHubDoctor()
        results = await plugin.analyze(_ctx(), _CREDS)
        self.assertEqual(
            _by_slug(results)['github-repository-link-match'].status,
            'pass',
        )

    @respx.mock
    async def test_homepage_mismatch(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(
                200,
                json={**_REPO_PAYLOAD, 'homepage': 'https://example.com'},
            )
        )
        results = await GitHubDoctor().analyze(_ctx(), _CREDS)
        item = _by_slug(results)['homepage-url-match']
        self.assertEqual(item.status, 'fail')
        self.assertIn(_UI_URL, item.description)
        assert item.remediation is not None
        self.assertEqual(item.remediation.id, _REPAIR_HOMEPAGE)

    @respx.mock
    async def test_homepage_unset(self) -> None:
        # GitHub reports an unset homepage as null (or '' on some
        # flavors); both are a soft finding with the repair offered.
        for unset in (None, ''):
            with self.subTest(homepage=unset):
                respx.get(_CANONICAL).mock(
                    return_value=httpx.Response(
                        200, json={**_REPO_PAYLOAD, 'homepage': unset}
                    )
                )
                results = await GitHubDoctor().analyze(_ctx(), _CREDS)
                item = _by_slug(results)['homepage-url-match']
                self.assertEqual(item.status, 'warn')
                assert item.remediation is not None
                self.assertEqual(item.remediation.id, _REPAIR_HOMEPAGE)

    @respx.mock
    async def test_homepage_check_skipped_when_disabled(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(
                200, json={**_REPO_PAYLOAD, 'homepage': 'https://example.com'}
            )
        )
        results = await GitHubDoctor().analyze(
            _ctx(
                options={
                    'flavor': 'ghec',
                    'host': _HOST,
                    'set_homepage': False,
                }
            ),
            _CREDS,
        )
        self.assertNotIn('homepage-url-match', _by_slug(results))

    @respx.mock
    async def test_homepage_unavailable_item_skipped_when_disabled(
        self,
    ) -> None:
        respx.get(_CANONICAL).mock(return_value=httpx.Response(500))
        results = await GitHubDoctor().analyze(
            _ctx(
                options={
                    'flavor': 'ghec',
                    'host': _HOST,
                    'set_homepage': False,
                }
            ),
            _CREDS,
        )
        by = _by_slug(results)
        self.assertIn('identifier-match', by)
        self.assertNotIn('homepage-url-match', by)

    @respx.mock
    async def test_homepage_unverifiable_without_ui_url(self) -> None:
        # No IMBI_UI_URL on the API: nothing to compare against, and no
        # repair is offered because there is nothing to write.
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        results = await GitHubDoctor().analyze(
            _ctx(project_ui_url=None), _CREDS
        )
        item = _by_slug(results)['homepage-url-match']
        self.assertEqual(item.status, 'warn')
        self.assertIsNone(item.remediation)

    @respx.mock
    async def test_canonical_fetch_fails_401_no_token(self) -> None:
        respx.get(_CANONICAL).mock(return_value=httpx.Response(401))
        plugin = GitHubDoctor()
        results = await plugin.analyze(_ctx(), {})
        by = _by_slug(results)
        self.assertEqual(by['canonical-url'].status, 'warn')
        # Body-dependent checks should all be warn when fetch fails
        self.assertEqual(by['identifier-type'].status, 'warn')
        self.assertEqual(by['identifier-match'].status, 'warn')

    @respx.mock
    async def test_canonical_fetch_fails_401_with_token(self) -> None:
        respx.get(_CANONICAL).mock(return_value=httpx.Response(401))
        plugin = GitHubDoctor()
        results = await plugin.analyze(_ctx(), _CREDS)
        self.assertEqual(_by_slug(results)['canonical-url'].status, 'fail')

    @respx.mock
    async def test_app_credentials_mint_token_for_analysis(self) -> None:
        # An App-only integration (app_id + private_key) must analyze
        # successfully by minting an installation token via the sync
        # path's resolver -- not warn "no token configured".
        token_route = respx.post(
            'https://api.aweber.ghe.com/app/installations/55/access_tokens'
        ).mock(
            return_value=httpx.Response(
                201, json={'token': 'ghs_minted', 'expires_at': _FAR_FUTURE}
            )
        )
        repo_route = respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        plugin = GitHubDoctor()
        results = await plugin.analyze(
            _ctx(),
            {
                'app_id': '971',
                'private_key': _APP_KEY_PEM,
                'installation_id': '55',
            },
        )
        self.assertEqual(_by_slug(results)['canonical-url'].status, 'pass')
        self.assertEqual(token_route.call_count, 1)
        self.assertEqual(
            'Bearer ghs_minted',
            repo_route.calls.last.request.headers['authorization'],
        )

    @respx.mock
    async def test_canonical_fetch_404(self) -> None:
        respx.get(_CANONICAL).mock(return_value=httpx.Response(404))
        plugin = GitHubDoctor()
        results = await plugin.analyze(_ctx(), _CREDS)
        by = _by_slug(results)
        self.assertEqual(by['canonical-url'].status, 'fail')
        self.assertEqual(by['identifier-match'].status, 'warn')

    @respx.mock
    async def test_transport_error(self) -> None:
        respx.get(_CANONICAL).mock(side_effect=httpx.ConnectError('boom'))
        plugin = GitHubDoctor()
        results = await plugin.analyze(_ctx(), _CREDS)
        self.assertEqual(_by_slug(results)['canonical-url'].status, 'fail')

    @respx.mock
    async def test_derives_url_from_links_when_no_canonical_url(self) -> None:
        derived_url = f'{_API_BASE}/repos/aweber/demo'
        respx.get(derived_url).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        plugin = GitHubDoctor()
        results = await plugin.analyze(
            _ctx(
                connections=[
                    ServiceConnection(
                        integration_slug=_TPS_SLUG,
                        identifier='134741',
                        canonical_url=None,
                    )
                ],
            ),
            _CREDS,
        )
        by = _by_slug(results)
        self.assertEqual(by['canonical-url'].status, 'pass')
        # No canonical URL on the edge → shape check should warn
        self.assertEqual(by['canonical-url-shape'].status, 'warn')

    @respx.mock
    async def test_token_fallback_credential(self) -> None:
        # The 'token' key is the documented fallback for 'access_token'.
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        plugin = GitHubDoctor()
        results = await plugin.analyze(_ctx(), {'token': 'gho_fallback'})
        self.assertEqual(_by_slug(results)['canonical-url'].status, 'pass')

    @respx.mock
    async def test_non_object_body_fails(self) -> None:
        # A 2xx with a malformed / non-object body must not raise; it is
        # reported as a failed canonical-url check.
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, text='not json')
        )
        plugin = GitHubDoctor()
        results = await plugin.analyze(_ctx(), _CREDS)
        by = _by_slug(results)
        self.assertEqual(by['canonical-url'].status, 'fail')
        self.assertEqual(by['identifier-match'].status, 'warn')


class RemediationOfferTestCase(unittest.IsolatedAsyncioTestCase):
    @respx.mock
    async def test_fail_findings_carry_offers(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json={**_REPO_PAYLOAD, 'id': 999})
        )
        plugin = GitHubDoctor()
        results = await plugin.analyze(_ctx(), _CREDS)
        by = _by_slug(results)
        offer = by['identifier-match'].remediation
        self.assertIsNotNone(offer)
        self.assertEqual(offer.id, _REPAIR_EDGE)

    @respx.mock
    async def test_unverified_identifier_offers_the_repair(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        connection = ServiceConnection(
            integration_slug=_TPS_SLUG,
            identifier='134741',
            canonical_url=_CANONICAL,
        )
        results = await GitHubDoctor().analyze(
            _ctx(connections=[connection]), _CREDS
        )
        item = _by_slug(results)['identifier-verified']
        self.assertEqual(item.status, 'warn')
        assert item.remediation is not None
        self.assertEqual(item.remediation.id, _REPAIR_EDGE)

    @respx.mock
    async def test_passing_findings_have_no_offer(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        plugin = GitHubDoctor()
        results = await plugin.analyze(_ctx(), _CREDS)
        for item in results:
            self.assertIsNone(item.remediation)


class RemediateTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_id_raises(self) -> None:
        plugin = GitHubDoctor()
        with self.assertRaises(PluginRemediationNotSupported):
            await plugin.remediate(_ctx(), _CREDS, 'bogus')

    async def test_no_service_binding_failed(self) -> None:
        plugin = GitHubDoctor()
        result = await plugin.remediate(
            _ctx(service_slug=None), _CREDS, _REPAIR_EDGE
        )
        self.assertEqual(result.status, 'failed')

    async def test_github_link_repair_no_connection_failed(self) -> None:
        # The github-repository link repair still requires an edge.
        plugin = GitHubDoctor()
        result = await plugin.remediate(
            _ctx(connections=[]), _CREDS, _REPAIR_GITHUB_LINK
        )
        self.assertEqual(result.status, 'failed')

    @respx.mock
    async def test_edge_create_when_no_connection(self) -> None:
        # No EXISTS_IN edge yet: the repo is resolved from the project
        # links and a ServiceWriteback is emitted to create the edge.
        repo_url = f'{_API_BASE}/repos/aweber/demo'
        respx.get(repo_url).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        plugin = GitHubDoctor()
        ctx = _ctx(connections=[])
        result = await plugin.remediate(ctx, _CREDS, _REPAIR_EDGE)
        self.assertEqual(result.status, 'fixed')
        assert ctx.service_writeback is not None
        self.assertEqual(ctx.service_writeback.identifier, '134741')
        self.assertEqual(ctx.service_writeback.canonical_url, _CANONICAL)
        self.assertEqual(
            ctx.service_writeback.dashboard_links, {_TPS_SLUG: _DASHBOARD}
        )

    async def test_edge_create_unresolvable_repo_failed(self) -> None:
        # No edge and no resolvable link -> cannot determine the repo.
        plugin = GitHubDoctor()
        result = await plugin.remediate(
            _ctx(connections=[], links={}), _CREDS, _REPAIR_EDGE
        )
        self.assertEqual(result.status, 'failed')

    @respx.mock
    async def test_edge_repair_emits_service_writeback(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json={**_REPO_PAYLOAD, 'id': 999})
        )
        plugin = GitHubDoctor()
        ctx = _ctx(
            connections=[
                ServiceConnection(
                    integration_slug=_TPS_SLUG,
                    identifier='134741',
                    canonical_url=_CANONICAL,
                )
            ]
        )
        result = await plugin.remediate(ctx, _CREDS, _REPAIR_EDGE)
        self.assertEqual(result.status, 'fixed')
        self.assertIsNotNone(ctx.service_writeback)
        assert ctx.service_writeback is not None
        self.assertEqual(ctx.service_writeback.identifier, '999')
        self.assertEqual(
            ctx.service_writeback.canonical_url,
            f'{_API_BASE}/repositories/999',
        )
        self.assertEqual(
            ctx.service_writeback.dashboard_links, {_TPS_SLUG: _DASHBOARD}
        )

    @respx.mock
    async def test_edge_repair_noop_when_correct(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        plugin = GitHubDoctor()
        ctx = _ctx()
        result = await plugin.remediate(ctx, _CREDS, _REPAIR_EDGE)
        self.assertEqual(result.status, 'noop')
        self.assertIsNone(ctx.service_writeback)

    @respx.mock
    async def test_edge_repair_verifies_an_unverified_edge(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        ctx = _ctx(
            connections=[
                ServiceConnection(
                    integration_slug=_TPS_SLUG,
                    identifier='134741',
                    canonical_url=_CANONICAL,
                )
            ]
        )
        result = await GitHubDoctor().remediate(ctx, _CREDS, _REPAIR_EDGE)
        self.assertEqual(result.status, 'fixed')
        assert ctx.service_writeback is not None
        self.assertEqual(ctx.service_writeback.identifier, '134741')

    @respx.mock
    async def test_github_link_repair_emits_link_writeback(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        plugin = GitHubDoctor()
        ctx = _ctx(
            links={
                _TPS_SLUG: _DASHBOARD,
                'github-repository': f'https://{_HOST}/aweber/stale',
            }
        )
        result = await plugin.remediate(ctx, _CREDS, _REPAIR_GITHUB_LINK)
        self.assertEqual(result.status, 'fixed')
        assert ctx.link_writeback is not None
        self.assertEqual(ctx.link_writeback.link_key, 'github-repository')
        self.assertEqual(ctx.link_writeback.new_url, _DASHBOARD)

    @respx.mock
    async def test_github_link_repair_noop_when_correct(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        plugin = GitHubDoctor()
        ctx = _ctx()
        result = await plugin.remediate(ctx, _CREDS, _REPAIR_GITHUB_LINK)
        self.assertEqual(result.status, 'noop')
        self.assertIsNone(ctx.link_writeback)

    @respx.mock
    async def test_homepage_repair_patches_github(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(
                200, json={**_REPO_PAYLOAD, 'homepage': ''}
            )
        )
        patch = respx.patch(_PATCH_URL).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        ctx = _ctx()
        result = await GitHubDoctor().remediate(ctx, _CREDS, _REPAIR_HOMEPAGE)
        self.assertEqual(result.status, 'fixed')
        self.assertTrue(patch.called)
        self.assertEqual(
            json.loads(patch.calls.last.request.content),
            {'homepage': _UI_URL},
        )
        # Writes to GitHub, not back into Imbi.
        self.assertIsNone(ctx.link_writeback)
        self.assertIsNone(ctx.service_writeback)

    @respx.mock
    async def test_homepage_repair_noop_when_correct(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        patch = respx.patch(_PATCH_URL)
        result = await GitHubDoctor().remediate(
            _ctx(), _CREDS, _REPAIR_HOMEPAGE
        )
        self.assertEqual(result.status, 'noop')
        self.assertFalse(patch.called)

    async def test_homepage_repair_no_connection_failed(self) -> None:
        result = await GitHubDoctor().remediate(
            _ctx(connections=[]), _CREDS, _REPAIR_HOMEPAGE
        )
        self.assertEqual(result.status, 'failed')

    @respx.mock
    async def test_homepage_repair_disabled_failed(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(
                200, json={**_REPO_PAYLOAD, 'homepage': ''}
            )
        )
        patch = respx.patch(_PATCH_URL)
        result = await GitHubDoctor().remediate(
            _ctx(
                options={
                    'flavor': 'ghec',
                    'host': _HOST,
                    'set_homepage': False,
                }
            ),
            _CREDS,
            _REPAIR_HOMEPAGE,
        )
        self.assertEqual(result.status, 'failed')
        self.assertFalse(patch.called)

    @respx.mock
    async def test_homepage_repair_without_ui_url_failed(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(
                200, json={**_REPO_PAYLOAD, 'homepage': ''}
            )
        )
        result = await GitHubDoctor().remediate(
            _ctx(project_ui_url=None), _CREDS, _REPAIR_HOMEPAGE
        )
        self.assertEqual(result.status, 'failed')

    @respx.mock
    async def test_homepage_repair_missing_full_name_failed(self) -> None:
        payload = {**_REPO_PAYLOAD, 'homepage': ''}
        del payload['full_name']
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json=payload)
        )
        result = await GitHubDoctor().remediate(
            _ctx(), _CREDS, _REPAIR_HOMEPAGE
        )
        self.assertEqual(result.status, 'failed')

    @respx.mock
    async def test_homepage_repair_patch_rejected_failed(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(
                200, json={**_REPO_PAYLOAD, 'homepage': ''}
            )
        )
        respx.patch(_PATCH_URL).mock(return_value=httpx.Response(403))
        result = await GitHubDoctor().remediate(
            _ctx(), _CREDS, _REPAIR_HOMEPAGE
        )
        self.assertEqual(result.status, 'failed')

    @respx.mock
    async def test_homepage_repair_patch_401_propagates(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(
                200, json={**_REPO_PAYLOAD, 'homepage': ''}
            )
        )
        respx.patch(_PATCH_URL).mock(return_value=httpx.Response(401))
        with self.assertRaises(PluginAuthenticationFailed):
            await GitHubDoctor().remediate(_ctx(), _CREDS, _REPAIR_HOMEPAGE)

    @respx.mock
    async def test_homepage_repair_transport_error_failed(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(
                200, json={**_REPO_PAYLOAD, 'homepage': ''}
            )
        )
        respx.patch(_PATCH_URL).mock(side_effect=httpx.ConnectError('down'))
        result = await GitHubDoctor().remediate(
            _ctx(), _CREDS, _REPAIR_HOMEPAGE
        )
        self.assertEqual(result.status, 'failed')

    @respx.mock
    async def test_401_propagates_for_identity_retry(self) -> None:
        respx.get(_CANONICAL).mock(return_value=httpx.Response(401))
        plugin = GitHubDoctor()
        with self.assertRaises(PluginAuthenticationFailed):
            await plugin.remediate(_ctx(), _CREDS, _REPAIR_EDGE)

    @respx.mock
    async def test_non_success_failed(self) -> None:
        respx.get(_CANONICAL).mock(return_value=httpx.Response(404))
        plugin = GitHubDoctor()
        result = await plugin.remediate(_ctx(), _CREDS, _REPAIR_EDGE)
        self.assertEqual(result.status, 'failed')

    @respx.mock
    async def test_token_fallback_credential(self) -> None:
        # The 'token' key is the documented fallback for 'access_token'.
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json=_REPO_PAYLOAD)
        )
        plugin = GitHubDoctor()
        result = await plugin.remediate(
            _ctx(), {'token': 'gho_fallback'}, _REPAIR_EDGE
        )
        self.assertEqual(result.status, 'noop')

    @respx.mock
    async def test_non_object_body_failed(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json=[1, 2, 3])
        )
        plugin = GitHubDoctor()
        result = await plugin.remediate(_ctx(), _CREDS, _REPAIR_EDGE)
        self.assertEqual(result.status, 'failed')

    @respx.mock
    async def test_missing_html_url_failed(self) -> None:
        respx.get(_CANONICAL).mock(
            return_value=httpx.Response(200, json={'id': 134741})
        )
        plugin = GitHubDoctor()
        result = await plugin.remediate(_ctx(), _CREDS, _REPAIR_EDGE)
        self.assertEqual(result.status, 'failed')


if __name__ == '__main__':
    unittest.main()
