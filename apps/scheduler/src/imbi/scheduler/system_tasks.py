"""Tasks the scheduler creates for the platform itself.

Each entry is a ``kind: system`` task that calls imbi-api as the scheduler's
service account. At startup the scheduler creates each entry that does not
exist. It never changes a task that exists, so an operator's changes (a new
schedule, a pause) stay after a restart. A change to a default here does not
reach an installation that already has the task. To get the new default,
delete the task and restart the scheduler.
"""

import contextlib
import logging
import typing

from imbi.common.auth import permissions
from imbi.scheduler import models, store
from imbi.scheduler.endpoints import tasks as tasks_endpoint

if typing.TYPE_CHECKING:
    from collections import abc

LOGGER = logging.getLogger(__name__)

#: The fields of each system task, as ``TaskCreate`` takes them, without
#: ``kind`` and ``identity``. The target must be an ``api`` target.
SYSTEM_TASKS: tuple[dict[str, typing.Any], ...] = (
    {
        'slug': 'marketplace-sync',
        'name': 'Sync agent marketplaces',
        'description': (
            'Starts the marketplace-sync maintenance operation, which reads '
            'the catalog of every agent marketplace again.'
        ),
        'trigger': {'kind': 'interval', 'hours': 6},
        'target': {
            'kind': 'api',
            'method': 'POST',
            'path': '/maintenance/operations/marketplace-sync/run',
        },
    },
    {
        'slug': 'cve-sync',
        'name': 'Sync the CVE catalog',
        'description': (
            'Starts the cve-sync maintenance operation, which imports the '
            'CVE records that changed in the CVE List.'
        ),
        'trigger': {'kind': 'cron', 'expression': '30 1 * * *'},
        'target': {
            'kind': 'api',
            'method': 'POST',
            'path': '/maintenance/operations/cve-sync/run',
        },
    },
    {
        'slug': 'ai-model-calls-prune',
        'name': 'Prune AI model calls',
        'description': (
            'Starts the ai-model-calls-prune maintenance operation, which '
            'deletes the AI model call records older than 90 days.'
        ),
        'trigger': {'kind': 'cron', 'expression': '30 2 * * *'},
        'target': {
            'kind': 'api',
            'method': 'POST',
            'path': '/maintenance/operations/ai-model-calls-prune/run',
        },
    },
    {
        'slug': 'plugin-step-calls-prune',
        'name': 'Prune plugin step calls',
        'description': (
            'Starts the plugin-step-calls-prune maintenance operation, '
            'which deletes the plugin step call records older than 90 days.'
        ),
        'trigger': {'kind': 'cron', 'expression': '45 2 * * *'},
        'target': {
            'kind': 'api',
            'method': 'POST',
            'path': '/maintenance/operations/plugin-step-calls-prune/run',
        },
    },
    {
        'slug': 'org-purge',
        'name': 'Purge deleted organizations',
        'description': (
            'Starts the org-purge maintenance operation, which deletes the '
            'analytics data of each organization deleted more than the '
            'grace period ago.'
        ),
        'trigger': {'kind': 'cron', 'expression': '15 3 * * *'},
        'target': {
            'kind': 'api',
            'method': 'POST',
            'path': '/maintenance/operations/org-purge/run',
        },
    },
    {
        'slug': 'orphan-purge',
        'name': 'Purge deleted projects and documents',
        'description': (
            'Starts the orphan-purge maintenance operation, which deletes '
            'the analytics data of deleted projects and documents after the '
            'grace period.'
        ),
        'trigger': {'kind': 'cron', 'expression': '30 3 * * *'},
        'target': {
            'kind': 'api',
            'method': 'POST',
            'path': '/maintenance/operations/orphan-purge/run',
        },
    },
    {
        'slug': 'deployment-sweep',
        'name': 'Close out stuck deployments',
        'description': (
            'Starts the deployment-sweep maintenance operation, which asks '
            'the remote about each deployment still running after 30 '
            'minutes and backfills drift verdicts from git notes.'
        ),
        'trigger': {'kind': 'interval', 'hours': 6},
        'target': {
            'kind': 'api',
            'method': 'POST',
            'path': '/maintenance/operations/deployment-sweep/run',
        },
    },
    {
        'slug': 'drift-classify',
        'name': 'Classify recent commits for drift',
        'description': (
            'Starts the drift-classify maintenance operation, which asks '
            'the drift classifier model about each recent commit with no '
            'drift verdict.'
        ),
        'trigger': {'kind': 'interval', 'hours': 1},
        'target': {
            'kind': 'api',
            'method': 'POST',
            'path': '/maintenance/operations/drift-classify/run',
        },
    },
    {
        'slug': 'deployment-state-backfill',
        'name': 'Repair stale deployment state',
        'description': (
            'Starts the deployment-state-backfill maintenance operation, '
            'which stores the current deployment state again on each '
            'project where a failed refresh left it stale.'
        ),
        'trigger': {'kind': 'interval', 'hours': 1},
        'target': {
            'kind': 'api',
            'method': 'POST',
            'path': '/maintenance/operations/deployment-state-backfill/run',
        },
    },
)


async def seed(
    tasks: store.Tasks,
    definitions: tuple[dict[str, typing.Any], ...] = SYSTEM_TASKS,
) -> list[str]:
    """Create each system task that does not exist, and return their slugs."""
    account = permissions.SCHEDULER_ACCOUNT
    created: list[str] = []
    for definition in definitions:
        task = tasks_endpoint.created(
            tasks_endpoint.TaskCreate(
                kind='system',
                identity=models.Identity(
                    kind='service_account', subject=account
                ),
                **definition,
            ),
            account,
        )
        try:
            await tasks.create(task)
        except store.DuplicateSlug:
            continue  # It exists. Keep it as the operator left it.
        LOGGER.info('Created system task %s', task.slug)
        created.append(task.slug)
    return created


@contextlib.asynccontextmanager
async def hook() -> 'abc.AsyncGenerator[None]':
    """Create the missing system tasks before the trigger loop starts.

    Register after :func:`imbi.scheduler.store.store_lifespan`, whose pool
    it borrows, and before the engine, so the first poll sees the tasks.
    """
    await seed(store.Tasks(store.pool()))
    yield
