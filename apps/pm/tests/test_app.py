"""Tests for the imbi-pm app: the lifespan starts and stops the loop."""

import unittest

from fastapi import testclient

from imbi.pm import app


class AppTestCase(unittest.TestCase):
    def test_status(self) -> None:
        # No service account: each round logs the error, and the
        # process stays up.
        with (
            self.assertLogs('imbi.pm.planner', 'ERROR'),
            testclient.TestClient(app.create_app()) as client,
        ):
            response = client.get('/status')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['service'], 'imbi-pm')
