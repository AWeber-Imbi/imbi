import pytest

from imbi.swarm.clients import http


@pytest.fixture(autouse=True)
def _fresh_http_clients() -> None:
    """Give each test its own HTTP clients.

    ``HTTPClient.get_instance`` keeps one client for each class for the
    process. A client that an earlier test made has that test's
    transport, so drop all clients before each test.
    """
    http.HTTPClient.reset()
