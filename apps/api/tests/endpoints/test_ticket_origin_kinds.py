"""The ticket response accepts every origin kind that a ticket can have.

A stored kind that the response model does not accept makes the ticket
list fail with a 500 for the whole org.
"""

import typing
import unittest

from imbi.api.endpoints import tickets
from imbi.api.tickets import store
from imbi.api.workflows import (
    deployment_trigger,
    release_trigger,
    runs,
    ticket_trigger,
)


class OriginKindTests(unittest.TestCase):
    def test_model_accepts_every_stored_kind(self) -> None:
        written = {
            tickets.HUMAN_ORIGIN,
            tickets.SERVICE_ACCOUNT_ORIGIN,
            *tickets.SERVICE_ORIGINS.values(),
            *store.CHILD_ORIGIN_KINDS,
            store.SWARM_RUN_ORIGIN,
            runs.CHILD_KIND,
            deployment_trigger.KIND,
            release_trigger.KIND,
            *ticket_trigger.KINDS,
            # Runs of the retired closed-ticket triggers made tickets
            # with these kinds, and the tickets keep them.
            'task_completed',
            'ticket_closed',
        }
        accepted = set(
            typing.get_args(
                tickets.AgentTaskOrigin.model_fields['kind'].annotation
            )
        )
        self.assertLessEqual(written, accepted)
