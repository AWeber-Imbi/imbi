# ADR 0036: Workflow Run Workflow Step

Date: 2026-11-30

## Status

Proposed

Related: [ADR 0021](0021-workflow-contract.md) (workflows: each step type
beyond v1 gets its own decision), [ADR 0020](0020-agent-task-contract.md)
(the agent step, whose create, poll, and cancel this step follows).

## Context

A workflow cannot start another workflow. An author who wants one
workflow to hand work to another must copy the second workflow's steps
into the first. An example is a triage workflow that starts a
remediation workflow with the findings of an agent step.

A person can already start a workflow through its manual trigger. The
trigger declares typed inputs (`string`, `text`, `number`, `boolean`).
Its `who` setting (`owner_team`, `admins`, `anyone`) says who may start
the workflow. `POST /organizations/{org}/workflows/{slug}/runs` checks
both, and the inputs become the trigger payload.

Only imbi-api creates runs. The engine runs as the `imbi-workflows`
service account, which has no `workflow:run` and is not a member of any
team.

The person who activated a workflow is its activator. Activation checks
that the activator holds each permission that the workflow's steps use.

## Decision

### The step type

A new step type, `run_workflow` ("Run workflow"), in the `action`
category. It starts a run of another workflow's active version through
that workflow's manual trigger. A workflow with no manual trigger cannot
be the target.

| Parameter | Meaning |
|---|---|
| `workflow` | The slug of the target workflow. A literal, not a template |
| `trigger` | Optional. The node id of the target's manual trigger, when it has more than one. A literal |
| `inputs` | Input names to values. Each value can be a template that references earlier steps, such as `{{ triage.result.severity }}` |
| `wait` | Whether the step waits for the child run to close. Default `true` |

The target is a literal so that activation and the editor can read the
target's inputs. A target chosen at run time could not be checked until
the step runs.

Output: `workflow`, `run_id`, and `status`. With `wait`, `status` is the
status the child run closed with. Without `wait`, `status` is the status
the child run had when the step created it, which is `queued`. The step
does not expose the outputs of the child run's steps. A workflow has no
declared output today, and exposing the child run's steps would make
their keys a contract between workflows.

Ports: `Succeeded` and `Failed`. With `wait`, a child run that closes
`succeeded` takes `Succeeded`, and one that closes `failed`,
`cancelled`, or `timed_out` takes `Failed`. Without `wait`, the step
takes `Succeeded` once the child run exists. A step that cannot create
the child run fails, and takes `Failed` when that port has an edge.

The step has `side_effect=True` and `idempotent=True`. Activating a
workflow with the step needs `workflow:run`. The step's timeout is 3600
seconds and covers the whole wait. An author sets a longer timeout on
the step for a long child workflow. The parent's `max_run_time_seconds`
still applies.

### The child run is created in imbi-api

The engine does not create the child run. It calls an engine-only route
in imbi-api, like the `agent-task` route of the agent step:

`POST /organizations/{org}/workflows/{slug}/runs/{run_id}/steps/{node_id}/run-workflow`

The route reads the rendered input of the running step from the
database, not from the request body. Then it:

1. Returns the child run that has the idempotency key
   `<parent run id>:<node key>`, when one exists, with no other checks.
   A retry after a lost response then gets the run that the first call
   created, even when the target or the lineage changed since.
2. Loads the target and its active version, and finds the manual
   trigger, with the same rules as a manual start.
3. Checks the target's `who` against the parent workflow's activator.
4. Checks the inputs against the trigger.
5. Checks the depth and lineage limits.
6. Creates the run with `RunStore.create`.

The manual start endpoint runs these checks itself today, in
`_manual_trigger`, `_check_who`, and `_check_inputs` in
`workflow_runs.py`. They move out of the endpoint into functions that
raise domain errors, so the manual start endpoint and the new route call
the same code.

The route refuses a child run with one of these errors. None of them is
retried.

| Error | Retry | Meaning |
|---|---|---|
| `workflow_not_found` | No | No workflow has the slug |
| `workflow_not_active` | No | The target is a draft or paused |
| `no_manual_trigger` | No | The active version has no manual trigger, or `trigger` names none |
| `invalid_inputs` | No | An input is missing, unknown, or of the wrong type |
| `forbidden` | No | The parent's activator does not pass the target's `who` |
| `lineage_limit_reached` | No | The depth or lineage limit is reached |

The child run has:

- `origin_kind = 'workflow'` and `origin_id = <parent run id>`.
- `origin = {kind, parent_run_id, parent_workflow, parent_node_id,
  depth, lineage, user}`. `user` is the parent origin's `user`, when it
  has one, so the agent steps of the child run open tickets owned by
  the same person.
- The idempotency key `<parent run id>:<node key>`. The unique index on
  (org, workflow, origin kind, origin id, key) makes a repeat of the
  call return the run that the first call created, so a retry never
  starts a second child run.
- The concurrency and dedupe keys of a manual run. A child run is never
  skipped as a duplicate. It waits in the target's concurrency queue
  like any other run. With `wait`, that time counts against the step's
  timeout.

