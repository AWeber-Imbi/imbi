# ADR 0039: Initiative Processes and Gates

Date: 2026-12-16

## Status

Proposed

Related: [ADR 0038](0038-initiatives-and-the-order-of-work.md)
(initiatives), [ADR 0021](0021-workflow-contract.md) (workflows),
[ADR 0017](0017-autonomous-deployment-principals.md) (deploys by autonomous
principals), and [ADR 0040](0040-pm-agent.md) (the PM agent).

## Context

The stage of a ticket says where it is in delivery. Today workflows move
it. In production, seven workflows with 166 steps move the tickets of one
delivery flow. Three problems follow:

- **Nothing owns the flow.** The rules are spread over the workflows. Two
  of them can act on one ticket, and one finds that the other moved it.
- **An approval is only a convention.** A workflow can ask a person, but
  nothing stops another workflow, an agent, or a person who moves the
  ticket past that step. The `default` role can change any ticket.
- **A ticket does not hold its change.** Deploys start by project. An
  automatic deploy can ship a change while its ticket waits for a person.

Some teams want work to go from a spec to production with no person in the
loop. Other teams, and some steps, must have a person. Both must use the
same engine, and a required person must not be something that an agent can
decide to skip.

## Decision

### A process is guidance and a table of stages

Each initiative has a **process** with two parts:

- **Guidance:** plain language that tells agents how to do the work. It
  replaces the base prompt of the organization for the initiative's
  tickets. Imbi does not enforce it.
- **Stages:** an ordered table. Each stage has a holder and one exit. Imbi
  enforces it.

The holder is an agent, a team, a role on the initiative, or Imbi. The
exit is one of three:

| Exit | The ticket moves on when |
| --- | --- |
| Decision | The approver says yes. A no sends it to the stage that the table names |
| Fact | Imbi sees that something occurred, such as a merge or a deploy |
| Finished work | The holder reports that the work is done |

Imbi moves the ticket. One function changes the stage and the assignee and
records the event in one transaction. Workflows can still react to a
change of stage, but they do not own the flow.

The table moves a ticket when its stage ends. The PM agent (ADR 0040)
handles what the table cannot see, such as a comment that says that the
change is broken. It can ask Imbi to send a ticket back, or to move it on
past finished work. Imbi checks the move against the table, so a gate and a
fact hold for the PM agent too.

### Approval is an option, and it is hard where it is set

A stage with the exit Decision is a **gate**. Its approver is an agent, a
role, or an agent that can pass the decision to a role. When the approver is
nobody, the stage has no gate, and Imbi moves the ticket on as if the
decision were yes. The same setting applies to proposals (ADR
0040) and to the requests of agents.

For each gate:

- No person, agent, or workflow moves the ticket past it, and nothing
  closes the ticket as done, without the decision. A person can always
  cancel a ticket. The one exception is a fact from outside Imbi (see
  [Facts are always recorded](#facts-are-always-recorded)).
- The agent that did the work cannot approve it.
- No timeout is a yes.
- Only a person can weaken it. Imbi refuses each change by an agent, a
  workflow, or a service account to the approver, the exit, or the place of a
  gate, and each change that lets a ticket go around the gate.

When the approver is a role, only a person who holds that role can decide.
An agent, a workflow, and a service account are refused, whatever
permissions they have. If nobody holds the role, the ticket waits and Imbi
shows a flag.

An administrator who is a person can **override** a gate. An override is a
separate action and needs a reason. Imbi records it as an override, not as
an approval by the role.

### A gate stops the action

A required approval also controls the action that it covers:

- **Deploy.** Imbi refuses each deploy, promotion, and publish that would
  ship the ticket's change to the environment, whoever starts it. The
  approval is for one commit. A rollback to a version that was live before
  is permitted.
- **Merge.** Imbi reports a check on the pull request. The repository must
  require that check, because GitHub controls the merge. Imbi shows a
  warning when a repository does not require it.

This is not a Blocker. Each principal that can deploy can also resolve a
blocker, and that includes agents.

### An environment can require approval

A gate covers only the changes that Imbi can connect to a ticket. An
environment can therefore require an approval for each deploy to it, with or
without a ticket. The environment names the team whose members can approve.
The setting is off by default, and only a person can change it.

The rules for a gate with a role as its approver apply: the approval is for
one commit, only a person can give it, an administrator can override it, and
a rollback to a version that was live before does not need it.
When one person may give both the approval of the gate and the approval of
the environment, one decision gives both.

### Facts are always recorded

A change can merge or deploy outside Imbi. The stage then shows what
occurred, and the decision stays open on the ticket. Imbi shows that the
gate was skipped, and the ticket cannot close as done until the approver
decides or an administrator overrides.

### The path can end in production

Imbi itself can promote a ticket's change when the stage before is done.
The controls of ADR 0017 and the release periods apply. An agent then
checks the health of the new version. An unhealthy version rolls back, and
the ticket goes back with the findings. After a set number of failures the
ticket stops and Imbi shows a flag.

The last stage is live in production for a project that deploys, released
for a project that releases, and merged for the others.

## Consequences

- One engine serves both kinds of work. To add a person to a flow, or to
  remove one, change the approver of a stage.
- A person can trust a required approval for each action that Imbi controls.
  Only an administrator can go around it there, and the record shows who did
  and why.
- Work stops when no person in the role answers. This is intended.
- Imbi must know which tickets a deploy contains. It uses the pull requests
  that are linked to a ticket. A gate does not hold a change with no link to
  its ticket. The rule on the environment does.
- Imbi does not deploy a new version to an environment that requires
  approval without a person. A rollback, or a deploy from outside Imbi, can
  reach it.
- Imbi cannot refuse a merge in a repository that does not require its
  check, or a deploy that does not go through Imbi.
- The stages of a ticket in a process come from the table, not from the
  `Ticket` blueprint.
- An emergency fix needs its approval or an override. A rollback needs
  neither.

## Alternatives Considered

- **Guidance only.** Agents usually obey a prompt. Usually is not
  sufficient for an approval.
- **Keep the flow in workflows.** The workflow engine has no approval step,
  its runs have a time limit, and nothing stops a second workflow.
- **Gates only, with no stages.** A gate that refuses each change of stage
  makes the stage wrong when code is already merged or deployed.
- **Always require a person before production.** Projects deploy with no
  person today, and some initiatives want that for the full path.
- **Use a Blocker for a missing approval.** An agent can resolve it.
- **No override for administrators.** An urgent fix then waits when nobody in
  the role answers.
- **Let an administrator give the approval of the role.** The record then
  does not show that the role did not decide.
- **Refuse each change with no linked ticket.** Many changes have no ticket
  today, and most environments do not need this.
