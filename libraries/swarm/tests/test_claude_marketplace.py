"""Tests for the installation of a Claude Code marketplace."""

import pathlib
import tempfile
import unittest
from unittest import mock

from imbi.swarm import claude, models


def _marketplace(**source: str) -> models.ClaudeMarketplace:
    return models.ClaudeMarketplace.model_validate({'source': source})


class InstallMarketplaceTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        self.plugins = self.tmp / 'plugins'

    async def test_clone_sources(self) -> None:
        for marketplace, url in (
            (
                _marketplace(source='github', repo='org/tools'),
                'https://github.com/org/tools.git',
            ),
            (
                _marketplace(source='git', url='https://git.example/t.git'),
                'https://git.example/t.git',
            ),
        ):
            with (
                self.subTest(url=url),
                mock.patch('imbi.swarm.git.clone_to_directory') as clone,
            ):
                dir_name = await claude._install_marketplace(
                    'tools', marketplace, self.plugins
                )
                self.assertTrue(dir_name.startswith('tools-'))
                self.assertEqual(clone.call_args.kwargs['clone_url'], url)
                self.assertEqual(
                    clone.call_args.kwargs['destination'],
                    pathlib.Path('marketplaces') / dir_name,
                )

    async def test_same_name_different_source(self) -> None:
        """A name reused with a new source does not get the old clone."""
        with mock.patch('imbi.swarm.git.clone_to_directory'):
            first = await claude._install_marketplace(
                'tools',
                _marketplace(source='github', repo='org/tools'),
                self.plugins,
            )
            (self.plugins / 'marketplaces' / first / '.git').mkdir(
                parents=True
            )
            with mock.patch('imbi.swarm.git.clone_to_directory') as clone:
                second = await claude._install_marketplace(
                    'tools',
                    _marketplace(source='github', repo='other/tools'),
                    self.plugins,
                )
        self.assertNotEqual(first, second)
        clone.assert_called_once()

    async def test_clone_failure(self) -> None:
        for marketplace in (
            _marketplace(source='github', repo='org/tools'),
            _marketplace(source='git', url='https://git.example/t.git'),
        ):
            with (
                self.subTest(source=marketplace.source.source),
                mock.patch(
                    'imbi.swarm.git.clone_to_directory',
                    side_effect=RuntimeError('denied'),
                ),
                self.assertRaisesRegex(RuntimeError, 'Failed to clone'),
            ):
                await claude._install_marketplace(
                    'tools', marketplace, self.plugins
                )

    async def test_already_cloned(self) -> None:
        marketplace = _marketplace(source='github', repo='org/tools')
        dir_name = claude._marketplace_dir_name('tools', marketplace)
        (self.plugins / 'marketplaces' / dir_name / '.git').mkdir(parents=True)
        with mock.patch('imbi.swarm.git.clone_to_directory') as clone:
            await claude._install_marketplace(
                'tools', marketplace, self.plugins
            )
        clone.assert_not_called()

    async def test_directory(self) -> None:
        source = self.tmp / 'source'
        source.mkdir()
        marketplace = _marketplace(source='directory', path=str(source))
        for _ in range(2):  # the second call finds the link
            dir_name = await claude._install_marketplace(
                'local', marketplace, self.plugins
            )
        link = self.plugins / 'marketplaces' / dir_name
        self.assertEqual(link.resolve(), source.resolve())

    async def test_directory_missing(self) -> None:
        marketplace = _marketplace(
            source='directory', path=str(self.tmp / 'nope')
        )
        with self.assertRaisesRegex(RuntimeError, 'does not exist'):
            await claude._install_marketplace(
                'local', marketplace, self.plugins
            )

    async def test_missing_location(self) -> None:
        for source in ('github', 'git', 'directory'):
            marketplace = models.ClaudeMarketplace.model_construct(
                source=models.ClaudeMarketplaceSource.model_construct(
                    source=models.ClaudeMarketplaceSourceType(source),
                    repo=None,
                    url=None,
                    path=None,
                )
            )
            with (
                self.subTest(source=source),
                self.assertRaisesRegex(ValueError, 'missing'),
            ):
                await claude._install_marketplace(
                    'x', marketplace, self.plugins
                )
