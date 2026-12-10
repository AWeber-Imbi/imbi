# Scheduled Tasks

A task is four decisions: **when** it fires (`trigger`), **who** it fires as
(`identity`), **what** it calls (`target`), and **how** failures are handled
(`execution`).

## The API

Every route below is relative to `IMBI_SCHEDULER_API_PREFIX` (default `/api`).

| Method | Path | Permission |
| --- | --- | --- |
| `GET` | `/tasks` | `scheduled_task:read` |
| `POST` | `/tasks` | `scheduled_task:create` |
| `GET` | `/tasks/{slug}` | `scheduled_task:read` |
| `PATCH` | `/tasks/{slug}` | `scheduled_task:write` |
| `DELETE` | `/tasks/{slug}` | `scheduled_task:delete` |
| `POST` | `/tasks/{slug}/pause` | `scheduled_task:write` |
| `POST` | `/tasks/{slug}/resume` | `scheduled_task:write` |
| `POST` | `/tasks/{slug}/run` | `scheduled_task:run` |
| `POST` | `/tasks/{slug}/dry-run` | `scheduled_task:read` |
| `GET` | `/tasks/{slug}/runs` | `scheduled_task:read` |
| `GET` | `/runs/{run_id}` | `scheduled_task:read` |
| `POST` | `/runs/{run_id}/cancel` | `scheduled_task:run` |

Reading a task *definition* is unrestricted by ownership: seeing the schedule is
not managing it, and an operator asking why something fired needs to see the task
that did it. Reading a task's *run history* is not — `GET /tasks/{slug}/runs` and
`GET /runs/{run_id}` additionally require having created the task or holding
`scheduled_task:admin`. A run carries `response_excerpt`, part of what the target
sent back, which the definition never exposes. A run whose task has since been
deleted is readable only with `scheduled_task:admin`.
Changing a task requires either having created it or holding
`scheduled_task:admin`. A `kind: system` task needs `scheduled_task:admin`
however it was created — those are the platform's own jobs, and the scheduler's
service account is what creates them, so ownership alone would hand every system
task to that account's holders.

`PATCH` takes a JSON Patch. Server-owned fields (`/id`, `/created_by`, the
timestamps, `next_run_at`, and the outcome counters) are refused rather than
silently ignored, so a caller never believes an edit took effect.

## Triggers

| `kind` | Fields | Fires |
| --- | --- | --- |
| `cron` | `expression`, `jitter` | On a cron expression, in the task's timezone |
| `interval` | `seconds`, `minutes`, `hours`, `days`, `start_at`, `end_at` | Every fixed span |
| `calendar` | `days`, `weeks`, `months`, `at_time`, `start_at`, `end_at` | On calendar steps at a wall-clock time, DST included |
| `date` | `run_at` | Once |

`timezone` is an IANA name and applies to the whole task. `calendar` exists
because "the 1st of every month at 09:00" is not an interval — adding a month is
a calendar operation, and doing it in local time is what keeps it at 09:00 across
a DST boundary.

There is no `coalesce` option. One claim per due timestamp means a task that fell
behind fires once on catch-up rather than once per interval it missed, so
coalescing is not behavior to configure.

## Identity

| `kind` | Runs as | Requires |
| --- | --- | --- |
| `service_account` | The scheduler's own account | nothing further |
| `delegated_user` | `subject`, via a short-lived token | `consent_id` |

`delegated_user` is accepted and stored but does not execute yet: it needs the
token-exchange grant `imbi-api` has not implemented, so every firing is
`skipped` until then. See
[ADR 0003](adr/0003-no-local-token-minting-bridge.md).

Identity is resolved **at fire time**, never at creation time, so revoking
consent or deactivating a user stops future runs without touching the task. A
task that cannot resolve its principal records a `skipped` run — not a failure,
and it does not consume retries. Withdrawn consent should stop a task quietly
rather than look like an outage.

Consecutive skips are counted, and after `CONSECUTIVE_SKIPS_LIMIT` of them the
task is disabled: a task that can never resolve an identity is not going to fix
itself.

Only identity skips count toward that streak. A firing the engine declined for a
missed grace window or a full instance limit is also recorded as `skipped`, but
leaves both counters untouched — it says nothing about the task's identity, and
counting it would permanently disable a task whose only fault was a slow target
or a scheduler that was down.

## Targets

Only two, and neither takes an arbitrary URL — so every run is attributable by
construction. See [ADR 0002](adr/0002-no-credential-store-in-v1.md).

### `api`

Calls `imbi-api` as the task's identity.

```json
{
  "kind": "api",
  "method": "GET",
  "path": "/projects/",
  "query": {},
  "body": null
}
```

`path` must be relative — an absolute URL is refused. A non-2xx response is a
`failed` run.

`path` has these limits:

- It must start with `/`.
- It cannot contain `%` or a backslash.
- It cannot contain a `.` or `..` segment.
- It cannot be under `/auth`. Those routes act on the session of the
  caller, which is the scheduler's own service account.

