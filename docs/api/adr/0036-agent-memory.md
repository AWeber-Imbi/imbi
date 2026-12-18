# ADR 0036: Agent Memory

Date: 2026-12-01

## Status

Accepted

## Context

Every agent session starts with what its ticket says and nothing else.
Imbi has no place to keep what an agent, a workflow, or a person learns
between sessions:

- A notifier needs to know that a person does not want Slack messages
  after 6pm, and which nudges it held for that person's morning
  summary. Today it can keep neither.
- The code-change agents find the same project facts again on each
  run: how to run the tests, which repository holds the schema, who
  releases the project.
- People say things once in Slack ("I am out until the 12th", "add me
  as reviewer on billing tickets"), and no agent sees them again.

A ticket keeps its own history, and since #889 a reopened ticket's
session reads its earlier sessions. Nothing keeps knowledge about a
person, a project, a team, or the organization.

Imbi already has pieces that memory can use: org scoping on every
entity, ticket roles that name people, the harness MCP tools that
agents call, and the `public.embeddings` pgvector table with the
configured embedding model.

## Decision

### A folder of markdown files for each subject

A **memory** is a folder of markdown files about one subject. Each file
in it is a **memory file** about one topic. The paths are:

| Folder | About | Example files |
|---|---|---|
| `people/<email>/` | A person | `preferences.md`, `time-off.md` |
| `projects/<slug>/` | A project | `how-to-test.md`, `releases.md` |
| `teams/<slug>/` | A team | `ownership.md`, `conventions.md` |
| `org/` | The organization | `glossary.md` |
| `agents/<agent>/` | An agent's own working files | `held/<email>.md` |

Every folder belongs to one organization. Nothing crosses
organizations. Tickets get no folder: a ticket's history already holds
what its sessions learned.

People and agents use these paths. Imbi stores the id of the project, team,
or agent in place of its slug, so a new slug keeps the memory, and a new
project that gets an old slug does not.

The `orphan-purge` operation removes the memory of a deleted project, team,
or agent after its grace period. A user delete removes the memory of that
person at once, because a new account can have the same email.

Each folder has an `index.md` that Imbi builds from the title and
description of each file. No one edits it, so it is always current.

There is no limit on the number of files. A file can have 256 Ki characters,
which is a technical limit and far more than a topic needs. The index and a
limit on the memory block keep a session's context small (see Reading).

Memory files are data, not instructions. Agents read them as quoted
context, as they read ticket comments.

### The files use the Open Knowledge Format

Memory files follow the
[Open Knowledge Format](https://github.com/open-knowledge-format/open-knowledge-format/blob/main/SPEC.md)
(OKF) 0.3: markdown with YAML frontmatter. The memory of one organization
is one OKF bundle.

- Imbi requires `type` and `description`. `type` is the kind of the file,
  such as `Preference`, `Playbook`, or `Reference`. `description` is one
  sentence, and the index shows it. `title`, `tags`, and `stale_after` are
  optional. An edit that leaves frontmatter that is not valid is refused.
- After its `stale_after` time, a file stays, and the index marks it as
  stale. A reader must check it before use.
- The revisions are the source of truth for the author and the trust. Imbi
  adds `generated` and `x-imbi-trust` when it exports a file, and gives them
  to other readers beside the text. It ignores these keys and `verified` in an edit, because an
  agent could otherwise say that a person confirmed its text.
- Imbi can export the memory of an organization, or one folder, as a bundle.
  The permissions for a read apply.

OKF is before version 1.0, and a minor version can break it. Imbi writes one
version, names it in `okf_version`, and changes it only by decision. The
tables do not depend on the format.

### The path decides who can edit

| File | Who can edit |
|---|---|
| `people/<email>/preferences.md` | Only that person, or an agent that writes the person's own words from the current turn. Imbi checks the turn's author. |
| Other files in a subject folder | Agents, workflows, and people with `memory:write` |
| `agents/<agent>/` | Only that agent, and administrators |
| `index.md` | No one. Imbi builds it. |

A line can end with `(until <date>)`. A nightly sweep removes lines
whose date has passed.

### Every edit is a revision

Each edit writes a revision with the author, the source (a person, an
agent session with its agent and ticket, or a workflow run with its
workflow and node), the trust of the source, and the result. Imbi
calculates the diff from the revision before. Imbi sets the trust, never
the agent:

- `person`: the person the file is about wrote it, directly or through
  an agent that relays their words.
- `member`: another person in the organization, or a workflow run that
  a person started, when the step's text is literal in the workflow.
- `agent`: an agent wrote it from its own work.
- `external`: it came from a webhook run or other outside text.

Edits take effect at once. There is no confirmation step. People see
every revision on the Memory tab and revert the ones they disagree
with. A write must name the version it read; a stale write gets `409`.

Each line has the trust of the edit that wrote it, and the trust of a file
is the lowest trust of its lines. An agent that changes an `external` line
does not raise its trust.

A revert undoes one revision and keeps later edits of other lines. When a
later edit changed the same lines, the revert gets `409`. A delete is also
a revision, so a person can revert it.

### Reading

When an agent session starts, the harness adds a memory block to the
agent's context. It holds:

- the `index.md` of each relevant folder: the ticket's owner,
  assignee, and role holders; its projects and team; `org/`; and the
  agent's own folder for those subjects
- the full `preferences.md` of each of those people

The block has a size limit. When its content is larger, Imbi cuts the
longest indexes first, and cuts a `preferences.md` only when no index
remains to cut. The block says which files are cut, and tells the agent to
read a cut `preferences.md` in full before it contacts that person.

The agent reads other files when it needs them. Lines from an
`external` revision are marked in the block and never reach a
`preferences.md`.

Agents use one harness tool, `memory`, whose commands follow
Anthropic's memory tool, which Claude models already use: `view` (a
file or a folder listing), `create`, `str_replace`, `insert`, `delete`,
plus `search`. `search` matches free text against chunks of every file
the agent can read, filtered by path. It matches by meaning and by exact
words, and combines the two results. An embedding model can miss an exact
name, such as a ticket id, a host, or a function. Each command that writes
makes one revision.

When `create` or `insert` adds text that is similar to text in another
file that the agent can read, the result names that file. The write still
takes effect. The agent decides whether to merge the two.

### Workflows, the Slack bot, and the UI

- Two workflow steps, `memory_read` (a file, a listing, or a search)
  and `memory_edit` (the same commands as the tool). A run that a
  person started writes with trust `member` when the step's text is
  literal; templated text and all other runs write with `external`.
- A tool for the Slack bot's assistant. "Remember that I am out
  Friday" edits the speaker's own folder with trust `person`. The bot
  and the assistant already get a tool for each imbi-api operation, as
  the person who asks, so the memory API is this tool.
- A Memory tab on every person, project, team, and organization page:
  the files, edit in place, the history with the author and trust of
  each revision, and revert.
- An API under `/organizations/{org}/memory` to list, read, write,
  and revert files and to list revisions.

### Which agents use memory

An agent uses memory only when its definition turns it on. The
definition names the paths the agent can read and write. An agent
that has memory turned on reads the indexes and preferences of its
ticket's people and projects by default. Writing to subject folders is
a separate setting.

### Permissions

New permissions `memory:read`, `memory:write`, and `memory:admin`. A
person can always read their own folder, edit their `preferences.md`,
and revert any revision in their own folder, without these
permissions.

### Secrets

An edit is refused when the file that results contains text that looks like
a credential (a token, a key, a password). Imbi checks the full file and not
only the new text, because an edit can complete a credential that is already
there in part. Memory does not redact the text, so that the author
knows that the secret was not stored.

The check lives in `imbi.common.redact`, beside the patterns that scrub log
lines, but it is stricter about what is a credential. Those patterns can
also redact prose: "basic usage" becomes "basic [redacted]". That is safe
for a log line, but here it would refuse a correct edit. The check matches
a known token prefix, a private key, and a value of any length that is
assigned to a credential name, such as `password: hunter2`. Prose that only
names a credential must pass. The refusal says which text matched, so that
the author can write it in a different way.

The check cannot find each secret. Agents are told not to write secrets to
memory, and an administrator can remove a file with all its revisions.

### Storage

Two PostgreSQL tables:

- `memory.files`: organization, path, content, version, updated_at,
  unique on organization and path. Imbi builds `index.md` from these
  rows and does not store it.
- `memory.revisions`: file, version, content, author, source, trust, at.
  A revision keeps the full content, because a revert and a diff then need
  no other revision. The files are small.

Imbi splits each file into chunks and stores them in
`public.embeddings` under a new node label. It rebuilds them on each
edit, so `search` uses the configured embedding model. The match by exact
words uses PostgreSQL full text search on the same chunks.

`search` compares the question with each chunk that the caller can read,
and does not use the HNSW index. The index finds the nearest chunks of the
full table first, and a filter after it can leave none. An organization
with more than about 100,000 chunks needs an index.

## Consequences

- Agents keep knowledge about people, projects, teams, and the
  organization between sessions, and people can see, change, and
  revert all of it.
- A notifier can respect a person's working hours from their
  preferences and hold messages for a summary in its own folder, so
  Imbi needs no separate quiet hours or notification rules feature.
  Handoff messages do not go through memory.
- With no limit on size, long files are possible. The index and the limit
  on the memory block keep the session context small. Agents are told to
  add to the file for a topic instead of starting a new one and to merge
  files that overlap.
- An agent can write something wrong into a subject file. It shows on
  the Memory tab with the agent and ticket that wrote it, and a person
  can revert it.
- A set of questions with known answers measures `search`. A change to the
  chunks, the model, or the ranking must not make its result worse.
- The harness, the Slack bot, and the UI change. Agents that do not
  turn memory on see no change.

## Alternatives Considered

- **One record for each fact.** Separate records need deduplication,
  limits, and eviction, and agents write near-duplicates. Files per
  topic group related knowledge, and agents already edit markdown
  well.
- **Markdown with no frontmatter.** It is simpler, and OKF costs some tokens
  in each file. But the index then depends on the first line of a file, a
  whole file cannot become stale, and other tools cannot read the export.
- **OKF files in a git repository.** Git gives history and review. But the
  rule for who can edit depends on the path, and memory contains personal
  data that must be removable.
- **One file for each subject.** Imbi would have to parse headings to
  protect the preferences part, two agents would edit the same file at
  the same time, and a long file would have to be cut to fit a
  session. Separate files avoid all three.
- **Confirmation before an agent's edit takes effect.** A review queue
  that no one works stops memory from being useful. Every edit is
  visible and can be reverted instead.
- **Quiet hours and notification rules as their own features.** They
  would copy HandoffBee's settings one to one. A person's preferences
  in memory, read by the notifier, cover the same need with less to
  build.
- **An existing memory server, such as
  [agentmemory](https://github.com/rohitg00/agentmemory).** Version 0.9.37
  permits one writer process for each store, and Imbi runs more than one API
  process. It has its own store and access file, so permissions, backups,
  and the deletion of an organization would be separate from Imbi. It
  stores passages of what agents do and say, not pages for each subject
  that people read and edit. This ADR uses its mix of word and meaning search and its hint
  for similar text.
- **ClickHouse.** Memory files are small, change often, and are read
  when each session starts. PostgreSQL fits that use.
