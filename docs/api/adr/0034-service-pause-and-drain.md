# ADR 0034: Service Pause and Drain

Date: 2026-11-29

## Status

Accepted

## Context

Before a deployment, a database maintenance window, or an incident
response, an operator must stop the workflow engine, the scheduler, and
the agent harness from starting new work, and let the work that is in
progress finish. Imbi has no control to do this.

The current controls apply to one item at a time:

- A workflow can be `paused`. This disables its scheduler binding.
- A scheduler task can be paused. This sets `enabled = false`.
- A ticket can be paused.

To stop a whole service, an operator must pause each item and then
resume each item again. Or the operator must scale the service to
zero, which does not let work finish:

- The workflow engine and the scheduler stop on SIGTERM. They finish
  the current step, but they wait for a maximum of 25 seconds.
- The harness runner does not drain. On SIGTERM it stops its agent
  processes, abandons the chain, and imbi-api puts the chain back in
  the queue. A long agent task starts again from the beginning.

The three services take work from the same PostgreSQL database:

- The workflow engine claims runs from `workflow_runtime.runs` with
  `FOR UPDATE SKIP LOCKED`. A run is a state machine with many steps.
  A worker claims one run, does one step, and releases the lease.
- The scheduler claims due tasks with `claim_due` and calls their HTTP
  targets. The cron triggers of workflows are scheduler tasks.
- The harness runners claim tasks through imbi-api
  (`POST /harness/runners/{id}/claim` and `.../chain/claim`). KEDA
  starts runner pods from the count that `GET /harness/pools/{name}/queue`
  returns.

## Decision

### One pause flag for each service

A table in the shared database holds one row for each service that is
paused: `workflows`, `scheduler`, or `harness`. The row records
`paused_at`, `paused_by`, and `reason`. When a service has no row, it
is not paused, so a new installation runs normally. imbi-api and the
scheduler create the table when they start.

Each claim query reads the row, so a pause applies at the next claim.
A resume sends a PostgreSQL NOTIFY on the channel that the loop of the
workflow engine or the scheduler already listens on, so the loop does
not wait for its next poll.

### Pause stops new work; work in progress continues

A pause is a drain, not a freeze:

- **Workflow engine:** workers do not claim `queued` runs. They
  continue to claim `running` runs, and runs with a cancel request, so
  each run that started goes to its end. New runs are created and stay
  `queued` until the resume.
- **Scheduler:** the loop does not call `claim_due`. Requests to run a
  task immediately get `409 Conflict`. Calls that are already in
  progress finish. On resume, the existing misfire rule applies: a task
  that is late by less than its `misfire_grace_time` fires one time; a
  task that is later is declined and goes to its next scheduled time.
- **Harness:** imbi-api does the check, so the runners do not change.
  `claim` returns `204` (no work), and the pool queue endpoint returns
  `queued: 0`, so KEDA starts no new runner pods. `chain/claim`
  continues to work, so each chain that started finishes its child
  tasks.

A pause of the scheduler also stops the cron triggers of workflows. A
pause of the workflow engine does not stop the scheduler from creating
`queued` runs.

### Control and visibility in imbi-api

imbi-api has endpoints to read, set, and clear the pause for each
service (`/maintenance/pauses`). The Services section of the admin
Maintenance page shows them. For each service, the section shows the
pause state, who set it, the reason, and the quantity of work in
progress:

- workflows: runs with status `running`
- scheduler: task calls in progress
- harness: tasks that are claimed and not complete

When a paused service has no work in progress, the page shows it as
**drained**. An operator can then deploy or do maintenance safely.

The existing maintenance permissions control the endpoints:
`admin:maintenance:read` to read and `admin:maintenance:manage` to pause
and resume. Only administrators have them by default. Each pause and
each resume writes a warning to the imbi-api log. The operations log is
not used, because each of its entries is for one project.

## Consequences

- One control for each service replaces the pause of many items, and
  the operator can see when the drain is complete.
- The harness runners and their Helm chart do not change. The pause is
  effective for all runner pools at the same time.
- A workflow run that is in progress can start new agent tasks while
  the workflow engine is paused. To drain all agent work, pause the
  workflow engine and the harness together.
- Work does not leave the queue during a pause. After a long pause, the
  queue can be large on resume. Scheduler tasks follow the misfire rule
  and do not all fire.
- A pause is not a substitute for graceful shutdown. The SIGTERM
  behavior of each service does not change.

## Alternatives Considered

- **Scale the deployments to zero.** This does not let work finish, and
  KEDA starts harness pods again when tasks are queued.
- **An environment variable or a Helm value.** A change needs a
  redeployment, which restarts the pods that must drain.
- **Freeze the workflow runs (hard pause).** Runs would stop between
  steps and hold their concurrency keys during the pause. A drain is
  what operators need before a deployment.
- **Store the flag in Valkey.** The workflow engine, the scheduler,
  and the harness runners do not use Valkey. All three services already
  use PostgreSQL and its NOTIFY channel.