The scheduler checks them when you create the task (`422`). It checks them
again on the rendered path when the task fires. A rendered path that breaks
them is a `failed` run, and no request is made.

The `organization` of the task scopes the request. It must be a bare
organization slug, for example `acme`. The `path` of a task of an
organization is always relative to `/organizations/<slug>`: the scheduler
adds that prefix. So `"path": "/projects/"` on a task with
`"organization": "acme"` calls `/organizations/acme/projects/`. A create
or a `PATCH` that gives a task of an organization a path that starts with
`/organizations` gets a `422`. Only a task with no organization (a system task) calls `path` from
the root of the API. The target has no `organization` field: a create that
sends one gets a `422`.

The same organization owns the task. You must be a member of it to make
the task or to move the task to it, and the scheduler stores its ID in
`organization_id`. A caller sees only the tasks and runs of the
organizations where their role has `scheduled_task:read`, or where they
are a platform admin. To change,
run, or delete a task, the role of the caller in the organization of the
task must have the permission: a role in a different organization does
not count. Only a platform admin and the `imbi-scheduler` and
`imbi-workflows` service accounts see all tasks, also the tasks with no
organization. They can make a task with no organization when they have
`scheduled_task:create`. This applies only when the token is not bound to
an organization and the request is not on behalf of a different
principal. A token that is bound to one organization works only in it,
also for a platform admin. A request on behalf of a principal gets only
the organizations of that principal. `GET
/tasks?organization=<slug>&include_unscoped=true` returns the tasks of
that organization and, for a caller that sees all tasks, also the tasks
with no organization. For other callers the flag changes nothing.

The same organization owns the task. You must be a member of it to make
the task or to move the task to it, and the scheduler stores its ID in
`organization_id`. A caller sees only the tasks and runs of the
organizations where their role has `scheduled_task:read`, or where they
are a platform admin. To change,
run, or delete a task, the role of the caller in the organization of the
task must have the permission: a role in a different organization does
not count. Only a platform admin and the `imbi-scheduler` and
`imbi-workflows` service accounts see all tasks, also the tasks with no
organization. They can make a task with no organization when they have
`scheduled_task:create`. This applies only when the token is not bound to
an organization and the request is not on behalf of a different
principal. A token that is bound to one organization works only in it,
also for a platform admin. A request on behalf of a principal gets only
the organizations of that principal.

Every request has headers that the task cannot change:
`X-Imbi-Scheduled-Task` (the task id), `X-Imbi-Scheduled-Task-Accountable`
(who last patched or resumed the task, else who made it; a patch that only
disables the task does not count, and a run now sends who fired it, for that
run only), `X-Imbi-Scheduled-Task-Org` (the organization of the request,
when the task names one), and `Idempotency-Key` (the run id, unless
`idempotency_key` sets one). All attempts of a run send the same key.

`imbi-api` gives a request only what the accountable principal could do
themselves. The request has only the permissions that both the scheduler's
service account and the accountable principal have, and on a route of one
organization, the accountable principal must be a member of that
organization too. So a task cannot use the scheduler to reach an
organization, or do a thing, that the person who set it cannot.
`imbi-api` reads `X-Imbi-Scheduled-Task-Accountable` only from the
`imbi-scheduler` service account, and ignores it from every other
caller. If the accountable principal is inactive or deleted, every
request gets a `403`.
Admins, and Imbi's own services (`imbi-scheduler` for system tasks,
`imbi-workflows` for workflow schedule triggers), are not limited this way.

To start agent work on a schedule, post to the agent tasks of an organization.
`imbi-api` records the task with a `schedule` origin, and a retry of the run
returns the first task. The person accountable for the scheduled task owns the
agent task, so that person must be a member of the
organization and hold `ticket:create`. The `organization` of the scheduled
task must be that organization:

```json
{
  "kind": "api",
  "method": "POST",
  "path": "/tickets/",
  "body": {
    "agent_slug": "triage",
    "title": "Nightly dependency audit",
    "description": "Audit the dependencies of every project."
  }
}
```

### `gateway`

Delivers a webhook payload to `imbi-gateway`. Carries no identity: that endpoint
has no bearer check and derives attribution from the payload, so a token would be
theater.

```json
{
  "kind": "gateway",
  "webhook_id": "nightly-scoring",
  "payload": {"event": "rescore"}
}
```

The gateway reports its disposition in the status code, and the run state follows
it: `202` is `succeeded`; `204` means the delivery was accepted and then dropped
(no matching webhook, no project resolved, no rule matched) and becomes
`no_effect`. Recording that as a success would hide a task that silently does
nothing forever. After `CONSECUTIVE_NO_EFFECT_LIMIT` of them the streak is
logged as a warning, but the task is left running: intermittent no-ops are
legitimate when the gateway's rules are conditional.

## Templating

`path`, `query` values, `body` values, header values, and `idempotency_key` are
Jinja2 templates over:

