# Agent Runtime

This page shows how an agent task goes from its definition to its
outcome. It names the parts and links to the pages that give the detail.
For the contract, see
[ADR 0020](../api/adr/0020-agent-task-contract.md). For the runner and
the secrets broker, see
[ADR 0022](../api/adr/0022-agent-harness-and-secrets-broker.md).

```mermaid
flowchart TD
    subgraph define[1. Definition]
        AG[Agent version] --- PR[CMS prompt version] --- MC[AI model catalog] --- PC[Base configuration]
    end
    subgraph start[2. Task creation]
        H[Person: UI, API, Slack bot] ~~~ SC[imbi-scheduler] ~~~ GW[imbi-gateway] ~~~ WF[imbi-workflows]
    end
    Q[(Queued task in Postgres)]
    D[3. Claim: chain pin and lease]
    subgraph pod[4. Runner pod]
        R[runner: Agent SDK, model proxy, relay, PreToolUse policy] <-->|socket| X[executor: clone, run_with_secret]
    end
    SB[5. Secrets broker]
    EV[6. Events and usage]
    OUT[7. Outcome: workflow step, Operations Log, inbox]
    start --> Q
    define --> Q
    Q --> D
    D -->|bundle and tokens| R
    R -->|model calls| LLM[Anthropic API or LiteLLM]
    R -->|Imbi tools| MCP[imbi-mcp, then imbi-api]
    R -->|relayed plugin tools| PMCP[Plugin MCP servers]
    R -->|resolution: handle| SB
    X -->|materialize and release| SB
    R --> EV
    EV --> IG[Iggy] --> IC[iggy-connect] --> CH[(ClickHouse)]
    EV --> OUT
```

## 1. Definition

An **agent** is a node in the graph of one organization. It has an owner
team, tools, plugins, subagents, and limits. Each save writes an agent
version. Imbi also makes a service account for the agent. See
[Agents](../admin/agents.md).

The system prompt, the model, and the model parameters are a prompt in
the [prompt CMS](../admin/prompts.md): `agents/<org>.<agent>@stable`. The
agent version records the prompt version. The model comes from the
[AI model catalog](../admin/ai-models.md). The catalog also gives the
prices that Imbi uses to calculate the cost.

Each organization has one **base configuration**: the permission mode,
the sandbox, the allowed and denied tools, the hooks, and the plugin
marketplaces. An agent can only
make it stricter.

## 2. Task creation

A task is a row in the `tickets` schema in Postgres. It starts as
`queued`. When Imbi creates it, Imbi pins the agent version, the prompt
version, and the base configuration version. A later change to the agent
does not change a task that exists.

| Origin | Made by |
|---|---|
| `human` | A person in the UI, with the API, or through the Slack bot |
| `schedule` | imbi-scheduler, from a scheduled task with an `api` target |
| `webhook` | imbi-gateway, from the `create_agent_task` action. The delivery must have a verified signature |
| `ticket` | A parent ticket, when its agent delegates to a subagent (`task` in rows from before 2.56.0) |

