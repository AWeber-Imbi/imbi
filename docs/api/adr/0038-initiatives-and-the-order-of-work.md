# ADR 0038: Initiatives and the Order of Work

Date: 2026-12-16

## Status

Proposed

Related: [ADR 0028](0028-tasks-become-tickets.md) (tickets),
[ADR 0022](0022-agent-harness-and-secrets-broker.md) (runners and claims),
[ADR 0039](0039-initiative-processes-and-gates.md) (processes), and
[ADR 0040](0040-pm-agent.md) (the PM agent).

## Context

Imbi orders work by the priority of a ticket, then by its age. Nothing
records which body of work a ticket serves, or which body of work matters
more:

- A runner takes the queued ticket with the highest priority, then the
  oldest. It ignores the order that people set in the backlog.
- If each ticket of one effort is high priority, the other efforts wait
  until that effort has no more tickets.
- Agents can make tickets faster than people can rank them, so an order
  that people keep by hand does not stay correct.

The order must give more capacity to the work that matters more. It must
not stop the rest.

## Decision

### Initiatives

An **initiative** is a named body of work in one organization that tickets
belong to. A ticket belongs to one initiative or to none.

- An initiative has a **level**: Low, Medium, or High. Each level has a
  **weight**, 1, 2, and 4 by default. The organization sets the weights. A
  weight is more than zero, and Imbi refuses other values.
- An initiative is **bounded**, with an end and a target date, or it is a
  **stream** that does not end.
- The list is flat. An initiative has no parent.
- The people in the roles of an initiative hold the same roles on its
  tickets, unless a ticket sets its own.

The PostgreSQL row is the source of truth, because the claim query must
join it. The graph holds a node with the id, the key, and the name, so that
documents can attach to an initiative as they do to other entities.

### Shares count starts

Initiatives compete for the workers of a **pool**. Each one gets a
**share** of the starts in that pool: its weight divided by the weights of
all the initiatives that have ready work there. A start is a ticket that a
worker takes. Work is ready when a worker in the pool can take it.

Each initiative has a counter in each pool. A start adds `1 / weight` to
the counter, and the initiative with the lowest counter goes next. The rules
for ties and for an initiative that joins or returns are in the code and its
tests. They must give these results, when no Critical ticket waits and a
worker can take the tickets:

- Initiatives that have ready work all the time get their shares.
- An initiative gets no credit for the time that it had no ready work. The
  starts that it took while others waited still count when it returns.
- An initiative that waits gets its next start within a limit that depends
  only on the weights of the initiatives that wait with it. This is true
  however many initiatives join, leave, or return.

A Critical ticket goes before all others, whatever its initiative. Its
start does not change a counter, so it does not use the initiative's share.
Critical is the new label of the `urgent` priority. The stored value does
not change.

### All agents are one pool

The agents of an organization are one pool, because they share runners.
Each team's people are a pool of their own.

The limits that exist stay. A ticket is skipped while its agent is at its
task limit, or while the runner does not have a label that the agent
requires. The runner then takes the next ticket that it can run. It does not
stay idle to keep the shares exact. When runners serve more than one
organization, the organizations take turns.

### One order for everyone

One calculation gives the order of the agent queue, the team backlogs, and
the lists of each person. Inside an initiative, Critical tickets go first.
The order of the others is the backlog rank, then priority, then age. A
place that a person gives to a ticket holds until a person changes it.

Imbi can explain the place of each ticket: its level, its place in the
initiative, the due share, the actual share, and who placed it.

The child tickets of a chain are not in this order. The runner that holds
the chain works them oldest first, as today, because they delay no other
ticket. The start of the root ticket counts for the share, and the starts of
its children do not.

### Tickets with no initiative

They compete in each pool as if they were one more initiative. Its level
is Medium, and the organization can change it.

## Consequences

- An initiative with ready work always gets starts from the workers that can
  take its tickets, unless Critical tickets take all of them. Critical has
  no limit, so people must use it rarely.
- With weights of 4, 4, and 2 and one worker, a simulation of 10,000 starts
  gave 40%, 40%, and 20%.
- Runners follow the backlog order, which they ignore today. This changes
  the agent queue of each organization, also with no initiatives.
- The claim does more work. Claims run one at a time already, so the
  counters are exact, but the claim must stay fast.
- An initiative that frequently has no ready work gets less than its share,
  because it gets no credit for that time. The PM agent or a person must keep
  tickets ready.
- A share is a part of the starts and not of the time. An initiative with
  long tickets uses more runner time than its share.
- Automatic agent work with no initiative is one Medium group. It can wait
  longer than today when the runners are busy. From 2 to 16 December 2026,
  less than 3% of agent tickets waited for more than one minute.

## Alternatives Considered

- **Share the work in progress, not the starts.** A pool with one or two
  places never took a ticket from the lower level in the simulation.
- **Strict order by level.** Low work never starts while High work is
  ready.
- **One pool for each agent.** Something must then choose between agents.
  When agents take turns, a High and a Low initiative on two agents get 50%
  each, not 80% and 20%. When the agent with the oldest next ticket goes
  first, an agent whose next ticket is always new never starts.
- **An epic as a ticket type.** A parent ticket closes, has an assignee,
  and goes through the queue. An initiative does none of these.
- **An initiative as a graph node only.** The claim would need a graph
  query each time that a runner asks for work.
