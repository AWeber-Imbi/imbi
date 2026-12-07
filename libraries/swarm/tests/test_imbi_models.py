"""Tests for Imbi models."""

import unittest

from imbi.swarm import models


class ImbiEnvironmentTestCase(unittest.TestCase):
    """Test cases for ImbiEnvironment model."""

    def test_slug_required_field(self) -> None:
        """Test slug is a required field."""
        env = models.ImbiEnvironment(
            name='Production', slug='production', icon_class='fa-cloud'
        )
        self.assertEqual(env.slug, 'production')

    def test_slug_with_spaces(self) -> None:
        """Test slug can contain hyphens for multi-word names."""
        env = models.ImbiEnvironment(
            name='Staging Environment',
            slug='staging-environment',
            icon_class='fa-server',
        )
        self.assertEqual(env.slug, 'staging-environment')

    def test_slug_lowercase(self) -> None:
        """Test slug can be lowercase."""
        env = models.ImbiEnvironment(
            name='QA Testing', slug='qa-testing', icon_class='fa-test'
        )
        self.assertEqual(env.slug, 'qa-testing')

    def test_slug_preserved_when_provided(self) -> None:
        """Test explicit slug is preserved and not overwritten."""
        env = models.ImbiEnvironment(
            name='Development', slug='dev', icon_class='fa-laptop'
        )
        self.assertEqual(env.slug, 'dev')

    def test_slug_from_api_standard_slug(self) -> None:
        """Test parsing API response with standard slug field."""
        api_response = {
            'name': 'Production',
            'slug': 'production',
            'icon_class': 'fa-cloud',
            'description': 'Production environment',
        }
        env = models.ImbiEnvironment.model_validate(api_response)
        self.assertEqual(env.name, 'Production')
        self.assertEqual(env.slug, 'production')

    def test_slug_custom_value(self) -> None:
        """Test parsing API response with custom slug value."""
        api_response = {
            'name': 'Production',
            'slug': 'prod',
            'icon_class': 'fa-cloud',
            'description': 'Production environment',
        }
        env = models.ImbiEnvironment.model_validate(api_response)
        self.assertEqual(env.name, 'Production')
        self.assertEqual(env.slug, 'prod')

    def test_slug_with_normalized_spaces(self) -> None:
        """Test slug can have normalized spacing."""
        env = models.ImbiEnvironment(
            name='Test  Multiple   Spaces',
            slug='test-multiple-spaces',
            icon_class='fa-test',
        )
        # Multiple spaces normalized to single hyphen in slug
        self.assertEqual(env.slug, 'test-multiple-spaces')

    def test_slug_with_sanitized_characters(self) -> None:
        """Test slug can be sanitized version of name."""
        env = models.ImbiEnvironment(
            name='Prod (US/East)', slug='prod-us-east', icon_class='fa-test'
        )
        self.assertEqual(env.slug, 'prod-us-east')


class GitHubApiTestCase(unittest.TestCase):
    def test_api_url(self) -> None:
        for host, expected in (
            ('github.com', 'https://api.github.com'),
            ('acme.ghe.com', 'https://api.acme.ghe.com'),
            ('git.acme.io', 'https://git.acme.io/api/v3'),
        ):
            with self.subTest(host=host):
                self.assertEqual(
                    models.configuration.github_api(host), expected
                )


class ImbiProjectServicesTestCase(unittest.TestCase):
    """Test cases for ImbiProject integration services."""

    def make_project(self, services: list[dict]) -> models.ImbiProject:
        return models.ImbiProject.model_validate(
            {
                'id': 'proj_1',
                'name': 'Example',
                'slug': 'example',
                'team': {'name': 'Platform', 'slug': 'platform'},
                'services': services,
            }
        )

    def test_parses_api_services(self) -> None:
        project = self.make_project(
            [
                {
                    'integration_slug': 'ghec',
                    'integration_name': 'GitHub Enterprise Cloud',
                    'identifier': '123456',
                    'canonical_url': (
                        'https://api.example.ghe.com/repositories/123456'
                    ),
                    'dashboard_url': 'https://github.example.com/org/repo',
                }
            ]
        )
        self.assertEqual(project.services[0].integration_slug, 'ghec')
        self.assertEqual(
            project.github_repository_id('example.ghe.com'), '123456'
        )

    def test_github_repository_id_by_host(self) -> None:
        cases = (
            ('github.com', 'https://api.github.com/repositories/7', '7'),
            ('a.ghe.com', 'https://api.a.ghe.com/repositories/7', '7'),
            (
                'ghes.example.com',
                'https://ghes.example.com/api/v3/repositories/7',
                '7',
            ),
            ('a.ghe.com', 'https://api.github.com/repositories/7', None),
            ('github.com', 'https://api.github.com/repositories/8', None),
            ('github.com', None, None),
        )
        for host, url, expected in cases:
            with self.subTest(host=host, url=url):
                project = self.make_project(
                    [
                        {
                            'integration_slug': 'any',
                            'identifier': '7',
                            'canonical_url': url,
                        }
                    ]
                )
                self.assertEqual(project.github_repository_id(host), expected)

    def test_github_repository_from_link(self) -> None:
        cases = (
            ('https://github.com/Octo/Demo', ('7', 'octo/demo')),
            ('https://github.com/octo/demo.git', ('7', 'octo/demo')),
            ('https://github.com/octo/demo/tree/main', ('7', 'octo/demo')),
            ('https://github.com/octo', None),
            ('https://example.com/octo/demo', None),
        )
        for link, expected in cases:
            with self.subTest(link=link):
                project = models.ImbiProject.model_validate(
                    self.make_project(
                        [
                            {
                                'integration_slug': 'any',
                                'identifier': '7',
                                'canonical_url': (
                                    'https://api.github.com/repositories/7'
                                ),
                            }
                        ]
                    ).model_dump()
                    | {'links': {'github-repository': link}}
                )
                self.assertEqual(
                    project.github_repository(
                        'github.com', 'github-repository'
                    ),
                    expected,
                )

    def test_github_repository_id_empty_identifier(self) -> None:
        project = self.make_project(
            [
                {
                    'integration_slug': 'ghec',
                    'identifier': '',
                    'canonical_url': 'https://api.github.com/repositories/',
                }
            ]
        )
        self.assertIsNone(project.github_repository_id('github.com'))
