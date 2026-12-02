"""The git options and the token pipe of :mod:`imbi.harness.gitsafe`."""

import os
import unittest

from imbi.harness import gitsafe


class GitSafeTestCase(unittest.TestCase):
    def test_only_https_unless_http_is_asked(self) -> None:
        options = gitsafe.config()
        self.assertIn('protocol.allow=never', options)
        self.assertIn('protocol.https.allow=always', options)
        self.assertNotIn('protocol.http.allow=always', options)
        self.assertIn('protocol.http.allow=always', gitsafe.config(http=True))
        self.assertNotIn(
            'credential.helper=', gitsafe.config(credential=False)
        )

    def test_token_pipe(self) -> None:
        env: dict[str, str] = {}
        with gitsafe.token_pipe('secret', env) as fds:
            (fd,) = fds
            self.assertEqual(env[gitsafe.TOKEN_FD], str(fd))
            self.assertEqual(os.read(fd, 100), b'secret')
        with self.assertRaises(OSError):
            os.fstat(fd)
        with gitsafe.token_pipe(None, env := {}) as fds:
            self.assertEqual((fds, env), ((), {}))
