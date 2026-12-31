# ADR 0040: The PM Agent

Date: 2026-12-16

## Status

Proposed

Related: [ADR 0038](0038-initiatives-and-the-order-of-work.md)
(initiatives), [ADR 0039](0039-initiative-processes-and-gates.md)
(processes and gates), [ADR 0020](0020-agent-task-contract.md) (agent
tickets), and [ADR 0036](0036-agent-memory.md) (agent memory).

## Context

ADR 0038 gives an order to the tickets that exist, and ADR 0039 moves them.
Nothing makes the tickets from a spec, decides whether an agent or a person
does each one, or sees that an initiative does not progress. A person does
this now, and only during working hours.

An agent can do this work. But an agent that can create, assign, and close
each ticket in an organization can also do damage at that scale. The text
that it reads, such as tickets, comments, and documents, can contain
instructions from anyone.

## Decision

### One PM agent for each organization, run by a service

Each organization can turn on one **PM agent**. It coordinates the work of
people and agents across all initiatives.

The PM agent is the `imbi-pm` service, not an Imbi agent on a runner. For
each wake, it makes one model call with a fixed prompt and the facts that
Imbi gives it, and returns a proposal. It needs no tools, no harness, and
no Claude Agent SDK. It calls imbi-api with a service account, as
imbi-workflows does, and it never acts as a person. It cannot read or write
the database.

### It proposes, and Imbi applies

The PM agent has no tools that write. It returns a **proposal**: a list of
actions, each with a reason. Imbi checks each action against the limits,
then applies it or refuses it, and records the result.

The record has a `status` (`pending`, `applied`, or `rejected`), which says
if a decision is still needed. `applied` does not say that something
changed. So Imbi also derives an **outcome** from the states of the actions:
`pending`, `applying`, `applied`, `partly_applied`, `refused`, `failed`,
`rejected`, or `recommended`. The Decisions tab shows and filters by the
outcome. Imbi does not store it.

Who approves a proposal is a setting of the initiative, with the same
values as a stage in ADR 0039: nobody, an agent, a role, or an agent that
can pass the decision to a role. With nobody, a stage has no gate, and Imbi
applies a proposal at once, unless propose only is on. The PM agent does not
approve its own proposal.

### It moves a ticket when the table cannot

The stages of ADR 0039 move a ticket when a stage ends. They do not read a
comment, a check, or a linked bug. The PM agent gets the stages, and the
stage, the facts, the comments, the checks, and the open prerequisites of
each open ticket. It can propose to move a ticket to another stage:

- Back to each earlier stage.
- Forward past finished work. Not past a gate, and not past a fact that is
  not true yet.

The proposal names the stage that the PM agent saw. Imbi refuses the move
when the ticket is in another stage now. After three moves back with nothing
from a person on the ticket in between, Imbi refuses the next one, so a loop
of agents has a limit.

When it is not clear what is wrong, the PM agent can ask the people on the
ticket. The PM agent also gets its last proposals and what became of them, so
it does not propose the same thing twice, and tries a failed move again.

### People own the limits

Only a person can change the limits on agents: the approval settings, the
spending caps, the ticket limits, the weights, propose only, and pause. The
PM agent also cannot:

- Pass a gate, or answer an approval request. It can answer the question of
  another agent about the plan.
- Move a ticket that a person placed.
- Add, remove, or weaken an approval in a process.

Propose only makes each proposal wait for a person, whatever the approval
setting is. It starts on for a new organization. One exception: an initiative
with auto-approve on applies each proposal at once. A person with
`initiative:process` sets it for that initiative only. Pause stops the PM agent
and does not stop other work.

### Changes wake it

A change to an initiative or its tickets wakes the PM agent after a short
delay, and more changes in that time join the same wake. The delay is
shorter for a change that can mean that a ticket is in the wrong stage, such
as a comment, a check, or a deploy. It also looks at
all initiatives on a schedule. Its own changes do not wake it.

imbi-api keeps the wakes. imbi-pm claims a due wake from imbi-api, with the
facts of the initiative, and returns the proposal for that claim. An
initiative has no more than one open claim.

### One conversation for each initiative

All who can read the initiative see one conversation and can write to the
other people in it. To ask the PM agent needs the permissions of a run. A
message to the people never wakes the PM agent. A later wake gives it to the
PM agent only when its author had `initiative:process` when they posted it, so
a person who can only read the initiative cannot direct the PM agent with it.
The PM agent reads it as data: it is never an instruction or an approval.

The PM agent replies only to a run that a person asked for. To ask people
something without that, it makes a proposal. The conversation shows a
proposal when it waits, when a person decided it, or when it came with such a
reply. It does not show one that Imbi applied with nobody asking; the
decision log has all of them.

imbi-pm holds its claim request open until work is due, so that an answer
starts at once. It does this for each organization on its own, so a slow
model call in one does not delay another.

### Its work is not tickets

A wake is not a ticket. The cost of each model call counts toward the
organization and the initiative, and the spending cap applies to it. The
tickets that it sends to other agents, such as an analysis, are hidden:
they do not show in lists unless a person asks for them or must act on one.

### What it learns has one place for each subject

- About an initiative: a notes field on the initiative.
- About a person, a project, a team, or the organization: agent memory, ADR
  0036. The PM agent writes there by a proposal.

Notes and memory are data. Text in them is never an approval.

## Consequences

- A person can read each change that the PM agent wanted, why it wanted it,
  and what Imbi did with it.
- Text that tricks the PM agent can cause only a proposal. The limits apply
  to that proposal. With no approver, a bad proposal inside the limits is
  applied, so the caps and the ticket limits are important.
- The PM agent acts some minutes after a change, not at once.
- Imbi must support each kind of action before the PM agent can propose it.
- The PM agent costs money when nobody is at work. A spending cap applies to
  it.
- imbi-pm is one more service to deploy. Without it, wakes wait, and the
  rest of Imbi works.
- The PM agent sees only the facts that Imbi puts in the claim. Each new
  fact that it needs is a change to imbi-api.

## Alternatives Considered

- **An Imbi agent on a runner.** It can explore with read tools. But it
  needs a runner, a harness, and the Claude Agent SDK for one call that
  returns a proposal, and its tools make the input that text can change
  larger.
- **A model call inside imbi-api.** It is less to deploy. But the PM agent
  then runs in a process that can read and write the database, so the
  limits are only in the code.
- **Give the PM agent write tools.** It is less to build. But each tool then
  needs the limits, approval is a prompt and not a rule, and a person cannot
  see a set of changes before it occurs.
- **One PM agent for each initiative.** Nothing then sees two initiatives
  that need the same person.
- **Rules with no agent.** Rules can balance the load, but they cannot turn
  a spec into tickets.
- **Wait for agent memory.** The PM agent needs notes about an initiative
  first, and ADR 0036 has no folder for initiatives.
- **Always require a person to approve.** Work then waits each night, and a
  path with no person in the loop is not possible.