A workflow `agent` step also makes a task. The task keeps the origin of
the workflow run. imbi-workflows reads the task until it closes, then
continues the run. See [Tickets](../admin/tickets.md#triggers)
and [Workflows](../admin/workflows.md).

## 3. Dispatch and leases

Runners pull work. imbi-api does not push it.

1. A runner registers with the pool credential. It gets a runner
   credential and an executor credential.
2. It long-polls `POST /harness/runners/{id}/claim`. imbi-api gives it the
   next queued task in the
   [order of work](../admin/tickets.md#the-order-of-work) that it can
   run: the agent is enabled and under its `max_concurrent_tasks`, the
   pool serves the organization, and the runner has every label that the
   agent requires.
3. The claim pins the **chain** (the root task and its child tasks) to
   the runner, in one attempt. The response holds the task, the identity
   bundle, an agent token, and an agent API token.
4. The runner heartbeats. Each heartbeat renews the 60 second lease and
   the agent API tokens.

The identity bundle comes only from the pinned versions. It has the
rendered system prompt, the model, the merged configuration, the
repository to clone, the subagents, and the secret references that the
grants allow.

When a lease expires, the lease sweep marks the runner lost and moves the
chain to `fencing` with the next attempt. The agent tokens of the old
attempt stop at once. The sweep releases the runner's secrets. If that
fails, the chain is `stuck` and the sweep tries again. After 120 seconds
of grace, the chain goes back to the queue. See
[Agent Runners](../deployment/agent-runners.md).

## 4. The runner pod

A runner pod has two containers from the `imbi-harness` image:

| Container | What it does |
|---|---|
| `runner` | Runs the Claude Agent SDK and the CLI. Holds the tokens, the model proxy, and the relay. Writes the task events |
| `executor` | Holds the executor credential. Clones repositories, and runs `run_with_secret` commands |

The model and its tools run as the unprivileged `agent` user. The `agent`
user cannot read the tokens, the executor socket, or the other
container. The runner holds one chain, then removes the workspace and
exits.

The runner has these parts:

- **Model proxy.** One loopback proxy for each task. The CLI gets the
  proxy address and a placeholder key. The proxy adds the real model key
  and forwards only `POST /v1/messages` and
  `POST /v1/messages/count_tokens` to the upstream (the Anthropic API or a
  LiteLLM gateway). It reads the token usage of each response. When the
  budget is spent, it refuses the next call. A vendor access token from
  workload identity federation (the broker marks it `bearer`) goes in
  `Authorization: Bearer`, not in `x-api-key`. The runner gets a new token
  before the old one expires, and after a `401` it gets a new token and
  sends the call again one time.
- **Imbi relay.** The runner is the MCP client of imbi-mcp. It calls with
  the agent API token, which the model never sees. The model gets only
  the Imbi tools that the agent's tool map has. imbi-api checks the
  permissions of the agent's service account on each call. See
  [Agent API tokens](security.md#agent-api-tokens).
- **Default tools.** Every agent has a set of read-only Imbi tools:
  projects and their relationships, search, documents, tickets, the
  project operations log, pull requests, drift, environments, releases,
  deployments, and components. `DEFAULT_ROUTES` in
  `imbi.api.agent_tools` lists their routes. imbi-api adds them to the
  tool map of the bundle, so the runner and the tool call check see
  them. A tool map entry for a default tool sets its configuration
  (for example approval). An agent cannot turn a default tool off.
- **Memory tool.** When the definition of the agent turns memory on
  ([ADR 0036](../api/adr/0036-agent-memory.md)), the runner adds a memory
  block to the first message, as untrusted text, and gives the model the
  `memory` tool. imbi-api checks the paths and sets the trust of each
  line. The runner sends the version and the id of the file that the
  model saw last, so an edit of a file that changed is refused. An edit
  is also refused when a slug change puts another file at the path.
- **Other MCP servers.** An agent gets other MCP servers only from the
  plugins of its marketplaces. The MCP servers in Admin › Assistant are
  for the assistant only. The CLI connects to a plugin's server itself,
  unless the agent turns the server off or gives it secrets.
- **Plugin relay.** When an agent maps the header variables of a
  plugin's `http` or `sse` server to secrets, the runner removes the
  server from its copy of the plugin and connects to it instead
  ([ADR 0031](../api/adr/0031-plugin-mcp-server-credentials.md)). It
  resolves each secret with the purpose `mcp_header` and fills the
  headers on each request, so a renewed secret applies to the open
  session. It sends the secrets only over HTTPS to the origin that the
  agent's entry records, and refuses a redirect to another origin. It
  goes through the egress proxy like the CLI, and trusts the
  `extraCaCerts` bundle. The CLI gets the server as the in-process
  server `plugin:<plugin>:<server>`, so its tools keep the names
  `mcp__plugin_<plugin>_<server>__<tool>`, and the plugin's allow rule
  and the tool policy apply to them. The relay keeps one session for
  each server. When the server drops it, the failed call returns an
  error and is not sent again, and the next call opens a new session.
  Each call has the time limit and stop of the Imbi relay. The tool
  descriptions, schemas, and results reach the model as the server sent
  them, as from a server that the CLI connects to itself, with each
  secret value removed. A server
  that fails a check, whose secret Imbi refuses, or that does not
  answer is left out with a task warning, and the CLI does not get it
  either.
- **PreToolUse policy.** A hook checks each tool call before the CLI runs
  it:
    1. A built-in tool must be in the allowed tools of the merged
       configuration. An MCP tool must be in the agent's tool map. The
       opt-in built-in tools `Skill` and `Agent` are in the allowed tools
       only when the agent's tool map has `builtin.Skill` or
       `builtin.Agent`. When the organization sets `allowed_tools`, the
       list must also name the tool (`Skill`, or `Agent` or its earlier
       name `Task`); an unset `allowed_tools` does not block them.
    2. An `environment` argument must not name a blocked environment.
    3. A tool with approval set opens a request, and the task waits for a
       person (`blocked`). A tool in `approval_tools` also needs approval
       when no person started the task.
    4. imbi-api counts the call against its rate limit.

  The model's `Bash` runs as the CLI's uid. The `agent` uid cannot read
  the CLI binary, so the kernel starts the CLI as not dumpable: `Bash`
  cannot open the CLI's stdio pipes through `/proc/<pid>/fd`, read its
  memory, or ptrace it (#1460). As a second check, the runner sends an
  MCP tool call to the harness tools, the relay, or a plugin relay only
  if the hook passed a call of the same tool with the same arguments.
  Each passed call is used one time. So each MCP tool call gets the
  policy, approval, and rate limit checks.
- **Subagents and background work.** The runner sets
  `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`, so a subagent of `Agent` and
  a `Bash` command run in the foreground: the result comes back in the
  turn that started them. If a subagent or workflow still runs in the
  background, a `success` result ends only the turn. The runner keeps
  the session open until each background task ends and the CLI gives its
  result to the agent in a new turn. An error result, the task timeout,
  the budget, and a cancel end the wait.

## 5. Secrets broker

The runner never gets a secret value from imbi-api directly:

1. The runner asks for a resolution with its agent token
   (`POST /harness/secret-resolutions`). imbi-api takes the organization,
   agent, project, task, and runner from the token and the chain. A grant
   must allow the request. imbi-api returns a single-use handle.
2. The runner sends the handle to the executor on the local socket.
3. The executor materializes it with the executor credential
   (`POST /harness/executor/secret-materializations`), just before it runs
   the command.
4. The executor releases the resolution after the command. Imbi also
   releases all resolutions of a task when the task closes, and of a
   runner when its lease expires.

The runner's own setup secrets use the same path, with the purposes
`model_inference`, `workspace_checkout`, `marketplace_fetch`, and
`mcp_header`. The executor gives them to the runner on a file
descriptor, never to a model command. See [Secrets](../admin/secrets.md) and
[Secrets broker](security.md#secrets-broker).

## 6. Events and usage

The runner opens a session on the task and calls the task routes under
`/organizations/{org}/tickets/{short_id}/`: `sessions`, `events`,
`usage`, `requests`, and `outcome`. It redacts each payload before it
sends it.

imbi-api writes each change and its event in one Postgres transaction.
After the commit, it publishes the event to the Iggy topic
`tickets` of the stream `ticket_events`, and each usage row to the topic
`agent_tasks` of the stream `agent_usage`. iggy-connect writes them to the ClickHouse tables of
the same names. If a publish fails, the archive sweep publishes the row
again. When ClickHouse has all the events of a closed task, the sweep
deletes them from Postgres.

Each usage report returns the task state. When the cost is over the
budget, imbi-api closes the task with `exceeded_ceiling`, and the runner
stops the SDK. The **Reports > Agent Usage** report reads `agent_usage`.

## 7. Outcome

The agent reports its outcome with the `report_outcome` tool. The runner
sets the outcome and closes the task. When the agent ends a turn
without a report, the runner asks it once, in one more turn, to call
`report_outcome`. When that turn ends without a report too, the runner
sets `failed_external` with the reason `no_outcome_reported`. A report never changes the outcome of a run that
the SDK ended with an error (for example `partial_capped`). An agent
that calls `hand_off` instead gives the ticket to a person: imbi-api
closes the session in the same write, and the ticket gets no outcome
(see [Hand off a ticket](../admin/tickets.md#hand-off-a-ticket)). For a
closed task:

- The change hooks release the secrets of the task, and start the runs
  of the matching workflow `ticket_state_changed` triggers. The trigger
  runs also start when a ticket is created or changes to another status.
  If a hook fails, a sweep does its work again. The transaction that
  makes the change writes a `trigger_outbox` row when the organization
  has an active `ticket_state_changed` trigger, and the sweep retries
  until the runs start and the row is deleted.
- A workflow `agent` step that waits on the task continues.
- The task inbox shows the result. See
  [Outcomes](../admin/tickets.md#outcomes).

When every task of the chain is closed, the runner finishes and exits.
The pool starts a clean pod.