| Variable | Value |
| --- | --- |
| `now` | The firing time |
| `task` | The task, as JSON |
| `run` | `{id, fired_at}` |
| `last_run` | The previous `last_run_at`, ISO 8601, or `null` |

Same syntax as `imbi-automations`, so an operator learns it once. The
environment is sandboxed and undefined names are an error, not an empty string:
task definitions are writable by anyone holding `scheduled_task:create`, so they
are treated as untrusted input rather than as code. A template that fails to
render is a `failed` run and no request is made — a broken template is the
definition's fault, not the target's.

Templates render in the prompt CMS sandbox, with the same
[render limits](../common/api/prompts.md#render-limits): a work budget,
`range()` up to 1000 items, loops nested at most 2 deep, a size limit on each
value, and only the allowed filters and `str` methods. Macros are not allowed.
The scheduler renders on its event loop, so a template that breaks a limit is a
`failed` run, not a stalled scheduler. A create or a patch that changes a
template is refused with a 422 when the template does not compile in the
sandbox (a syntax error, a macro, loops nested too deep, or an unknown filter
outside a conditional). Jinja checks a filter inside an `if` branch, a global,
and a `str` method only at render time. Thus a template with an unsupported use
of one of these saves, and its run is `failed` only when the render evaluates
that use: `range()` within its limit is allowed, and an unknown filter in a
branch that does not run causes no error. Use the dry run to find these errors.

## Execution policy

| Field | Default | Meaning |
| --- | --- | --- |
| `timeout` | `120` | Seconds the HTTP call may take |
| `retries` | `0` | Attempts after the first |
| `retry_backoff` | `exponential` | `none`, `linear`, or `exponential` |
| `max_running_instances` | `1` | Concurrent runs of this task, across replicas |
| `misfire_grace_time` | `300` | Seconds late a firing may still run |
| `idempotency_key` | — | Template sent so the target can dedupe |

The two-minute default timeout is deliberate: a trigger endpoint is expected to
enqueue rather than block. Long-running work belongs to the service that owns it.

## Run states

| State | Meaning |
| --- | --- |
| `running` | In flight |
| `succeeded` | 2xx, or a gateway `202` |
| `no_effect` | Gateway `204` — accepted, then dropped |
| `failed` | Non-2xx, the template would not render, or the run was lost: no replica held it for two sweeps five minutes apart (`error_type` `lost`; the target may have acted) |
| `timed_out` | Exceeded `timeout` |
| `skipped` | No principal could be resolved, the misfire grace elapsed, the instance limit was full, or the task was deleted as it fired |
| `cancelled` | Cancelled through the API |

History lives in ClickHouse (`imbi.scheduler_runs`) and is read through
`GET /tasks/{slug}/runs` and `GET /runs/{run_id}`.

## Trying a task without firing it

`POST /tasks/{slug}/dry-run` renders the target and resolves the identity, then
reports what *would* be sent without sending it. Use it to check a template
before a schedule does it for you.

`POST /tasks/{slug}/run` fires immediately, subject to the same lease and
concurrency limit as a scheduled firing.

`POST /runs/{run_id}/cancel` interrupts a run in flight. The request is broadcast
with `pg_notify`, so it reaches whichever replica is holding the call open rather
than only the one that received it.

## System tasks

The scheduler creates some `kind: system` tasks for the platform itself. They
are listed in `imbi.scheduler.system_tasks.SYSTEM_TASKS`, and each one calls
imbi-api as the scheduler's service account.

| Slug | Fires | Calls |
| --- | --- | --- |
| `marketplace-sync` | Every 6 hours | `POST /maintenance/operations/marketplace-sync/run` |
| `cve-sync` | Daily at 01:30 UTC | `POST /maintenance/operations/cve-sync/run` |
| `ai-model-calls-prune` | Daily at 02:30 UTC | `POST /maintenance/operations/ai-model-calls-prune/run` |
| `plugin-step-calls-prune` | Daily at 02:45 UTC | `POST /maintenance/operations/plugin-step-calls-prune/run` |
| `org-purge` | Daily at 03:15 UTC | `POST /maintenance/operations/org-purge/run` |
| `orphan-purge` | Daily at 03:30 UTC | `POST /maintenance/operations/orphan-purge/run` |
| `deployment-sweep` | Every 6 hours | `POST /maintenance/operations/deployment-sweep/run` |
| `drift-classify` | Every hour | `POST /maintenance/operations/drift-classify/run` |
| `deployment-state-backfill` | Every hour | `POST /maintenance/operations/deployment-state-backfill/run` |

At startup the scheduler creates each system task that does not exist. It
never changes a task that exists, so a changed schedule or a pause stays after
a restart. A new default in a later release does not change a task that
exists. To get the new default, delete the task and restart the scheduler.
To stop a system task, pause it: a deleted one comes back at the next start.

A system task that fires while the previous maintenance run is still active
gets a `409` from imbi-api and records a `failed` run. The work did not fail;
the task fired again before the previous run finished.
