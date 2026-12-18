# ADR 0041: Ticket Prefixes

Date: 2026-12-17

## Status

Proposed

Related: [ADR 0028](0028-tasks-become-tickets.md) (tickets) and
[ADR 0038](0038-initiatives-and-the-order-of-work.md) (initiatives).

## Context

Each ticket has an id such as `T-21345`. One counter for each organization
gives the number, and agents and webhooks make most of the tickets. The id
says nothing about the work, and the few tickets that people read have high
numbers with no pattern.

People put ids in titles, branches, and messages, so an id must never
change and must never name two tickets.

## Decision

A ticket gets a prefix and a number when it is made, and keeps them for
life, also when it joins, leaves, or changes initiative. Each prefix has its
own counter in each organization. The first rule that matches gives the
prefix:

| # | The ticket | Prefix |
|---|---|---|
| 1 | Is made by a swarm run | `SWARM` |
| 2 | Is made under another ticket | `T` |
| 3 | Is made in an initiative | The key of the initiative |
| 4 | Is made for a team that has a key | The key of the team |
| 5 | Is made by a person, for a person or for nobody, on projects that one team owns, and the team has a key | The key of that team |
| 6 | Is made by a person, for a person or for nobody | `IMBI` |
| 7 | Is another ticket | `T` |

- Rules 5 and 6 do not apply to schedules, webhooks, workflows, and service
  accounts. Their tickets are `T`, unless their configuration names a team
  or an initiative.
- A key has 2 to 10 letters and digits, and starts with a letter. `T`,
  `SWARM`, and `IMBI` are reserved. The other keys are unique among the
  initiatives and the teams of an organization.
- A key cannot change after a ticket uses it. If the team is deleted, its
  used key stays reserved, so an id never names two tickets.
- Tickets from before this decision keep their ids. `T` continues its count.

### A team key is optional

A team has no key until someone sets one. Imbi does not make a key from the
slug of the team. Teams often have the same short name in Imbi and in Jira,
so a key from the slug would give two meanings to ids such as `PSE-12`, and
such an id cannot be corrected later.

### Text that looks like an id

Other trackers use the same form as a ticket id. Imbi reads ids in the title
and the branch of a pull request, and keeps only those that are tickets of
the organization.

This does not help when a key is also the key of a project in another
tracker. Then one text can name a ticket in each. The person who sets a key
must prevent this.

## Consequences

- The id tells which initiative or team a ticket is from. It does not tell
  where the ticket is now: a ticket that moves keeps its first prefix.
- A tool that expects `T-<n>` must accept other prefixes, for example a
  GitHub autolink reference.
- Tickets of one initiative take turns on one counter row while they are
  made, as all tickets of an organization did before.

## Alternatives

- **One counter for all prefixes.** Ids stay unique by number, but the
  numbers stay high and have gaps.
- **Change the id when a ticket moves, and redirect the old one.** The id
  would always tell the current initiative. But branches, commits, and
  messages keep the old id.
- **A key for each team from its slug.** No setup is necessary, but the keys
  can be the same as keys in Jira.
