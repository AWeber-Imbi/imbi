# Workflows

A workflow is a graph of steps that runs without a person at each step. A
trigger starts a run. The steps after the trigger wait, ask a decision
model, send email, post to Slack, release, deploy, roll back, or give a task
to an agent.

Open the section at **Agents > Settings > Workflows**. Each organization has its own
workflows. The `imbi-workflows` service runs them.

Setup has four steps:

1. [Prepare the platform](#operator-prerequisites): an operator does this
   one time for each install and organization.
2. [Build the workflow](#build-a-workflow) in the editor, then click
   **Save**.
3. [Test it](#test-run): click **Test run**. Nothing real happens.
4. [Activate it](#activate-a-workflow): set the switch to **Active**.

## How the parts connect

| Part | What it is |
|---|---|
| Workflow | A name, a slug, an owner team, tags, and its versions |
| Version | One saved graph and its settings. A version never changes after you save it |
| Active version | The one version that triggers start. Saving does not change it |
| Step | One action or decision of the workflow. Its step type sets its parameters and output ports |
| Trigger | A step that starts a run: **Manual run**, **Schedule**, or **Webhook** |
| Connection | An edge from an output port of one step to the input of the next |
| Run | One execution of the active version, with a record for each step |

A workflow has one of three statuses:

| Status | Meaning |
|---|---|
| **Draft** | No version was activated yet |
| **Active** | Triggers start runs of the active version |
| **Paused** | Triggers start no runs |

See [ADR 0021](../api/adr/0021-workflow-contract.md) for the design.

## Build a workflow

1. Open **Agents > Settings > Workflows** and click **New workflow**.
2. Enter a name in the header. Imbi makes the slug from the name.
3. Click **Add entry point**, and select a trigger.
4. Click **Add step** to add the steps that follow. See
   [The outline](#the-outline).
5. Open the **Settings** tab. Select the **Owner team**. A workflow must
   have an owner team.
6. Click **Save**.

Each save makes a new version. The header shows `Saved · v<n>`, or
**Unsaved changes**.

The editor has four tabs:

| Tab | What it shows |
|---|---|
| **Editor** | The steps, as an outline or a map, with the inspector on the right |
| **Settings** | The [workflow settings](#workflow-settings) |
| **Runs** | The runs of the workflow. The number counts the runs of the last 30 days |
| **Versions** | The saved versions, with the active one marked |

Use **Outline** and **Map** at the top right to change the view. Imbi
keeps your choice in this browser.

### The outline

The outline shows the workflow from top to bottom:

- **Starts when** lists the triggers. Each one shows the flow that it
  starts. A trigger that shows **Starts nothing** has no step after it.
- Each flow lists its steps in order. **Main flow** is the flow of the
  first trigger.
- A label such as **Found** or **Failed** names the output that leads to the
  next step. When a step has more than one connected output, each output is
  an indented branch. Click the label to collapse or expand the branch.
- **Continues at** shows a step that another branch or flow also leads to.
  Click it to go to that step.
- **Not connected** lists the steps that no trigger leads to. They do not
  run.

To change the steps:

- Click **Add step** at the end of a branch. The dialog shows where the new
  step goes. **Suggested here** lists the types that follow a step of this
  type in this workflow. Select a group, or use **Search steps**, to find
  another type.
- To add a step between two steps, use the [**Then** list](#the-then-list).
- Press Delete or Backspace to remove the selected step. When the step has
  one connected output, the step before it connects to the step after it.
- Press Escape to clear the selection.

### The map

The map shows the same steps as a diagram. Imbi places the steps, so you
cannot drag them. Click a step to see its inspector.

Use the controls at the bottom to zoom, to fit the map to the window, and to
collapse or expand the side branches. Add steps in the outline, or from the
inspector.

### The inspector

Select a step to see its inspector. It has these fields:

| Field | What it does |
|---|---|
| Title | The name of the step in the outline and the map |
| **Key** | The name that [references](#references) use. Imbi makes it from the title. Use lower case letters, digits, and `_`, and start with a letter. Each key must be unique |
| **Run when** | For a step with more than one input: **Any input arrives** or **All inputs arrive**. See [Joins](#joins) |
| **Parameters** | The form for the step type. See [Step types](#step-types) |
| **Timeout and retries** | The limits of this step. Empty: the defaults of the step type |
| **Output** | What the step returned in the last test run or run |

Fields that few steps need show as one row. Click the row to change the
field.

A reference to a step shows as a chip with the title of the step. Click in
the field to see and edit the text of the reference. **Uses values from**
lists the steps that the parameters refer to.

Use the **More actions** menu at the top of the inspector to duplicate or
delete the step.

#### The Then list

**Then** shows where each output of the step goes. The run ends at an output
with no step. Open the menu of an output to:

- add a step, or insert a step into the connection
- connect the output to a step that exists
- remove the connection

You cannot connect a step to a trigger, to a step before it, or twice on the
same output.

Imbi validates the graph while you edit. A step with a warning shows
a warning icon with the reason. An error shows in red. The header counts the steps
that need configuration.

### Workflow settings

Open the **Settings** tab to see the workflow settings.

| Field | Values | Default |
|---|---|---|
| **Owner team** | A team in the organization | None. Required |
| **Tags** | Organization tags. They only classify the workflow. You can make a tag with a color from this field. The workflows list shows them, with the owner team | None |
| **Concurrency** | **Unlimited**, **One run at a time**, **One run per key** | **Unlimited** |
| **Concurrency key** | A key template, for **One run per key** only | None |
| **Dedupe key** | A key template. A run that repeats the key of an earlier run is skipped. See [Dedupe](#dedupe) | None |
| **Dedupe window (days)** | How long a key skips a repeat. Shows when a dedupe key is set | Empty (no limit) |
| **Max run time (minutes)** | A run that runs longer stops as `timed_out`. The time counts from when the run starts, so time spent queued behind other runs of its concurrency key does not count | 120 |
| **When a run fails** | **Notify the owner team**, **Do nothing** | **Notify the owner team** |
| **Comment on the ticket that started the run** | On or off. When a run that a ticket started fails or passes its max run time, Imbi comments on that ticket. See [Tell the ticket of a failed run](#tell-the-ticket-of-a-failed-run) | Off |

Only an admin or a member of the owner team can make a workflow for that
team. Only an admin or a member of the current owner team can change the owner
team.

#### Tell the ticket of a failed run

A run that a ticket trigger started can fail or time out before it reaches
the step that tells the ticket owner. With **Comment on the ticket that
started the run** on, Imbi then comments on that ticket once. The comment
names the workflow and the step that failed, with its error code, or says
that the run passed its max run time. It says that the run does nothing
more, so the owner retries the run or takes the next step on the ticket.

- Only runs of the ticket triggers (ticket state changed, commented, fields
  changed, labels changed) get it. Other runs are not tied to a ticket.
- A closed ticket gets no comment.
- The workflow service account writes the comment, as for an
  [Update ticket](#update-ticket) comment, so it starts no
  [Ticket commented](#ticket-commented) run.
- It is off by default, because a workflow that every ticket of the
  organization starts would comment on tickets whose people do not know
  the workflow.
- It does not change **When a run fails**: the owner team gets its
  email as before, only for a failed run with **Notify the owner team**
  set, and never for a run that passed its max run time.

You do not write the description. When a save changes the name, the
steps, or the connections, a model writes one sentence that says what the
workflow does and names the agents that it uses. The workflows list shows
it, and shows all of it when you hold the pointer over a row. The settings
panel shows it as read-only text, and shows the author below the owner
team. The prompt is `imbi-api/workflow-description` in the
[prompt CMS](prompts.md). Edit it, and choose its model, on
**Agents > Platform**. Without a model, imbi-api uses its default
Anthropic model. Run `imbi-api setup-prompts` once to seed the prompt on
an install made before it existed. When no model answers, the save keeps
the description that the workflow had.

## Step types

The table shows each step type, its group, and its output ports. A step
with one output port has no port name.

| Type | Label | Group | Output ports |
|---|---|---|---|
| `manual` | Manual run | Triggers | One |
| `schedule` | Schedule | Triggers | One |
| `webhook` | Webhook | Triggers | One |
| `ticket_state_changed` | Ticket state changed | Triggers | One |
| `ticket_commented` | Ticket commented | Triggers | One |
| `ticket_fields_changed` | Ticket fields changed | Triggers | One |
| `ticket_labels_changed` | Ticket labels changed | Triggers | One |
| `deployment_recorded` | Deployment recorded | Triggers | One |
| `release_recorded` | Release recorded | Triggers | One |
| `slack_message` | Slack message received | Triggers | One |
| `slack_reaction` | Slack reaction added | Triggers | One |
| `wait` | Wait | Logic | One |
| `model_decision` | Model decision | Logic | One for each branch |
| `condition` | Condition | Logic | `True`, `False`, or one for each case and `No match` |
| `for_each` | For each | Logic | `Each`, `Done`, `Failed` |
| `script` | Script | Logic | One, or one for each branch |
| `llm_call` | LLM Call | Logic | One |
| `email` | Send email | Actions | One |
| `slack` | Slack message | Actions | `Posted`, `No Slack user`, `No channel` |
| `assign_ticket` | Assign ticket to role | Actions | `Assigned`, `No one in role` |
| `get_ticket` | Get ticket | Actions | `Found`, `Not found` |
| `update_ticket` | Update ticket | Actions | `Updated`, `Nobody`, `Not found`, `Stage refused` |
| `create_ticket` | Create ticket | Actions | `Created`, `Failed` |
| `report_check` | Report check | Actions | One |
| `deploy` | Deploy | Actions | `Succeeded`, `Failed` |
| `release` | Release | Actions | `Succeeded`, `Failed` |
| `rollback` | Rollback | Actions | One |
| `search_logs` | Search logs | Actions | One |
| `memory_read` | Read memory | Actions | `Found`, `Not found` |
| `memory_edit` | Edit memory | Actions | `Saved`, `Refused` |
| `http` | HTTP request | Actions | `Succeeded`, `Failed` |
| `agent` | Agent task | Actions | `Succeeded`, `Failed` |
| `run_workflow` | Run workflow | Actions | `Succeeded`, `Failed` |
| `run_swarm` | Run swarm | Actions | `Succeeded`, `Failed` |

Each step that is not a trigger has a default timeout and a default retry
count:

| Type | Timeout | Retries |
|---|---|---|
| `wait` | None | 0 |
| `model_decision` | 60 seconds | 2 |
| `condition` | 10 seconds | 0 |
| `for_each` | None. Each step of its body has its own, and the max run time limits the whole run | 0 |
| `script` | 30 seconds. The script itself stops at 5 seconds | 0 |
| `llm_call` | 5 minutes. One model call stops at 165 seconds, which includes the time to get provider credentials | 2 |
| `email` | 2 minutes | 0 |
| `slack` | 2 minutes | 3, for a Slack rate limit or a failed user lookup only |
| `assign_ticket` | 1 minute | 0 |
| `get_ticket` | 1 minute | 2 |
| `update_ticket` | 1 minute | 0 |
| `create_ticket` | 1 minute | 2 |
| `report_check` | 1 minute | 2 |
| `deploy`, `release`, `rollback` | 1 hour | 2 |
| `search_logs` | 5 minutes | 2 |
| `memory_read` | 1 minute | 2 |
| `memory_edit` | 1 minute | 0 |
| `http` | 1 minute | 2. With a method other than `GET` or `HEAD`, a timeout or a transport error is retried only when the node sets `retries` |
| `agent` | None. The max run time limits it | 2 |
| `run_workflow` | 1 hour. It covers the whole wait for the child run | 2 |
| `run_swarm` | None. The max run time limits it | 2 |

A retry waits 5 seconds, then 10, doubling each time. When the step
cannot connect to imbi-api, such as a refused connection while imbi-api
restarts, the request was not sent. The step tries again about every 30
seconds and does not use a retry. It waits for imbi-api for its timeout
or 30 minutes, whichever is longer, then fails. A step with no retries
also waits. Other errors without a response, such as a read timeout,
use the retries of the step, because the request possibly arrived at
imbi-api. The timeout limits all the attempts of a step in total. It
does not count the waits between attempts. When a step uses all of its
timeout, it fails with `timeout` and is not retried.

The API also accepts `timeout_seconds` and `retries` (0 to 10) on a node to
replace the defaults. The editor has no field for them.

The timeout of an `llm_call` node must be at least 190 seconds, or the save
returns `422`.

`GET /organizations/{org}/workflow-step-types/` returns each type with its
parameter schema, output schema, and sample output.

### Manual run

A person starts a run with the **Run** button.

| Parameter | What to enter | Default |
|---|---|---|
| `inputs` | The inputs that the person must enter. Each has a `name` (a key) and a `type`: `string`, `text` (a string entered in a text area), `number`, or `boolean` | None |
| `who` | Who can start and cancel runs: `owner_team`, `admins`, or `anyone` | `owner_team` |

The inspector shows `inputs` as rows. Each row has a name and a type. Click
**Add input** to add a row, and click the remove button on a row to remove it.

Every input is required. Imbi refuses an input that is not declared, and a
value of the wrong type.

**Output:** the inputs, by name. Use `{{ trigger.<name> }}`.

`admins` means Imbi administrators. An administrator can always start and
cancel a run.

A service account with the `workflow:run` permission can also start a
manual run through the API (`POST
/organizations/{org}/workflows/{slug}/runs`). A service account is not a
member of a team, so the trigger's `who` must be `anyone`. The run's origin
is `service_account`, and the run shows the slug of the service account.

### Schedule

imbi-scheduler starts a run on a cron schedule.

| Parameter | What to enter | Default |
|---|---|---|
| `cron` | A cron expression. imbi-scheduler checks it | Required |
| `timezone` | An IANA time zone, for example `America/New_York` | `UTC` |

**Output:** `fired_at`, the time of the firing. Use
`{{ trigger.fired_at }}`.

### Webhook

A delivery to a gateway Webhook starts a run.

| Parameter | What to enter | Default |
|---|---|---|
| `webhook_id` | A Webhook of the organization. It must be a literal id | Required |
| `filter` | A CEL expression. A delivery starts a run only when it is true | None (every delivery) |
| `delivery_id_selector` | A JSON pointer to the id of the delivery. A retry with the same id starts no second run | The id that the integration reads. See [Delivery ids](../gateway/index.md#delivery-ids) |

**Output:** `payload`, the body of the delivery. Use
`{{ trigger.payload.<field> }}`, for example
`{{ trigger.payload.repository.name }}`.

Create the Webhook first at **Admin > \<organization\> Admin > Webhooks**.

### Ticket state changed

A ticket of the organization that is created or changes its status starts
a run. Each change starts its own run. A save that does not change the
status starts no run.

| Parameter | What to enter | Default |
|---|---|---|
| `agent_id` | Start a run only for the tickets of this agent | None (any agent) |
| `states` | Start a run only for a change to one of these statuses: `held`, `queued`, `running`, `paused`, `open`, `in_progress`, `needs_review`, `blocked`, `closed`. `created` is the creation of a ticket | None (every change) |
| `outcomes` | Start a run for a close, or for a ticket that goes to its owner as `needs_review`, only when the agent ended with one of these outcomes. A change to another status ignores this parameter | None (any outcome) |
| `types` | Start a run only for tickets of one of these types: `bug`, `task`, `feature` | None (every type) |
| `initiatives` | Start a run only for a ticket in one of these initiatives (keys, for example `["CSLEAD"]`) | None (every ticket) |

A new ticket matches `created` and also its first status (usually
`queued`).

An Agent task step makes `task` tickets. A workflow that acts only on
tickets that people file as bugs or features can set `types` to `bug`
and `feature`, so the tickets of other workflows' agents start no run.
Such a run would also count toward the run limit of those workflows'
tickets, described below.

A run that a ticket change starts can make tickets with an Agent task
step, and those tickets change too. Imbi stops such a chain after five
levels of runs. The tickets that come from one first ticket start at
most 25 runs per hour, with the child runs and swarm runs that their
steps start. Imbi counts the runs of the last hour, so a ticket that
lives for days and goes through many reworks keeps working, while two
workflows that trigger each other stop within the hour. Imbi checks this
limit for one change of the lineage at a time, so changes that occur at
the same time cannot start more runs.

The 25-runs-per-hour limit counts only the runs that workflows cause: a
change
that an Update ticket or Create ticket step, an agent, or the system
makes. A person's comment and a person's own change of the status,
custom fields, or labels of a ticket always start their runs, and those
runs do not count. People cannot loop the way workflows can, so a busy
ticket keeps working however much people comment on it. The child runs
and the tickets of a run that a person started do count, and so does a
ticket that a person's close of its prerequisite releases. When a change
reaches the limit, Imbi starts no run of the workflows that it would
still start, and logs a warning (`starts no more workflow runs`) with
the ticket and its lineage. Runs that the change started before it
reached the limit stay. When the ticket is open, Imbi also tries to
comment on it, usually once per UTC clock hour for each ticket and
lineage (a ticket archived and reopened within the hour can get it
again), that it
stopped starting workflow runs for the ticket because 25 workflow runs
started in the last hour, which usually means two workflows trigger
each other. A closed ticket gets no comment, and a comment that fails
to write is logged and skipped. The comment comes from the system, so
it starts no `Ticket commented` run. A stopped run is not started later,
unless its change stays pending (for example, because another workflow
of the change failed to start) and the workflow sweep retries it. The
count is of the 60 minutes before each attempt to start a run, not of a
clock hour: runs start again once fewer than 25 runs of the lineage
started in the 60 minutes before the attempt, which happens within an
hour.

Activate a workflow with this trigger only after every imbi-api pod runs
the release that adds it. During a rolling deploy, the workflow sweep of
a pod of the previous release can delete the pending change of a ticket
before its runs start.

**Output:** the attributes of the ticket and the change. Use
`{{ trigger.<field> }}`.

| Field | Value |
|---|---|
| `task_id` | The short id of the ticket, for example `T-12` |
| `agent_id` | The id of the agent that held the ticket at the change. After a hand-off to a person, the agent that handed it off. `null` on a person ticket |
| `from_state` | The status before the change. `null` when the ticket was created |
| `to_state` | The status after the change. On creation, the first status of the ticket |
| `outcome` | The outcome when `to_state` is `closed`, or the outcome of the agent when `to_state` is `needs_review`. Else `null` |
| `reason` | The reason of `outcome`, for example `pr_opened`, or `null` |
| `origin_kind` | How the ticket was made: `human` (a person, in the UI, Slack, or the API), `schedule`, `webhook`, a workflow run, or a parent ticket |
| `owner` | The email of the person accountable for the ticket |
| `assignee_kind` | `agent` or `person`: who held the ticket right after the change. `null` on a change recorded before 2.67.0 |
| `assignee` | The email of the person who held the ticket right after the change, or `null` when an agent held it |
| `from_assignee_kind` | `agent` or `person`: who held the ticket before the change. `null` on creation |
| `from_assignee` | The email of the person, or the id of the agent, that held the ticket before the change. `null` on creation |
| `description` | The description of the ticket |
| `title` | The title of the task |
| `url` | The link to the task in the UI. `null` when `IMBI_UI_URL` is not set |
| `project` | The slug of the first project of the task. `null` when the task has no project |
| `project_types` | The project type slugs of the first project, such as `["library"]`. Empty when the task has no project |
| `initiative` | The key of the initiative of the ticket, such as `CSL`. `null` when it is in none |
| `agent` | The slug of the agent |
| `cost_usd` | The cost of the task in USD |
| `type` | `bug`, `task`, or `feature` |
| `priority` | `low`, `normal`, `high`, or `urgent` |
| `due_date` | The due date as `YYYY-MM-DD`, or `null` |
| `labels` | The labels of the ticket |
| `roles` | The people in named roles, as `{role: email}`. Use `{{ trigger.roles.reviewer }}` |
| `team` | The slug of the team of the ticket, or `null` |
| `custom_fields` | The values of the custom fields of the ticket, as `{field: value}`. Use `{{ trigger.custom_fields.severity }}`. See [Custom fields](tickets.md#custom-fields) |

### Ticket commented

Starts a run when a person comments on a ticket: a reply in the ticket
page, in Slack, or through the API. Comments of agents, workflows, and
the system start no run. The trigger has no agent filter; use the
`agent` field of the output in a later step.

| Parameter | What to enter | Default |
|---|---|---|
| `states` | Start a run only for a comment on a ticket in one of these statuses: `held`, `queued`, `running`, `paused`, `open`, `in_progress`, `needs_review`, `blocked`. Leave out `running` when the agent of a running ticket should read the comment itself | None (any status) |
| `initiatives` | Start a run only for a ticket in one of these initiatives (keys, for example `["CSLEAD"]`) | None (every ticket) |

Runs that comments start stop at the same five levels as `Ticket state
changed` runs. Only people's comments start runs, so they do not count
toward the 25-runs-per-hour limit, and the limit does not stop them.

**Output:** the comment and the attributes of the ticket. Use
`{{ trigger.<field> }}`.

| Field | Value |
|---|---|
| `task_id` | The short id of the ticket, for example `T-12` |
| `comment` | The text of the comment |
| `author` | The email of the person who wrote it |
| `channel` | `web`, `slack`, `mcp`, or `api` |
| `seq` | The number of the comment in the ticket's activity |
| `status` | The status of the ticket when the comment was written |
| `origin_kind` | How the ticket was made: `human`, `schedule`, `webhook`, a workflow run, or a parent ticket |
| `owner` | The email of the person accountable for the ticket |
| `assignee_kind` | `agent` or `person`: who holds the ticket |
| `assignee` | The email of the person who holds the ticket, or `null` when an agent holds it |
| `description` | The description of the ticket |

The output also has the ticket attributes of [Ticket state
changed](#ticket-state-changed): `title`, `url`, `project`, `agent`,
`cost_usd`, `type`, `priority`, `due_date`, `labels`, `roles`, `team`,
`custom_fields`, `project_types`, and `initiative`.

A person who cannot read tickets sees only `task_id` and `status` of a
run that a comment started.

### Ticket fields changed

Starts a run when a write changes the [custom
fields](tickets.md#custom-fields) of a ticket, such as the `stage`
field. A person in the UI, an API caller, a Slack form, and an [Update
ticket](#update-ticket) or [Create ticket](#create-ticket) step all
start it. A write that leaves every custom field at its value starts no
run. Labels, roles, the due date, the type, and the team are not custom
fields and start no run. For labels, use [Ticket labels
changed](#ticket-labels-changed).

| Parameter | What to enter | Default |
|---|---|---|
| `fields` | Start a run only when one of these custom fields changed, for example `["stage"]` | None (any custom field) |
| `to_values` | Start a run only when one of those fields changed to one of these values, for example `["implementing"]`. `null` matches a field that was cleared. A value matches by type: `"3"` does not match `3`, and `true` does not match `1`. The editor takes text values; send numbers, `true`, `false`, and `null` in the workflow JSON | None (any value) |
| `initiatives` | Start a run only for a ticket in one of these initiatives (keys, for example `["CSLEAD"]`) | None (every ticket) |

One write starts one run of each trigger that it matches, also when it
changes several fields. A ticket made with custom fields counts as a
change of each field from `null`, so a ticket that a person or a
`create_ticket` step makes in stage `analysis` matches `to_values:
["analysis"]`.

Runs that field changes start count in the same chain limits as `Ticket
state changed` runs: five levels, and 25 runs per hour for the tickets
of one first ticket. A person's own field change does not count. A workflow that triggers on a field and sets that field
on the same ticket starts a run for each change, until the ticket's
runs reach 25 in an hour. Use `stage_from` on the Update ticket step, or `to_values`
on the trigger, so that a run does not move the ticket back to a value
that starts it again.

During a rolling deploy, a field change that a pod of the previous
release writes starts no run.

**Output:** the changes and the attributes of the ticket. Use
`{{ trigger.<field> }}`.

| Field | Value |
|---|---|
| `task_id` | The short id of the ticket, for example `T-12` |
| `changes` | Every custom field that the write changed, by field name, as `{field, from, to}`. `from` is `null` for a field that had no value, and `to` is `null` for a field that was cleared |
| `field` | The name of the first change that matched `fields` and `to_values` |
| `from_value` | The value of `field` before the write |
| `to_value` | The value of `field` after the write |
| `status` | The status of the ticket at the write |
| `origin_kind` | How the ticket was made: `human`, `schedule`, `webhook`, a workflow run, or a parent ticket |
| `owner` | The email of the person accountable for the ticket |
| `assignee_kind` | `agent` or `person`: who holds the ticket |
| `assignee` | The email of the person who holds the ticket, or `null` when an agent holds it |
| `description` | The description of the ticket |

The output also has the ticket attributes of [Ticket state
changed](#ticket-state-changed): `title`, `url`, `project`, `agent`,
`cost_usd`, `type`, `priority`, `due_date`, `labels`, `roles`, `team`,
`custom_fields`, `project_types`, and `initiative`. `custom_fields` holds the values when the run
starts, which a later write can have changed; `changes` holds the values
of the write.

To start one run per ticket at a time, set **Concurrency** to **One run
per key**, then set the concurrency key to `{{ trigger.task_id }}`. With
the other modes, the concurrency key does not apply.

Do not set a dedupe key for this trigger. Imbi records each write that
changes a field one time, and starts one run of each trigger for that
record. When Imbi delivers the same record again, for example after a
restart, it starts no second run. A write that sets a field to the
value that it has already changes nothing and starts no run. But a
retry of an earlier write after a later write changed the field is a
new change, and it starts a new run: when a ticket moves to
`implementing`, then to `review`, a retry of the first write moves it
back to `implementing` and starts a run again. A key that you make from
the trigger fields cannot tell a repeat from a new move:

- A key such as
  `{{ trigger.task_id }}:{{ trigger.field }}:{{ trigger.to_value }}`
  is the same for a ticket that moves to `implementing`, then to
  `review`, then to `implementing` again. Imbi skips the second
  `implementing` run. A dedupe window does not prevent this for a
  return within the window.
- When a field is cleared, `to_value` is `null`. A key that names a
  `null` value has no value, and Imbi does not dedupe the run.

A person who cannot read tickets sees only `task_id` and `status` of a
run that a field change started.

### Ticket labels changed

Starts a run when a write adds a label to a ticket or removes one. A
person in the UI, an API caller, and an [Update ticket](#update-ticket)
step (`labels_add`, `labels_remove`) all start it. The labels that a
ticket is made with start no run: use `created` in [Ticket state
changed](#ticket-state-changed) for a new ticket. A write that leaves
the labels as they were, or only changes their order, starts no run.

| Parameter | What to enter | Default |
|---|---|---|
| `added` | Start a run when one of these labels was added, for example `["ticket-flow"]` | None |
| `removed` | Start a run when one of these labels was removed | None |
| `initiatives` | Start a run only for a ticket in one of these initiatives (keys, for example `["CSLEAD"]`) | None (every ticket) |

With both empty, any label added or removed starts a run. With either
set, a run starts when a label of `added` was added or a label of
`removed` was removed; other label changes start none. Imbi normalizes
the labels as it does on tickets, so `Ticket Flow` matches
`ticket-flow`.

One write starts one run of each trigger that it matches, also when it
adds or removes several labels. Runs that label changes start count in
the same chain limits as `Ticket state changed` runs: five levels, and
25 runs per hour for the tickets of one first ticket. A person's own label
change does not count. A workflow that triggers on a label and adds that label again after removing it starts a run for
each add, until the ticket's runs reach 25 in an hour.

During a rolling deploy, a label change can start no run: a pod of the
previous release records none, and its sweep can clear one that a pod
of the new release recorded.

**Output:** the labels that the write changed and the attributes of the
ticket. Use `{{ trigger.<field> }}`.

| Field | Value |
|---|---|
| `task_id` | The short id of the ticket, for example `T-12` |
| `added` | Every label that the write added |
| `removed` | Every label that the write removed |
| `status` | The status of the ticket at the write |
| `origin_kind` | How the ticket was made: `human`, `schedule`, `webhook`, a workflow run, or a parent ticket |
| `owner` | The email of the person accountable for the ticket |
| `assignee_kind` | `agent` or `person`: who holds the ticket |
| `assignee` | The email of the person who holds the ticket, or `null` when an agent holds it |
| `description` | The description of the ticket |

The output also has the ticket attributes of [Ticket state
changed](#ticket-state-changed), `labels` among them: a snapshot of
the labels that Imbi takes near the change. Another write can change the
labels before or after that snapshot, so `labels` can differ from the
ticket's labels at the change, when Imbi makes the run, and when the run
starts. `added` and `removed` are exact. Read the ticket with a Get
ticket step for its current labels.

To start one run per ticket at a time, set **Concurrency** to **One run
per key**, then set the concurrency key to `{{ trigger.task_id }}`.
Imbi records each write that changes the labels one time and starts one
run of each trigger for that record, so you do not need a dedupe key.

A person who cannot read tickets sees only `task_id` and `status` of a
run that a label change started.

### Deployment recorded

Starts a run when Imbi records a finished deployment: a GitHub
`deployment_status` that the gateway reports, or the end of an Imbi
promote. Imbi also records the end of a deploy or a promote that it sees
when the release train reads the live status of the run. A deployment
starts no run when:

- a resync records it (**Resync deployments**, or the `deployment-sync`
  service account);
- the deployment event is more than 3 hours old;
- it is not finished (`pending` or `in_progress`);
- the workflow was activated after the deployment was recorded.

A deployment starts at most one run of each `Deployment recorded` trigger
for each status, also when the gateway and the promote both report it. A
workflow with two such triggers that both match a deployment starts two
runs, unless its dedupe key makes the second a duplicate.

| Parameter | What to enter | Default |
|---|---|---|
| `environments` | Start a run only for a deployment to one of these environments (slugs, for example `staging`, `production`) | None (any environment) |
| `statuses` | Start a run only for these statuses: `success`, `failure`. A `failed` or `rolled_back` deployment is a `failure` | None (any status) |
| `projects` | Start a run only for a deployment of one of these projects (ids) | None (any project) |

**Output:** use `{{ trigger.<field> }}`.

| Field | Value |
|---|---|
| `project` | The id of the project |
| `project_slug` | The slug of the project |
| `environment` | The slug of the environment |
| `status` | `success` or `failure` |
| `version` | The tag of the release, or its commit when it has no tag |
| `sha` | The commit of the release, as Imbi stores it (often the 7-character form) |
| `previous_sha` | The commit of the previous successful deployment of the project to the environment, or `null` when there is none |
| `performed_by` | The person who deployed it, or `null` when Imbi does not know |
| `is_rollback` | `true` when `sha` is not `previous_sha` but is the commit of an older successful deployment to the environment |
| `pull_requests` | The pull requests that the deployment shipped, oldest merge first. See below |
| `ticket_keys` | The Imbi ticket keys of all the pull requests, sorted, for example `["T-12", "T-40"]` |

Each pull request has `url`, `number`, `title`, `branch` (the head
branch), `author` and `merged_by` (GitHub logins), and `ticket_keys`.
The `ticket_keys` of a pull request are each ticket id in its title or
its branch (any case, written upper case), and the tickets that link
the pull request, with their ancestors. Imbi ignores text such as `ABC-12`
that is not a ticket of the organization. Imbi does not read the
description of the pull request.

Imbi does not store the parents of a commit, so the pull requests are the
ones whose merge commit is later than `previous_sha` and not later than
`sha`, by commit time. If the merge commit is not synced, or pr-sync
recorded the pull request before 2.85.0, Imbi uses the merge time of the
pull request. The list is empty when there is no `previous_sha`, when
Imbi has not synced one of the two commits, or when `sha` is older than
`previous_sha` (a rollback). It has at most 100 pull requests. `branch`
is empty for a pull request that pr-sync recorded before 2.69.0 and has
not synced again. `merged_by` is filled only from a webhook event of the
pull request, so it is empty for a pull request that only a history
resync recorded.

### Release recorded

Starts a run when Imbi records a release of a releasable project (a
library). A releasable project has no environments, so
`Deployment recorded` never starts for it. The release is recorded when
its tag exists:

- **Cut release** cuts the tag, when the project has no release
  workflow;
- the release workflow that **Cut release** started finishes, when the
  project has one.

A publish does not start a run. A release starts no run when:

- the project is deployable: its deployments start `Deployment
  recorded` runs;
- the release is more than 3 hours old when the run would start;
- the workflow was activated after the release was recorded.

A release starts at most one run of each `Release recorded` trigger,
also when Imbi records it again. A workflow with two such triggers that
both match a release starts two runs, unless its dedupe key makes the
second a duplicate.

| Parameter | What to enter | Default |
|---|---|---|
| `projects` | Start a run only for a release of one of these projects (ids) | None (any project) |

**Output:** use `{{ trigger.<field> }}`.

| Field | Value |
|---|---|
| `project` | The id of the project |
| `project_slug` | The slug of the project |
| `version` | The tag of the release |
| `sha` | The commit of the tag, as Imbi stores it (often the 7-character form) |
| `previous_version` | The tag of the previous release of the project, or `null` when there is none |
| `previous_sha` | The commit of `previous_version`, or `null` |
| `performed_by` | The person who cut the release, or `null` when Imbi does not know |
| `release_url` | The URL of the release on the code host, or `null` |
| `pull_requests` | The pull requests that the release includes, oldest merge first. They have the fields of the `Deployment recorded` pull requests |
| `ticket_keys` | The Imbi ticket keys of all the pull requests, sorted, for example `["T-12", "T-40"]` |

The previous release is chosen from the tags that Imbi synced for the
project, as the release drift chooses the latest release: the tag on the
newest synced commit. A tag of this release, a tag on the same commit,
and a tag on a commit newer than this release's commit are not
candidates.

The pull requests are the ones that pr-sync recorded as merged after the
commit time of `previous_sha` and at or before the commit time of
`sha`, at most 100. The list is empty when there is no previous release,
or when Imbi has not synced the commit of the previous release yet. When
Imbi has not synced `sha` yet, such as a version bump commit that the
release workflow just pushed, the time of the release ends the range
instead, so the list can still hold pull requests.

### Slack message received

A message in a Slack channel starts a run. The Slack bot compares each
message with the triggers of the organization, and calls Imbi only for a
message that matches.

| Parameter | What to enter | Default |
|---|---|---|
| `channels` | Channel names, for example `#deploys`, or channel IDs | None (every public channel that the bot is in) |
| `sender` | `person` for messages from people, `bot` for messages from bots. A bot is each app that posts, also a Slack workflow or an incoming webhook | `anyone` |
| `users` | The senders: the display name, full name, or handle of a person, the name of a bot, the email address of an Imbi user, or a Slack ID | None (any sender) |
| `thread` | `standalone` for messages in the channel, `in_thread` for replies in a thread. The first message of a thread is standalone | `any` |
| `contains_text` | The message must contain one of these texts. Upper and lower case are the same | None |
| `not_contains_text` | The message must contain none of these texts. Upper and lower case are the same | None |
| `pattern` | A regular expression ([RE2 syntax](https://github.com/google/re2/wiki/Syntax)) that must match a part of the message. Start it with `(?i)` to ignore upper and lower case | None |

Set at least one of `channels`, `users`, `contains_text`, and `pattern`. A
message must match every parameter that you set. In `channels`, `users`,
and `contains_text`, one match is sufficient.

Names ignore upper and lower case. Imbi keeps each name for 15 minutes, so
a new name in Slack can take that long to match. When a channel gets a new
name, change the trigger, or use the channel ID.

!!! warning
    A person can change their name in Slack, and two people can have the
    same name. When only a certain person must start the workflow, use
    their email address or Slack ID. An email address or an ID never
    matches a name. Enter an ID in capital letters, as Slack shows it:
    Imbi reads lower case text as a name.

Before you use the trigger:

1. Connect the Slack workspace to the organization. See
   [Slack bot](../slackbot/index.md#how-the-bot-knows-who-you-are).
2. Invite the Imbi bot to each channel. The bot does not see the messages
   of a channel that it is not in.

A new or changed trigger starts runs after at most 30 seconds. One message
starts at most one run of each trigger.

These messages start no run:

- a message that the Imbi bot posted, so a workflow that posts to the
  channel does not start itself. Another bot can start a run. Do not make
  a workflow and another bot answer each other;
- a direct message, also a group direct message;
- a message in a private channel that is not in `channels`, or that the
  person who activated the workflow is not a member of. Imbi finds the
  person in Slack by their email address, and checks again after 15
  minutes;
- an edit, a deletion, or a notice such as a person who joins.

!!! warning
    Each person who can read the runs of the workflow can read the
    message, also when it is from a private channel.

**Output:** use `{{ trigger.<field> }}`.

| Field | Value |
|---|---|
| `message` | The full message event, as Slack sent it, for example `{{ trigger.message.blocks }}` |
| `text` | The text of the message, with the text of its blocks and attachments. The text filters use it |
| `channel` | The channel ID |
| `channel_name` | The channel name, without `#`, or `null` when Slack does not give it |
| `sender` | `person` or `bot` |
| `user_name` | The name of the sender in Slack, or `null` when Slack does not give it |
| `user` | The Slack user ID of the sender, or `null` for a bot that has none |
| `user_email` | The email of the sender, or `null` when the sender is not an Imbi user of the organization |
| `ts` | The timestamp of the message, which is its ID in the channel |
| `thread_ts` | The thread to reply in: the thread of the message, or the message |
| `in_thread` | `true` when the message is a reply in a thread, else `false` |

To reply in the thread, add a [Slack message](#slack-message) step with
`channel` set to `{{ trigger.channel }}` and `thread_ts` set to
`{{ trigger.thread_ts }}`.

The person who activated the workflow owns the agent tasks of the run, not
the sender. An agent gets the description of such a task as untrusted
text, because each person in the channel can write it.

### Slack reaction added

A reaction to a message in a Slack channel starts a run. Use it when a
person decides which messages need work, for example when a person reacts
with `:ticket:` to a report that a bot posted.

| Parameter | What to enter | Default |
|---|---|---|
| `reactions` | The emoji names, for example `:ticket:`. One match is sufficient. A skin tone makes no difference. When an emoji has two names, such as `:+1:` and `:thumbsup:`, enter both | Required |
| `channels` | The same as for [Slack message received](#slack-message-received) | None (every public channel that the bot is in) |
| `users` | The people who can start a run with a reaction: the display name, full name, or handle, the email address of an Imbi user, or a Slack ID | None (any person in the channel) |
| `thread` | `standalone` for reactions to messages in the channel, `in_thread` for reactions to replies in a thread. The first message of a thread is standalone | `any` |

A reaction must match every parameter that you set. The rules for names,
private channels, and direct messages are the same as for
[Slack message received](#slack-message-received), and the same steps come
first. The Slack app also needs the `reactions:read` scope and the
`reaction_added` event. See the
[manifest](../slackbot/slack-app-manifest.md#workflow-triggers-on-reactions).

One message starts at most one run of each trigger. A second person who
reacts, or a person who removes the reaction and adds it again, starts no
second run. A reaction of the Imbi bot starts no run, but a reaction of a
person to a message of the Imbi bot does. Imbi does not see a reaction that
a person added before the workflow was active.

**Output:** the fields of
[Slack message received](#slack-message-received), for the message that has
the reaction, and these fields:

| Field | Value |
|---|---|
| `reaction` | The emoji name, without colons and skin tone |
| `reactor` | The Slack user ID of the person who reacted |
| `reactor_name` | Their name in Slack, or `null` when Slack does not give it |
| `reactor_email` | Their email, or `null` when they are not an Imbi user of the organization |

`message` is the message as Slack stores it now, so it includes later edits.

The Imbi user who reacted owns the agent tasks of the run, if they can make
agent tasks. See [Agent task](#agent-task). An agent gets the description of such a task as
untrusted text, because another person can write the message.

### Wait

Holds the run for a time.

| Parameter | What to enter |
|---|---|
| `duration` | A number and a unit: `s`, `m`, `h`, or `d`. Example: `10m`. Or one reference to a value in that form, such as `{{ calc.result.duration }}` |

With a reference, an earlier step computes the time, for example a script
that finds the next release window. Its value needs the unit too: `7200s`
and `2h` work, but a bare number such as `7200`, or an ISO 8601 duration
such as `PT2H`, fails the step with `invalid_params`. The max run time of
the workflow still limits the wait.

**Output:** `waited_seconds`.

### Model decision

A decision model selects one branch.

| Parameter | What to enter | Default |
|---|---|---|
| `model_id` | A decision model from the AI Model catalog | Required |
| `prompt` | The question for the model | Required |
| `context` | The text that the model decides on. Without it, the model gets the prompt | None |
| `min_confidence` | 0 to 1 | `0.7` |
| `branches` | Two or more unique names. Each name is one output port | Required |

When the probability of the choice is less than `min_confidence`, the step
takes the **last** branch. Put the safe branch last, for example
`["yes", "no"]`.

The model must be enabled, its provider must be enabled, its type must be
`decision`, its driver must be `typesafe`, and it must have credentials.
Otherwise the step fails with `model_unavailable` or
`model_credentials_missing`. See [AI Models](ai-models.md).

**Output:** `choice`, `probability`, and `reasoning`.

### Condition

Compares values from earlier steps. The step has two modes:

- **Boolean** takes `True` when the conditions hold, and `False` when
  they do not.
- **Case** checks a list of cases in order and takes the port of the
  first case that holds. When no case holds, it takes `No match`. Each
  case is a group of conditions with its own `match`.

| Parameter | What to enter | Default |
|---|---|---|
| `mode` | `boolean` or `case` | `boolean` |
| `conditions` | Boolean mode: 1 to 10 rows. Each row has `a`, an `operator`, and `b` | Required in boolean mode |
| `match` | Boolean mode. `all`: every row must be true. `any`: at least one row must be true | `all` |
| `cases` | Case mode: 1 to 20 cases. Each case has a `label`, 1 to 10 `conditions`, and a `match` | Required in case mode |
| `ignore_case` | Treat uppercase and lowercase letters as the same when comparing text | `false` |

Each case is an output port, in order, and `No match` is the last port.
The `label` of a case names its port, up to 40 characters. The port
name is the label without the spaces, tabs, and line breaks around it.
A label is plain text: it cannot hold template syntax (`{{` or `{%`).
A case without a label, or with only whitespace, is `Case 1`, `Case 2`,
and so on, by its position. Each port name must be unique, so a label
cannot be the default name of another case, and no label can be
`No match`.

`a` and `b` are values or templates, for example `{{ triage.result.risk }}`.
`is_empty` and `is_not_empty` take no `b`.

| Operator | Holds when |
|---|---|
| `equals`, `not_equals` | `a` is (or is not) the same as `b` |
| `greater_than`, `greater_or_equal`, `less_than`, `less_or_equal` | The number `a` compares to the number `b` |
| `contains`, `not_contains` | The text `a` has (or does not have) `b` in it, or the list `a` has `b` as an item |
| `starts_with`, `ends_with` | The text `a` starts or ends with `b` |
| `matches` | The text `a` matches the regular expression `b` ([RE2 syntax](https://github.com/google/re2/wiki/Syntax)) |
| `is_empty`, `is_not_empty` | `a` is (or is not) empty: no value, empty text, an empty list, or an empty object |

How values compare:

- A template with text around it always gives text. A value that is one
  reference keeps its type. See [References](#references).
- Numbers compare as numbers, also when one is text: `"5"` equals `5.0`.
- `true` and `false` compare as text in any case: `"True"` equals `true`.
- Other values compare as text.
- A reference to a skipped step is empty.

In boolean mode, the step checks every row. In case mode, it checks
every row of each case until a case holds, and it does not check the
cases after that one. When a row cannot be checked, the step fails, and
the run fails. The error is one of these:

| Error | Cause |
|---|---|
| `not_a_number` | A number operator got a value that is not a number |
| `not_text` | `starts_with`, `ends_with`, or `matches` got an `a` that is not text. `contains` got an `a` that is not text or a list |
| `invalid_pattern` | `b` of `matches` is not a valid regular expression |

When a row references a step output whose type does not suit the operator,
the editor outlines the row in red. Validation shows
`condition_type_mismatch` as a warning. An example is `greater_than` on a
text field. Unlike other warnings, it does not stop activation: a text
field that holds a number, such as `"5"`, still compares as a number. A
value that does not fit fails the step when the workflow runs.

**Output:**

- `result`: in boolean mode, whether the conditions hold. In case mode,
  whether a case holds.
- `conditions`: in boolean mode, each row with its values and its
  `result`. Empty in case mode.
- `case`: in case mode, the port name of the case that holds. `null`
  when no case holds, and in boolean mode.
- `cases`: in case mode, each case that the step checked, with its
  `label` (its port name), `match`, `result`, and `conditions`. Empty
  in boolean mode.

### For each

Runs a set of steps once for each item of a list. The steps that you
connect after the **Each** port, and every step after them, are the
body. When every item is done, the step takes **Done**, or **Failed**
when an item failed.

| Parameter | What to enter | Default |
|---|---|---|
| `items` | One reference to a list, for example `{{ find.result.items }}` | Required |
| `max_items` | The most items, 1 to 100. A longer list fails the step with `too_many_items`, and no item runs | 50 |
| `concurrency` | How many items run at once. Only 1: the engine runs one step of a run at a time | 1 |

The steps of the body can use `{{ item }}`, the item itself, and
`{{ index }}`, its position from 0. An item can be text, a number, or an
object: `{{ item.email }}`. They can also reference steps before the For
each step, and earlier steps of the body for the same item.

How a run goes:

- Items run one after another, in list order. Each item has its own step
  records, with the id `<step id>.<index>`, the key `<key>.<index>`, and
  the title `<title> [<index>]`. The run page lists them in that order,
  for example `Notify [0]`, `Notify [1]`.
- Each step of an item has its own timeout, retries, and idempotency key
  `<run id>:<key>.<index>`, so a retry or a repeat after a crash never
  acts for another item.
- An item fails when one of its steps fails and that step does not take
  a `Failed` connection, the same rule that fails a run. The rest of the
  item's steps are `cancelled`, and the next item starts. A failed item
  does not stop the others.
- Branches in the body work as usual: the steps of a port that an item
  did not take are `skipped` for that item.
- When every item is done, the step takes **Failed** if an item failed,
  else **Done**. With no **Failed** connection, a failed item fails the
  run with `item_failed`, after all the items ran.
- An empty list takes **Done** at once, with no results.
- A cancel or the max run time closes the run as usual: the For each
  step and every open step of every item, a running one too, are
  `cancelled`.

The steps after **Done** and **Failed** cannot reference the steps of
the body. They use `results` instead.

**Output:** `results`, one per item, in list order. Each has `index`,
`item`, `status` (`succeeded` or `failed`), and `outputs`: the output of
each body step that ran for the item, by its key.

| Error | Cause |
|---|---|
| `items_not_list` | `items` is not a list when the step starts |
| `too_many_items` | The list has more items than `max_items` |
| `item_failed` | An item failed |

Limits:

- A For each step cannot be in the body of another one
  (`nested_for_each`).
- Only the **Each** port and the steps after it can connect to a step of
  the body (`for_each_body_entry`).
- No step can have the key `item` or `index` in a workflow with a For
  each step (`reserved_key`).
- An operator cannot retry a failed step of an item. Its item failed,
  not the run. **Retry run** works for a manual run only, and it runs
  every item again with new idempotency keys, so the items that
  succeeded repeat their side effects, such as an email. Check what they
  did before you retry.

The editor shows the three ports and the parameters. The reference picker
does not offer `item` and `index` yet: type them. The inspector shows the
result of the For each step, not of each item; the run page lists every
item's steps.

### Script

Runs a short Python program and returns a structured result. Use it to
count, filter, or reshape data from earlier steps, or to select a branch
by a rule that is too complex for a condition. See
[ADR 0027](../api/adr/0027-workflow-script-step.md).

| Parameter | What to enter | Default |
|---|---|---|
| `inputs` | Up to 20 names and values. Each name becomes a variable of the script. A value can be a template | None |
| `code` | Python, up to 16 KiB. It is never a template | Required |
| `output_fields` | The fields of the result, as for an agent step | Required |
| `branches` | Unique names. Each name is one output port | None (one port) |

The value of the last line of `code` is the result. It must be a dict with
the fields of `output_fields`:

```python
failed = [run for run in runs if run["status"] == "failure"]
{"count": len(failed), "branch": "alert" if len(failed) > limit else "ok"}
```

Here `runs` and `limit` are inputs. A value that is one reference, such as
`{{ trigger.payload.runs }}`, keeps its type, so `runs` is a list. Any other
value is text.

With `branches`, the result must also hold `branch`, the name of the
branch to take. You cannot name an output field `branch`.

**The sandbox.** The script runs in
[pydantic-monty](https://github.com/pydantic/monty), a sandbox for a part of
Python. The script cannot read files or environment variables, open a
network connection, or call Imbi. It stops after 5 seconds or 64 MiB of
memory. Some Python features are not available, for example class
inheritance, generators, and third-party packages. The vendor lists them at
[Limitations](https://pydantic.dev/docs/monty/limitations/).

**Run script.** Below the parameters, the inspector has **Sample inputs**
and a **Run script** button. The button runs the code now, in the same
sandbox and with the same limits, and shows the result, the branch, the
printed text, or the error. It renders no reference: write a sample value
for each input. It saves nothing. It needs `workflow:write`.

A script error fails the step and the run. The step does not retry. The
error is one of these:

| Error | Cause |
|---|---|
| `script_syntax_error` | The code is not valid Python |
| `script_error` | The code raised an exception. The error has its type and message |
| `script_timeout` | The code ran for more than 5 seconds |
| `script_memory` | The code used more than 64 MiB, or printed more than 64 KiB |
| `script_output_invalid` | The last line is not a dict, a value has no JSON form, text holds a NUL character, or the result does not match `output_fields` |
| `script_output_too_large` | The output is more than 64 KiB of JSON |
| `script_branch_invalid` | `branch` is missing, or is not one of `branches` |

**Output:** `result` (use `{{ <key>.result.<field> }}`), `branch`, and
`stdout`: the first 8 KiB of the text that the script printed.

### LLM Call

Sends a prompt to a generative model from the AI Model catalog and
returns the answer. Use it to summarize, classify, or extract data from
earlier steps, or to write the brief of a later agent task. See
[ADR 0030](../api/adr/0030-workflow-llm-call-step.md).

The inspector has these fields:

| Field | What to enter | Default |
|---|---|---|
| Model | A generative model from the AI Model catalog | Required |
| System prompt | Instructions for the model. Jinja2 | None |
| User message | The request to the model. Jinja2 | Required |
| Max tokens, Temperature | The limits of the answer | The model defaults |
| Inputs | Up to 20 names and values. Each name becomes a variable of the prompt. A value can be a template | None |
| Output fields | The fields of a structured answer, as for an agent step | None |

Use each input in the prompt as `{{ name }}`. Imbi renders the inputs
first, then the prompt. For example, with the input `diff` set to
`{{ trigger.payload.diff }}`, the user message can be
`Summarize this diff: {{ diff }}`. An input name cannot be `true`,
`false`, `none`, `not`, or `self`, because Jinja2 reads them as other
things.

**Where the prompt is stored.** When you save the workflow, the editor
writes the model and the prompt to the [Prompt CMS](prompts.md), as
`workflows/<org>.<workflow>.<step key>`. The step holds that reference
and a version number. An edit to the prompt makes a new version when you
save, so an older workflow version keeps its prompt. When you delete the
step or the workflow, Imbi archives the prompt. You cannot delete or
rename a `workflows` prompt on the Prompts page.

**Output fields.** Without output fields, later steps use the answer as
`{{ <key>.text }}`. With output fields, the model must return a
structured answer, and later steps use each field as
`{{ <key>.result.<field> }}`. The model must have **Structured output**
set in [AI Models](ai-models.md#structured-output). For other models, the
editor disables the output fields, and Imbi refuses the save.

**Run prompt.** Below the fields, the inspector has **Sample inputs** and
a **Run prompt** button. The button sends the prompt, as it is in the
editor, to the model with the sample values, and shows the answer, the
tokens, and the cost. It renders no reference: write a sample value for
each input. Save a new workflow before you run a prompt: the button is
off until the workflow exists. The run needs `workflow:write` or
`prompt:update`, and it costs provider credit.

Imbi records each model call, also a preview, for 90 days, or longer
while its workflow run is open. The record holds the prompt as sent and
the answer. See [Maintenance](maintenance.md). When the engine asks
again for the same attempt, for example after a restart, a lost
response, or a `5xx` without an error code, Imbi does not call the
model a second time. It returns the recorded result of the attempt:
the answer, the recorded error (for example
`provider_outcome_unknown`), or
`call_in_progress` while the first call runs. A retry after a known
failure is a new call. A retry after a call that timed out asks for
the call of the earlier attempt, with the same results.

The step fails with one of these errors:

| Error | Cause | Retry |
|---|---|---|
| `model_answer_invalid` | The answer does not match the output fields | Yes |
| `rate_limited`, `provider_unavailable` | The provider sent an HTTP `429` or `5xx` response: it is busy or down | Yes |
| `provider_unreachable`, `credentials_unavailable` | Imbi did not send the request: no connection to the provider, or no credentials in time | Yes |
| `provider_outcome_unknown` | The request may have reached the provider, and no answer came back (a timeout or a lost connection). Imbi cannot confirm the outcome. The provider may have run and billed the call. A retry could be a second, billed call, so Imbi does not retry. Look at the provider's usage, then start the run again if necessary | No |
| `provider_refused` | The provider refused the request, or the model refused to answer | No |
| `provider_misconfigured`, `credentials_failed` | The provider has no usable credentials or settings | No |
| `model_no_structured_output` | The step has output fields and the model does not support structured output | No |
| `forbidden` | The model is restricted to teams that do not include the owner team of the workflow | No |
| `outcome_unknown` | An earlier call of the attempt did not finish. Imbi does not know if the model answered | No |

A record from before this release can hold `provider_unreachable` for a
request that reached the provider. When the engine asks again for that
call, Imbi returns the recorded error and the step can retry. Do not
use a `provider_unreachable` error from such a record as proof that the
provider did not run or bill the call.

**Output:** `text`, `result` (with output fields), `model`, `model_id`,
`prompt_version`, `usage` (`input_tokens`, `output_tokens`, and
`cache_read_tokens` when the provider reports cache reads), and
`cost_usd` (`null` when the provider did not report a token count).

### Send email

Sends an email to users and teams of the organization.

| Parameter | What to enter |
|---|---|
| `to` | One or more recipients. Each has a `kind` (`user` or `team`) and an `id` |
| `subject` | The subject. Templates are allowed |
| `title` | Optional. The heading of the email. Default: the subject |
| `label` | Optional. A short label at the top right, for example `Workflow alert` |
| `status` | Optional. `success`, `failure`, `warning`, or `info`. Shows a coloured status pill, and sets the colour of the callout |
| `body` | Optional. Plain text. A blank line starts a new paragraph. Templates are allowed |
| `fields` | Optional. A list of `{key, value}` rows, shown as a table in the order given. Templates are allowed in each value |
| `callout` | Optional. Text in a box below the table, for example an error code. `callout_label` is its heading |
| `action_label`, `action_url` | Optional. A button and its link. Set both or neither. The URL must start with `http://` or `https://`, or be a template. If the rendered URL is not an http or https URL, the step fails with `invalid_params` and sends nothing. To remove the button, clear both fields |
| `reason` | Optional. Why the recipient got the email. It shows below the message |

Each optional part shows only when it is set. Imbi escapes all values: the
email cannot contain HTML from the workflow. For example:

```yaml
subject: "Deploy of {{ trigger.project }} failed"
label: Deployment
status: failure
fields:
  - {key: Project, value: "{{ trigger.project }}"}
  - {key: Version, value: "{{ trigger.version }}"}
callout: "{{ deploy.error }}"
callout_label: Error
action_label: View deployment
action_url: "{{ deploy.url }}"
```

Enter a user by user id. Select a team from the list. Imbi sends only to
active members of the organization. It never sends to an address outside
Imbi.

If the send fails for one or more recipients, the step fails with
`email_failed` and the addresses. Imbi does not retry it, because the other
recipients already have the message.

**Output:** `recipients`, the addresses that got the message.

### Slack message

Posts a message to a Slack channel, or to a person as a direct message,
as the Imbi bot. Set one of `channel`, `user`, or `team_of`.

| Parameter | What to enter |
|---|---|
| `channel` | The channel ID, for example `C0123456789`, or one plain reference such as `{{ trigger.channel }}`. Not the channel name |
| `user` | A person to send a direct message to: an email address, or one plain reference such as `{{ trigger.assignee }}` |
| `team_of` | A project id, or one plain reference such as `{{ trigger.project }}`. The message goes to the **Slack channel** of the team that owns the project |
| `fallback_channel` | Optional, with `team_of` only. The channel ID to use when the team has no Slack channel, or the project has no team |
| `text` | The message, in Markdown, up to 40,000 characters. Text over 12,000 characters is sent as more than one message. Templates are allowed |
| `ticket` | Optional. An agent task (a ticket) to show below the message: a short id such as `T-12`, or one plain reference such as `{{ trigger.task_id }}` or `{{ ask.task_id }}`. With `user`, it also picks the thread (see below) |
| `thread_ts` | Optional, with `channel` only. A message of the channel to reply to in its thread: the timestamp of the message, for example `1700000000.000100`, or one plain reference such as `{{ tell.ts }}` |

With `team_of`, when there is no team channel and no
`fallback_channel`, the step posts nothing, logs this, and takes its
`No channel` port. A team with no **Slack channel** does not use its
slug here. When the `team_of` reference has no value, the step fails
with `invalid_params`.

Set the team **Slack channel** to a channel ID if the message can be
long. Slack cannot upload a file to a channel name, so a single block
over 12,000 characters (one paragraph or code block) fails to post
there.

To find a channel ID in Slack, open the channel details. The ID is at the
bottom of the **About** tab.

Setup:

1. Run imbi-slackbot. It posts the messages for imbi-api, with its
   `SLACK_BOT_TOKEN`. The Slack app needs the `chat:write` scope, and
   `files:write` for a block of text over 12,000 characters, which goes
   as a file. See [Kubernetes](../deployment/kubernetes.md#slack-bot).
2. Set `IMBI_INTERNAL_SLACKBOT_URL` on imbi-api to the in-cluster URL of
   imbi-slackbot. With Helm, set `service.internalSlackbotUrl`.
3. Invite the bot to each channel that a workflow posts to:
   `/invite @<bot name>` in the channel.

The bot posts only to channels that it is a member of. Do not give the app
the `chat:write.public` scope, or a workflow can post to any public
channel.

Errors:

| Error | Cause |
|---|---|
| `slack_not_configured` | imbi-api has no `IMBI_INTERNAL_SLACKBOT_URL`, or imbi-slackbot is not connected to Slack |
| `slackbot_unavailable` | imbi-slackbot did not answer before the post. Nothing was posted, and the step tries again |
| `slack_failed: not_in_channel` | The bot is not a member of the channel. Invite it |
| `slack_failed: channel_not_found` | No channel has this ID, or the bot cannot see it |
| `slack_failed: <code>` | Slack refused the message with another [error code](https://docs.slack.dev/reference/methods/chat.postMessage#errors) |
| `slack_ratelimited` | Slack rate-limited the post after every retry |
| `outcome_unknown` | The call to Slack failed, Slack answered with a 5xx, or Slack answered `internal_error`, `fatal_error`, `request_timeout`, or `service_unavailable`. Slack may have posted the message. See [unknown outcome](#calls-with-an-unknown-outcome) |
| `invalid_params`, `invalid_channel`, `invalid_user`, `invalid_thread_ts` | The rendered channel is not a channel ID, the rendered user is not an email address, the rendered ticket is not a short id, or the `thread_ts` reference has no value or is not a message timestamp |
| `slack_lookup_failed` | The lookup of the Slack user of `user`, or of a person mentioned in `text`, failed. Nothing was posted, and the step tries again up to 3 times |
| `ticket_not_found` | The organization has no task with this short id |

When Slack refuses a message, it posts nothing, and Imbi does not retry
it. The one exception is a rate limit (`ratelimited`): the step tries
again up to 3 times, with a backoff, and fails with `slack_ratelimited`
after that.

Each value that a template prints in `text` (`{{ ... }}`) is escaped for
Markdown: `&`, `<`, and `>` become entities, and each of
``\ ` * _ ~ [ ] ( ) # |`` gets a backslash. A value from a webhook
payload or a ticket title then shows as plain text. It cannot add a
mention such as `<!channel>`, a link, a heading, or emphasis. The text
that you write in `text`, with its mentions, links, and Markdown, is kept
as written. Comparisons and lookups see each value as it is, so
`{% if trigger.action == 'review_requested' %}` works. The other
parameters (`channel`, `user`, `ticket`, `thread_ts`) are not escaped:
Imbi checks their rendered form instead.

To keep the Markdown of a value, such as a report that an agent wrote,
add the `markdown` filter last: `{{ report.text | markdown }}`. Then only
`&`, `<`, and `>` are escaped, so the value still cannot add a mention.
It can add a link with any label, so use the filter only for a value
that you trust.

To mention a person, write their email address between `<@` and `>` in
`text`, for example `<@{{ ask.result.person_email }}>`. Imbi looks up
the person's Slack user before it posts and sends a mention. The lookup
needs the `users:read.email` scope. When no Slack user has the email,
the user is a bot or is deactivated, or Slack refuses the lookup, the
message shows the bare email. A lookup that times out or that Slack
cannot answer is `slack_lookup_failed`.

With `ticket`, Imbi reads the task when the step runs and adds a block
below the message: the short id and title (a link to the task when
`IMBI_UI_URL` is set), then the status, outcome, and project of the
task. Each value from the task is escaped like a template value in
`text`, so a task title cannot add a mention or a link. If the message
and the block are longer than 40,000 characters, Imbi cuts the end of the message. A workflow
with a `ticket` needs `ticket:read` to activate.

With `thread_ts`, the message is a reply in the thread of the message
that has this timestamp. To reply to the message of an earlier Slack
step, use its `ts` output, such as `{{ tell.ts }}`. Use the timestamp of
the first message of a thread, not the timestamp of a reply.

When the reference has no value, the step fails with `invalid_params`
and posts nothing, so a reply does not become a new message in the
channel. A missing value, `null`, and an empty string are all no value.
This occurs, for example, after an operator marked the earlier Slack
step done, because that step then has no `ts`. To post to the channel
when there is no thread, put a [Condition](#condition) step with
`is_empty` before the step.

With `user`, the bot finds the Slack user with that email address and
sends the message as a direct message. When the person has no Slack
account, or the account is a bot or is deactivated, the step sends
nothing and takes its `No Slack user` port, so an agent never gets a
message. A step saved before this port existed keeps its edges on
`Posted`.

With `user` and `ticket`, the message goes in the person's thread for
the ticket: the same thread as the
[handoff messages](tickets.md#handoff-messages-in-slack) of the ticket.
When the person has no thread for the ticket yet, the message starts one,
with the ticket block. A reply of the person in the thread becomes a
comment on the ticket.

Imbi keeps the thread in Valkey, for 180 days after its last message. A
message starts a new thread only when Imbi cannot read a thread of the
person for the ticket as it sends the message, or when the thread it
reads is in another channel than the person's direct message channel
now. The new thread then takes the place of the old one. When Slack
reports that a thread it read is gone, the step fails and sends
nothing. When Valkey fails as the
message is sent, the message is still sent. If it went in a thread
that Imbi read, that thread stays as it was, and a reply to the message
is still a comment. If it started a new thread, Imbi could not keep
that thread: a reply to the message goes to the assistant and is not a
comment, and the next message joins the earlier thread of the ticket,
or starts another one when there is none. When Valkey fails later, as
a reply comes in, the bot answers "Imbi is not available. Try again." in the thread and does
not pass the reply to the assistant, because the thread can be a
ticket's.

The direct messages need the `users:read.email` and `im:write` scopes,
which the bot already has for ticket requests.

**Output:** `channel` (with `user`, the direct message channel), `ts`
(the message timestamp), and `permalink` (a link to the message, or
empty when Slack did not return one). On `No Slack user`, `channel` is
empty and `ts` and `permalink` are `null`. `No channel` gives the same
output.

### Assign ticket to role

Gives a ticket to the person in one of its roles, as a handoff to a
person. Use it to move a ticket to its reviewer when it changes state,
for example.

| Parameter | What to enter |
|---|---|
| `ticket` | A short id such as `T-12`, or one plain reference such as `{{ trigger.task_id }}` |
| `role` | The role name, for example `reviewer`. Imbi normalizes it as it normalizes labels |

A ticket in an initiative also has the roles of the initiative that it
does not set itself.

When nobody is in the role, nothing changes and the step takes the
`No one in role` port. When the person has the ticket already, nothing
changes and the step takes the `Assigned` port.

Errors:

| Error | Cause |
|---|---|
| `ticket_not_found` | The organization has no ticket with this short id |
| `assignee_not_member` | The person in the role is not in the organization |
| `ticket_closed` | The ticket is closed |
| `session_open`, `chain_pinned` | An agent works the ticket now |
| `cancel_pending` | A cancel of the ticket is not done yet |
| `roles_changed` | The roles of the ticket changed while the step ran. Start the run again |
| `outcome_unknown` | An earlier call of the step did not finish. The ticket may have moved. See [unknown outcome](#calls-with-an-unknown-outcome) |

A failed hand-off is not retried in the same run. A person may have
moved the ticket after the first call, and a second call could take the
ticket back from them. Look at the ticket, then start the run again if
necessary.

A workflow with this step needs `ticket:manage` to activate.

**Output:** `task_id`, `role` (normalized), and `assignee` (the email of
the person, or `null` when nobody is in the role).

### Get ticket

Reads a ticket, its delivery stage, and its pull requests. Use it to
decide what to do with a ticket that a trigger or an earlier step names.

| Parameter | What to enter |
|---|---|
| `ticket` | A short id such as `T-12`, or one plain reference such as `{{ trigger.task_id }}` |

When the organization has no such ticket, the step takes the `Not found`
port, and its output has only `task_id`.

**Output:**

| Field | Value |
|---|---|
| `task_id` | The short id of the ticket |
| `status` | The status of the ticket |
| `outcome`, `outcome_reason` | How a closed ticket ended, or `null` |
| `description` | The description of the ticket |
| `origin_kind` | How the ticket was made: `human`, `schedule`, `webhook`, a workflow run, or a parent ticket |
| `owner` | The email of the person accountable for the ticket |
| `assignee_kind` | `agent` or `person` |
| `assignee` | The email of the person who holds the ticket, or `null` when an agent holds it |
| `stage` | The `stage` custom field: the delivery stage of the ticket, or `null` |
| `session_open` | `true` while an agent session is open on the ticket |
| `workflow_run_status` | The status of the workflow run in the ticket's `origin.workflow_run_id` (`queued`, `running`, `succeeded`, `failed`, `timed_out`, or `cancelled`). Only tickets an agent step made carry that reference, so a `create_ticket` ticket has `null`. `null` also when the reference is missing, malformed, or matches no run of the organization |
| `pull_requests` | The pull requests of the ticket. See below |

The output also has the ticket attributes of [Ticket state
changed](#ticket-state-changed): `title`, `url`, `project`, `agent`,
`cost_usd`, `type`, `priority`, `due_date`, `labels`, `roles`, `team`,
`custom_fields`, `project_types`, and `initiative`.

`pull_requests` lists the pull request links of the ticket and of its
descendants, then the
pull requests of the organization's projects whose title or head branch
has the short id of the ticket, such as `T-12: fix the login` or
`feature/T-12-login`. Imbi matches the key in
any case, and not inside another key: `T-12` does not match `T-123`. At
most 50 are listed. Each one has:

| Field | Value |
|---|---|
| `url` | The URL of the pull request |
| `repo` | `owner/name` of the repository, from the URL |
| `number` | The number of the pull request |
| `state` | `open`, `draft`, `merged`, or `closed`. `null` for a link that Imbi has no record of, such as a repository of no project |
| `merged_at` | When it merged, or `null` |
| `merge_sha` | The merge commit. `null` until it merges, and for a pull request that pr-sync recorded before 2.85.0 and has not synced again |
| `environments` | The slugs of the environments that hold the merge: the current deployment of the project started at or after the merge. Imbi does not record commit ancestry, so this is by time, as in the pending deploy view |
| `project_environments` | The environments of the project of the pull request, in promotion order (the environment's sort order), each as `{slug, terminal}`. `terminal` is `true` for an environment that ends one promotion pipeline. The list is flat, so a later entry can start another, independent pipeline: don't cut the list at the first terminal entry. A pull request of a repository that several projects share has the union of their environments. Empty when the project has no environments, or for a link that Imbi has no record of |

Compare `environments` with `project_environments` to tell how far a
pull request got in its own project's chain. Projects deploy to
different environments, so one environment slug does not mean the same
thing for every pull request of a ticket. For a repository that several
projects share, both lists cover all of those projects, so the
comparison cannot show how far each one got.

Errors:

| Error | Cause |
|---|---|
| `pull_requests_unavailable` | ClickHouse did not answer. The step retries |

A workflow with this step needs `ticket:read` to activate. Only people
with `ticket:read` see the input and output of the step in run detail.

### Update ticket

Changes a ticket: its type, stage, labels, roles, or due date. It can also
comment on the ticket, reopen it, hand it to someone, and set the
status of a person ticket. Each change
goes through the same ticket writes that people use, with the workflow
service account as the actor, so the ticket activity shows each one,
a change of status starts `Ticket state changed` runs, and a change of
the stage starts [Ticket fields changed](#ticket-fields-changed) runs.
A comment of a workflow starts no `Ticket commented` run, and an agent does not read it:
give an agent context in `hand_off.note` instead.

| Parameter | What to enter |
|---|---|
| `ticket` | A short id such as `T-12`, or one plain reference such as `{{ trigger.task_id }}` |
| `type` | The new type: `bug`, `task`, or `feature`. The Ticket blueprints that match the new type check the `stage` and the `custom_fields` of the same step |
| `stage` | The new delivery stage, the `stage` custom field. In an initiative with a [process](tickets.md#the-process-of-an-initiative), the process says which stages there are. Otherwise, a Ticket blueprint that matches the ticket must declare `stage`, or the step fails with `custom_fields_invalid`. In a process, the step can only report that the work of a stage is finished: it moves the ticket to the next stage, and never past a gate. Otherwise it takes the `Stage refused` port and changes nothing. If the step reopened the ticket before that, the ticket stays open and the step returns `stage_refused` in `error` |
| `stage_from` | Make the step's changes only when the current stage is in this list. Imbi does not compare the order of stages: list the stages that may move to `stage`. `""` matches a ticket with no stage. Empty means any stage. When the current stage is not in the list, the step changes nothing (no fields, comment, reopen, or hand-off) and takes the `Stage refused` port. It guards the whole step, also a step that sets no `stage` |
| `custom_fields` | Other custom fields to set, as `{field: value}`, such as `{"design": "{{ analysis.result.design }}"}`. A Ticket blueprint that matches the ticket must declare each field, or the step fails with `custom_fields_invalid`. `null` clears a field. Set the stage with `stage`, not here. |
| `labels_add`, `labels_remove` | Labels to add and to remove. Imbi normalizes them |
| `roles` | People in named roles, as `{role: email}`. Merged into the roles of the ticket. Each person must be in the organization. `null` clears a role, for example `{"tester": null}`; a role that is not set stays unset. A role that you clear can still come from the initiative of the ticket |
| `due_date` | The new due date, as `YYYY-MM-DD`. `""` clears it |
| `initiative` | The key of the initiative that the ticket joins, such as `SDLC`, or one plain reference. The subtickets of the ticket join too. When the initiative has a [process](tickets.md#the-process-of-an-initiative), the ticket starts in its first stage, or keeps its stage when the process has it, and who holds that stage gets the ticket. So a step with `initiative` has no `stage` and no `hand_off`: use a later step. The step does not move a ticket out of an initiative: when the ticket is in a different one, the step fails with `other_initiative`. The step checks the `custom_fields` against the blueprints that match the ticket before it joins |
| `comment` | A comment on the ticket |
| `comment_key` | Skip the comment when the ticket already has a comment with this key, for example `merged:{{ trigger.sha }}`. Without it, the key is the run and the step, so a repeat of the step does not comment twice. Imbi does not see the keys of a ticket whose activity was archived after it closed |
| `reopen` | `true` reopens the ticket when it is closed |
| `hand_off` | Give the ticket to someone. See below |
| `status` | The new status of a person ticket: `open`, `in_progress`, or `needs_review`. See [Update ticket status](#update-ticket-status) |

`hand_off` takes the first of these that names someone:

| Field | What to enter |
|---|---|
| `roles` | Role names, in order. The first role that has a person wins, for example `["tester", "product-owner"]` |
| `email` | A person of the organization |
| `github_login` | A GitHub login. Imbi finds the person through the GitHub identity that they connected to the organization. A login of nobody, or of a person who left the organization, is skipped |
| `agent_id` | An agent of the organization, as a literal id. Only a person ticket can go to an agent, and the owner of the ticket must be able to make agent tickets |
| `fallback_owner` | `true` (the default) gives the ticket to its owner when nothing else matches. When the service account of an agent is the owner, the ticket is unassigned |
| `fallback_unassigned` | `true` leaves the ticket unassigned when nothing else matches and `fallback_owner` is `false`. Defaults to `false` |
| `note` | Why, for the new assignee |
| `notify` | `false` sends no [handoff message](tickets.md#handoff-messages-in-slack) in Slack, so the workflow can send its own. The `note` still shows in the ticket activity and in the history that an agent reads. Defaults to `true` |

The step makes its changes in this order: the reopen, the fields, the
initiative, the comment, the hand-off, then the status. A reopen with a hand-off gives
the ticket to the new assignee in the reopen when that person or agent
is the target before the step changes anything. A person ticket whose `hand_off.roles`
reads a role that the same step sets in `roles` reopens under its
current assignee instead, and the hand-off is a separate write after
the fields. If that write is refused, the ticket stays reopened under
the previous assignee and the step returns the refusal code in `error`.
An agent ticket is different: kept, it would wait for an agent runner,
so it reopens to the target even when the target comes from a role that
the same step sets. If the role write is then refused, the person has
the ticket but the role is unchanged. When the person has the ticket
already, the hand-off changes nothing.

The step takes the `Nobody` port when `hand_off` matches no one: no role
has a person, no other field names someone, and `fallback_owner` and
`fallback_unassigned` are `false`. The other changes are still made. It takes the `Not found` port
when the organization has no such ticket, and `Stage refused` when
`stage_from` does not allow the current stage, or the process of the
initiative does not allow the new one. Otherwise it takes
`Updated`, also when nothing changed.

Errors:

| Error | Cause |
|---|---|
| `ticket_closed` | The ticket is closed and `reopen` is not `true` |
| `session_open`, `chain_pinned` | An agent works the ticket now |
| `cancel_pending` | A cancel of the ticket is not done yet |
| `agent_ticket` | `hand_off.agent_id` names an agent and an agent has the ticket |
| `initiative_closed` | The initiative that the ticket would join, or the initiative of a ticket that would reopen, is done or cancelled |
| `initiative_not_found` | The organization has no initiative with the key in `initiative` |
| `other_initiative` | The ticket is in a different initiative than `initiative` |
| `follows_parent` | The ticket has a parent, so it can only have the initiative of its parent |
| `triggers_pending` | The ticket cannot reopen yet: the runs of its last change have not all started |
| `gate_open` | The ticket waits for the approver of its stage |
| `stage_refused` | The process did not allow the stage, after the step made a different change |
| `roles_changed` | The roles of the ticket changed while the step ran. Start the run again |
| `ticket_changed` | The labels, the type, or the priority of the ticket changed while the step ran, the stage moved to one that `stage_from` does not allow, (before a reopen with no `hand_off`) the assignee changed, or (for a `fallback_owner` or `agent_id` hand-off, or a reopen that keeps an agent) the owner changed. Start the run again |
| `not_closed` | Someone else reopened the ticket while the step ran |
| `assignee_not_member`, `role_not_member` | A person is not in the organization |
| `agent_not_found`, `agent_disabled`, `owner_forbidden` | The agent of `hand_off.agent_id` cannot get the ticket |
| `invalid_labels`, `invalid_roles`, `invalid_due_date`, `custom_fields_invalid` | A value is not valid |
| `outcome_unknown` | An earlier call of the step did not finish. See [unknown outcome](#calls-with-an-unknown-outcome) |

A failed step is not retried in the same run, for the reason given for
[Assign ticket to role](#assign-ticket-to-role). Each change is its own
write. When the ticket refuses a change after an earlier change of the
step was made, the step fails with the code of the refusal, and the
ticket keeps the earlier changes. A repeat of the call with the same
key returns that failure and changes nothing.

A workflow with this step needs `ticket:manage` to activate, and
`ticket:create` too when `hand_off.agent_id` is set.

**Output:** `task_id`, `stage`, `status` (the status after the step), `custom_fields`, `assignee`, `assignee_kind`, `roles`,
`labels`, `initiative` (the key), `changed` (`true` when the step changed the ticket),
`handed_off` (`null` without `hand_off`, `false` when nobody matched),
`stage_refused` (`true` when `stage_from` did not allow the current stage, or the process did not allow the new one),
`status_refused` (`true` when the ticket refused `status`),
and `error` (`null` unless the step failed after a change).

#### Update ticket status

`status` moves a person ticket through the same write as the
[person status API](tickets.md#person-tickets), so the change starts
`Ticket state changed` runs. Use it to keep the
status in step with the stage: `in_progress` while agents build the
ticket, `needs_review` when its pull requests wait on the person's
review, which puts the ticket in the **Review** stage of their To do
list. A status that the ticket has already changes nothing. The status
is the last change of the step, so a hand-off from an agent to a
person, which makes the ticket `open`, does not undo it. `stage_from`
guards it as it guards every change of the step. A move to
`needs_review` carries no agent outcome, so a `Ticket state changed`
trigger that lists `outcomes` does not start for it.

The ticket refuses the status, and the step still takes `Updated` with
`status_refused: true` and its other changes made, when the ticket is
an agent ticket (also one that `hand_off` just gave to an agent), is
closed, or cannot move to `status` from its current status: a `held` or
`blocked` ticket, or `needs_review` to `open`.

### Create ticket

Makes a ticket for a person or an agent. Use it when a schedule or
webhook run starts work that has a lifecycle: the step makes a root
ticket that its owner is accountable for, an [Agent
task](#agent-task) step works under it with `parent_ticket`, and later
runs move it on with [Update ticket](#update-ticket). The ticket
outlives the run.

| Parameter | What to enter | Default |
|---|---|---|
| `title` | The title, up to 200 characters. Templates are allowed | Required |
| `description` | What the assignee should do. Templates are allowed | Required |
| `type` | `bug`, `task`, or `feature` | `task` |
| `priority` | `low`, `normal`, `high`, or `urgent` | `normal` |
| `labels` | Labels of the ticket. Imbi normalizes them | None |
| `due_date` | `YYYY-MM-DD`, or one plain reference | None |
| `owner` | The email of the person accountable for the ticket, or one plain reference. A member of the organization | With `agent_id`, the owner of the task of an [Agent task](#agent-task) step of the run, which can be the service account of the agent. Else the same person, or the person who activated the workflow |
| `project` | A project of the organization: a literal id or slug, or one plain reference | None |
| `initiative` | The key of the initiative that the ticket joins, such as `CSL`, or one plain reference. The step takes **Failed** when the initiative is done or cancelled | None |
| `roles` | People in named roles, as `{role: email}`. Each person must be in the organization | None |
| `assignee` | The email of the person who gets the ticket, or one plain reference | The owner |
| `agent_id` | An agent of the organization, as a literal id. The step makes an agent ticket for it. Not with `assignee`. The owner must be able to make agent tickets | None |
| `unassigned` | `true` makes a person ticket that nobody has yet; anyone in the organization can take it. Not with `assignee` or `agent_id` | `false` |
| `custom_fields` | The custom fields of the ticket, such as `{"stage": "triage"}`. Templates are allowed. The Ticket blueprints that match the ticket check them, as for a ticket that a person makes. See [Custom fields](tickets.md#custom-fields) | None |
| `requires` | Prerequisites of the ticket, as `[{"ticket": "T-12", "gates": true}]`. `ticket` is a short id or one plain reference, such as `{{ release.task_id }}`. A gating prerequisite (`gates`, the default) that is open makes the ticket start `held`: an agent ticket starts when its last gating prerequisite closes with a `done_*` outcome. With `gates: false` the dependency is a link only. See [Relations and associated projects](tickets.md#relations-and-associated-projects) | None |
| `idempotency_key` | A key such as `nightly-{{ trigger.fired_at }}`. A repeat with the key returns the ticket that a step of the same workflow made with it for the same run origin, also in another run: the same scheduler task, webhook, or person. A run of another origin, such as another deployment or another ticket of a trigger, makes its own ticket | The run and the step, so a retry makes no second ticket |

The ticket keeps the origin of the run, so a ticket of a webhook run is
untrusted text for an agent, as the tickets of its agent steps are, and
a ticket of a [Ticket state changed](#ticket-state-changed) run counts
in the depth of its chain. A ticket made with `custom_fields` starts
[Ticket fields changed](#ticket-fields-changed) runs. It is not the task of a step:

- The run does not cancel or close it when it ends, and the workflow
  sweep does not cancel it.
- An agent that ends an agent ticket of this step hands it back to its
  owner as `needs_review`, as for a ticket that a person makes. When the
  service account of the agent is the owner, the ticket goes to nobody,
  and the bot tells the team in Slack. See
  [Tickets that an agent owns](tickets.md#tickets-that-an-agent-owns).
- The ticket page has a link to the run that made the ticket.
- Its history shows the workflow service account as the actor that made
  it.

Reference the ticket in later steps as `{{ <key>.task_id }}`. A typical
flow:

1. A `schedule` trigger.
2. `create_ticket` with key `make`, owned by the accountable person.
3. An `agent` step with `parent_ticket: {{ make.task_id }}`.
4. On the outcome, an `update_ticket` step moves the root on, or closes
   it when there was nothing to do.

To start work when other work is done, make the agent ticket with a
gating prerequisite: `create_ticket` for the person who does the first
part, then `create_ticket` with `agent_id` and
`requires: [{"ticket": "{{ first.task_id }}"}]`. The agent ticket waits
as `held` and starts when the person closes the first ticket as done.

The step takes `Failed`, with the code in `error` and the reason in
`message`, when Imbi refuses to make the ticket:

| Error | Cause |
|---|---|
| `owner_not_member`, `assignee_not_member`, `role_not_member` | A person is not in the organization |
| `owner_forbidden` | The owner of an agent ticket cannot make agent tickets |
| `agent_not_found`, `agent_disabled` | The agent cannot get the ticket |
| `project_not_found`, `team_not_found` | The project is not in the organization |
| `invalid_due_date`, `invalid_params`, `custom_fields_invalid` | A value is not valid |
| `task_key_conflict` | A ticket that this workflow did not make has the key, such as one that the person of a manual run made |
| `prerequisite_not_found` | A ticket in `requires` is not in the organization |

The step fails, and the run follows its failure policy, when the
activator can no longer make tickets (`forbidden`).

A workflow with this step needs `ticket:create` to activate. Only people
with `ticket:read` see the input and output of the step in run detail.
You cannot delete an agent that a `create_ticket` step names.

**Output:** `task_id`, `status`, `description`, `owner`,
`assignee_kind`, `assignee`, `stage` (the `stage` custom field), and the
ticket attributes `title`, `url`, `project`, `agent`, `cost_usd`,
`type`, `priority`, `due_date`, `labels`, `roles`, `team`, and
`custom_fields`. On `Failed`, the output has only `error` and `message`.

### Report check

Reports a [check](tickets.md#signals-and-checks) on the work of a ticket,
such as the health of a deploy. imbi-api writes the `check.reported` event
with the service account of the workflow as the actor. A failed check holds
the promotions of the ticket, and a check that fails after Imbi promoted the
work sends the ticket back.

| Parameter | What to enter |
|---|---|
| `ticket` | A short id such as `T-12`, or one plain reference such as `{{ trigger.task_id }}` |
| `name` | The name of the check, at most 100 characters |
| `verdict` | `pending` when the check starts, then `pass`, `fail`, or `warn`, or a reference that gives one |
| `timeout_minutes` | Optional, for `pending` only. The minutes to wait for the result, 1 to 1440. The default is 60 |
| `value`, `baseline`, `delta` | Optional. A number or a short text |
| `source` | Optional. A URL of the evidence, or a short text |
| `sha` | Optional. The commit that the check is about |
| `environment` | Optional. The slug of the environment that the check is about |

A workflow with this step needs `ticket:check` to activate. The step fails
when the ticket is not found, or when a rendered value is not
valid for a check (`invalid_check`). A retry writes the event one time.

**Output:** `task_id` and `event_id`, the id of the event.

### Deploy

Deploys a version of a project to an environment, then waits for the
deployment to finish.

| Parameter | What to enter |
|---|---|
| `project_id` | A project id, or one reference such as `{{ trigger.project }}` |
| `environment` | An environment slug |
| `version` | A tag or a commit |

The step takes `Succeeded` when the deployment succeeds. It takes `Failed`
when the deployment fails or is cancelled, or when the step fails after its
retries.

The `imbi-workflows` service account does the deployment. See
[Operator prerequisites](#operator-prerequisites) for what it needs.

**Output:** `deployment_id` and `status`.

### Release

Cuts a new tag at a commit and promotes it to an environment, as
**Promote** does, then waits for the build and the rollout.

| Parameter | What to enter | Default |
|---|---|---|
| `project_id` | A project id, or one reference | Required |
| `from_environment` | The environment slug that runs the commit | Empty |
| `environment` | The environment slug to release to | Empty |
| `commit` | The commit to release | Required |
| `tag` | The tag to cut | Drafted |
| `release_notes` | Markdown | Drafted |

An empty `tag` or `release_notes` is drafted as **Promote** drafts it: from
the commits since the newest tag of the project, or from the history for a
first release. The step never releases a commit whose CI failed, and
`environment` must allow promotion. To deploy a commit that already has a
tag, use a deploy step.

Set both environments, or neither. With neither, the step only cuts the
release, as **Release** does for a project that releases and does not
deploy. The draft then does not read the deployments, and the step takes
`Succeeded` when Imbi cut the release, or when the Release workflow built
it. `deployment_id` is empty, or the build with a Release workflow.

The step takes `Succeeded` when the deployment succeeds. It takes `Failed`
when the step fails after its retries, or with the reason in `error`:

| `error` | Why |
|---|---|
| `build_failed`, `deploy_failed`, `failed`, `deployment_<status>` | The build or the deployment failed. Imbi's reason follows, when it gives one |
| `promote_not_watched` | Imbi started the build but cannot follow it |
| Imbi's warning | The tag was cut, but the deployment did not start |
| `tag_exists: <tag>` | The tag exists. Cutting it again would ship its code |
| `commit_already_tagged: <tag>` | The commit has a tag. Deploy it with a deploy step |
| `commit_has_several_tags: <tags>` | The commit has more than one tag |
| Imbi's reason | For example an open release blocker or a failing CI |

**Output:** `deployment_id`, `deployment_run_id` (the run of the
deployment that the step started, when Imbi knows it; with a Release workflow,
`deployment_id` is the build), `status`, `tag`, `release_notes`, `degraded`
(the draft was made without the model), and `error`.

### Rollback

Deploys an earlier version of a project again.

| Parameter | What to enter | Default |
|---|---|---|
| `project_id` | A project id, or one reference | Required |
| `environment` | An environment slug | Required |
| `target` | `last_healthy`, `previous`, or `version` | `last_healthy` |
| `version` | The tag or commit. Required when `target` is `version` | None |
| `avoid_commit` | For `last_healthy` and `previous`: a commit that the rollback never deploys | None |

- `last_healthy`: the newest successful release that is not the release of
  the newest attempt.
- `previous`: the successful release before the one that serves now.

If Imbi finds no release, the step fails with
`no_release_to_roll_back_to`. A rollback has one output port, so a failed
rollback fails the run.

**Output:** `deployment_id` and `status`.

### Search logs

Gets the log entries of a project from its logs plugin, as the **Logs** tab
of the project does. The step sends the same search to imbi-api as the
`imbi-workflows` account.

| Parameter | What to enter | Default |
|---|---|---|
| `project_id` | A project id, or one reference | Required |
| `source` | The slug of the logs integration | The default logs integration of the project |
| `environments` | Environment slugs. With two or more, Imbi searches each one and merges the entries | None. The plugin searches with no environment |
| `start_time` | An ISO 8601 time | 30 minutes before now, also when you set `end_time` |
| `end_time` | An ISO 8601 time | Now |
| `cursor` | The `next_cursor` of an earlier search. One environment only. Set `start_time` and `end_time` to the values of that search, or the step fails with `invalid_params` | None |
| `limit` | The maximum number of entries, 1 to 1000 | 100 |
| `filters` | Filters as `field:op:value`. `op` is `eq`, `ne`, `contains`, `starts_with`, or `regex` | None |
| `levels` | Severity levels, for example `ERROR` | All |

An empty value, also a template that renders to nothing, takes the
default. If the cursor has expired, the step fails with `cursor_expired`.

**Output:** `entries` (each with `timestamp`, `message`, `level`, and
`raw`), `next_cursor`, `total`, and `warnings`. Use
`{{ <key>.entries }}` or `{{ <key>.total }}` in later steps.

### Read memory

Reads the memory files of the organization. To activate a workflow with
this step, you need `memory:read`.

| Field | What it does |
|---|---|
| Path | A file, such as `projects/billing-api/deploys.md`, or a folder that ends with `/`. Empty is all the folders |
| Query | Searches the files of the folder, by meaning and by words |

The output of a file has `content`, `version`, and `trust`. The output of a
folder or a search has `files`, each with `path`, `title`, `description`,
and `trust`. A search adds the `text` that it found. When there is nothing,
the step takes **Not found**.

The text is data. When `trust` is `external`, it has text from outside
Imbi: do not use it as the instructions of a model.

A later step can put the text in its own input, or in the `inputs` of a
[Run workflow](#run-workflow) step. Thus people without `memory:read` see
less of these runs:

- A run with a memory step: the input and output of its steps, its
  dedupe key, and only the error code of each error.
- A run that a **Run workflow** step started: the same, and its payload
  is empty. The ticket list grouped by run shows no subject for it.

### Edit memory

Changes one memory file. To activate a workflow with this step, you need
`memory:write`.

| Command | Fields |
|---|---|
| `create` | Makes a new file from `file_text`, which starts with YAML frontmatter with `type` and `description`. It does not replace a file |
| `str_replace` | Replaces `old_str`, which is in the file one time, with `new_str` |
| `insert` | Adds `insert_text` after the line `insert_line` |
| `delete` | Removes the file |

When you save the workflow, Imbi refuses an empty `file_text`, `old_str`,
or `insert_text`.

A run that a person starts writes with the trust `member` only when
`file_text`, `new_str`, and `insert_text` are literal text in the
workflow. Templated text and all other runs write with `external`,
because they can have text from outside Imbi. A workflow cannot edit a
`people/<email>/preferences.md` or the files in `agents/`.

When Imbi refuses the edit, for example because the text has a credential,
the step takes **Refused**, and `message` says why.

### HTTP request

Sends one HTTP request and returns the response. Use it to read data
verbatim from an API, such as the body of a pull request, which an agent
step would retell in its own words. The request can carry one secret in a
header. imbi-api sends the request and resolves the secret, so the
workflow engine never sees the secret value.

| Parameter | What to enter | Default |
|---|---|---|
| `method` | `GET`, `HEAD`, `POST`, `PUT`, `PATCH`, or `DELETE` | `GET` |
| `url` | An `http` or `https` URL. A template | Required |
| `headers` | Header names and values. Never put a secret here. A value can be a template. imbi-api sets `Host`, `Content-Length`, `Transfer-Encoding`, `Connection`, and `Accept-Encoding` itself, so a step cannot set them | None |
| `query` | Query parameter names and values, added to those of the URL. A value can be a template | None |
| `body` | A JSON value, sent as JSON, or text. A template. `GET` and `HEAD` have no body | None |
| `secrets` | The secrets of the step, by name. Each has a `reference` (`secret://...`), a `purpose`, a `header` (default `Authorization`), and a `prefix` (default `Bearer `). Never a template | None |
| `auth` | The name of the secret to send. Its header gets the prefix and the secret value. Never a template | None |
| `project_id` | The project that the request is for. A template, or `{{ trigger.project }}` for the project of the run's origin. A secret of a project, such as a GitHub App token, needs it | None |
| `output_fields` | The fields to take from a JSON response, as for an agent step | None |

`secrets` and `auth` are saved as written and never rendered, so each
version shows which secrets it uses. When the step runs, imbi-api reads
them, and whether the step has a project, from the version that the run
pinned, not from the engine.

**Rules of every request:**

- A request with `auth` must use `https` on port 443.
- A URL cannot hold a user name or password.
- No redirect is followed. A `3xx` response is the result.
- The host must resolve to public addresses only. imbi-api refuses a
  private, loopback, or link-local address with `address_not_allowed`.
  An operator can allow them with
  `IMBI_WORKFLOW_HTTP_ALLOW_PRIVATE_ADDRESSES=true` on imbi-api.
- The response body can be at most 64 KiB as sent, or the step fails
  with `response_too_large`. imbi-api asks for an uncompressed response
  and refuses a compressed one with `response_encoded`.
- The secret value is replaced with `[redacted]` in the response headers
  and body: as sent, JSON escaped, and percent-encoded, and in each
  string of a JSON response.
- One request takes at most 60 seconds, and less when the step timeout
  has less left. The time to read the secret counts.

**The secret.** A [Secret Grant](secrets.md#grants-for-workflows) that
names the workflow must allow the secret's reference and purpose, with
the delivery mode `http_header`. The binding must allow `http_header`
and list the URL's host in its **Allowed hosts**. When the grant lists
projects, the step's `project_id` must be one of them. A secret that is a
JSON object needs a field in its reference, such as
`secret://github/app#token`. The broker reads the secret for this one
request and revokes its lease after the response. The request ends
when the secret's TTL does: the least of the request's time limit and
the maximum TTL of the binding and of the grant.

**Ports.** A `2xx` status takes `Succeeded`. Any other status takes
`Failed`, and the step counts as failed. A request that gets no
response, such as a timeout or a refused connection, fails the step with
an error, and the step retries as the table of
[step types](#step-types) says.

**Output:** `status`, `headers` (by lower case name, with the secret
redacted), `json` (the body of a JSON response), `text` (any other
body), and `result`. With `output_fields`, a `2xx` JSON response must be
an object with those fields, or the step fails with
`http_result_invalid`. `result` holds those fields only: the response's
other properties are left out. Use `{{ <key>.json.<property> }}` or
`{{ <key>.result.<field> }}` in later steps.

| Error | Cause |
|---|---|
| `invalid_url` | The rendered URL is not an `http` or `https` URL with a host, or it has a user name or password |
| `https_required` | The request has `auth` and the URL uses `http` or a port other than 443 |
| `header_not_allowed` | A header that imbi-api sets, or a second header of the secret |
| `invalid_request` | A header value that is not ASCII, or another request that cannot be sent |
| `address_not_allowed` | The host resolves to an address that is not public |
| `project_not_found` | The project is not in the organization |
| `trigger_project_missing` | `project_id` is `{{ trigger.project }}`, and the run's origin has no project |
| `http_timeout`, `http_transport_error` | No whole response. The step retries as the table of [step types](#step-types) says |
| `response_too_large` | The response body is more than 64 KiB |
| `response_encoded` | The server sent a compressed response |
| `http_result_invalid` | The JSON response does not match `output_fields` |
| `secret_access_denied`, `delivery_mode_not_allowed`, `secret_field_not_allowed` | The broker refused the secret. The run's audit events say why |
| `secret_provider_unavailable` | The secret provider did not answer. The step retries |

**Example: copy a pull request body.** The step `fetch_pr` reads a pull
request from GitHub Enterprise with a token, and a later step uses its
body as written:

```json
{
  "method": "GET",
  "url": "https://ghe.example.com/api/v3/repos/{{ trigger.payload.owner }}/{{ trigger.payload.repo }}/pulls/{{ trigger.payload.number }}",
  "headers": {"Accept": "application/vnd.github+json"},
  "secrets": {
    "github": {
      "reference": "secret://github/reader",
      "purpose": "github_read",
      "prefix": "token "
    }
  },
  "auth": "github"
}
```

A later step uses `{{ fetch_pr.json.body }}`. The binding
`secret://github/reader` allows `http_header` and lists
`ghe.example.com`, and a grant names the workflow with the purpose
`github_read` and the mode `http_header`.

### Agent task

Gives an agent a task and waits for its outcome. See
[Tickets](tickets.md).

| Parameter | What to enter | Default |
|---|---|---|
| `agent_id` | An agent of the organization. It must be a literal id | Required |
| `instruction` | What the agent must do. Templates are allowed | Required |
| `task_title` | The title of the agent task, up to 200 characters. Templates are allowed, for example `{{ trigger.ticket_key }}: implement` | `<workflow name>: <step title>` |
| `project_id` | The project of the task: a literal id, or one plain reference such as `{{ trigger.project }}` or `{{ review.result.project }}`. A reference can render to a project id or slug | None |
| `parent_ticket` | The ticket that the task works for: a literal short id such as `T-12`, or one plain reference such as `{{ trigger.task_id }}`. The task is made under it. An empty value, or a reference that renders to nothing, means no parent. See [Parent ticket](#parent-ticket) | None |
| `budget` | A limit in USD. It cannot be more than the task budget of the agent | The task budget of the agent |
| `custom_fields` | The custom fields of the ticket, as field names and values. Templates are allowed. See [Custom fields](tickets.md#custom-fields) | None |

The step takes `Succeeded` when the outcome is `done_acted`,
`done_nothing_to_act_on`, or `no_reason_to_run`. Every other outcome takes
`Failed`. The engine checks the task every 30 seconds.

The person who started a manual run owns the task. For a webhook run, the
Imbi user who caused the delivery owns the task, for example the author of a
GitHub pull request. The gateway finds that user with the webhook's user
subject selector and an identity connection. For a Slack reaction run, the
Imbi user who reacted owns the task. When there is no such person, or
that person cannot make agent tasks, the service account of the agent owns the
task. The service account also owns the task of a scheduled run. When the
service account is not active or has no `ticket:create`, the person who
activated the workflow owns the task.

When the service account owns a ticket, no person has it. See
[Tickets that an agent owns](tickets.md#tickets-that-an-agent-owns).

When a ticket trigger started the run, the owner of that ticket owns the
task, so the agent's requests, and its hand-offs back to its owner, go to the
person whose ticket the run works. That holds when a workflow, an agent, or
Imbi changed the ticket (a state, a custom field, or its labels), or when the
ticket owner's own comment started the run. A comment by another person, or a
change that a person made, does not make the ticket's owner own the task: the
run does not know which person made a change. When the ticket's owner cannot
make agent tasks, the rules above apply.

The activator stays the authority for every run. If the activator cannot make
agent tasks when the step runs, the step fails with `owner_forbidden`, whoever
started the run.

When `project_id` is a reference, the step fails with `project_not_rendered`
if it renders to nothing, and with `422` if no project of the organization
has that id or slug.

When a `Ticket` blueprint that matches the ticket has a required field with
no default, and `custom_fields` does not give it, the step fails with
`custom_fields_invalid`. The step does not retry. The imbi-workflows log
names the fields.

When you cancel the run, or the run passes its max run time, Imbi cancels
the task and every open child ticket under it that an agent holds, also
the children of a child that already closed. A child ticket that a person
holds stays open. A ticket that is being cancelled makes no new child
tickets. A step timeout does not cancel the task.

#### Parent ticket

With `parent_ticket`, the task is made under that ticket, as its parent.
It shows on the **Links** tab of both tickets. The history of the task
starts with "Ticket created under T-12", and the parent gets a
`child.created` event. A parent whose log is archived gets no event, but
the task is still made under it. The task is still a task of the run: it keeps the
origin of the run, the run gets its outcome, and the run, not the parent,
controls it.

- The parent must be a ticket of the organization of the run. Otherwise
  the step fails with `parent_ticket_not_found`. A ticket of another
  organization is never found.
- The parent cannot be in an initiative that is done or cancelled.
  Otherwise the step fails with `initiative_closed`. This includes a
  workflow that starts when the cancel of an initiative closes a ticket.
- The activator must be able to read tickets (`ticket:read`). Activation
  asks for it, and the step checks it again when it makes the task, not
  on each later check of the task.
  Otherwise the step fails with `forbidden` (`parent_ticket_forbidden`).
- When `parent_ticket` is a reference that renders to nothing, the task
  is made with no parent, as when `parent_ticket` is not set. A workflow
  with a manual trigger and a
  [Ticket fields changed](#ticket-fields-changed) trigger can use
  `{{ trigger.task_id }}`, for example, and work under the ticket only
  when one started the run.
- When `parent_ticket` is a reference, the step fails with
  `parent_ticket_not_rendered` if it renders to another reference, and
  with `invalid_params` if it renders to any other value that is not a
  short id.
- A closed parent, or a parent that has a cancel, still takes the task.
  The parent is only a relation: the run needs the task to go on, and a
  ticket that a person closes can still start a workflow that works for
  it, for example a [Ticket state changed](#ticket-state-changed) trigger
  on `closed`.
- A cancel of the parent does not cancel the task. When the parent is the
  task of another run's agent step, cancelling that run cancels its own
  child tickets but skips this task and the tickets under it. Cancel this
  run to cancel them.
- A retry of the step makes its new task under the same parent.
- The parent does not join the task to a runner chain. The task starts
  its own chain, as every task of an agent step does.

You cannot retry the task of an agent step from its ticket. A copy of the
task would not belong to the run, so the run would not see its outcome and
its later steps would not run. The retry returns `409` with
`workflow_step_task`, and the ticket page explains this in place of the
retry form. To do the work again, use **Retry step** on the page of the
failed run (see [Runs](#runs)).

You cannot delete an agent that a workflow uses. The delete returns `409`
with "used in N workflow(s)".

**Output:** `task_id`, `outcome`, `reason`, `summary` (the last text message
of the agent, or the outcome reason when it wrote none; never its
thinking), `result` (the structured output), and the attributes of
the task: `title`, `url`, `project`, `agent`, `cost_usd`, `type`,
`priority`, `due_date`, `labels`, `roles`, `team`, and `custom_fields`. These
attributes are the same as in the output of a
[Ticket state changed](#ticket-state-changed) trigger. Run detail shows `reason`,
`summary`, and `result` only to people with `ticket:read`.

### Run workflow

Starts a run of another workflow through that workflow's manual trigger.
Use it to hand work to a workflow that people can also start by hand. For
example, a triage workflow can start a remediation workflow with the
findings of an agent step.

| Parameter | What to enter | Default |
|---|---|---|
| `workflow` | The slug of the workflow to start. It is never a template | Required |
| `trigger` | The node id of the manual trigger to start, when the workflow has more than one. It is never a template | The only manual trigger |
| `inputs` | A value for each input of the manual trigger. Templates are allowed | None |
| `wait` | Whether the step waits for the child run to close | `true` |

Only an active workflow with a manual trigger can be the target. A
workflow cannot start itself. The inspector lists the active workflows
that have a manual trigger, other than the workflow that you edit. When
you pick one, the inspector shows one row for each input of its manual
trigger, read from its active version. Each row shows the name and the
type of the input, and takes a value with references.

When the target has more than one manual trigger, pick one in
**Trigger**. It lists the manual triggers of the target's active version
by title. **None** starts the only manual trigger. A saved trigger that
the target no longer has stays in the list, so that you can see and
replace it. When you pick another workflow, the inspector clears
**Trigger**. When you pick another workflow or another trigger, the
inspector drops the values of the inputs that the new trigger does not
declare.

A value that is one reference, such as `{{ triage.result.total }}`, keeps
its type. Any other value is text. For a `number` input, Imbi converts
text that is a number. For a `boolean` input, Imbi converts `true` or
`false`, in any case. Any other value of the wrong type fails the step
with `invalid_inputs`. A value that is one reference to a skipped step
has no value, so it also fails the step with `invalid_inputs`. In a
value with other text, a reference to a skipped step is empty text.

With `wait`, the step waits for the child run to close. It takes
`Succeeded` when the child run closes `succeeded`, or is `skipped` as a
duplicate. It takes `Failed` when the child run closes `failed`,
`cancelled`, or `timed_out`. The step
timeout covers the whole wait, also the time that the child run waits for
a concurrency slot of its workflow. For a long child workflow, set a
longer `timeout_seconds` on the node through the API. The max run time of
the parent still applies. While it waits, the parent run keeps its own
concurrency slot.

Without `wait`, the step takes `Succeeded` as soon as the child run
exists, and the parent run goes on.

**Dedupe.** The child run dedupes as a webhook run does. When the target
has a dedupe key and an earlier run of the target made the same key
within the window, Imbi records the child run as `skipped`, with a link
to the earlier run (see [Dedupe](#dedupe)). The earlier run did the work,
or is still doing it, so the step takes `Succeeded`, with or without
`wait`. A step in the body of a [For each](#for-each) step can start one run of a
workflow for each item, and its dedupe key skips the items that an
earlier run already worked on.

When the step cannot create the child run, it fails. It takes `Failed`
when that port has a connection. The step does not retry these errors:

| Error | Cause |
|---|---|
| `workflow_not_found` | No workflow has the slug |
| `workflow_not_active` | The target is a draft or is paused |
| `no_manual_trigger` | The active version of the target has no manual trigger, or `trigger` names none |
| `invalid_inputs` | An input is missing, is not declared, or has the wrong type |
| `principal_unavailable` | The `who` of the target's manual trigger is not `anyone`, and the activator of this workflow, or the person of this run's origin, is not an Imbi user, or is not active |
| `forbidden` | The activator of this workflow, or the person of this run's origin, does not pass the `who` of the target's manual trigger |
| `lineage_limit_reached` | The depth or the lineage limit is reached |

An automatic retry of the step never starts a second child run. It gets
the child run that the first attempt created. **Retry step** on a failed
run (see [Runs](#runs)) is different: when the failure cancelled this
step, the step runs again with a new key and starts a new child run.

**Authorization.** The child run is authorized as the person who activated
this workflow, and as the person of this run's origin when it has one. To
activate a workflow with this step, you need `workflow:run`, and you must
pass the `who` of each target's manual trigger. An admin passes both. When
the step runs, Imbi checks the `who` of the target against the activator
again. When a person started this run, or a webhook delivery of this run
names an Imbi user, Imbi also checks the `who` of the target against that
person. A child run keeps that person, so the check applies at each depth.
Only an active member of the owner team passes `owner_team`. If a check
fails, the step fails with `forbidden`, and this workflow does not pause.
When the activator or that person is not an Imbi user, or is not active,
the step fails with `principal_unavailable` before the check. When the
`who` of the target is `anyone`, Imbi does not do these checks, so
`principal_unavailable` does not apply. So a
person who can start this workflow cannot cause runs of a workflow that
they could not start themselves. When a person started this
run, that person also owns the agent tasks of the child run.

**Activation.** Activation refuses (`422`) a step whose target does not
exist, is not active, or has no manual trigger. It also refuses a step
whose target has more than one manual trigger when `trigger` is empty, a
step whose target is this workflow, and a step whose `inputs` names differ
from the inputs of the target. The target can change after activation, so
Imbi checks it again each time the step runs. A change to the inputs of a
manual trigger can break every workflow that starts it.

**Depth and lineage.** The origin of the child run is `workflow`. Its run
page shows **Started by workflow** and the slug of this workflow, and
links to this run. On the page of this run, the step links to the child
run. Runs that start each other form a lineage, which also counts the
runs that ticket triggers start and the swarm runs of `run_swarm` steps.
The runs of a person's comment or own ticket change do not count. The
step fails with `lineage_limit_reached` when the child run would be
more than 5 runs deep, or when the lineage already started 25 runs in
the last hour. Runs of one lineage that start at the same time are
counted one at a time, so a lineage never starts more than 25 counted
runs in an hour.

**Cancellation.** When the step waits on a child run and ends before the
child run closes, Imbi cancels the child run. This happens when this run
is cancelled or passes its max run time, and when the step fails or times
out. Imbi never cancels a child run that the step started without `wait`.

**Output:** `workflow`, `run_id`, and `status`. With `wait`, `status` is
the status that the child run closed with. Without `wait`, it is
`skipped` for a duplicate. Otherwise it is `queued`, even when a retry
finds that the child run has moved on. The
step does not return the outputs of the steps of the child run.

### Run swarm

Starts a run of a swarm (ADR 0029) and waits for the run to end. Use it
to start a swarm from a schedule, a webhook, or a ticket change.

| Parameter | What to enter | Default |
|---|---|---|
| `swarm` | The slug of a swarm of this organization that has an active version | Required |
| `target` | `project_ids`, `project_type`, `all_projects`, or `repository_url` | `project_ids` |
| `project_ids` | The projects, for the `project_ids` target. An item can be `{{ trigger.project }}` | None |
| `project_type` | The slug of a project type, for the `project_type` target | None |
| `repository_url` | The URL of one repository, for the `repository_url` target | None |
| `dry_run` | Report what would change. Nothing is pushed | `false` |
| `concurrency` | Project runs at one time, 1 to 100 | `1` |
| `exit_on_error` | Cancel the project runs that are not started when one fails | `false` |
| `cost_limit` | USD. Reaching it pauses the swarm run | The organization limit |
| `include_archived` | Include archived projects | `false` |

The inspector shows only the field of the target that you choose. The
filter of the swarm applies to a project type and to all projects. In a
workflow whose triggers are all webhooks, an item of `project_ids` can be
**Detected from webhook** (`{{ trigger.project }}`): the project that the
webhook delivery matched. Imbi reads it from the origin of the run, not
from the payload.

The run always uses the active version of the swarm. The step takes
`Succeeded` when the swarm run is `finished` and no project run is
`failed`, `conflict`, or `interrupted`. It takes `Failed` when a project
run has one of these results, or when the swarm run is `cancelled` or
`failed`. A paused swarm run is not ended: the step waits until a person
resumes or cancels it. The step asks imbi-api for the state of the swarm
run each `IMBI_WORKFLOWS_AGENT_POLL_SECONDS` (default 30 seconds).

When the step cannot start the swarm run, it fails. It takes `Failed`
when that port has a connection. The step does not retry these errors:

| Error | Cause |
|---|---|
| `swarm_not_found` | The organization has no swarm with the slug |
| `swarm_not_active` | The swarm has no active version |
| `invalid_inputs` | The field of the target is empty, or a value is not valid |
| `trigger_project_missing` | `{{ trigger.project }}` is in `project_ids`, and the run has no project |
| `principal_unavailable` | The activator of this workflow, or the person of this run's origin, is not an Imbi user, or is not active |
| `forbidden` | The activator of this workflow, or the person of this run's origin, does not hold `swarm:run` and `project:read` |
| `lineage_limit_reached` | The depth or the lineage limit is reached |

The start of a swarm run can also fail with the errors of
`POST /organizations/{org_slug}/swarms/{slug}/runs`, such as
`cost_limit_too_high` or `too_many_projects`.

An automatic retry of the step never starts a second swarm run. You cannot
retry a failed swarm step directly. When **Retry step** retries a failed
agent step, a swarm step that the failure cancelled starts a new swarm run
when the run goes on.

**Authorization.** The swarm run is started as the person who activated
this workflow. The planner of the swarm run acts for that person, and the
project runs act for the person who activated the swarm version, as for a
run that a person starts. To activate a workflow with this step, you need
`swarm:run` and `project:read`. When the step runs, Imbi checks these
permissions of the activator again. When a person started this run, or a
webhook delivery of this run names an Imbi user, Imbi also checks the
permissions of that person. Activation refuses (`422`) a step
whose swarm does not exist or has no active version.

**Depth and lineage.** The swarm run counts as one run of the lineage
depth of this run, and as one of the 25 runs per hour of the lineage. The tickets of the swarm run carry the depth and the
lineage, so a ticket trigger that a project run starts counts on from
there. The limits are those of [Run workflow](#run-workflow).

**Cancellation.** When the step ends before the swarm run ends, Imbi
cancels the swarm run. This happens when this run is cancelled or passes
its max run time. When the engine cannot send the cancel, the workflow
run sweep of imbi-api cancels the swarm run later.

**Output:** `swarm`, `run_id`, `state`, and the number of projects with
each result: `succeeded`, `failed`, `skipped`, `conflict`,
`interrupted`, and `cancelled`. On the page of this run, the step links
to the swarm run and shows the counts.

## References

A parameter can use the output of an earlier step with `{{ }}`. The syntax
is the sandboxed Jinja of [Prompts](prompts.md).

| Reference | Value |
|---|---|
| `{{ trigger.<name> }}` | A manual input, `fired_at` of a schedule, `payload` of a webhook, or a field of a ticket state changed trigger |
| `{{ <key>.<field> }}` | An output field of a step before this one, by its key |
| `{{ item }}`, `{{ index }}` | In the body of a For each step, the item and its position from 0. See [For each](#for-each) |

Examples:

- `Deploy {{ trigger.service }} to production`
- `{{ decide.reasoning }}`
- `{{ trigger.payload.release.tag_name }}`

Rules:

- A reference can name only a step that comes before this step on a path
  from a trigger. Otherwise validation shows `unknown_reference`.
- The field after the key must be an output of that step type. Agent,
  script, and LLM call steps put their output fields under `result`.
  Ticket steps do not: a get ticket step has `{{ ticket.labels }}`, not
  `{{ ticket.result.labels }}`. Otherwise validation shows
  `unknown_output_field` with the outputs that the step has.
- When the whole value is one reference, the step gets the typed value.
  Otherwise the step gets text.
- A reference to a skipped step is empty.
- If a template fails when the step starts, the step fails with
  `invalid_params`.

Some ids have more rules, so that run input cannot select a resource in a
different organization:

| Parameter | Allowed |
|---|---|
| `webhook_id`, `agent_id` of an agent step, and `hand_off.agent_id` of an update ticket step | A literal id only |
| `project_id` of agent, deploy, release, and rollback steps, email recipient ids | A literal id, or one plain reference such as `{{ trigger.project }}` |
| `ticket` of a Slack step, `parent_ticket` of an agent step | A literal short id, or one plain reference. Imbi reads the task in the organization of the run only |

A literal id must exist in the organization. Otherwise validation shows
`resource_not_in_organization`.

The Slack `channel` takes a literal channel ID or one plain reference, but
a channel is not a resource of an organization, so Imbi does not check it.
The Slack `user` takes a literal email address or one plain reference.
Imbi does not check that the person is in the organization; the bot finds
them in its own Slack workspace only.
The bot can post only to the channels that it was invited to. Invite it
only to the channels that workflows may post to. The Slack `thread_ts`
takes a literal message timestamp or one plain reference, and Imbi does
not check it either: Slack reads it in the channel of the step only.

The `duration` of a Wait step also takes one plain reference. See
[Wait](#wait).

## Joins

A step with more than one input has a join. Set it in **Run when**:

- **Any input arrives** (`any`): the step runs one time, at the first
  input. It ignores the other inputs.
- **All inputs arrive** (`all`): the step runs when every input arrived or
  will not arrive, and at least one arrived.

A branching step (model decision, condition, script with branches, deploy,
release, agent task) takes one port. The steps on its other ports are `skipped`. A
step whose inputs are all from skipped paths is `skipped` too.

Validation warns when an **Any input arrives** step can get two inputs in
one run.

## Concurrency

| Mode | What it does |
|---|---|
| **Unlimited** | Runs start at once |
| **One run at a time** | One run of the workflow at a time. Other runs wait in `queued` |
| **One run per key** | One run at a time for each key value. Runs with other keys start at once |

Runs that wait start in the order that Imbi made them.

For **One run per key**, the **Concurrency key** is a
[key template](#key-templates).

More rules for **One run per key**:

- Each **Manual run** trigger must declare an input for each reference
  in the key.
- You cannot use it with a **Schedule** trigger.
- When a run has no value for the key, Imbi refuses it with
  `422 concurrency_key_missing` and makes no run.

### Key templates

The **Concurrency key** and the **Dedupe key** are key templates: one or
more references to trigger values, with optional literal text between
them.

- `{{ trigger.service }}`
- `{{ trigger.payload.repository.name }}`
- `{{ trigger.payload.repository.full_name }}:{{ trigger.payload.workflow_run.head_sha }}`

A reference is `{{ trigger.<field> }}`, with `.` for nested fields. A
webhook trigger's body is under `trigger.payload`. Filters such as
`| upper`, `{% %}` tags, and references to other steps are not allowed.
Each reference must name a value, not a list or an object. The key is the
template with each reference replaced by its value, for example
`octo/imbi:4f2a9c1`.

A number in a reference names an item of a list:
`{{ trigger.payload.workflow_run.pull_requests.0.number }}`.

A reference can name alternatives joined by `or`, and takes the value of
the first one that has a value. Use it when different events hold the
same value at different paths. For example, a GitHub review carries a
pull request's number in `pull_request.number`, a comment on it in
`issue.number`, and a failed Actions run in
`workflow_run.pull_requests`:

```text
{{ trigger.payload.repository.full_name }}#{{ trigger.payload.pull_request.number or trigger.payload.issue.number or trigger.payload.workflow_run.pull_requests.0.number }}
```

Each of those events on pull request 257 makes the key
`octo/imbi#257`. GitHub sends an empty `workflow_run.pull_requests` for a
run on a pull request from a fork, so that run has no key. A missing, empty, or blank value, a list, or an object
counts as no value. When no alternative of a reference has a value, the
run has no key.

## Dedupe

Dedupe skips a run that repeats work an earlier run already did. Use it
when a trigger fires more than once for the same thing and the payload
cannot tell the repeats apart. For example, a scheduled job redeploys an
unchanged commit, and each redeploy sends the same webhook.

Set **Dedupe key** to a [key template](#key-templates) that names the
thing a run works on. Set **Dedupe window (days)** to how long a key
skips a repeat. Leave the window empty to skip repeats forever.

When a **Webhook** or **Ticket state changed** trigger starts a run, or a
[Run workflow](#run-workflow) step starts one, Imbi fills the key from the
payload. If a run of the same workflow with the
same key was made within the window, Imbi does not start the new run. It
records it as `skipped`, with a link to the earlier run.

Example: review each commit once in 14 days, for a webhook that receives
GitHub `workflow_run` events:

| Setting | Value |
|---|---|
| **Dedupe key** | `{{ trigger.payload.repository.full_name }}:{{ trigger.payload.workflow_run.head_sha }}` |
| **Dedupe window (days)** | `14` |

The API stores this as:

```json
{
  "dedupe_key": "{{ trigger.payload.repository.full_name }}:{{ trigger.payload.workflow_run.head_sha }}",
  "dedupe_window_seconds": 1209600
}
```

Which runs count:

| Earlier run | Counts |
|---|---|
| `queued`, `running`, `succeeded` | Yes |
| `cancelled` after it started | Yes. Someone stopped it on purpose, so a repeat does not start it again |
| `failed`, `timed_out` | No. The next matching delivery retries the work |
| `cancelled` before it started | No |
| `skipped` | No. The window counts from the last run that did work |

More rules:

- A run that a person starts with **Run** is never skipped. Its key still
  counts, so a webhook run with the same key after it is skipped.
- A run whose payload has no value for a reference in the key is never
  skipped and stores no key.
- When one webhook delivery starts a run for each project it matches,
  each project dedupes on its own: only an earlier run of the same
  project, or a run with no project such as a person's run, counts. A
  run with no project matches any earlier run of the workflow with the
  key.
- Two deliveries with the same key at the same time start one run.
- Dedupe works with any **Concurrency** mode.
- You cannot use a dedupe key with a **Schedule** trigger.
- A **Manual run** trigger does not have to declare the inputs that the
  key uses. A manual run that a person starts is never skipped, and one
  without a value for the key stores no key.
- A window without a key is an error.

## Validation

Imbi validates the graph while you edit, when you save, and when you
activate. A save always stores the version with its issues, except when the
graph is too large.

| Check | Issue code |
|---|---|
| At most 100 steps, 200 connections, and 256 KiB of graph JSON. A save is refused | `too_many_nodes`, `too_many_edges`, `graph_too_large` |
| At least one trigger | `no_trigger` |
| Each step type exists | `unknown_type` |
| Parameters are valid. A missing required parameter is a warning | `invalid_param`, `missing_param` (warning) |
| Keys and ids are unique | `duplicate_key`, `duplicate_node_id`, `duplicate_edge` |
| No connection into a trigger, and each port exists | `edge_into_trigger`, `port_out_of_range`, `unknown_node` |
| No cycles | `cycle` |
| Each step can be reached from a trigger | `unreachable` |
| Templates are valid, and references name earlier steps and fields that their output has | `invalid_template`, `unknown_reference`, `unknown_output_field` |
| Ids are literal where required, and exist in the organization | `invalid_reference`, `resource_not_in_organization` |
| The model of a **Model decision** step is an enabled decision model of the organization | `model_not_found`, `model_disabled`, `model_not_decision` |
| Concurrency key rules | `missing_concurrency_key` (warning), `invalid_concurrency_key`, `concurrency_key_with_schedule`, `concurrency_key_input_missing` |
| Dedupe key rules | `invalid_dedupe_key`, `dedupe_key_with_schedule`, `dedupe_window_without_key` |
| An **Any input arrives** step can get two inputs | `any_join_overlap` (warning) |
| A condition row references an output whose type does not suit its operator | `condition_type_mismatch` (warning) |
| For each rules. See [For each](#for-each) | `nested_for_each`, `for_each_body_entry`, `reserved_key`, `item_id_conflict` |

## Delete a workflow

Open the workflow and click the trash button in the header, then confirm.
You need `workflow:delete`, or `workflow:write` and membership of the
owner team. A workflow with a queued or running run cannot be deleted
(`409`). The CMS prompts of its LLM Call steps are archived. Imbi removes
the workflow from each Secret Grant and deletes each grant that names no
agent or workflow after that.

## Activate a workflow

1. Save the workflow. The switch is off while there are unsaved changes.
2. Set the switch in the header to **Active**.

Activation makes the latest version the active version. Runs that already
started keep the version that they started with.

When you save an active workflow, the new version does not become active.
The header then shows both versions, for example `Active: v3 · Saved: v5`,
and an **Activate v5** button. Click the button to make the latest version
the active version. The workflow stays active, so schedule and webhook
triggers continue to start runs. The button is off while there are unsaved
changes. Activation can fail for the same causes as the switch.

Activation fails in these cases:

| Response | Cause | Fix |
|---|---|---|
| `422 validation_failed` | The version has issues. Warnings count, except `condition_type_mismatch` | Fix every issue, save, and activate again |
| `403 missing_permissions` | You do not hold a permission that a step needs. The message lists them | Ask an admin to activate it, or to give you the permissions |
| `403 secret_grant_forbidden` | An HTTP request step declares a secret that you cannot grant | Ask a person who can grant it to activate the workflow |

Imbi checks the permissions of your role in the workflow's organization
only. The permissions that steps need:

| Step | Permission |
|---|---|
| Schedule | `scheduled_task:create` |
| Webhook | `webhook:update` |
| Deploy, Release, Rollback | `project:deployment:write` |
| Search logs | `project:logs:read` |
| Ticket state changed | `ticket:read` |
| Ticket labels changed | `ticket:read` |
| Deployment recorded | `project:deployment:read` |
| Agent task | `ticket:create` |
| Run workflow | `workflow:run` |
| Run swarm | `swarm:run`, `project:read` |
| LLM Call | `prompt:run` |
| Slack message with a `ticket` | `ticket:read` |
| Assign ticket to role | `ticket:manage` |
| Get ticket | `ticket:read` |
| Update ticket | `ticket:manage`, and `ticket:create` with a `hand_off.agent_id` |
| HTTP request with `secrets` | `secret_grant:write`, and either `secret_binding:write` or membership of the owner team with each binding **Grantable** |

An HTTP request step with `secrets` follows the activator, as every
permission in this table does: the person who activates the workflow
must be able to grant each binding that its steps declare, as for
[grants by owners](secrets.md#grants-by-owners). An admin can always.
The activation does not make a grant; a grant that names the workflow
must still exist when the step runs.

Imbi records who activated the workflow. A workflow cannot do more than
that person can do. When a run starts, the engine checks the person again.
If the person is no longer an active member of the organization, or no
longer holds the permissions, the run fails with
`activator_lacks_permission` and the workflow pauses. A person with the
permissions must activate it again. A run of the earlier activation that
is still queued checks its own activator when it starts. If that person
still does not hold the permissions, the run fails too. This failure does
not pause an activation with a different version or activator.

To pause a workflow, set the switch to **Inactive**. Its triggers start no
runs. Runs that already started continue.

## Triggers

Activation, pause, and delete write a trigger binding for each schedule
and webhook trigger. imbi-workflows syncs each binding when imbi-api tells
it, and every 5 minutes (`IMBI_WORKFLOWS_RECONCILE_INTERVAL`). After a
failed sync it tries again after 5, 15, 30, and 60 seconds, then every 5
minutes until the binding syncs.

- **Schedule:** imbi-workflows makes the imbi-scheduler task
  `workflow-<binding id>`. The task runs as the `imbi-scheduler` service
  account. A pause disables the task. Do not edit this task: imbi-workflows
  changes it back.
- **Webhook:** imbi-workflows adds a `gateway-actions#start_workflow` rule
  to the Webhook. The rule stays when you pause the workflow. The gateway
  then gets `409` and records the delivery as no effect.

Only the `imbi-workflows` service account can add, change, or remove a
`start_workflow` rule. Other changes get `403 workflow_rule_forbidden`. You
can still edit the other rules of the Webhook.

The workflow from `GET /organizations/{org}/workflows/{slug}` has a
`bindings` list. Each binding has a `sync_state`:

| `sync_state` | Meaning |
|---|---|
| `pending` | imbi-workflows did not sync it yet |
| `synced` | The task or the rule exists. The trigger starts runs |
| `failed` | The sync failed. `error` has the cause. imbi-workflows tries again within seconds, then every 5 minutes |

A trigger whose binding is not `synced` starts no runs. A bad cron
expression gives a `failed` binding with the error from imbi-scheduler.

A schedule firing or a webhook delivery starts at most one run, also when
it is sent again.

## Runs

### Test run

Click **Test run** to walk the saved latest version. Each step returns its
sample output. Nothing is sent, deployed, or written.

- Save first. The button is off while there are unsaved changes.
- A branching step takes its first port.
- A For each step runs its body for one sample item, then takes **Done**.
- Errors stop the test run with `422 validation_failed`. Warnings do not.

The **Test log** below the steps shows each step and its port. Click a step
to see its output in the inspector.

### Run

Click **Run** to start a run of the active version. This is not always
the version in the editor: the tooltip of **Run** names the version that it
starts. To run a newer saved version, activate it first (see
[Activate a workflow](#activate-a-workflow)). The workflow must be
active and have a **Manual run** trigger. If the trigger declares inputs,
enter them, then click **Run workflow**.

You can also start a run from the workflow list. On the row of an active
workflow, click **Manual run** in the **Trigger** column. The editor then
opens with the new run.

Schedule and webhook triggers start runs without a person.

### Run history

The **Runs** tab of the editor lists the runs of the workflow, newest
first. Click a run to see each step: status, duration, branch, error,
input, and output. Open runs refresh every 2 seconds.

The workflow list shows **Runs 30d** and **Last run** for each workflow.
Neither counts `skipped` runs, so a skipped repeat does not hide the
outcome of the run before it.

Click the star next to a name to star it. Click it again to remove the
star. Only you see your stars. Starred workflows are at the top of the list in
each sort order. To show only them, open the filter on the **Name**
column and select **Starred**.

| Run status | Meaning |
|---|---|
| `queued` | Waiting for the engine, or for another run with the same concurrency key |
| `running` | The engine works on it |
| `succeeded` | No step is left to run |
| `failed` | A step failed and no connection handles the failure |
| `cancelled` | A person cancelled it |
| `timed_out` | It ran longer than the max run time |
| `skipped` | It never ran: its dedupe key matches an earlier run. The run list shows **Duplicate of run** and the run links to the earlier run |

The engine keeps the run log in Postgres until ClickHouse has every event of
a closed run. Then run detail reads from ClickHouse. If ClickHouse is not
available, run detail of an old run returns `503`, and **Runs 30d** and
**Last run** are empty.

### Cancel a run

Open the run and click **Cancel run**. The engine stops the run before its
next step. Steps that did not finish become `cancelled`. Imbi cancels the
task of an agent step and the open child tickets under it that an agent
holds; a child ticket that a person holds stays open. Imbi cancels a run
that a Run workflow step waits on, and the swarm run of a Run swarm
step. Imbi does not stop a deployment that
already started.

To cancel, you need `workflow:run` and the same `who` as the trigger that
started the run. A schedule or webhook run allows the owner team.

### Runs of every workflow

The **Runs** tab of the Workflows page lists the runs of every workflow,
newest first. Filter by status, workflow, trigger, and time window (24
hours, 7 days, or 30 days). The status filter shows a count for each
status:

- **Failed**: a run that failed or timed out.
- **Stuck**: an open run that no engine works on. A stuck run shows at
  any age.
- **Running**: a queued or running run that is not stuck.

**Failure causes** groups the failed runs by reason. Click a reason to show
only its runs. The reason comes from the failed step, not from the error of
the run: the reason of the agent task of an agent step, else the error of
the step, else the error of the run. Only people with `ticket:read`
see the reason and summary of an agent task.

The **Definitions** tab shows **Failed 7d** for each workflow: the failed
runs of the last 7 days and the most frequent reason.

Click a run to open its page. **Why it failed** shows the failed step, the
reason, the outcome, and the summary of the agent. The steps list also
shows the steps that the run did not reach. **Retry run** starts a new run
with the same inputs. Only a manual run can be retried.

**Retry step** runs the failed agent step of a failed run again, and the
run goes on from that step. You need `workflow:recover`. The step makes a
new ticket. Its description adds the outcome and the last agent message
of the failed ticket, and your note. A note is an instruction to the
agent, so when you add one, you own the new ticket and need
`ticket:create`. Without a note, the step owner owns it, as before. The
steps that the failure cancelled
run again, and the max run time counts again from the retry. The button
shows until Imbi archives the run, which is at least 7 days after the run
failed. After that, only **Retry run** remains, which is for a manual run of the
active version only. A scheduled or webhook run then has no retry. The
retry returns `409` when the run
is running again, has a cancel request, or another run with its
concurrency key is running, or when the step took its `Failed`
connection.

The list comes from `GET /organizations/{org}/workflow-runs/`, which
returns at most 500 runs by default (`limit`, up to 1000). The status
counts, the failure causes, and **Failed 7d** come from
`GET /organizations/{org}/workflow-runs/counts`, which counts every run in
the time window. With a search, the counts take `search=<text>` and
count every run in the window that matches, not only the listed runs.
The search matches the run id, the workflow name, the origin id, the
failed step title, the task id, and the reason. Each run in the list
has its `reason`, which is the same reason that the counts group by.
Both take
`workflow=<slug>` to return only the runs of one workflow: the
**Workflow** filter and the run page use it. While a run is open, the
list refreshes every 15 seconds, and the counts refresh only when the
list changes. The engine stores
the failed step on the run when it closes the run, so these lists do not
read ClickHouse for it. A run closed before that change has its failed
step in ClickHouse after it is archived. If ClickHouse is not available,
such a run has no failed step.

### Failures, timeouts, and retries

- **Retries.** An error (a timeout, a `5xx`, a lost connection, a model
  error) uses the retries of the step. The first retry waits 5 seconds. Each
  retry after that waits two times longer.
- **imbi-api outage.** When a step cannot connect to imbi-api, the step
  does not use a retry. It tries again about every 30 seconds, for its
  timeout or 30 minutes, whichever is longer. Then it fails.
- **No retry.** A `4xx` from imbi-api, a `403`, and a failure that the step
  reports (a failed deployment, a failed agent outcome) are not retried.
- **Failed port.** After the retries, a failed step takes its `Failed` port
  when its type has one and a connection starts there.
- **Run fails.** Otherwise the run fails at once. Steps that did not start
  become `cancelled`. Then the failure policy runs.
- **Failure policy.** **Notify the owner team** sends an email to the
  members of the owner team. **Do nothing** sends nothing.
- **Step timeout.** The timeout limits all the attempts of a step in
  total, without the waits between them. A step that uses all of its
  timeout fails with `timeout` and is not retried.
- **Max run time.** The engine counts it from when the run started, or
  from the last **Retry step**. A run that passes it closes as
  `timed_out`.

Deploy, release, rollback, email, and Slack send the idempotency key
`<run_id>:<node_key>` to imbi-api. After a crash, imbi-api returns the first
result, so the step does not deploy, send, or post two times. If the first call
did not finish, imbi-api returns `409 outcome_unknown`, and the step fails
without a retry.

### Calls with an unknown outcome

A call stays unknown until an operator resolves it. Imbi never expires one,
because the first call may have acted. A run that an unknown call failed keeps its
step records in Postgres, so its step can run again.

The **Calls with an unknown outcome** section at the top of
**Agents > Workflows** lists the calls that started more than 15 minutes
ago and did not finish. You need `workflow:recover` to see it. For each
call:

1. Find out what happened. For a deployment, click **Find deployment**.
   Imbi asks the project's deployment plugin for the deployments of the
   step's version to the step's environment that started at most one
   minute before the call. Another deploy of the same version and
   environment at that time also shows, so make sure that you select the
   correct one. If the plugin cannot search (only GitHub can), or the step
   is a release, look in the deployment provider yourself. For an email, ask the recipients. For a
   Slack message, look in the channel.
2. Set **Retry step** before you resolve the call. When it is selected,
   the run opens again and the step runs again when you resolve the call.
   The box shows only when the step failed the run with `outcome_unknown`,
   the run is not archived, and its max run time has not passed.
3. Resolve the call with one of these actions:
   - Click **Use this deployment** on the deployment that the call made,
     and confirm. Imbi records it as the result of the call, so a retry
     follows that deployment and does not deploy again.
   - Click **Clear** to make Imbi forget the call: a retry deploys or
     sends again.
   - Click **Mark done** to record that the call acted: a retry of a step
     email or Slack message sends nothing and the step succeeds. A deployment marked done
     with **Mark done** cannot run again, because Imbi does not know its
     deployment run.

The row shows the step's parameters (for a deployment, the project, the
environment, and the version) and links to the run.

The API is `GET /organizations/{org}/workflow-runs/side-effects`,
`GET /organizations/{org}/workflow-runs/side-effects/deployments?key=`, and
`POST /organizations/{org}/workflow-runs/side-effects/resolve`. To use a
deployment that the search found, send `resolution: mark_done` with its
`deployment_run_id`.

## Permissions

| Permission | Allows |
|---|---|
| `workflow:read` | View workflows, their versions, and their runs |
| `workflow:create` | Create workflows |
| `workflow:write` | Edit, activate, and pause workflows |
| `workflow:delete` | Delete any workflow. With `workflow:write` only, you can delete a workflow whose owner team you are in |
| `workflow:run` | Start manual and test runs, and cancel runs |
| `workflow:recover` | Resolve calls with an unknown outcome, and retry their steps |

The default roles get these permissions:

| Role | Permissions |
|---|---|
| `admin` | All |
| `developer` | `workflow:read`, `workflow:create`, `workflow:write`, `workflow:run` |
| `default`, `readonly` | `workflow:read` |

The editor has no delete button. To delete a workflow, call
`DELETE /organizations/{org}/workflows/{slug}`. Imbi refuses it with `409`
while a run is `queued` or `running`.

See [Roles and Permissions](roles-and-permissions.md).

## Operator prerequisites

Do these steps one time for each install.

1. Run `imbi-api setup-permissions`. This adds the `workflow:*`
   permissions, `workflow:run` to the `imbi-scheduler` and `imbi-gateway`
   roles, and `scheduled_task:*` to the `imbi-workflows` role.
2. Run `imbi-api setup-clickhouse`. This makes the `workflow_runs` and
   `workflow_run_events` tables.
3. Restart iggy-connect after the first deploy, so that it reads the two
   new streams.
4. Run imbi-workflows. It runs in Helm `service.mode: all`, or as its own
   release with `service.mode: workflows` (port 8006).
5. Give imbi-workflows its service account credential. See
   [Helm values](#helm-values).

Each organization that uses workflows needs three service accounts as
members: `imbi-workflows`, `imbi-scheduler` (for schedule triggers), and
`imbi-gateway` (for webhook triggers). Each account has the role of the
same name in the organization.

`imbi-api setup` does this for the organization that it creates. For each
other organization, run this command:

```shell
imbi-api setup-service-accounts --organization <organization slug>
```

Run `imbi-api setup-permissions` first, because the command assigns the
seeded roles by name. When only one organization exists, you can omit
`--organization`. The command does not change an account or a credential
that already exists.

A platform operator can also add an account to an organization with the
API: `POST /service-accounts/imbi-workflows/organizations` with
`{"organization_slug": "<slug>", "role_slug": "imbi-workflows"}`. Do the
same for `imbi-scheduler` and `imbi-gateway` with the role of the same
name. The Admin UI does not show the internal service accounts, because
no organization owns them.

For deploy, release, and rollback steps, the `imbi-workflows` account also
needs the bounds of
[ADR 0017](../api/adr/0017-autonomous-deployment-principals.md):

1. Grant `integration:act-as-service` to the `imbi-workflows` role at
   **Admin > Global Admin > Roles**. Imbi does not grant it by default.
2. Select **Allow Autonomous Deployments** on each target environment at
   **Admin > \<organization\> Admin > Environments**.

The `imbi-workflows` account also needs organization membership for agent
steps.

### Helm values

| Value | Purpose |
|---|---|
| `workflows.serviceAccount.clientId` | Client id of the `imbi-workflows` service account |
| `workflows.serviceAccount.clientSecret` | Client secret of that account |
| `workflows.schedulerUrl` | imbi-scheduler's task API with its route prefix, for example `http://imbi-scheduler.<namespace>.svc.cluster.local:8005/api`. Set it when imbi-workflows runs as its own release. Empty works in `all` mode only |

`imbi-api setup` seeds the account to match the client id and secret. Set
both or neither. With neither, setup makes a pair and prints it one time.
With `existingSecret`, the chart reads the `workflows-sa-client-id` and
`workflows-sa-client-secret` keys. In `service.mode: workflows`, the pod
does not start without them.

A release with `service.mode: workflows` also needs
`service.internalApiUrl` and `service.publicApiUrl`, as for the scheduler.
See [Kubernetes](../deployment/kubernetes.md).

### Engine settings

| Variable | Purpose | Default |
|---|---|---|
| `IMBI_WORKFLOWS_WORKERS` | Runs that one process works on at the same time | `10` |
| `IMBI_WORKFLOWS_POLL_INTERVAL` | Most seconds between polls for runs | `10` |
| `IMBI_WORKFLOWS_LEASE_SECONDS` | How long a claim of a run lasts. More than 30 | `300` |
| `IMBI_WORKFLOWS_DEPLOY_POLL_SECONDS` | Seconds between deployment checks | `15` |
| `IMBI_WORKFLOWS_AGENT_POLL_SECONDS` | Seconds between agent task checks | `30` |
| `IMBI_WORKFLOWS_RUN_WORKFLOW_POLL_SECONDS` | Seconds between child run checks | `15` |
| `IMBI_WORKFLOWS_SCHEDULER_URL` | imbi-scheduler's task API. Helm sets it from `workflows.schedulerUrl` | `http://localhost:8005/api` |
| `IMBI_WORKFLOWS_RECONCILE_INTERVAL` | Seconds between trigger binding syncs | `300` |
| `IMBI_WORKFLOWS_SCRIPT_MAX_MEMORY_MB` | Memory one script step can use, in MiB | `64` |
| `IMBI_WORKFLOWS_SCRIPT_MAX_SECONDS` | Seconds one script step can run | `5` |

Each engine process keeps up to `IMBI_WORKFLOWS_WORKERS` `monty` sandbox
processes for script steps, and imbi-api keeps two for **Run script**. Allow
memory for them in the pod limits. The preview always uses the default
limits.

See also [Agents](agents.md), [Tickets](tickets.md), and
[Agent runners](../deployment/agent-runners.md).
