"""Identity resolution.

Resolved at fire time, never at creation time: a task stores *who* it runs as,
and the credential is obtained fresh for each run. That is what makes revoking
consent or deactivating a user take effect without touching the task.

Phase 1 supports service-account identity. Delegated (run-as-user) identity
needs the RFC 8693 token-exchange grant that ADR 0016 specifies and `imbi-api`
does not implement yet; there is deliberately no local-minting fallback (ADR
0003), so a delegated task is refused rather than run under a lie.
"""

import httpx

from imbi.common import api
from imbi.common.auth import permissions
from imbi.scheduler import models, settings


def unresolvable(identity: models.Identity | None) -> str | None:
    """Return why `identity` can never resolve, or None if it can.

    Checked when a task is stored as well as when it fires, from here so the
    two cannot drift: accepting an identity at creation that fire time refuses
    produces a task that skips every firing and then disables itself, with the
    reason buried in run history rather than returned to whoever created it.

    Delegated identity is deliberately absent: it is refused at fire time
    (ADR 0003) but a task may legitimately be written ahead of the
    token-exchange grant landing.
    """
    if identity is None or identity.kind != 'service_account':
        return None
    if identity.subject != permissions.SCHEDULER_ACCOUNT:
        return (
            f'cannot run as service account {identity.subject!r}: '
            "only the scheduler's own service account is available "
            '(see ADR 0002)'
        )
    return None


class IdentityError(Exception):
    """Identity could not be resolved.

    Raised rather than returned because every caller must treat it the same
    way: record a `skipped` run with the reason and leave retries untouched.
    A task whose principal cannot be established has not failed — it should
    stop quietly.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ServiceAccountToken:
    """The scheduler's own client-credential token: one token for every
    system task. Each failure is an :class:`IdentityError`, so that
    ``executor.execute`` records a ``skipped`` run."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        config: settings.Scheduler | None = None,
    ) -> None:
        config = config or settings.Scheduler()
        self.credentials = api.ClientCredentials(
            client,
            config.api_base_url,
            config.sa_client_id,
            config.sa_client_secret,
            'IMBI_SCHEDULER_SA',
        )

    async def token(self) -> str:
        """Return a valid access token, fetching one if needed."""
        try:
            return await self.credentials.token()
        except api.TokenError as err:
            raise IdentityError(str(err)) from err
        except httpx.HTTPError as err:
            raise IdentityError(
                f'service account token request failed: {err}'
            ) from err

    def invalidate(self) -> None:
        """Discard the cached token so the next call re-fetches."""
        self.credentials.invalidate()


class Resolver:
    """Turns a task's identity into a bearer token for its run."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        config: settings.Scheduler | None = None,
    ) -> None:
        self._settings = config or settings.Scheduler()
        self.service_account = ServiceAccountToken(client, self._settings)

    async def bearer(self, task: models.Task) -> str | None:
        """Return the bearer token for `task`, or None if it needs none.

        Gateway targets need none: the endpoint has no bearer check and
        derives attribution from the payload, so attaching a credential would
        be theater.
        """
        if task.identity is None:
            return None
        if task.identity.kind == 'service_account':
            return await self._service_account_bearer(task.identity)
        return await self._delegated_bearer(task.identity)

    async def _service_account_bearer(self, identity: models.Identity) -> str:
        reason = unresolvable(identity)
        if reason is not None:
            raise IdentityError(reason)
        return await self.service_account.token()

    def invalidate(self, task: models.Task) -> None:
        """Discard the credential `task`'s next run would otherwise reuse.

        A 401 from a target means the cached token is no longer good — a
        rotated client secret, or a token revoked inside the refresh margin.
        Without this the cache would keep serving it until its own
        ``expires_at`` lapses, failing every run in between.
        """
        if task.identity is not None and (
            task.identity.kind == 'service_account'
        ):
            self.service_account.invalidate()

    async def _delegated_bearer(self, identity: models.Identity) -> str:
        raise IdentityError(
            f'delegated execution as {identity.subject!r} requires the '
            'token-exchange grant from ADR 0016, which imbi-api does not '
            'implement yet'
        )

    def actor_name(self, task: models.Task) -> str:
        """Return the actor behind a delegated run, for attribution."""
        if task.identity is not None and (
            task.identity.kind == 'delegated_user'
        ):
            return permissions.SCHEDULER_ACCOUNT
        return ''
