# Tickets

A **ticket** is one piece of work for one [agent](agents.md) or one
person (a [person ticket](#person-tickets)). Before
release A of [ADR 0028](../api/adr/0028-tasks-become-tickets.md), a
ticket was named an "agent task". Each ticket has a short id, for
example `T-42` or `CSLEAD-12`. The id is unique in the organization and
never changes. See [Ticket ids](#ticket-ids).

A ticket has:

- A title and a description. The description is the instruction for the
  agent.
- An owner. The owner is a person, and the agent asks the owner for input.
  The service account of the agent can own a ticket that a workflow makes.
  See [Tickets that an agent owns](#tickets-that-an-agent-owns).
- Zero or more projects. The agent gets the repository of each project.
- A budget in USD.
- A priority: **Low**, **Normal**, **High**, or **Urgent**. The default
  is **Normal**.
- An event log. Each change to the ticket writes an event. Events are never
  changed.

When Imbi makes a ticket, it pins the agent version, the prompt version, and
the base configuration version. A later change to the agent does not change
a ticket that exists.

A runner pod runs the ticket. See
[Agent Runners](../deployment/agent-runners.md). For the contract, see
[ADR 0020](../api/adr/0020-agent-task-contract.md).

## Permissions

| Permission | Lets you | Roles that have it |
|---|---|---|
| `ticket:read` | See tickets, their events, usage, and the dashboard | `admin`, `developer`, `default`, `readonly`, `imbi-scheduler` |
| `ticket:create` | Create tickets | `admin`, `developer`, `default`, `imbi-scheduler`, `imbi-gateway` |
| `ticket:manage` | Pause, resume, cancel, reassign, and hand off tickets. Reply. Change relations and associated projects | `admin`, `developer`, `default` |
| `ticket:resolve` | Answer feedback requests and resolve approvals | `admin`, `developer`, `default` |
| `ticket:delete` | Delete closed tickets | `admin` |

Before ADR 0028 these permissions were `agent_task:*`. `imbi-api
setup-permissions` gives each role that has an old permission the new
one, then removes the old one. An API key or token scope that names an old
permission still gives the new permission with the same action.

You must also be a member of the organization. The permissions come from
your role in that organization only. Only a person can resolve a
request, reply, or change relations. A service account gets `403`, also
when it has the permission.

## States

| State | Label | Meaning |
|---|---|---|
| `held` | Held | A gating prerequisite holds the ticket. A runner does not take it |
| `queued` | Queued | The ticket waits for a runner |
| `running` | Running | A runner works on the ticket |
| `blocked` | Needs input | The agent waits for an answer or an approval |
| `paused` | Paused | A person paused the ticket |
| `open` | Open | A person ticket that its assignee has not started |
| `in_progress` | In progress | The assignee of a person ticket started work |
| `needs_review` | Needs review | An agent finished or failed a ticket that a person made, and the owner reviews it. A person ticket is also `needs_review` when its assignee, or a workflow, moved it there because its work waits on the assignee's review |
| `closed` | Closed | The ticket is done. It has an outcome |

An agent ticket is never `open`, `in_progress`, or `needs_review`; a person ticket is
never `queued`, `running`, or `paused`. A person ticket is `blocked` when
its assignee waits on something.

A ticket also has a control value: `run`, `pause`, or `cancel`. People change
it. When a runner holds the ticket, the runner reads the control value and
stops or pauses. When no runner holds the ticket, the change applies at once.
A cancel then closes the ticket with `cancelled_by_human`, and each open
request closes as **Withdrawn**. A cancel that waits on the runner closes the
ticket when the runner stops. When the cancel does
not supply a reason, the reason is `cancelled_without_session` if no runner
holds the ticket, and `cancelled` if the cancel waits on the runner. When the
system supplies a reason (`step_ended`, `swarm_cancelled`,
`swarm_exit_on_error`, `planner_not_linked`, or
`initiative_cancelled`), the ticket records that
reason in both cases.

## Ticket ids

The id of a ticket has a prefix and a number. The ticket gets it when it is
made, and keeps it when it moves to another initiative or team (ADR 0041).
The first row that matches gives the prefix:

| The ticket | Prefix |
|---|---|
| Is made by a swarm run | `SWARM` |
| Is made by an agent or a workflow under another ticket | `T` |
| Is made in an initiative | The key of the initiative |
| Is made for a team that has a key | The key of the team |
| Is made by a person, for a person or for nobody, on projects that one team owns, and the team has a key | The key of that team |
| Is made by a person, for a person or for nobody | `IMBI` |
| Is another ticket | `T` |

To give a team a key, open **Settings** > **General** > **Teams** under the
organization, open the team, and set **Ticket key** (needs `team:update`).
You cannot change the key after a ticket uses it.

Do not use the key of a project in another tracker, such as Jira. Imbi would
read `PSE-12` in a pull request as its own ticket when both exist.

GitHub makes a link from an id only when the repository has an autolink
reference for the prefix. Add one for each key that you use.

## Outcomes

A closed ticket has an outcome and, for all outcomes except `done_acted`, a
reason. The reason is a short slug, for example `project_not_found`.

| Outcome | Label | When |
|---|---|---|
| `done_acted` | Completed | The agent changed something |
| `done_nothing_to_act_on` | Nothing to do | The agent found nothing to do |
| `failed_external` | Failed | The agent reports that it could not do the work, the agent stopped without a report (`no_outcome_reported`), or the model or the runner failed. See [Task failure reasons](../deployment/agent-runners.md#task-failure-reasons) |
| `failed_at_gate` | Failed | The agent reports that it could not do the work |
| `partial_capped` | Partly done | The agent used all of its turns (`max_turns`) |
| `exceeded_ceiling` | Over budget | The cost went over the budget (`budget`), or the ticket ran longer than the task timeout (`task_timeout`) |
| `cancelled_by_human` | Cancelled | A person cancelled the ticket (`cancelled` when a runner held it, `cancelled_without_session` when no runner held it), or Imbi cancelled it: its workflow agent step ended (`step_ended`), its swarm run was cancelled (`swarm_cancelled`) or stopped on an error (`swarm_exit_on_error`), its swarm planner was not linked (`planner_not_linked`), or its initiative was cancelled (`initiative_cancelled`) |
| `unhandled_no_actor` | Unhandled | The agent has no service account (`service_account_missing`) |
| `no_reason_to_run`, `request_expired`, `interrupted_by_operator`, `superseded`, `suppressed_duplicate`, `unmapped_subject`, `refused_rate_ceiling` | Not needed, Request expired, Interrupted, Superseded, Duplicate, Unmapped, Refused | Part of the contract. A harness can report them. Imbi and its runner do not set them in this release |

The agent reports its own outcome with the `report_outcome` tool:
`done_acted`, `done_nothing_to_act_on`, `failed_external`, or
`failed_at_gate`. The last report wins. The runner turns the reason
into a slug: `Merged PR-12` becomes `merged_pr-12`. When the agent stops
without a report, the runner asks it once more to report. A ticket whose
agent still does not report fails with `failed_external` and the reason
`no_outcome_reported`, even when the agent changed something: Imbi
cannot tell whether the work is done. Tell the agent to call `report_outcome` in
its prompt if it often forgets.

The **Agent report** card at the bottom of the ticket's **Overview** tab
shows what the agent said when it last stopped: the note of its handoff,
or the optional `summary` of its `report_outcome` call. When the agent
gives neither, the card shows its last message. While the agent works
again, the card keeps the report of the earlier session.

When a ticket is created or changes its status, Imbi starts each active
[workflow](workflows.md) with a **Ticket state changed** trigger
(`ticket_state_changed`) that matches the change.

## Person tickets

A person ticket goes to one person (the **assignee**), by email. The
assignee must be a member of the organization. The owner and the
assignee can be different people. A runner never takes a person ticket,
and it has no budget, sessions, or usage.

A person ticket can also have no assignee (**Unassigned**): send
`"assignee": null`, or leave the person empty in the New ticket dialog.
An unassigned ticket is not in **Assignee is Me** of anyone. It is in
**Waiting on me** of its owner only when it is **Held** because a
gating prerequisite closed without success. To find the tickets that you made, use **Owner is Me**
(**Tickets I own** in the Filter menu). Any member of the organization
can take an unassigned ticket: click **Take** on the ticket page, or
hand it off to yourself. Until it has an assignee, only people with
`ticket:manage` can change its status. Slack `/create-ticket` and the
workflow `create_ticket` step can also make unassigned tickets.

A person ticket starts **Open**. Its assignee, or a person with
`ticket:manage`, moves it on the ticket page or with
`POST /organizations/{org}/tickets/{id}/status`:

| From | To | Body |
|---|---|---|
| `open`, `needs_review` | `in_progress` | `{"status": "in_progress"}` |
| `open`, `in_progress` | `needs_review` | `{"status": "needs_review"}` |
| `open`, `in_progress` | `blocked` | `{"status": "blocked", "reason": "Waiting on ops"}` |
| `blocked` | `open`, `in_progress` | `{"status": "in_progress"}` |
| every status | `closed` | `{"status": "closed", "outcome": "done_acted"}` |

The ticket page has no button for `needs_review`. Ticket workflows set
it with the `status` of an [Update ticket](workflows.md#update-ticket)
step, for example when the pull requests of a ticket wait on its
person's review. A ticket in `needs_review` has the action **Review**
in its person's To do list from the moment it moved there. Its owner does
not have that action when another person is the assignee. When no person
is the assignee, the owner has it.

The outcome of a person ticket is `done_acted`, `done_nothing_to_act_on`,
`superseded`, or `cancelled_by_human`. Pause, resume, cancel, and retry
apply to agent tickets only. A `held` person ticket opens when its gating
prerequisites are done.

You cannot retry an agent ticket that a workflow step made. The retry
returns `409` with `workflow_step_task`. Start a new run of the workflow
instead. See [Agent task](workflows.md#agent-task).

## Review a finished ticket

When a person makes a ticket and gives it to an agent, the agent does not
close it. The same holds for a ticket that a [Create
ticket](workflows.md#create-ticket) workflow step makes. When the agent's work ends, done or failed, Imbi gives the
ticket to its **owner** with the status **Needs review**. This includes
failures that Imbi detects: a budget or spend cap, a timeout, or a model
that cannot be used. The `state.changed` event has the reason
`review_requested` and the agent's `outcome`.

These close the ticket as before:

- A person cancels the ticket (`cancelled_by_human`).
- The outcome is `interrupted_by_operator`, `superseded`, or
  `suppressed_duplicate`.
- The agent step of a workflow, a schedule, a webhook, or another
  ticket made the ticket.

The owner then does one of these:

- **Close** the ticket with an outcome.
- **Take over** the ticket (`in_progress`) and finish it.
- **Hand off** the ticket to the agent again, with a note about what to
  change.

A gating prerequisite releases its dependents only when the ticket
closes, so the dependents wait for the review.

## Hand off a ticket

A ticket can go from an agent to a person, from a person to an agent,
and from a person to another person. It keeps its id, log, owner,
parent, dependencies, projects, and cost. On the ticket page, click
**Hand off** (the arrows icon), or use
`POST /organizations/{org}/tickets/{id}/hand-off`:

```json
{"assignee_kind": "person", "assignee": "ops@example.com", "note": "Merge the PR"}
{"assignee_kind": "agent", "agent_slug": "triage"}
```

The owner, the assignee, and people with `ticket:manage` can hand off a
ticket. The status changes in the same write:

| From | To a person | To an agent |
|---|---|---|
| `queued`, `paused` | `open` | |
| `open`, `in_progress`, `needs_review` | | `queued` |
| `blocked` | `open` | `queued` |
| `held` | `held` | `held` |

- Imbi refuses a handoff while a runner holds the ticket (`409
  session_open` or `chain_pinned`). To take a running ticket, pause it,
  and hand it off when its session closes.
- Each open request closes as **Withdrawn**, with no answer.
- An agent gets the ticket at the agent version that it has now. The
  task budget of the agent caps the budget of the ticket; a ticket with
  no budget gets the task budget. The budget counts the cost
  of every agent period of the ticket. The task timeout counts from the
  first session after the last handoff.
- An agent ticket cannot go to another agent.
- From a person to another person, only the assignee changes
  (`assignee.changed`). Other handoffs write `handed_off`.
- A handoff to the person who already has the ticket changes nothing.
  With a note, it writes `handed_off` with the same person as `from`
  and `to`, so that person gets the note in Slack. Without a note, or
  with `notify` set to `false`, it writes nothing.
- To unassign a person ticket, send `"assignee_kind": "person",
  "assignee": null`, or click **Unassign** in the Hand off menu.

An agent gives its own ticket to a person with its `hand_off` tool, with
a note. The default person is the owner. The tool ends the session; the
ticket does not get an outcome. Use it when a person must do the rest of
the work, or must decide something that can take days. A new session of
an agent reads the handoffs and their notes in the ticket history.

### Handoff notes on the To do list

The **What to do** column of the To do list on Home, and the **Do next**
card, show why a ticket is with you: the note of the newest handoff that
gave it to you, with who sent it and when, for example "from Jenn F ·
Dec 14". A workflow shows as Imbi. A handoff with no note keeps the text
of the stage and adds who sent it. The card of a ticket to review has no
stage text, so it shows only who sent it. Only a handoff that still holds
counts: a ticket that you handed on to someone else shows no note. A
note to the person who already has the ticket shows as the newest note,
but does not restart the wait clock of the row.

`GET /organizations/{org}/tickets/todo` returns it as `handoff`: `note`,
`by` (an email, `imbi-workflows`, or an agent id), `by_kind` (`human`,
`system`, `agent`, or `subagent`), and `at`. It is `null` when no
handoff gave you the ticket.

### Handoff messages in Slack

When a ticket goes to a person, the Imbi Slack bot sends them a direct
message: the ticket id and title as a link, who handed it over, and the
handoff note. This covers every handoff to a person: from the ticket
page, the API, an agent's `hand_off` tool, a workflow, a reopen with a
new assignee, and an agent ticket that goes back to its owner as
`needs_review`.

- Each person has one thread for each ticket. The first message starts
  it; a later handoff of the same ticket to the same person is a reply in
  it. That includes a handoff with a note to the person who already has
  the ticket, such as a workflow that tells the owner a pull request is
  ready. A [Slack message](workflows.md#slack-message) step with `user` and
  `ticket` posts in the same thread.
- The message waits 2 minutes. When the ticket goes to someone else in
  that time, only the last person gets a message, and a ticket that went
  to an agent or closed sends nothing. So a workflow that moves a ticket
  on right after the owner gets it back does not message the owner.
- Nobody gets a message for a handoff that they made themselves, and the
  bot never messages an agent, a Slack bot, or a person with no Slack
  account. A handoff with `notify` set to `false` sends no message, so
  that a workflow can send one message for many tickets.
- A reply in the thread becomes a comment on the ticket, as the person
  who wrote it, with the `slack` channel. It starts
  [Ticket commented](workflows.md#ticket-commented) workflows like any
  other comment. The bot marks the reply with a check mark. You need
  `ticket:manage`; when Imbi refuses the comment, the bot says why in the
  thread.

The threads are kept in Valkey for 180 days after the last message that
the bot or a step posts in them. When a thread is lost, the next message
starts a new one, and a reply in the old thread goes to the assistant as
any other direct message.

## Create a ticket

You need `ticket:create`. There are three places to start:

- Click **+** in the top bar, then **New Ticket**.
- On the **Tickets** page, click **New ticket**.
- On an agent's detail page, click **Run**. The dialog opens with that
  agent selected.

In the **New ticket** dialog:

1. In **Describe the work**, describe the outcome that you want. When
   you stop typing, a model writes the **Subject** (tagged **AI**).
   The model writes a subject only for a description of 20 characters
   or more. Until it answers, for a shorter description, or when no
   model is available, the first line without its links is the subject
   (tagged **Auto**, 96 characters maximum). Type in **Subject** to use
   a different one.
2. Optional: paste a link. The dialog shows it as the **Source**: a Sentry
   issue, a pull request, a Slack thread, or a link.
3. In **Assign to**, select **Agent** and an agent, or **Person** and a
   person. The agent list shows enabled agents only, with the agents that
   you used last at the top.
4. Optional: select a **Type** (**Bug**, **Task**, or **Feature**), a
   **Priority**, and a **Due** date. The defaults are **Task** and
   **Normal**.
   Type the due date as `mm/dd/yyyy`, for example `12/01/2026`, or pick it from the calendar. It can't be a day in the past.
5. Optional: add **Projects** and **Labels**. Archived projects are not in
   the list. See [Labels](#labels).
6. Complete the custom fields that the dialog asks for. It asks for each
   required field with no default of the `Ticket` blueprints that match
   the type, the priority, and the labels. See
   [Custom fields](#custom-fields).
7. Optional: expand **Owner** to make another person the owner (needs
   `ticket:manage`), **Team** to set the team that owns the work,
   **Initiative** to put the ticket in an [initiative](#initiatives),
   **Roles** to put people in named roles, or
   **Relations** to set a parent and prerequisites. A prerequisite is
   gating by default: clear **Gating** to make it information only.
8. Click **Create ticket**.

An agent ticket starts as **Queued**, a person ticket as **Open**. With
an open gating prerequisite, the ticket starts as **Held**. You are its
owner, unless you selected a different **Owner**: when that change
succeeds, that person is the owner. The ticket page opens.

### With the API

```http
POST /organizations/{org}/tickets/
```

```json
{
  "agent_slug": "triage",
  "title": "Check the failing build",
  "description": "Find why the main branch build fails, and open a fix.",
  "project_ids": ["<project id>", "<project id>"],
  "budget": "2.50",
  "idempotency_key": "build-1234"
}
```

`project_ids`, `budget`, `idempotency_key`, `type` (`bug`, `task`, or
`feature`), `due_date` (`YYYY-MM-DD`), `labels`, `roles`, `team` (a team
slug), and `custom_fields` are optional. A `team` that is not a team of
the organization returns `422` with `team_not_found`. A repeat with
the same `idempotency_key` returns the first ticket with `200`. A disabled
agent returns `409`.

For a person ticket, send `"assignee_kind": "person"` and `"assignee":
"<email>"` instead of `agent_slug`, and no `budget`. Send `requires` to
add prerequisites, for example
`"requires": [{"short_id": "T-12", "gates": true}]`.

`roles` is an object of role names to member emails, for example
`{"reviewer": "dev@example.com"}`. Each person must be in the
organization. A workflow can read the roles and hand the ticket to the
person in a role: see [Assign ticket to role](workflows.md). A ticket in
an initiative also has the roles of the initiative that it does not set:
see [Initiatives](#initiatives).

To change the type, the due date, the labels, the roles, the team, or
the custom fields later, send only those fields. You need `ticket:manage`.
Each change writes a `<field>.changed` event; `"due_date": null` clears
the due date and `"team": null` clears the team.

```http
PATCH /organizations/{org}/tickets/{short_id}
```

The prompt that writes the subject is `imbi-api/ticket-subject` in the
[prompt CMS](prompts.md). Edit it there, and choose its model; without a
model it uses the default Anthropic model of imbi-api. Run
`imbi-api setup-prompts` once to seed it on an install made before it
existed.

```http
POST /organizations/{org}/tickets/subject
```

```json
{"description": "The deployments list returns a 500 ..."}
```

The response has `subject`, and `degraded: true` when no model answered.
You need `ticket:create`.

## Custom fields

A [blueprint](blueprints.md#ticket-blueprints) of type `Ticket` adds
custom fields to the tickets that its filter matches: by type, priority,
labels, and initiative.

- The **New ticket** dialog asks for each required field with no
  default.
- The **Overview** tab shows the fields in the **Custom fields** card.
  With `ticket:manage`, click a value to change it.
- A [Markdown field](blueprints.md#markdown-fields) gets its own card
  on the **Overview** tab, under the **Description** card, for example
  **Design**. With `ticket:manage`, on a ticket that is not closed,
  click its pencil, change the text, and click **Save**. A field whose
  blueprint sets `"x-ui": {"editable": false}` has no pencil.
- A [summary field](blueprints.md#summary-fields) shows its value as a
  chip on the rows of the **Tickets** page and of the **To do** list,
  for example **Stage: review**.
- When the type, the labels, or the initiative change, other blueprints
  can match. Imbi keeps the values of fields that no longer match, and
  does not show them. Imbi never deletes a value.

Imbi checks every create, for every trigger. A required field with a
default gets the default. When a required field has no value, or a value
is not valid, the create returns `422`:

```json
{
  "detail": {
    "error": "custom_fields_invalid",
    "message": "The ticket is missing required custom fields",
    "missing": [
      {"field": "severity", "title": "Severity", "type": "string",
       "enum": ["sev1", "sev2", "sev3"]}
    ],
    "invalid": [
      {"field": "due_by", "message": "Input should be a valid date"}
    ]
  }
}
```

`missing` gives the property of each field, so that the caller can build
the value. A field that no matching blueprint declares is in `invalid`.
A `PATCH` checks only the fields that it sends; `null` clears one field.

To get the fields of a ticket before you create it:

```http
GET /organizations/{org}/tickets/schema?type=bug&priority=high&label=api&initiative=SDLC
```

The response also has `filterable`: the fields of every `Ticket`
blueprint that the list can filter on, whatever the ticket.

Filter the list by a custom field with `filter=<field>:<op>[:<value>]`.
The operators are `eq`, `ne`, `in`, `not_in` (comma-separated values),
`exists`, and `not_exists`:

```http
GET /organizations/{org}/tickets/?filter=severity:in:sev1,sev2
```

Each automatic caller must send the required fields:

| Caller | How to send them |
|---|---|
| Schedule | Add `custom_fields` to the body of the `api` target. A failed run keeps the `422` body |
| Webhook | Add `custom_fields` to the handler config, as CEL expressions. See [Webhooks](#webhooks). The gateway logs the `422` |
| Workflow | Set `custom_fields` on the agent step. See [Agent task](workflows.md#agent-task) |
| Child ticket | An agent's child ticket is a `task` of `normal` priority with no labels, in the initiative of its parent. It gets the values of the parent for the fields that its matching blueprints declare. The values that the agent sends replace them, and the defaults fill the remaining fields. A required field gets its value from one of these three sources |

A change of a custom field, and a ticket made with custom fields, can
start a workflow: see [Ticket fields
changed](workflows.md#ticket-fields-changed). A change by a person, an
API caller, or a workflow step counts.

The agent of a ticket gets the custom fields that have a value in its
instruction. People and webhooks write the values, so the agent reads
them as data, not instructions.

## Initiatives

A ticket belongs to one initiative or to none (ADR 0038). **Work** >
**Initiatives** lists the initiatives of the organization. Select one to
see its tabs:

| Tab | What it shows |
|---|---|
| Overview | The progress, the description, the level, the health, who takes the tickets, what it waits on, and the latest changes |
| Tickets | All tickets, with each child under its parent; **Open** shows only the open ones. **Show in Tickets** opens them on the **Tickets** page |
| Board | The open tickets, in a column for each stage. See [Ticket board](#ticket-board) |
| Documents | The documents of the initiative, such as a specification |
| Numbers | The starts, the tickets done, the agent cost, and the time in each stage. See [Numbers of an initiative](#numbers-of-an-initiative) |
| Settings | The fields of the initiative, and what it waits on |

To make an initiative, click **New initiative** (needs `initiative:write`).
A **Bounded** initiative ends and has a target date. A **Stream** has no
end. A change of the level needs `initiative:level`. Webhook
rules and workflow steps name an initiative by its key. If you change the
key, change it there too. You cannot change the key after a ticket is made
in the initiative, because the key is the start of the id of the ticket.
See [Ticket ids](#ticket-ids).

To put a ticket in an initiative:

- On the **Tickets** tab of an active initiative, click **New ticket**
  (needs `ticket:create`). The dialog opens with the initiative selected.
- In the **New ticket** dialog, expand **Initiative**.
- On the **Overview** tab of a ticket, select the **Initiative**.
- To add many tickets, filter the ticket list, then click **Add these
  tickets to an initiative** above the list. It moves the tickets that
  the filters find, also those in a different initiative. It skips a
  ticket with a parent that the filters do not find, because a child
  moves only with its parent.

In the API, use `initiative` with the key of the initiative when you create
a ticket. To change it later, you need `ticket:manage`:

```http
PUT /organizations/{org}/tickets/{short_id}/initiative
```

```json
{"initiative": "CSLEAD"}
```

- `{"initiative": null}` removes the ticket from its initiative.
- A ticket with a parent has the initiative of its parent. The children
  move with their parent. To move a child alone gives `409` with
  `follows_parent`.
- When you move a ticket under a new parent, it gets the initiative of
  that parent. A ticket that becomes a root keeps its initiative.
- The ID of the ticket does not change. Each ticket that moves gets an
  `initiative.changed` event, unless its log is archived. Closed tickets
  can move.
- A ticket has the roles of its initiative, unless it sets the same role
  itself. `roles` of the ticket has only its own roles, and
  `initiative.roles` has the others. Workflows use both.

To add many tickets, use the filters of the ticket list. This moves the
tickets that the list finds, also those in a different initiative:

```http
POST /organizations/{org}/tickets/initiative?label=leads&status=queued
```

```json
{"initiative": "CSLEAD"}
```

The response has `moved` and `skipped`. A skipped ticket has a parent that
the filters did not find. One request can move the tickets of a filter
that finds 500 tickets or less, and at least one filter is necessary.

```http
GET /organizations/{org}/tickets/?initiative=CSLEAD
```

### The process of an initiative

An initiative can have a **process** (ADR 0039): guidance for agents, and a
table of stages that Imbi moves its tickets through. With no stages, the
tickets follow no process.

To change it, open the **Process** tab of the initiative:

1. Write the **Guidance**. It replaces the base prompt of the organization for
   each agent that works a ticket of the initiative.
2. Click **Add stage**. Give the stage a name, and select **Work**,
   **Decision**, or **Fact**.
3. For **Work**, select who does it: an agent, a team, or a role. For
   **Decision**, select the agent, the role, or both, and where a ticket goes
   after a no. For **Fact**, select what Imbi waits for, and who has the ticket
   in the meantime.
4. Click **Save process**. If a different person changed the process since you
   opened it, Imbi refuses the save. Load the page again.

A stage with a new name counts as a new stage: the tickets of the old one go to
the stage before it.

To start from the process of a different initiative, select it in **Copy the
process of**. Imbi fills the form, and you can change it before you save.

When nobody has a role that a stage needs, the **Process** tab and the list of
initiatives tell you. Set the roles on the **Settings** tab.

In the API, `guidance` is text, and `stages` is the table, in order:

```json
[{"op": "replace", "path": "/stages", "value": [
  {"stage": "triage", "exit": "finished", "holder": {"agent": "triage"},
   "instructions": "Find the cause and write it down."},
  {"stage": "decide", "exit": "decision",
   "approver": {"role": "product-owner"}},
  {"stage": "build", "exit": "fact", "fact": "pr_ready",
   "holder": {"agent": "builder"}},
  {"stage": "review", "exit": "decision", "on_no": "build",
   "approver": {"agent": "reviewer", "role": "product-owner"}},
  {"stage": "production", "exit": "fact", "fact": "deployed",
   "environment": "production"}
]}]
```

| Field | What to enter |
|---|---|
| `stage` | The name. It becomes the `stage` custom field of the ticket. A `Ticket` blueprint does not have to declare it |
| `instructions` | What the holder must do. An agent reads it after the guidance |
| `exit` | `finished`: the ticket moves on when its holder closes it as done, or when its agent finishes. `decision`: the ticket moves on when the approver says yes. `fact`: the ticket moves on when Imbi sees the `fact` |
| `fact` | For `fact`: `pr_ready`, `merged`, `released`, or `deployed`. See [Facts](#facts-move-a-ticket) |
| `environment` | For the fact `deployed`: the slug of an environment |
| `holder` | For `finished` and `fact`: an `agent`, a `team`, `"owner_team": true`, or `roles`. `owner_team` is the team that owns the projects of the ticket. When the ticket has no project, or more than one team owns them, the owner gets it. With no holder, the owner has the ticket while it waits for a fact. The first role that a person has gets the ticket. If nobody has a role, or the agent is disabled, the owner gets it |
| `approver` | For `decision`: an `agent`, a `role`, or both. With both, the agent gets the ticket and can ask the person in the role. That person can also decide while the agent does not work on the ticket. With neither, the ticket moves on at once |
| `on_no` | The earlier stage that a ticket goes to after a no. With no value, the ticket closes. After three noes of an agent at the gate, a person decides, so a loop of agents has a limit |

When the ticket leaves the last stage, it closes as done. When an agent
fails in a stage of work, its ticket goes to the owner as **Needs review**.
When an agent that approves fails, the person in the role of the approver gets
the ticket. If nobody has that role, the ticket waits with no assignee. If the
approver has no role, the owner gets it. In each stage, the
ticket can use the task budget of the agent of that stage.

A stage with an approver is a **gate**. Nothing moves the ticket past it,
hands it to somebody else, or closes it as done before the decision. Only a
fact, such as a merge or a deployment, can move the stage past an open gate;
see [Facts move a ticket](#facts-move-a-ticket). The ticket still gets the decision before it closes. The
response is `409` with `gate_open`. These rules apply to people, agents, and
workflows:

- Only the person who has the role in the initiative can decide. A role with
  the same name on the ticket does not count. If nobody has the role, the
  ticket waits with no assignee.
- An agent cannot approve a ticket that it worked on. The person in the role
  decides, or, with no role, the owner.
- When the approver is an agent with no role, the owner can decide only when
  the ticket is assigned to a person. This occurs after the agent asks for a
  person or fails, or at once when that agent worked on the ticket.
- A person can always cancel the ticket.
- A person can move the ticket back to an earlier stage with no decision, but
  not while an agent works on it. So can [the PM agent](#the-pm-agent).
- A yes must wait while a prerequisite holds the ticket.
- To change `stages` or `guidance`, or who has a role that approves, you must
  be a person with `initiative:process`. You also need it to take a ticket out of an
  initiative before its last gate.

To decide, click **Yes** or **No** on the ticket, or in your **To do** list. The
button that sends the answer tells you where the ticket goes next. Only the
person who decides has the ticket in To do. To drop the ticket, click
**Cancel** on it. In the API:

```http
POST /organizations/{org}/tickets/{short_id}/decision
```

```json
{"stage": "decide", "decision": "yes", "note": "Build the small version"}
```

An administrator (`initiative:override`) can move the ticket past a gate. Click
**Override** on the ticket and give a reason, or use `POST .../override` with a
`reason`. The activity of the ticket shows it as an
override. `POST .../stage` moves the ticket to an earlier stage, or to a later
one when no gate is in the way.

When you change the table, each open ticket keeps its stage. If you remove
that stage, the ticket goes to the nearest earlier stage that is left. A
ticket that waits at a gate goes to the new approver. If you remove the
approver of a gate, its tickets go on to the next stage. After the last stage,
they close as done when no prerequisite holds them. While an agent works on a
ticket, the ticket goes to its new holder when that work ends.

#### Facts move a ticket

Each minute, Imbi looks at the pull requests that are linked to a ticket and
to its subtickets. A stage with the exit `fact` ends when the fact is true for
all of them. A repository that more than one project uses needs the fact for
one of the projects:

| Fact | It is true when |
|---|---|
| `pr_ready` | Each pull request is open and not a draft, or is merged |
| `merged` | Each pull request is merged |
| `released` | A project of the pull request has a release that is newer than the merge. When no project of it releases, it is ready after the merge |
| `deployed` | A project of the pull request serves the merge in the environment. When no project of it deploys there, it is ready after the release, or after the merge |

A pull request that closed with no merge does not count. While Imbi does not
know a pull request, no fact is true. When a ticket has no pull request, a
fact does not move it.

- Only a change moves a ticket. After a no sends a ticket back to a stage that
  waits for `pr_ready`, the pull request that is ready does not finish the
  stage again. The agent must finish its work, or a new pull request must
  become ready.
- Nobody can report a fact. To close such a ticket as done returns `409` with
  `stage_refused`.
- Work can merge or deploy before its approval. Then the stage shows where the
  work is, and the ticket shows the decision that it still needs. The ticket
  goes to that approver before it closes.
- After a rollback, the ticket goes back to the stage of the deployment, and
  its holder gets a message.
- When a deployment of the work to the environment of the current stage
  fails, a person who holds the ticket gets one message for each deployment.
  When an agent holds it, the activity of the ticket shows the failure.

Imbi compares the times of commits to find out whether a deployment has a
merge. A release branch that does not have the merge, but has a newer commit,
looks as if it has it.

To try a table before you use it, select **Only record** (`record_only`). The
tickets then follow no process. The activity of each ticket shows where a fact
would move it, and which decisions it would not have. When you clear the
setting, each open ticket enters the process.

#### Imbi promotes

A stage that waits for `deployed` can promote: select **Imbi promotes**
(`promote`). A stage before it must wait for `deployed` to a different
environment. When the work of a ticket runs in that environment, Imbi promotes
the commit that it runs to the environment of the stage. The fact then moves
the ticket on, as for a deployment by a person.

Each minute, after the facts move the tickets, Imbi checks each commit that a
ticket in such a stage waits for.
The activity of the ticket shows each result one time:

| Result | Meaning |
|---|---|
| Queued | The checks passed. imbi-workflows ships the commit with the code of the `release` step |
| Waits | A check failed. Imbi checks again each minute, also for a queued promotion that failed the check before it shipped |
| Refused | The promote route refused the promotion. Imbi tries again after 15 minutes |
| Failed | The release or the deployment failed. Imbi does not try the commit again |

A promotion waits when:

- The project is archived, its type is not in the policy, or it opted out.
- A check of the ticket failed. See [Signals and checks](#signals-and-checks).
- The newest deployment to the source environment did not succeed.
- Another principal deployed to the target environment after the source got
  the commit. This can be a rollback, so a person must promote. A deployment
  that a promotion of Imbi started does not hold the next promotion only when
  Imbi matches the run of the deployment to the run that the promotion
  recorded. A later redeployment of the same commit has a different run, so
  it holds the promotion. When Imbi did not record the run, the deployment
  also holds the next promotion.

Imbi runs these checks again when imbi-workflows takes a queued promotion,
before the release starts. A promotion that fails them waits, and Imbi
queues it again when the checks pass.

The promote route refuses a promotion when the target environment has
`can_promote` or `allow_autonomous` off, the commit has an open release
blocker, a promotion of the project is building or deploying, CI fails on the
commit, a release period is on, a gate waits, or the environment needs an
approval.

Imbi promotes as the `imbi-workflows` service account, so the controls of
autonomous deployments, the release periods, the gates, and the approvals of
environments apply. Imbi promotes one commit to one environment one time.

The policy of the organization is `promotion` on the organization. Only a
person with `initiative:process` can change it:

| Field | Meaning |
|---|---|
| `project_types` | The slugs of the project types that Imbi promotes. Empty: all |
| `opt_out_fact` | A project fact. A project whose value is `false` opted out |
| `principals` | The principals that deploy for Imbi. A deployment by one of them does not hold a promotion. A deployment by `imbi-workflows` holds it, unless Imbi promoted that commit |

An initiative that only records does not promote.

##### A stage that waits for a release

A stage that waits for `released` can promote too. It needs no stage before
it. For each project of a merged pull request that releases and has no
release since the merge, Imbi cuts a release at the merge commit, with the
code of the `release` step and no environments. The checks of the project
apply: archived, type, and opt-out. The checks of the environments do not.
The release route refuses a release when delivery is off for the project,
the tag does not match a tag format of the project, CI fails on the commit,
or a release of the tag is building. The `released` fact then moves the
ticket on.

##### A review agent

A stage that promotes can have a review agent (**Reviewed by agent**,
`review_agent`). When a new commit passes the checks, Imbi makes a ticket
for the agent, as a child of the ticket of the stage, before it queues the
commit. The ticket gives the project, the environments, the commit that the
target runs now, and the commit to promote. The agent returns:

| Field | Meaning |
|---|---|
| `safe` | `true` only when there are no blockers |
| `classification` | What the change is, in one sentence |
| `blockers` | Each one has a `kind` (`acceptance_coverage`, `new_setting_without_default`, `external_contract`, `breaking_change`, or `other`) and a `detail` |

The owner of the ticket of the stage owns the review ticket. When the owner
cannot make agent tickets, the service account of the agent owns it. When
neither can, the promotion waits.

| Result | Meaning |
|---|---|
| Reviewing | The agent reviews the change. Imbi checks the review ticket each minute |
| Queued | The review ticket closed as done, and the agent found the change safe |
| Declined | The agent found a blocker, or the review ticket closed in a different way. The activity shows the classification and the blockers. Imbi does not review or promote the commit again: a person must promote it |

Imbi reviews each commit one time. A new commit gets a new review. A
promotion that waits or that was refused after its review does not get a
new review.

##### Signals and checks

Imbi does not decide if a deploy is healthy. Agents, workflows, and people
report checks on the work of a ticket, such as the error rate after a
deploy, and Imbi acts on them. A check is a `check.reported` event. The
**Signals and checks** tab of the ticket shows the latest report of each
check.

To report a check, send
`POST /organizations/{org}/tickets/{short_id}/checks`. You need
`ticket:check`. Only the Administrator role has it by default, because a
failed check can roll back a deploy. An operator gives it to the service
accounts that report checks. An agent can use this route with its token
if the service account of the agent has `ticket:check`. The accountable
principal of the token, if any, must also have it. The ticket can
be closed, so that a check after the deploy that closed it counts:

| Field | What to enter |
|---|---|
| `name` | The name of the check, at most 100 characters. Only the latest report of each name counts |
| `verdict` | `pending` when the check starts, then `pass`, `fail`, or `warn` |
| `timeout_minutes` | Optional, for `pending` only. The minutes to wait for the result, 1 to 1440. The default is 60 |
| `value`, `baseline`, `delta` | Optional. A number or a short text |
| `source` | Optional. A URL of the evidence, or a short text |
| `sha` | Optional. The commit that the check is about, 7 to 40 hex characters. With no commit, the check is about the ticket as a whole |
| `environment` | Optional. The slug of the environment that the check is about |

```json
{"name": "error-rate", "verdict": "fail", "value": 4.2, "baseline": 0.3,
 "source": "https://grafana.example.com/d/web", "sha": "3f2a9c1",
 "environment": "production"}
```

**Report a check when it starts.** Report `pending` when the check starts,
and the result under the same `name` when it ends. The tab shows a pending
check as **Running**. A pending check holds the promotions of the ticket in
the same way as a failed one, so a new run of a failed check does not let the
promotion go. It does not wake the PM agent. When no result comes in
`timeout_minutes`, Imbi reports the check as `fail` with `timed_out`, and the
tab shows **No result**. That check still holds the promotions, but it does
not send the ticket back or roll back a deploy, because it does not say that
the work is bad. A result that comes later replaces it. Imbi cannot see a
check that never started.

**A failed check holds the next promotion.** When the latest report of a
check of the ticket is `fail`, each promotion and release of the ticket
waits. A check with a `sha` holds only the promotion of that commit. A check
with no `sha` holds each promotion of the ticket. To let the promotion go,
report the same check again with `pass` or `warn`: a later report of the same
name replaces the earlier one. A check with a `sha` also stops holding when
the candidate of the promotion is a different commit.

**A check that fails after the deploy.** When a check with the
`environment` of a stage that promotes fails after Imbi shipped the
promotion of the ticket to that environment, the stage says what Imbi does
(**When a check fails**, `on_failed_check`):

| Value | What Imbi does |
|---|---|
| `hold` (default) | It holds the next promotion only |
| `rollback` | It also rolls back the deploy to the last healthy release, with the code of the `rollback` step, as `imbi-workflows`. Imbi rolls back a deployment one time |

With both values, the ticket goes back to the build stage, the last stage
before the stage that promotes whose exit is `finished`, or else the first
stage. The holder of that stage gets the ticket with a note that names each
failed check, with its value, baseline, and source. Imbi does this one time
for each promotion. When one failed check is about the promotions of more
than one project of the ticket, the ticket goes back one time, and with
`rollback` Imbi rolls back each of those deploys.

After three such send-backs from one stage, Imbi does not send the ticket
back again. The owner gets the ticket as **Needs review**, with a note that
says why, and decides. This is the same limit as for the noes of an agent at
a gate.

A ticket that the deploy closed, because the stage that promotes is the
last stage, stays watched for 24 hours after it closed
(`initiative_promote.WATCH_CLOSED`). When a check fails in that time, Imbi
opens the ticket again, to its owner, and then sends it back as above. The
rules of a reopen apply: a ticket of a swarm run does not open again, and
while a reopen is refused for a short time, for example while a runner
holds its chain, Imbi tries again at the next round.

###### Wire a health watch

1. Open the workflow that watches the health of a deploy, for example
   **Deploy health watch**.
2. Add two **Report check** steps (`report_check`): one before the watch
   starts, and one after the step that gives the verdict. In both, set
   `ticket` to the ticket of the deployment, for example
   `{{ trigger.task_id }}`, `name` to the name of the check, and `sha` and
   `environment` to the commit and the environment of the deployment. The
   result replaces the pending check only when the two names are the same.
   - In the first step, set `verdict` to `pending`, and `timeout_minutes`
     to longer than the watch.
   - In the second step, set `verdict` to the verdict of the watch. Give
     `value`, `baseline`, and `source` so that the note tells the builder
     what failed.
3. Give the service account of the workflow `ticket:check`.
4. In the process of the initiative, on the stage that promotes to that
   environment, set **When a check fails** to **Hold the next promotion** or
   **Roll back the deploy**.

#### A gate stops the deployment

A gate before a stage that waits for `deployed` stops each deployment and
promotion to that environment that has a change of the ticket. A gate before
a stage that waits for `released` stops each release, and each promotion that
makes a release. A gate before `deployed` also stops the release of a project
that does not deploy there.
The response is `409` with `stage_approval_required` and the tickets that
wait. Imbi also stops when the branch or the tag moves to a different commit
before its last check. Imbi then sends the name of the branch or the tag, not
the commit: a move after the last check and before the deployment starts is not
found. The rule is the same for people, agents, workflows, and service accounts.

- An approval covers the newest commit of each pull request of the ticket at
  the time of the decision. After a new commit or a new pull request, move the
  ticket back to the gate to get a new approval.
- A ticket that closed with no approval, and with an outcome that is not done,
  also stops its change. Reopen it to get the decision. A ticket that closed
  as done does not stop a change.
- A pull request of a gated ticket that Imbi has not read yet stops the
  deployment of a project with the same repository, because Imbi cannot tell if
  it ships. Try again when the sync reads it. This applies only for one hour
  after the link was added, so a link that never syncs does not stop
  deployments.
- A rollback has no gate, and a change that the environment already has does not
  stop the next deployment.
- When Imbi does not know the commit that you deploy, it looks at all the
  changes of the project that the environment does not have.
- While a change waits for an approval, an agent cannot record a release or a
  deployment of the project. Imbi uses these records to find the changes that
  an environment already has. A service account can record them, so give
  `project:write` only to service accounts that you trust.
- An administrator does not deploy past a gate. They override the gate on the
  ticket, with a reason, and then deploy.

Imbi finds the tickets by their linked pull requests. It does not stop a
change that no ticket links, or a deployment that does not go through Imbi.

#### A gate stops the merge

GitHub controls the merge, so Imbi reports a gate before a stage that waits for
`merged` as the commit status `imbi/approval` of each open pull request. The
status is pending while a gate waits for its decision, and success after it.
Imbi sends it each minute when it changes, with a link to the ticket that
waits.

After the first gate, each open pull request of the repository gets the status,
also one that no ticket links. Then GitHub can require it:

1. In the repository settings, open **Rules** > **Rulesets**, and add a branch
   ruleset for the default branch.
2. Select **Require status checks to pass**, and add `imbi/approval`.
3. As the source of the check, select the GitHub App of Imbi. Then an agent or
   a person cannot set the status.

The **Process** tab shows a warning for each repository of the initiative where
the default branch does not require the check, where the check has no source,
and where the GitHub App of Imbi cannot set commit statuses. Imbi looks again
each 10 minutes while a repository has a problem, and each 6 hours after. A
repository whose plugin cannot set commit statuses shows `unsupported`; Imbi
looks at it again each 6 hours.

Imbi checks only the default branch. A pull request to a different branch gets
the status, but GitHub waits for it only when a rule of that branch requires it.

When no gate needs the check and the repository does not require it, Imbi
stops to send it.

A merge queue tests a different commit, so it does not get the status. Do not
require the check in a merge queue.

#### Subtickets

Subtickets that a person makes follow the process too. The tickets that an
agent, a workflow step, or a swarm makes as a part of other work do not.

### Close an initiative

On the page of an initiative, click **Mark as done** when no ticket is
open, or **Cancel initiative**. Before a cancel, Imbi tells you how many
open tickets it closes. To keep a ticket, first move it to a different
initiative. **Make active** opens the initiative again.

An initiative is `active`, `done`, or `cancelled`. `open_tickets` and
`tickets` of the initiative give the number of its tickets:

```http
PUT /organizations/{org}/initiatives/{key}/status
```

```json
{"status": "cancelled", "open_tickets": 12}
```

- `done` needs `initiative:write`. While a ticket is open, the response is
  `409` with `open_tickets`.
- `cancelled` needs `initiative:cancel`. It closes each open ticket as
  cancelled, with the reason `initiative_cancelled`. Send the number of
  open tickets that you saw. If more are open, the response is `409` with
  the new number, and nothing changes.
- A ticket that an agent works on closes when its runner stops. A swarm
  run whose planner is in the initiative is cancelled too, and its
  tickets close with the reason `swarm_cancelled`.
- No ticket can join or reopen in an initiative that is not active. The
  response is `409` with `initiative_closed`.
- `active` makes the initiative active again. It opens no ticket.

### Dependencies and health

`PUT` and `DELETE` on `/organizations/{org}/initiatives/{key}/depends-on/{other}`
set what an initiative waits on. A cycle gives `409` with
`dependency_cycle`. `depends_on` of the initiative shows the status of each
one. Imbi does not stop work on an initiative that waits.

`health` is for an active initiative with a target date. It is `at_risk`
when the share of its tickets that are open is more than 20 points larger
than the share of the time that is left, or when the target date is past
and a ticket is open. Otherwise it is `on_track`.

### Documents of an initiative

`GET` and `POST` on `/organizations/{org}/initiatives/{key}/documents/`
list and make documents, such as a specification.

An initiative can also use a document that belongs to a project, to the
organization, or to another initiative. Link it with **Link a document**
on the **Documents** tab, or with **Link to an initiative** on the
document. The document then shows in both places, and each initiative
it is linked to shows as a chip on it. On the initiative's **Documents**
tab, **Delete** on a linked document only removes the link; the document
stays where it belongs. On the **Documents** tab of the project (or other
owner), **Delete** deletes the document, also when an initiative links it.

- `PUT /organizations/{org}/initiatives/{key}/documents/{document_id}`
  makes the link, and `DELETE` on the same path removes it. Both need
  `initiative:write`. Agents cannot call them.
- Each document in the API has `initiatives`: the initiatives that it is
  linked to.
- The prompt of an agent that works a ticket of the initiative lists the
  titles and ids of the initiative's documents, its own and linked, up to
  50. The agent reads one with `get_org_document`.

### The PM agent

Each organization can turn on its PM agent. It will plan the initiatives.
It is the `imbi-pm` service, not an agent on a runner (ADR 0040). It
returns proposals, and Imbi applies them. It cannot change anything
itself.

- Turn it on, and pause it, in **Settings** > **Order of work**, or with
  `PUT /organizations/{org}/pm-agent` and the body
  `{"enabled": true, "paused": false, "propose_only": true}`.
- **Propose only** makes each proposal wait for a person, whatever the
  approval setting of the initiative is. It is on for a new organization.
  An initiative with `auto_approve` on is the exception.
  An initiative also has `propose_only`, which only a person with
  `initiative:process` can change.
- The PM agent, its pause, and propose only are limits on agents. Only a
  person with `initiative:weights` can change them, and a change of
  propose only also needs `initiative:process`. Agents can read them.
- When paused, the PM agent does not wake. Tickets keep moving by the order
  of work and their processes.
- **Wakes:** when the PM agent is on, these changes wake it for an
  initiative: a ticket is created, closed, handed off, or given to another
  assignee; a move to another stage, also one that the PM agent made; a
  reply that is not from an agent; an answered request; a
  ticket moves into or out of the initiative; a change to the
  initiative; a report of a check that is not from the harness; a merge, a
  release, a deploy, or a rollback that Imbi saw for a ticket; a failed
  deployment; a new prerequisite, such as a bug; and a change to the text
  (the title or the content) of a
  document that is attached or linked to the initiative
  (`document.changed <id> v<version> <title>`). A change to the tags of
  a document only does not wake it. An initiative that is not active
  does not wake it. The first
  change makes a wake due in 5 minutes. A reply, a check, a move, a new
  prerequisite, or a merge, release, or deploy makes it due in 1 minute,
  because the ticket can be in the wrong stage. More changes before then
  only add their reason, up to 50.
- **Claims:** imbi-pm calls `POST /organizations/{org}/pm-agent/claims`
  and gets the oldest due wake, with the reasons, the guidance, the
  notes, the documents, and at most 100 open tickets. A document that a
  `document.changed` reason names also has its text, cut to 8,000
  characters. A wake also gives the level and target date, the actual
  and due share of the initiative in each pool over 7 days, the open
  ticket that the most open tickets wait on and who holds it, and the
  other active initiatives with the people who hold their open tickets.
  It gives the stages of the process, and for each open ticket its stage
  and when it last went back, the facts that are true, its last 3 comments that are not from agents
  (cut to 1,000 characters each), the last report of each of its checks,
  and its open prerequisites. It also gives the last 20 proposals and
  what became of each action, so the PM agent tries a failed move again.
  Imbi refuses a move or a question that already waits for a person.
  With no due wake, once in 24 hours, it gets the daily pass: all
  the active initiatives. It then calls
  `POST /organizations/{org}/pm-agent/claims/{id}/done`. Changes after the
  claim stay for the next wake. A claim that is not done in 10 minutes
  opens again. The routes need `initiative:plan`, and agents cannot call
  them.
- A ticket can be hidden: an analysis ticket that the PM agent sends to an
  agent, and the ticket of an agent approver. The ticket list, its counts and
  labels, To do, Waiting on Me, and the subtickets of a ticket do not show
  them. A direct link opens one. The ticket list with `hidden=true` shows
  only the hidden tickets: the **Hidden** view on the Tickets tab of the
  initiative uses it. The ticket numbers of an initiative do not
  count them, and an initiative can be done while one is open. Their cost
  counts toward the initiative.
- Each initiative has `notes`: what the PM agent keeps from one wake to the
  next. Only a person can change them. They are data, not instructions.
- **Proposals:** imbi-pm sends the actions of a claim with its done call.
  Imbi applies these kinds of action:
    - `create_ticket`: a ticket of work for the initiative, with its
      title, description, assignee (a person or an agent), projects,
      prerequisites, and the part of a spec that it serves. With no
      assignee, it goes to the team that owns all its projects. While the
      initiative waits on another active initiative, Imbi refuses it. The
      ticket starts in the first stage of
      [the process](#the-process-of-an-initiative), or in the `stage` of
      the action: for example, in `implementing` when another ticket has
      its design. It cannot start past a gate or past a fact that is not
      true yet.
    - `create_analysis_ticket`: work for an agent. The ticket is hidden,
      and it does not follow the process of the initiative. It has no
      projects: Imbi refuses one with projects, because an analysis only
      reads.
    - `change_ticket`: change the title, the description, the assignee
      of a ticket, or add prerequisites, as a person can through the
      ticket routes. The text of an agent ticket changes only before its
      agent claims it. While the initiative waits, Imbi refuses a change
      to an agent assignee, as for `create_ticket`. An analysis ticket
      does not go to a person.

      A new assignee in `change_ticket` assigns a ticket with no assignee
      (PRD G2) or hands it off (PRD G1), with the rules of the hand-off
      route. The reason is the note of the hand-off: the person reads it
      in To do. An agent ticket does not go to another agent. When a
      person takes an unassigned ticket after the PM agent read it, the
      action fails and the person keeps the ticket. The spending cap and
      a wait on another initiative stop agent work. At an open gate, the
      action fails unless the new assignee is the approver.
    - Availability (PRD G3): Imbi refuses a `create_ticket` or a
      `change_ticket` that gives a ticket to a person who is in time off
      today, in their time zone. Working hours only inform the PM agent:
      its wake gives the hours of each person who set them, and whether
      they work now. A person who did not set hours can work at any
      time. A person sets them in **Settings > Availability**. The
      hand-off route of people does not check them.
    - `move_ticket`: move a ticket from `from_stage` to another `stage` of
      [the process](#the-process-of-an-initiative). Who holds that stage
      gets the ticket, with the reason as the note. For example, a person
      writes in a comment that the change is broken in testing, and the
      PM agent sends the ticket back to `implementing`. It can also move
      a ticket forward past finished work. It cannot move a ticket past a
      gate or past a fact that is not true yet. The action fails while an
      agent works the ticket, and Imbi refuses it when the ticket left
      `from_stage`. After 3 moves back with nothing from a person on the
      ticket in between, a person decides. The spending cap and a wait on
      another initiative stop it when an agent holds or approves a stage.
    - `ask_person`: ask a question as a comment on the ticket, for example
      when a comment does not say what is wrong. The person who holds the
      ticket also gets it as the note in To do. Imbi refuses it while an
      agent holds the ticket. It fails while the last question of the PM
      agent has no answer.
    - `close_ticket`: close a person ticket as `superseded`, with the
      reason as its note. An agent ticket gets a cancel.
    - `rank_ticket`: put a ticket right after another ticket (`after`),
      or first. Imbi does not move a ticket that a person placed: the
      action fails, with the reason. A person's place holds until a
      person changes it.
    - `answer_request`: answer a question that an agent on a ticket of
      the initiative asks the PM agent (see
      [Who answers a request](#who-answers-a-request)), or give it to the
      person on the ticket with `to_person`. The PM agent cannot answer an
      approval request.
    - `state_conflict`: this initiative and another active initiative
      (`other`) need the same person or project (`need`). The action names
      the initiative that goes `first` and the `effect` on each target
      date. Imbi records a `conflict.stated` event on both initiatives.
      The order of work does not change: levels and shares make it.
    - `recommend_level`: Imbi never applies it. It stays in the log as
      `recommended`, for a person to read (PRD H1).

    A change, a move, a close, and a rank name a ticket of the initiative by its
    id, and `after` and each prerequisite of a change must be a ticket of
    the initiative too. Imbi refuses each other ticket, each other kind,
    and each action with a field that it does not know, such as an
    owner, and records why. The PM agent
    cannot change an approval or a limit, pass a gate, answer a request,
    or act as a person. Imbi checks each action again when it applies
    it, so a ticket that moved to another initiative after the proposal
    is refused.
- **Auto-approve:** with `auto_approve` on (**Auto-approve proposals** in
  the **PM agent** card), Imbi applies each proposal at once. The approver
  role, the approver agent, and propose only of the initiative and of the
  organization do not apply. The pause, the spending cap, the ticket
  limit, and the cadence still apply. It is off by default. Only a person
  with `initiative:process` can change it. A proposal that already waits
  continues to wait.
- **Approval:** set **Approver role** and **Approver agent** in the **PM
  agent** card on the **Settings** tab of the initiative. You need
  `initiative:process`. With no approver on the initiative and propose only off
  for the organization and the initiative,
  Imbi applies a proposal at once. Else the proposal waits. The person in
  the role that approves decides it. With no person in that role, or when
  only propose only or an agent approver holds it, a person with
  `initiative:process` decides. An agent approver does not decide yet.
  Accept with `POST .../initiatives/{key}/proposals/{id}/accept` and the
  body `{"cleared": [1]}` to skip the action at index 1, or reject with
  `POST .../proposals/{id}/reject`. Agents cannot call these routes.
  When imbi-api stops before it applies all the actions of an applied
  proposal, the sweep of the workflow runs applies the rest 5 minutes
  after the decision. One apply of a proposal runs at a time, and the
  key of each ticket prevents a second ticket, so a retry does not pass
  the ticket limit again.
- **Who is asked:** when a proposal waits, imbi-slackbot sends a direct
  message to one person: the person in the approver role, else the person
  in the `product-owner` role, else the person who made the initiative.
  The message has the summary, a link to the proposal, each action with
  every field that it sets, and a form to accept or reject all of it.
  When the message cannot show all of that in 2000 characters, it is only
  a notice with the link, and you decide in Imbi. To clear single actions, open the
  proposal in Imbi. When Slack refuses the direct
  message, it goes to the `slack_channel` of the initiative, if there is
  one. After the decision, in Slack or in Imbi, the message shows who
  decided, and the accepted actions that Imbi could not apply. The
  proposal is also in the **To do** list on Home of that person, when
  they have the permission to decide it. It is in order with the tickets,
  with the action **Decide** and the target of an answer.
- **The tickets:** the owner is the person in the `product-owner` role of
  the initiative, else the person who made the initiative. The service
  account of imbi-pm makes them, not a person. Imbi makes one ticket for
  the same action on the same version of the same spec document: the key
  is the initiative, the document, its version, the kind, and the part
  (or the title when there is no part). A ticket that a proposal makes
  does not wake the PM agent.
- **The decision log:** `GET .../initiatives/{key}/proposals` lists each
  proposal, newest first, with each action, its state, why Imbi refused
  it, the ticket that it made or changed, each value before and after
  (`changes`), who decided, and when. Each change also writes its own
  event on the ticket, by the service account of imbi-pm. The rows go with
  the initiative. `status=pending` (or `applied`, `rejected`) keeps one
  status. The **Decisions** tab of the initiative shows the log. Open a
  pending proposal there to clear actions, then accept or reject it.
- **Spending cap (PRD H6):** `spending_cap` of an initiative is a cap in US
  dollars on its agent cost: the cost of its tickets and `pm_cost`, the
  model cost of the wakes of the PM agent for it. No cap (`null`) is the
  default. At the cap, `cap_reached` is true, the initiative page shows
  **Cap reached** next to its health, and Imbi refuses each action that
  makes or starts agent work: a ticket for an agent, an analysis ticket,
  or a change to an agent assignee. A new ticket is agent work too when
  an agent holds or approves a stage of the process of the initiative.
  Other work for people still applies.
- **Ticket limit (PRD H7):** the PM agent can have at most `ticket_limit`
  open tickets in an initiative, with its analysis tickets. With no limit
  on the initiative, the limit of the organization applies:
  `ticket_limit` of `PUT /organizations/{org}/pm-agent`, 20 by default.
  Imbi refuses each new ticket over the limit.

- **Cadence:** `cadence` of an initiative limits the tickets that the PM
  agent creates in a day or a week, such as
  `{"limit": 1, "per": "day", "timezone": "America/New_York"}`. With no
  cadence (`null`, the default), there is no such limit. A period starts
  at midnight in the time zone, a week on Monday. The `create_ticket`
  actions that are pending or applied count; tickets of people and
  analysis tickets do not. Imbi refuses an action over the limit, and
  wakes the PM agent when the next period opens. An open ticket does not
  stop the next one. The ticket limit still applies.

  Only a person with `initiative:process` can change the cap, the
  cadence, the limits, the Slack channel of the digest, and the digest
  switch.
- **Status digest (PRD I4):** after the daily pass of the PM agent, Imbi
  posts a digest of each active initiative that has a `slack_channel` (a
  channel ID, such as `C0123456789`) and `daily_digest` on. It is on by
  default; turn it off to keep the channel and post nothing. The digest has the progress, the
  share of the starts in 7 days against the due share in each pool, the
  blocked tickets and who must act on them, the flags, and the agent
  cost. Imbi builds it from its own data, so it costs no model call.
  imbi-slackbot posts it: set `IMBI_INTERNAL_SLACKBOT_URL` on imbi-api,
  and invite the Imbi bot to the channel. Imbi logs a post that fails
  and does not send it again.

## Labels

A label groups tickets across projects. Imbi stores each label in one
form, so `api`, `API`, and `api-` are the same label:

- Letters become lowercase.
- Each run of spaces, underscores, and hyphens becomes one hyphen.
- Leading and trailing punctuation goes.

The label field suggests the labels that the organization has, most used
first, with their ticket count. A label that exists always wins over a new
one. Click a label on a ticket to see every ticket with that label, or
filter by **Label** on the Tickets page. More than one label filter
matches tickets that have all of them.

```http
GET /organizations/{org}/tickets/labels?q=ap
GET /organizations/{org}/tickets/?label=api&label=web
```

## The order of work

The backlog is the tickets that have not started (**Held**, **Queued**, and
**Open**): the **Queued** group on the Tickets page. Agent runners take
tickets in the same order that this group shows (ADR 0038):

1. Critical tickets (priority `urgent`), whatever their initiative.
2. The initiatives take turns. Each one gets a share of the starts: its
   weight divided by the weights of all the initiatives that have ready
   tickets. The weights are 1 for Low, 2 for Medium, and 4 for High. The
   tickets with no initiative take turns as one Medium initiative.
3. In an initiative: ranked tickets first, in rank order. Then the
   priority (high, normal, low), then the oldest.
4. Held tickets, and tickets whose agent is disabled, because they cannot
   start.

The agents of an organization are one pool, and the people of each team are
a pool. The initiatives take turns in each pool. A start is a ticket that a
runner takes, or a person ticket that moves from **Open** to
**In progress**. Only the first start counts: not a new claim after a lost
runner, and not a ticket that was blocked and continues. The start of a
Critical ticket does not use the share of its initiative. A list with
tickets of more than one pool keeps the order of each pool, and puts the
pools together by rank, then priority, then age.

A runner skips a ticket that it cannot run, for example because the agent is
at its task limit, and takes the next one. The **Queued** group does not show
this. When runners serve more than one organization, the organizations take
turns.

Set the weights, and the level of the tickets with no initiative, in
**Settings** > **Order of work**, or in `initiative_weights` of the
organization. This needs `initiative:weights`:

```http
PATCH /organizations/{org}
```

```json
[{"op": "replace", "path": "/initiative_weights",
  "value": {"low": 1, "medium": 2, "high": 4, "no_initiative": "medium"}}]
```

### Ticket board

The **Board** tab of an initiative and of a team shows the open tickets of
that initiative or team. It has one column for each value of the custom
field `stage`, and the column **No stage**. The tickets that a person
ranked are first, then the newest. To get the columns, add a [`Ticket` blueprint](blueprints.md) with a
property `stage` that has an `enum`.

To change the stage of a ticket, you need `ticket:manage`:

- **Mouse:** drag the card to a column.
- **Keyboard:** move the focus to the handle of the card and press Space.
  Press the left or the right arrow to choose the column, then Space to set
  it. Escape cancels.

If Imbi refuses the change, the card goes back and shows the reason.

### Numbers of an initiative

The **Numbers** tab of an initiative shows the last 7, 30, or 90 days:

- **Starts per day** in each pool that works on it, with the part that the
  initiative got and the part that its level gives it now. A Critical
  ticket does not use the share, so it does not count.
- **Tickets done per day**, by agents and by people.

It also shows the agent cost of the initiative, the 100 tickets that cost
the most, and the average time of a ticket in each **Stage**. The time in a
stage comes from the custom field `stage` of the tickets.

The list of initiatives shows the share of the agents for 30 days. The page
of a team shows how the starts of its people split. Imbi counts starts from
the release that adds these numbers, so the first days have none.

```http
GET /organizations/{org}/initiatives/{key}/numbers?days=30
GET /organizations/{org}/initiatives/pool-shares?team=platform&days=30
```

### Talk to the PM agent

The **PM** tab of an initiative runs the PM agent now and shows its
replies, the reasoning of the model, each failed model call, and each
proposal. A run needs `initiative:write`. A run with a message also needs
`initiative:process`. The message is direction for that run only, and it
is not added to the guidance. It stays in the conversation, where all who
can read the initiative see it. Only a person can call the route. An action
that you ask for is a proposal with the usual limits and approvals. A run
is refused when the PM agent is off or paused, or the initiative is not
active.

```http
GET /organizations/{org}/initiatives/{key}/pm-agent/runs
POST /organizations/{org}/initiatives/{key}/pm-agent/runs

{"message": "Audit the billing API next."}
```

At most 20 runs of an initiative can wait for an answer. Another run gets
a 409 until the PM agent answers.

### Targets of an initiative

A target names the projects that an initiative covers: all the projects of
one or more project types, or a list of projects. Archived projects are not covered.
Set it on the **Targets** tab of the initiative, or in `target`:

```json
[{"op": "replace", "path": "/target",
  "value": {"project_types": ["api", "consumer"]}}]
```

The **Targets** tab also shows how many covered projects are done. A project is
done when a ticket of the initiative for it closed as done, and no ticket
of the initiative for it is open. Each project also shows if its tickets
are open, if all of them closed and none as done, or if it has no ticket
yet. The PM agent gets the same numbers, and the projects with no ticket,
in the order of the project types of the target and then by name.

A stream can set `"repeat": true` in its target. When no covered project is
without a ticket and none has an open ticket, a new cycle starts at the next
wake of the PM agent. The coverage then counts only the tickets of the
current cycle.

With `swarm:run`, **Run a swarm** starts a run of a swarm over the target.
Each ticket of the run, the planner too, is in the initiative. The run then
counts toward the share, the cost, and the coverage of the initiative. A
ticket of the run that goes to a person stays in the initiative. To start
such a run from the API, give `initiative` in the body:

```http
GET /organizations/{org}/initiatives/{key}/coverage
POST /organizations/{org}/swarms/{slug}/runs
{"target": {"project_type": "api"}, "initiative": "CVE"}
```

### Work next

When nothing in **To do** is past its target, **Home** shows **Work next**:
the first ticket in the order of work that you can start. It is an open
ticket that you have, or an unassigned ticket of one of your teams or of no
team. **Take and start** gives it to you and starts it. Imbi gives you no
ticket that you did not take.

A parked ticket is not in **Work next**. A ticket with no initiative is there
only when it has a rank, because its owner must first decide to do it.

```http
GET /organizations/{org}/tickets/next
```

### To do targets

A target is the hours that a ticket can wait on a person before it is late.
A proposal of the PM agent that waits on a person uses the answer target.
The level of the ticket's initiative multiplies the target: High halves it,
Low doubles it, and Medium does not change it. Set the targets and the
factors in **Settings** > **Order of work**, or in `stage_targets` of the
organization:

```json
[{"op": "replace", "path": "/stage_targets/by_level",
  "value": {"low": 2, "medium": 1, "high": 0.5}}]
```

### Change the order

With `ticket:manage`, drag a ticket in the **Queued** group to set its rank.
A drop on the top half of a row puts the ticket before that row; on the
bottom half, after it. **Move to top** on the ticket's **Overview** does the
same without a drag. When you drop a ticket after an unranked ticket, the
unranked tickets above it get ranks too, so the order that you saw stays.

```http
POST /organizations/{org}/tickets/{short_id}/rank
```

```json
{"after": "T-12"}
```

`"after": null` puts the ticket first in its initiative. A rank does not
change the turns of the initiatives. When `after` is a ticket of another
initiative in the same pool, the ticket goes after the closest ticket above
`after` that is in its own initiative. The change writes a `rank.changed`
event.

The place that a person gives to a ticket stays until a person changes it.
An agent that tries to move the ticket gets `409` with `placed_by_person`.

### Why a ticket is where it is

```http
GET /organizations/{org}/tickets/{short_id}/place
```

| Field | Meaning |
|---|---|
| `pool` | `agents`, or `team` for a person ticket |
| `position` | The place in the pool, from 1. A ticket that a runner has is in the list, but does not count |
| `place` | The place among the tickets of the same initiative in the pool |
| `critical` | The ticket goes before the initiatives take turns |
| `level`, `weight` | The level of the initiative and its weight |
| `due_share` | The part of the starts that the initiative must get, from 0 to 1 |
| `actual_share` | The part of the starts in the pool that it got in the last 30 days |
| `waits_on` | The prerequisites that hold the ticket |
| `backlog_rank`, `rank_placed_by` | The rank, and who gave it: `person` or `agent` |

A ticket that started or is closed gives `409` with `not_in_backlog`.

## Triggers

The trigger of a ticket says what started it. It comes from the caller, not
from the request body.

| Trigger | Origin | Made by | Owner |
|---|---|---|---|
| Manual | `human` | A person: the UI, the API, or the Slack bot | That person |
| Schedule | `schedule` | The `imbi-scheduler` service account | The person accountable for the scheduled task |
| Webhook | `webhook` | The `imbi-gateway` service account | The person who last edited the webhook |
| Delegation | `ticket` (`task` before ADR 0028) | A parent ticket, when its agent calls a subagent | The owner of the parent ticket |

Any other service account gets `403`. The owner of a schedule or webhook
ticket must be an active user, a member of the organization, and hold
`ticket:create`.

A [workflow](workflows.md) `agent` step also makes tickets. The ticket keeps
the origin of the workflow run. The ticket page has a link to the run that
made the ticket (`workflow_run` in the API).

### Tickets that an agent owns

When no person started or caused a workflow run, the service account of the
agent owns the agent tickets that the run makes. The `owner` of such a ticket
is the slug of the service account, not an email. No person has the ticket:

- A request for input or approval goes to the Slack channel of the team, not
  to a direct message. See
  [Slack Bot](../slackbot/index.md#answer-a-ticket-that-needs-input).
- When the agent hands the ticket to its owner, or a ticket from a
  [Create ticket](workflows.md#create-ticket) step ends and needs a review,
  the ticket is unassigned. After two minutes, the bot tells the team
  channel, and a person clicks **Take** on the ticket.
- A handoff cannot use `return_step` (**Comes back to the owner to**).
- The agent can delegate to other agents only when its service account has
  `ticket:create`.

A person with `ticket:manage` can make a person the owner.

### Schedules

Use a scheduled task with an `api` target that posts to
`/tickets/`. The scheduled task must name the organization. See
[Scheduled Tasks](../scheduler/tasks.md#api). A retry of a run returns the
first ticket.

### Webhooks

Use the gateway action `create_agent_task` (**Create Agent Task from
Webhook**). Add a rule to the webhook at **Admin > \<organization\> Admin >
Webhooks**:

1. Click **Add Rule**.
2. Enter a **Filter Expression (CEL)**. See
   [Webhook Rule Filter Expressions](../gateway/webhook-filter-expressions.md).
3. Enter the **Handler** `gateway-actions#create_agent_task`.
4. Enter the **Handler Config (JSON)**:

    ```json
    {
      "agent_slug": "triage",
      "title_expression": "payload.issue.title",
      "description_expression": "payload.issue.body"
    }
    ```

    `title_expression` and `description_expression` are CEL expressions.
    For a fixed text, use a quoted CEL string. `custom_fields` is
    optional. It maps a custom field name to a CEL expression, for example
    `{"severity": "'sev2'", "repository": "payload.repository.name"}`.
    `initiative` is optional. It is the key of the initiative that each
    ticket joins, for example `CSL`. When that initiative is done or
    cancelled, the rule makes no ticket.
    `delivery_id_selector` is optional. It is a JSON pointer to the delivery id. The default is
    `/metadata/delivery_id`, the id that the integration reads from the
    request. See [Delivery ids](../gateway/index.md#delivery-ids).

5. Save the webhook.

The action makes one ticket for each matched project. A redelivery makes no
second ticket.

- The action runs only for a delivery with a verified signature. For
  GitHub, set the webhook secret to the secret of the GitHub hook.
- The action skips a delivery with no valid delivery id.
- The webhook text is not trusted. Imbi cuts the title to one line of 200
  characters. Imbi puts the text of the description after a fixed notice
  that tells the agent to treat it as data, not instructions.
- A webhook made before 2.38 has no owner. Edit and save it one time, or
  the action refuses it.

### Slack

Ask the Imbi Slack bot in plain words, for example: "@imbi create a task
to fix the issue in this thread and give it to mender". The bot finds the
agent, writes the title and the description from the thread, creates the
ticket, and replies with a link. You own the ticket. Your Slack user must map
to an Imbi user that has `ticket:create`.

The agent cannot read Slack. The bot puts what the agent needs in the
description.

!!! note
    An install with a CMS version of `imbi-slackbot/system` keeps that
    version. Add the **Agent Tasks** section of the packaged prompt to it.
    See [Prompts](prompts.md).

## The Tickets page

Click **Tickets** in the top bar. The page URL is `/tickets`. The page has
four groups:

| Group | Tickets |
|---|---|
| Human input required | Tickets with an open request, also paused tickets with an open request. The oldest request is first |
| Running | Running tickets, and paused tickets without an open request |
| Queued | The backlog: tickets that have not started, in the [order of work](#the-order-of-work) |
| Recently closed | Closed tickets, newest first |

- The page starts with **Assignee is Me**, so it shows only your tickets.
  To see all tickets, remove this filter. The browser tab keeps your filters;
  a new tab starts with **Assignee is Me** again. A link with filters uses
  its own filters. The address also has the search text and the grouping, so
  you can send a view of the list as a link.
- The filter field matches the title, the id, the agent, and the project.
  It searches only the tickets that the filters show.
- **State**, **Assignee**, **Owner**, **Agent**, **Initiative**, **Label**, and
  **Team** filter the list. Each custom field with a fixed set of values (an enum or a
  boolean) is also a filter.
- A ticket with a priority other than **Normal** shows its priority. A bug
  or a feature shows an icon for its type. A due date shows in amber when
  it is two days away or less, and in red when it is past.
- Each [summary field](blueprints.md#summary-fields) with a value shows
  as a chip after the priority, colored by its `color-map`.
- The page loads more tickets as you scroll. A count shown as `N+` can still
  grow.
- The page and the open ticket update without a reload.

### Group by workflow run

**Group by workflow run** (the layers button next to **Reveal in list**)
shows one row per unit of work instead of one row per ticket. A unit is
the tickets that one workflow run made, with their child tickets, or a
ticket that no run made, with its child tickets. The browser remembers the
choice.

- The filters pick the tickets, and the units are made from them.
- A unit is in the most urgent group of its tickets. For example, a run with
  one running ticket and three closed tickets is under **Running**.
- A unit row shows the subject of the run (a Jira key, for example) and the
  workflow, a bar for each ticket the run started (oldest first), and the
  number of tickets and child tickets.
- Click the arrow to list the tickets of the unit. Child tickets are
  indented; the last two show, with a button for the rest. **Open run**
  opens the run page.
- The footer shows the number of rows and the number of tickets in them.
- The API is `GET /organizations/{org}/tickets?group_by=run`; the counts and
  position endpoints take `group_by=run` too.

## Agent activity

A ticket row and the ticket header show an icon for what the agent does
now. Hover the icon to see the text. Person tickets and tickets that are not
active (queued, held, paused, or closed) show no icon.

| Icon | Activity | When |
|---|---|---|
| Activity (blue, pulses) | Working | The ticket is running and nothing below applies |
| Fork (blue) | Waiting on a subagent | The ticket is running and a child ticket is not closed |
| Shield with a question mark (amber) | Waiting on an approval | The ticket has an open approval request |
| Speech bubble with a question mark (amber) | Waiting on a person | The ticket has an open feedback request |
| Warning triangle (red) | Stalled | The ticket is running and its session sent no heartbeat in 60 seconds |

The API sends it as `agent_activity` on `GET /organizations/{org}/tickets`
and `GET /organizations/{org}/tickets/{id}`.

## Waiting on me

The **Tickets** item in the top bar shows the number of items that wait
on you. Click the hourglass on the Tickets page, or open
`/tickets/waiting`, to see them. The page has three lists:

| List | Items |
|---|---|
| Questions on your tickets | Open requests that have not expired, on the tickets that you own and that are not closed. Paused tickets are included |
| Assigned to you | Person tickets assigned to you that are not closed |
| Held: a prerequisite failed | Held tickets that you own with a gating prerequisite that closed with an outcome other than `done_*`, with those prerequisites |

The count is the number of items in the three lists. The API is
`GET /organizations/{org}/tickets/waiting`: it sends the count, and the
lists with `?lists=true`. A caller that is not a person gets a count of
`0`.

A ticket URL is `/tickets/<organization slug>/<short id>`. Add `/<tab>` to
open a tab. Old `/agents/tasks/...` URLs go to the new URL.

## Ticket detail

The header shows the id, the title, the priority (when it is not
**Normal**), the state, the agent, the project, the
trigger, the duration, and the cost. It also has a timeline of the phases
of the ticket.

- Hover the duration to see the turns, the model requests, the tool calls, the model time, the tool time, and the output speed.
- Hover the cost to see the share of the budget the ticket used, its tokens by kind (uncached input, cache read, cache write, and output), the cache hit rate, and the cost of each model when the ticket used more than one.

| Tab | What it shows |
|---|---|
| Overview | The description, the Markdown custom fields, the latest todo list, the owner, the priority, the team, the initiative, the custom fields, the budget, the cost, the tokens, the prompt version, and the outcome |
| Input required | The requests of the agent. See [Answer a request](#answer-a-request) |
| Activity | The events of the ticket, as a conversation, as a trajectory of every event, or as statistics for each turn. See [Read the activity](#read-the-activity) |
| Signals and checks | The latest report of each check, with its value, baseline, and verdict. The tab count shows the failing checks |
| Links | The projects, the related tickets, the pull requests, and the reference URLs of the ticket. The tab count is the total. See [Relations and associated projects](#relations-and-associated-projects) and [Links](#links) |

### Read the activity

The **Activity** tab shows the events of the ticket in three views. Pick a view with the switch at the start of the toolbar. The tab opens on the view you used last.

- The search field matches any text in the view and marks each match. It keeps its text when you switch views.
- The copy button copies the conversation loaded so far as Markdown, or the ticket and its events as JSON.

#### Conversation

The **Conversation** view shows the ticket as turns. A turn starts with a person's input, then the agent's work, then the agent's reply.

- The work of a turn folds under one line, such as **Worked for 37s**. Click the line to open or close it.
- Inside a turn, the work is grouped by kind, such as "ran 3 commands" or "read 2 files". A group with a failed or denied call is red.
- Each tool call shows the tool, a summary of its input, and its duration. Open a call to see its input and output. Bash calls show the command and output in a terminal pane, and Edit and Write calls show a diff.
- **Open in trajectory**, under an open call, opens the Trajectory view at that call.
- A subagent shows as a card: its description, its type, how many tools it called, its tokens and cost, and how long it ran, or **Running…** while it runs. Open the card to see what it was asked, its steps, and its answer, with **Open in trajectory**.
- Subagents that ran at the same time show under one **Ran N subagents in parallel** line, with their summed work time, tokens, and cost, and the time they took together.
- The line under a finished turn adds the subagents' share of its uncached tokens, such as **(18k in 7 subagents)**.
- An open request shows where the agent asked it, with its buttons.
- A change to the ticket, such as a new status, title, or assignee, shows as a short line. A change a person made shows who made it. A hand-off names its target, such as **Assigned to Tom K** or **Owner changed to Juan B**, with the note left with it. A hand-off that only sends the holder a note reads **Reminded** and the holder's name.
- **Compact**, **Standard**, and **Verbose** set how much work shows open. The browser remembers the choice.
- **Narrow** and **Wide** set the reading width. The browser remembers the choice.
- When another view shows an event in the conversation, the turn that holds it opens, scrolls into view, and flashes for a moment. A subagent's event shows in the turn of the call that started it.

#### Trajectory

The **Trajectory** view shows every event of the ticket as one row: a person's input, a model turn, a tool call, a subagent's call, or a system event.

- A change a person made, such as a reassignment, shows as **User** with the person's name, and a hand-off shows its target and its note. Changes by workflows and the system show as **System**.
- The strip at the top shows the Input, Model, and Tools lanes over time. A failed call is red. Click a block to select its row. The clock button switches between actual duration and equal widths, and the browser remembers the choice.
- A tinted box on the strip marks the rows that the table shows, and moves as you scroll or fold. A thin line marks the selected event.
- The fold buttons fold or unfold the turns, the tool calls, and the subagent calls. A greyed-out button has nothing to fold, and its tooltip says why. The browser remembers which fold buttons are on, and folds the new rows of a running ticket the same way.
- A subagent's call shows its description, its type, how many tools it called, its tokens, cost, and duration. Subagent calls of one model request that ran at the same time sit under a **N subagents in parallel** row with their wall time, work time, tokens, and cost.
- Click a row to open the inspector. Its tabs depend on the row: a tool call has **Summary**, **Payload**, **Result**, and **Timing**, a subagent's call adds **Usage** with its tokens and cost, and most rows have **Raw**, which shows the raw event. The selected row, or the row of the selected request, is tinted and outlined.
- **Show in conversation**, at the bottom of the inspector, opens the Conversation view at the turn that holds the event.
- A link that ends in `#e` and an event number opens the trajectory at that event, with its row in the middle of the list. Clicking a row inside the view selects it and leaves the list where it is.

#### Statistics

The **Statistics** view opens with a summary of the ticket, then shows one row for each turn, and a **Task total** row at the bottom.

- **Time** splits the ticket's time into model, subagents, tools, other, and **Idle**, the time no turn was running. Once the ticket closes, Time matches the duration in the header. Subagents that ran at the same time count once, and tool time counts only while no subagent ran.
- **Cost** splits the cost between the main agent and its subagents. **Tokens** counts every token, subagents included. **Context** shows the main agent's prompt size at each step.
- **Most expensive** and **Slowest** list the five steps or subagents that cost the most or ran the longest. Slowest leaves out steps that ran subagents and lists their subagents instead. Click an item to select its row in the table.
- Hover a column heading to see how it is counted.
- **Context** is the size of the prompt: uncached input, cache read, and cache write. **Cache** is the share of it served from the cache.
- **Output**, **Cost**, **Model** (model time), and **Tools** (tool time) come from the model requests. Hover a Model cell to see the output speed. The **Total** bar shows model time in purple, tool time in amber, and everything else in grey.
- Click a turn to show its steps, one for each model request. Under each step, its subagents show as rows with their own context, output, cache, cost, model time, and tools. The cost of a turn and of the task counts the subagents once.
- Click a row to select it. Double-click it, or use its trajectory button, to open the Trajectory view at that step or subagent.
- The speech-bubble button next to a turn opens the Conversation view at that turn.
- **Latest** shows the context of the last step of a turn, and **Cumulative** adds up its steps. The **±** button shows how much the context grew at each step. The browser remembers both choices.

Old links to the **Actions taken** and **Conversation** tabs open the Conversation view. Old links to the **Log** tab, and event links that end in `#e` and an event number, open the Trajectory view.

A ticket link without a tab opens the tab you used last.

### Pause, resume, cancel, reassign, and change the priority

You need `ticket:manage`. The controls do not show on a closed ticket.

- Click the pause button to pause the ticket. Click it again to resume.
- Click the cancel button, then click **Cancel ticket** in the dialog. You
  cannot resume a cancelled ticket. The API is
  `POST /organizations/{org}/tickets/{short_id}/cancel`.
- Click the reassign button, enter the email of the new owner, and click
  **Reassign**. The new owner must be a member of the organization.
- On the **Overview** tab, click a **Priority**. The API is
  `POST /organizations/{org}/tickets/{short_id}/priority` with
  `{"priority": "high"}`. The change writes a `priority.changed` event.

### Edit the title and the description

The owner and the assignee can edit them. Anyone else needs
`ticket:manage`. A closed ticket does not change.

- Click the pencil next to the title, change it, and click **Save**.
- On the **Overview** tab, click the pencil on the **Description** card,
  change the text, and click **Save**.

The API is `PATCH /organizations/{org}/tickets/{short_id}` with `title`,
`description`, or both. Each change writes a `title.changed` or
`description.changed` event with the old and the new text.

You can edit an agent ticket only before its agent claims it: while it is
`held` or `queued` and no runner has taken it. The agent works from the text that it read, so a later
edit returns `409` with `ticket_claimed`. Reply on the ticket to change
what the agent does.

### Reopen a closed ticket

The owner, the assignee, and people with `ticket:manage` can reopen a
closed ticket. Click **Reopen**, write why, and click **Reopen ticket**.
The API is `POST /organizations/{org}/tickets/{short_id}/reopen` with
`{"reason": "Still broken"}`.

- The outcome and the close time clear. The `reopened` event records the
  old outcome and the reason.
- A person ticket returns to `open`. An agent ticket returns to `queued`,
  and a runner starts a new session. The session history has the reason
  and the result of each earlier session: the last message that the
  agent wrote in it. The agent's reasoning and tool calls are not in the
  history.
- A reopen to an agent is checked as a handoff to an agent: you also
  need `ticket:create`, the owner must be able to make tickets, and the
  agent must be enabled. The ticket gets the agent version that the
  agent has now, and the task budget of the agent caps its budget. The
  task timeout counts from the first session after the reopen.
- The cost that the ticket spent stays. A ticket that closed on its
  budget runs out again at once when it reopens to an agent. Raise its
  budget or hand it off first.
- An agent ticket starts its own chain, also when an agent made it as a
  child of another ticket.
- To give the ticket a new assignee in the same request, add
  `"assignee_kind": "person", "assignee": "<email>"` or
  `"assignee_kind": "agent", "agent_slug": "<slug>"`.
- The log stays one log, also when it was archived.
- The request fails with 409 while a runner holds the chain of the
  ticket (`chain_pinned`), or while the workflow runs of its earlier
  changes have not all started (`triggers_pending`). Try again later.
- A ticket in an initiative that is done or cancelled does not reopen
  (409 `initiative_closed`).
- A ticket of a swarm run does not reopen (409 `swarm_ticket`), and its
  page shows no **Reopen**. Each action below makes a new ticket:
  - **Retry failed** on the run page, while the run is `running` or
    `finished` and has failed project runs. The API also accepts it
    while the run is `selecting`, but the page does not show it then.
  - **Resume** and **Re-run followup** on the page of one project run,
    while the run is `running` or `finished`. **Resume** needs a failed
    project run with a kept workspace that has not expired. **Re-run
    followup** needs a pull request and a followup stage.
  - **Resume** on the run page, while the run is `paused`. When the
    planner ticket closed on `spend_cap` or `model_not_configured`
    before the selection ended, the run paused. Fix the cause (raise
    the budget or configure the model), then resume the run: it makes a
    new planner ticket.
  - When a project ticket closed on `spend_cap` or
    `model_not_configured`, its project run ended and the run paused.
    Fix the cause, then **Resume** the run. The resume does not make a
    new ticket for that project. When the planner had not ended the
    selection, the resume sets the run to `selecting` and the page shows
    no **Retry failed**. Wait until the selection ends. When the run is
    `running` or `finished`, use **Retry failed** on the run page, or
    **Resume** on the page of the project run if its workspace is kept.
  - A `failed` or `cancelled` run has no such action; start a new run.
- The reopen is a status change (`closed` to `open` or `queued`), and
  a ticket that closes again is another close. Each one starts its own
  `ticket_state_changed` workflow runs.

## Answer a request

An agent can open two kinds of request. Each request moves the ticket to
**Needs input**.

- **Feedback**: a question. Click an option, or write an answer and click
  **Send answer**.
- **Approval**: approval for an action, for example a tool call that needs
  approval. Click **Approve** or **Reject**.

You need `ticket:resolve`. The request records who answered, when, and
from which channel.

- When another person answers first, the request closes in place and shows
  who answered.
- You cannot answer an expired request. A request expires only when the
  client that opened it set `expires_at`. Within about a minute of that
  time, Imbi marks the request **Expired** and closes its Slack form. An
  expired request does not keep the ticket in **Needs input**: the ticket
  changes as if the request was resolved.
- An approval covers the exact artifacts of the request. When the artifacts
  change, the agent opens a new request.

### Who answers a request

The setting **Agents answer requests** of an initiative is off by
default. Off, the person on the ticket answers each request of its agent,
as on a ticket with no initiative. A person with `initiative:process`
turns it on in the PM agent card of the initiative settings. On, the
approval setting of an active initiative says who answers the requests of
its agents (PRD H10):

| Approval setting | Who answers |
| --- | --- |
| An agent | That agent, on a hidden ticket that Imbi makes for it. Its result answers the request. When it returns `needs_person`, or its ticket closes with no answer (a cancel, a lost runner), the person in the role answers, else the person on the ticket. When the agent cannot answer (it is the agent of the ticket, it worked the ticket, or it cannot take work), the same people answer: Imbi never approves for it |
| A role | The person in the role. With nobody in the role, the person on the ticket |
| No agent and no role | An approval: Imbi approves it at once, as `imbi`. A question: the PM agent, with a proposal. With the PM agent off or paused, the person on the ticket |

A request that an agent or the PM agent answers is not in the To do list,
in **Waiting on me**, or in a Slack message of a person. A person with
`ticket:resolve` can still answer it on the ticket page.

An agent never answers its own request: the agent of the ticket, and an
agent that worked the ticket or one of its subtickets, is not its
approver, and Imbi refuses its answer. The request records the agent as
the one who answered (`resolved_by` is the agent id), and the
`request.resolved` event has the actor kind `agent`. A change of who
answers writes `request.rerouted`.

When the last open request is resolved or expires, a **Needs input** ticket
changes:

- A runner holds it: it goes to **Running**. A pause or a cancel applies
  when the runner reads it.
- No runner holds it: it goes to **Queued**, or to **Paused** when its
  control value is `pause`.

## Reply

The reply field shows at the bottom of the **Conversation** view of the
**Activity** tab. Write in the reply field. You need `ticket:manage`.

- **Reply** sends the text to the agent. The agent reads it at its next
  turn:
    - During a session, the harness sends the reply when the current turn
      ends, and the agent starts a new turn to read it. A reply that comes
      while the agent waits for a request answer or for background work
      goes with the next turn.
    - A reply that comes after the last turn ended, after a turn that
      failed, or while the ticket stops is not sent in this session. A
      later session of the ticket reads it in the ticket history.
- **Reply and hold** sends the text and pauses the ticket. Resume the ticket
  when the agent can go on.

On a closed ticket, **Reply** adds a comment to the ticket history, for
example a release or a verification note. The ticket stays closed and no
agent starts. If the ticket is reopened, its next session reads the comment
in the ticket history. A closed ticket has no **Reply and hold**.

A reply or an answer can be up to 64 KiB.

## Relations and associated projects

You need `ticket:manage` to change them. The owner of a ticket can also
move it under a parent.

The **Links** tab shows them in groups, with a filter for each type. One
field adds each type. The text that you enter decides the type:

| Text | Type |
|---|---|
| `https://…` | A pull request or a reference. See [Links](#links) |
| `T-…`, `CSLEAD-…` | A ticket |
| Other text | A project, by name or slug |

**Related tickets**: enter the ID of the ticket, select the relation, then
click **Link ticket**:

| Relation | Means |
|---|---|
| Requires | This ticket needs the other ticket first |
| Required by | The other ticket needs this ticket first |
| Parent | Move this ticket, with its descendants, under the other ticket |

A ticket cannot require itself.

**Gating dependencies**: a dependency is a link only, unless you select
**Gating** when you link the ticket. A gating prerequisite holds the dependent
ticket until the prerequisite closes with `done_acted` or
`done_nothing_to_act_on`.

- A `queued` ticket that gets an open gating prerequisite becomes `held`.
  The tab shows "Held: waiting on" and the prerequisites that hold it.
- A ticket that has started (not `queued` or `held`) refuses a gating
  prerequisite with `409` and `ticket_started`.
- A gate that makes a cycle of gates (the prerequisite waits, through
  gates, on the dependent) is refused with `409` and `gate_cycle`. No
  ticket in such a cycle could start. A plain link can make a cycle.
- When the last gating prerequisite closes with a `done_*` outcome, the
  dependent becomes `queued` (`paused` if a person paused it while it was
  held, `blocked` if it has an open request), in the same transaction as
  the close.
- When a gating prerequisite closes with another outcome, the dependent
  stays `held`. Cancel it, or remove the failed gate or make it a plain
  link. To use a replacement prerequisite, first remove or downgrade the
  failed gate, then add the replacement. A new prerequisite alone does not
  release the dependent. When you remove the last gate, or delete the
  prerequisite, the dependent is released.
- A held ticket refuses a harness session with `409` and `task_held`.
- Pause and resume change only the control value of a held ticket. Cancel
  closes it.

With the API: `PUT /organizations/{org}/tickets/{short_id}/requires/{prerequisite}`
with `{"gates": true}`. A request without `gates`, or with `false`, makes
an existing gate a plain link.

**Parent tickets**: a ticket can have one parent in its organization. A
ticket that an agent makes from its own ticket starts with that ticket as
its parent. A root ticket and its descendants are one piece of work, and
the owner of the root is accountable for it. The tab shows the parent, the
children, and the tree: its root and how many of its tickets are open.

- To move a ticket, enter the ID of the new parent and select **Parent**.
  To make it a root, unlink its **Parent** row. With `ticket:manage`, you
  can also unlink a **Child** row, which makes the child a root.
- Holders of `ticket:manage` can move a ticket. The owner of the ticket
  can also move it in the UI or with the API.
- A move that makes a ticket its own ancestor gets `409` with
  `parent_cycle`.
- Open and closed tickets can move. A move changes no status, assignee,
  dependency, or chain. The ticket gets a `parent.changed` event.
- When you delete a ticket, its children become roots.
- An agent step of a workflow can make its task under a ticket, with
  `parent_ticket` (see [Workflows](workflows.md#parent-ticket)). The run
  still owns that task. The parent gets a `child.created` event.

With the API: `PUT /organizations/{org}/tickets/{short_id}/parent` with
`{"parent": "T-5"}`, or `{"parent": null}` to make the ticket a root.

**Associated projects**: enter the name or the slug of a project, select
the project, then click **Link project**. The oldest project is first. You can remove each project, also a project that
you set when you made the ticket. A deleted project shows its slug and "No
longer available". You can still remove it.

A secret grant that lists projects applies to a ticket only when the grant
lists all the projects of the ticket. The GitHub token of a ticket covers the
verified repositories of all its projects. The repositories must be in one
GitHub App installation.

When the log of a closed ticket moves to the archive, its relations and
projects cannot change.

## Links

A ticket has a list of links: the pull requests that an agent opened, and
reference URLs that people add. Each link has a URL (`http` or `https`), an
optional title, and a kind, `pull_request` or `reference`. A ticket has
each URL one time.

- A running agent adds a link with the `add_link` tool.
- A person with `ticket:manage` adds and removes links on the ticket page,
  or with the API:

```text
GET    /organizations/{org}/tickets/{id}/links
POST   /organizations/{org}/tickets/{id}/links   {"url": "https://...", "title": "Runbook", "kind": "reference"}
DELETE /organizations/{org}/tickets/{id}/links?url=https://...
```

A new link writes `link.added`, and a removal writes `link.removed`. A
repeat of a URL that the ticket has returns `200` and changes nothing.

The list gives each pull request its `state`: `open`, `draft`, `merged`, or
`closed`. The ticket page shows it as a badge. The state comes from the last
sync of the pull request. It is `null`, with no badge, when no project of the
organization synced the pull request.

A ticket also lists the links of its descendants: a child ticket works
for its parent, so a pull request that an agent opens on a child is the
parent's too. Each URL is listed once, from the closest ticket that has
it. A descendant's link has `via`, the short id of the descendant, and
the ticket page shows the child ticket it comes from. The API removes only
the ticket's own links; the ticket page removes a descendant's link from the
descendant. The pull requests
of `Get ticket` and of the To do list, and the ticket keys of the
`Deployment recorded` and `Release recorded` triggers, follow the same
rule.

## Attachments

A ticket has a list of attached files. Imbi keeps the content in the S3
bucket and serves it through the API. The key of a file is
`organizations/{org_id}/tickets/{id}/attachments/{attachment}/{filename}`,
where `{id}` is the ticket id, such as `T-1000`.

- The owner, the assignee, and a person with `ticket:manage` attach and
  remove files on the **Attachments** tab, or with the API.
- A person with `ticket:read` opens and downloads them.
- An agent with `ticket:read` lists and reads the files. An agent cannot
  attach a file.

```text
GET    /organizations/{org}/tickets/{id}/attachments
POST   /organizations/{org}/tickets/{id}/attachments   (multipart form, field "file")
GET    /organizations/{org}/tickets/{id}/attachments/{attachment}
DELETE /organizations/{org}/tickets/{id}/attachments/{attachment}
```

A file can be of any type, up to `S3_MAX_FILE_SIZE` (50 MiB by default).
`S3_ALLOWED_CONTENT_TYPES` does not apply to attachments. A JPEG, PNG, GIF,
WebP, or PDF file opens in the browser. Every other type downloads, so a
file cannot run script in Imbi.

A new file writes `attachment.added`, and a removal writes
`attachment.removed`. When the log of a closed ticket moves to the archive,
its files cannot change. When a ticket is deleted, its files cannot be read,
and the `orphan-purge` maintenance operation deletes them after
`IMBI_PURGE_GRACE_DAYS`.

## Budgets

The budget of a ticket is a hard limit in USD.

- It defaults to the **Task budget** of the agent.
- A create can set a lower budget, never a higher one. A higher budget
  returns `422`.
- With no budget on the ticket or the agent, the ticket has no limit.

The runner reports the tokens of each model call. Imbi calculates the cost
from the prices in [AI Models](ai-models.md), including cache reads and
writes. When the cost goes over the budget, Imbi closes the ticket with
`exceeded_ceiling` and the reason `budget`. A model with no price counts as
$0.

The monthly cost cap of an agent is different. It only gives warnings. See
[Usage](agents.md#usage).