With `wait`, the step polls the child run, as the `deploy` and `agent`
steps poll their work. The engine calls the step again at intervals
until the step finishes. The first call stores the child run id in the
step state. Each later call reads the child run's status from
`workflow_runtime`, which the engine already reads, and finishes the
step when the child run closes.

### Authorization follows the activator

The child run is authorized as the parent workflow's activator. This
follows the current model, where activation checks that the activator
holds each permission the workflow's steps use, and the parent's own
`who` decides who can start the parent. So a person who can start the
parent can cause a run of a target they could not start themselves,
when the activator could. Whether a run should instead act with the
permissions of the person who started it is a question for all step
types, not for this one.

- At activation, the activator must hold `workflow:run` and pass the
  target's `who`. Admins pass both, as today.
- At run time, the route checks the target's `who` against the
  activator again. When that check fails, the step fails with
  `forbidden`. The parent workflow is not paused, because the target's
  settings changed, not the activator's permissions.
- The `imbi-workflows` service account does not get `workflow:run`. The
  engine-only route is the only way it starts a run.

### Activation checks the target, and the route checks it again

`validation.py` checks a single graph and cannot read another workflow.
The activation of a workflow with a `run_workflow` step reads each
target, and refuses (`422`) a step whose target:

- does not exist, is not active, or has no manual trigger
- has more than one manual trigger, and the step names none
- is the workflow itself
- declares inputs that differ from the names in `inputs`

The target can change after the parent is activated. It can be paused,
deleted, or get a new version with other inputs. So the route checks
everything again at run time, and the step fails with the matching
error from the route's error table.

### The route converts templated inputs to the trigger's types

`start_run` checks input types strictly. A value that is one whole
reference, such as `{{ count.result.total }}`, keeps its type when the
engine renders it. Any other template renders as a string. So the route
converts a string for a `number` input when the string parses as a
number. It converts a string for a `boolean` input when the string is
`true` or `false`, in any case. Any other value of the wrong type is
`invalid_inputs`. A whole reference to a skipped step renders as `None`,
and is also `invalid_inputs`. `start_run` does not change, because a
person sends typed values.

### Depth and lineage limits stop runs that start each other

Two workflows that start each other would run without end. To stop
this, the child run's `origin` carries `depth` and `lineage`. These are
the same fields that runs started by tickets (`ticket_state_changed`
and `ticket_commented`) carry.

- `depth` is the parent origin's `depth` (0 when it has none) plus one.
- `lineage` is the parent origin's `lineage`, else the parent run id.
  A lineage can therefore begin with a workflow run, not only with a
  ticket.

The route refuses a child run past `MAX_DEPTH` (5), or when the lineage
has `MAX_LINEAGE_RUNS` (25) runs. Because the fields are shared, a
lineage that mixes runs started by tickets and by `run_workflow` steps
counts against one limit. `RunStore.lineage_runs` counts runs of all
three origin kinds.

No lock holds the lineage count and the insert together, the same as
for runs started by tickets. Starts of one lineage at the same time can
each read a count under the cap, so the lineage can go past 25 by the
number of starts in flight. The cap stops a lineage that grows without
end. It is not an exact quota.

### The parent cancels a child run it waits on

When the parent waits on a child run and the step ends before the child
run closes, the child run is cancelled. The step ends early when the
parent run is cancelled or times out, or when the step fails or times
out. The engine asks imbi-api to cancel the child run through a second
engine-only route, `.../steps/{node_id}/run-workflow/cancel`, the same
way it cancels the ticket of an agent step.

The cancel is best effort. The reconcile sweep in imbi-api also cancels
a child run whose parent step has closed, as `cancel_orphan_agent_tasks`
does for tickets.

The parent never cancels a child run that it started without `wait`.

### The editor

- The `workflow` param is a picker of the active workflows that have a
  manual trigger.
- The `inputs` param shows one row for each input of the target's manual
  trigger, read from the target's active version. Each row is a template
  field with the reference picker.
- A run of the step links to its child run. A child run shows the run
  that started it.

## Consequences

- An author can split a workflow into workflows that others can also
  start by hand, and pass them values from agents and other steps.
- A manual trigger's inputs become a contract. Changing them can break
  every workflow that starts the target. The break shows only when a
  parent runs or is activated again.
- A person who can start a parent workflow can cause runs of the
  workflows it targets, with the activator's authority.
- A lineage can be at most 5 runs deep and hold 25 runs, counted with
  the runs that tickets start.
- A parent that waits holds its concurrency slot while the child run
  waits for its own.

## Alternatives Rejected

- **The engine calls `start_run` as its service account.** The service
  account passes `who` only when it is `anyone`, and would need
  `workflow:run` in every organization. `start_run` would also not know
  the parent run, so neither the lineage nor the cancel could find it.
- **A new trigger type for workflow-started runs.** The manual trigger
  already declares typed inputs and `who`. A second trigger would make
  an author declare the same inputs twice for a workflow that people
  and workflows both start.
- **A templated target.** Neither activation nor the editor could read
  the target's inputs, so a typo in a slug or an input name would show
  only at run time.
- **Expose the child run's step outputs.** It would make the step keys
  of the target a contract. It can be added later with a declared
  workflow output.
- **Fire and forget only.** A parent could not branch on the result of
  the child run, which is the reason to wait for it.
