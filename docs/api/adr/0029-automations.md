# ADR 0029: Swarms

Date: 2026-11-16

## Status

Accepted

Renamed on 2026-12-01: the feature is **Swarm**, and one definition is
a swarm. Earlier text called it an "automation". The `imbi-automations`
CLI, its package, and its branch and pull request names do not change.

Revised on 2026-12-01 for model selection at claim, spend caps, model
drivers, plugins, MCP servers, built-in prompts, token purposes, and
organization scope. The agent no longer gives the model or MCP
servers. It still gives the default task budget.

Revised on 2026-12-01 for the execution contract: the cost limit of a
run, the record of external writes and branch heads in the API, and
the dry-run answer of a write.

Related: [ADR 0020](0020-agent-task-contract.md) (agent tasks; a project
run is an agent task), [ADR 0021](0021-workflow-contract.md) (workflows;
one new step), [ADR 0022](0022-agent-harness-and-secrets-broker.md)
(harness and secrets broker; a second engine and new token purposes),
[ADR 0028](0028-tasks-become-tickets.md) (accepted; read "agent task"
below as "ticket").

## Context

`imbi-automations` is a CLI that applies one definition to many
projects. A definition is a directory with a `workflow.toml` file and
its prompt and template files. For each selected project the CLI checks
conditions, clones the repository, runs an ordered list of actions,
commits, and opens a pull request or pushes.

The CLI runs on a laptop. This has four costs:

1. A run uses the tokens of one person: GitHub, Imbi, the model
   provider, and Jira.
2. There is no record of a run. The result is terminal output.
3. A run for all projects holds a laptop for hours.
4. Only a person who has the CLI, the configuration, and the tokens can
   start a run.

Imbi has the parts to run this work on the server. The harness (ADR
0022) runs agent tasks in pods, with a clone of the project repository,
a GitHub App for each agent, a secrets broker, a model proxy with a
budget, and an event log. The workflow engine (ADR 0021) has triggers.

The owner of the platform decided the following on 2026-11-16:

- A swarm selects any number of projects, as the CLI does.
- The scope of behavior is the scope of the CLI. No action type and no
  stage is removed.
- The server reads `workflow.toml` directories as they are.
- The engine code moves into this repository. The CLI becomes a client
  of the server.
- Credentials reach the engine through a broker. The engine holds no
  token.

## Decision

Add **swarms**: a new entity whose definition is a `workflow.toml`
directory, a second engine in the harness that runs the moved
`imbi-automations` code, and runs that fan out to one agent task for
each selected project.

### Swarm and its versions

A swarm is organization-scoped. It has a slug, a name, a
description, an owner team, an agent, an origin (`imbi` or a source),
and versions.

- The slug rule is that of the CLI: the directory name in lower case,
  with `_` changed to `-`. The branch name
  `imbi-automations/<slug>` uses it.
- The agent gives the identity of each run: the GitHub App binding, the
  pool labels, and its plugins. It gives no model and no MCP servers.
- The budget of each project run and of the planner is the
  `AgentSettings.task_budget` of the agent, as for each agent task of
  ADR 0020. The model proxy refuses a call when it is spent.
- The `plugins` section of the definition is added to the plugins of
  the agent and the default plugins of the organization. Validation
  refuses a marketplace that is not in the `allowed_marketplaces` of
  the organization, as for agents. Each plugin is pinned to a
  marketplace commit.
- Validation refuses the `mcp_servers` section. Agents have no MCP
  servers; a plugin can bring them.
- The swarm, its agent, its owner team, and its source are in one
  organization. Each table below has the organization id, and the
  slug is unique in an organization.

Storage is Postgres, for both origins:

| Table            | Content                                                                                                                                             |
| ---------------- | --------------------------------------------------------------------------------------------------------------------------------------------------- |
| `swarms`         | The fields above, and the active version                                                                                                            |
| `swarm_versions` | Number, state (`draft`, `active`, `retired`), the definition as JSON, creator, activator. A sourced version also has commit SHA, path, and tree SHA |
| `swarm_files`    | One row for each other file of a version that Imbi owns: path, content, hash                                                                        |
| `swarm_sources`  | Repository URL, ref, path, head SHA, sync time, sync error                                                                                          |

- The definition JSON is the content of `workflow.toml` after
  validation with the engine models. It is the one form for the API,
  the editor, the activation diff, and the runner.
- A swarm that a person makes in the UI has one draft version.
  Each save validates the definition and writes the draft. Activation
  makes the draft a numbered version that does not change. The next
  edit starts a new draft. A run names one version.
- The files of a sourced version stay in git. The runner fetches them
  at the commit SHA, as it fetches a marketplace.
- `workflow.toml` text is made from the JSON for display and for
  export.
- Limits: 1 MiB for a file and 10 MiB for a version.

### Sources

A source is a git repository that Imbi syncs swarm directories
from. It uses the marketplace sync code (`RepositoryReader`).

- A sync reads the tree at the head SHA and finds each
  `<dir>/workflow.toml`. It saves a new version when the git tree SHA
  of the directory changed.
- A sourced swarm is read-only. A person activates each new
  version after a review of the diff of `workflow.toml` and of each
  file that changed. The diff marks new callables, plugins, and MCP
  servers.
- There is no activation on merge.

### Runs

A **run** is one start of a swarm version. Its inputs are those
of the CLI.

| Target                    | The `[filter]` of the definition |
| ------------------------- | -------------------------------- |
| Project ids               | Not applied                      |
| One project type          | Applied                          |
| All projects              | Applied                          |
| One GitHub repository URL | Not applied                      |

Options: include archived projects, dry run, concurrency, stop at the
first failure, cost limit, keep the workspace of a failed project, log
level.

A run has two parts:

1. **Selection.** One agent task, the planner, runs the selection code
   of the engine: list the projects of the target, apply the filter
   with its GitHub checks, and check the remote conditions of the
   definition. It has read access only and sees only the projects that
   the starter can read. It writes one row for each project to the
   API: selected, or not selected with a reason. The rows are
   idempotent.
2. **Project runs.** The API makes one **project run** for each
   selected row. A project run is an agent task with the origin kind
   `swarm_run`. The engine runs the definition for that one
   project. It checks the remote conditions again.

Rules:

- A project run ends as `succeeded` (pull request opened, pushed, or no
  change), `skipped` (conditions not met), `failed`, `cancelled`,
  `conflict`, or `interrupted`.
- A swarm has at most one active project run for one project.
- A lost pod starts the project run again from a clean clone only when
  the first attempt reported no external write. If it reported one, the
  project run ends as `interrupted` and a person decides. The runner
  records each external write in the API before it sends the request,
  so a pod that is lost during a write is not taken for one that is
  lost before it. The runner cannot see a send that a shell action or
  a callable makes to a host that the egress rules of the pod allow.
  Thus the runner records the start of each shell action and each
  callable action in the API as a possible external write. A pod that
  is lost after such a start ends the project run as `interrupted`.
- The limit on project runs in a run, and the limit on concurrent
  project runs in an organization, are organization settings.
- The cost limit is for one run. It adds the costs of the project runs
  of that run, and when the sum gets to the limit it pauses that run.
  The organization setting is the maximum; a starter cannot set a
  higher limit.
- The task lists of ADR 0020 do not show tasks of the origin kind
  `swarm_run` unless a person asks for them.

Differences from the CLI, on purpose:

- A push with no pull request goes to the default branch of the
  repository. The CLI pushes to `main` by name.
- A dry run gives a patch and a diff stat, not a saved directory.
- In a dry run the broker does no write. In the CLI a dry run skips
  only the push and the pull request, and `imbi` and `jira` actions
  still write.
- `docker build`, `pull`, and `push` fail with a clear message. The pod
  has no Docker daemon. `docker extract` uses a daemonless tool.
- There is no local configuration: no token fields, no `.env` file, no
  SSH clone, no local signing.
- There is no Bedrock path, and no `mcp_servers` section. The model
  proxy forwards only to an `anthropic` or `openai_compatible`
  upstream. A run in an organization whose model has a different
  driver stops with `unsupported_driver` before the planner starts.

### The swarm engine in the harness

Today the runner makes one `TaskRun` for each task. Its work step
builds the workspace, starts the model proxy, and runs a Claude Agent
SDK session.

- A new class, `SwarmRun`, derives from `TaskRun`. The runner
  selects the class from the kind of the task.
- `SwarmRun` keeps the session, the heartbeat, the pause and
  cancel control, the workspace and clone, the model key and model
  proxy, the event recorder, and the redactor.
- It replaces the work step. It starts the broker (below) and runs the
  engine as one long command in the executor, as uid `agent`. The task
  timeout is the limit of the command.
- The engine code is a workspace library in this repository. It is the
  source of `imbi-automations` 2.0.0b7, moved, with these changes:
  typed entry points for selection and for one project, a structured
  result, a reporter callback, a cancel check, no credentials in the
  configuration, and broker transports for its clients.
- The reporter callback becomes task events: action started, action
  finished, commit, external write, pull request, followup cycle, error
  handler.
- imbi-api selects the model at claim, as for each agent task: the
  default of the owner team of the swarm, else the default of the
  organization. A project run has no prompt version. The engine uses
  the pinned model for each of its model settings.
- `claude` actions, AI commit messages, and pull request bodies use the
  model proxy of the task. All of them count against the budget of the
  task and the monthly spend cap of the model. A spent cap pauses the
  run; it does not fail each project run that remains.
- The built-in prompts of the engine (commit message, pull request
  summary, the planning, task, and validation agents, and the retry
  prompts) stay package files. They are not prompts of the prompt CMS.
  The prompts of a definition do not change.
- `claude` actions use the session code of the engine, not
  `TaskRun.run_sdk`. The tool policy and the approval hooks of the
  agent do not apply to them. The egress rules of the pod and the
  broker scope do apply.
- A `followup` stage waits in the pod, as in the CLI. The pod stays
  for the time that CI needs. The runner asks for a new GitHub token
  when one expires.
- `callable` actions import Python packages. The runner image holds a
  fixed list of extra packages, each with a locked version and a hash.

### The broker

The engine, the shell actions, and the model run as uid `agent`. None
of them gets a token. The engine clients call the runner over a local
socket, and the runner does the operation with a credential from the
secrets broker of ADR 0022.

| Operation                      | Scope that the runner enforces                                                  | Token purpose       |
| ------------------------------ | ------------------------------------------------------------------------------- | ------------------- |
| GitHub API read                | The repositories of the task's project; the read routes below                   | `swarm_read`        |
| Push a branch, delete a branch | The repository of the task; branch `imbi-automations/<slug>` or default branch  | `swarm_write`       |
| Open a pull request            | The repository of the task                                                      | `swarm_write`       |
| Repository settings            | The repository of the task; the three routes below                              | `swarm_admin`       |
| Imbi API request               | The project of the task; the route list of agent API tokens; accountable header | The agent API token |
| Jira: create a ticket          | The Jira integration that the agent is bound to                                 | That of the plugin  |
| Model call                     | The model proxy, with the budget of the task                                    | The model key       |

The GitHub routes are those that the engine client calls today, and no
others:

- Read: the repository, file contents, the git tree, pull requests
  with their reviews, comments, and check runs, workflow runs with
  their jobs and logs, and environments.
- Write, for each project run: `POST /repos/{owner}/{repo}/pulls`.
- Write, only for a definition that has a `github` action:
  `PUT` and `DELETE /repos/{owner}/{repo}/environments/{name}`
  (`sync_environments`) and `PATCH /repos/{owner}/{repo}`
  (`update_repository`).

Three new token purposes. They use the optional-permission pattern of
the GitHub plugin: a permission that the App does not hold is left
out of the request. Only `administration` is to be verified against
GitHub in the first phase:

- `swarm_read`: `contents: read`, `pull_requests: read`,
  `actions: read`, `checks: read`.
- `swarm_write`: `contents: write`, `pull_requests: write`,
  `workflows: write`.
- `swarm_admin`: `administration: write`. The runner asks for it
  only when the definition has a `github` action. The token can do
  more than the three routes; the broker is what limits it, because
  the engine does not get the token.

The GitHub App of a swarm agent must hold these permissions.
`github_write` and `workspace_checkout` do not change.

- Jira goes through the Jira plugin, which is in progress. The broker
  calls the plugin with the integration that the agent is bound to.
  This ADR adds no Jira credential of its own. Until the plugin
  exists, a `jira` action fails with a clear message; one live
  definition has such an action.
- The runner does the push itself: a fixed remote URL, a fixed refspec,
  no hooks, and a git configuration that the workspace cannot change.
  It records each head that it pushes. The record is kept in the API on
  the project run, not in the pod, so that a second attempt in a new
  pod can read it. When it makes the clone, it records the head of a
  branch only if no earlier attempt recorded a push or a delete for
  that branch. Thus, after the runner records a push or a delete for a
  branch, that head stays the expected head across attempts, and a
  change that a person made between attempts is a conflict when a
  later attempt pushes or deletes that branch. An attempt that does not
  push or delete the branch does not compare its head, and the change
  of the person stays. If no
  attempt recorded a push or a delete, the clone of the next attempt
  sets the expected head, and a change that a person made before that
  clone is not a conflict. Before a push or a branch delete it compares the
  remote head with the last head that it recorded for that branch. An
  earlier recorded head is not sufficient: a person can reset the
  branch to it. A branch delete is a git push of an empty ref, not an
  API call. Each push and each branch delete names the last recorded
  head as the expected head (`--force-with-lease`), so the remote
  refuses it when the head changed after the comparison. For a new
  branch, the expected state is that the branch does not exist. A
  remote head that is not the last recorded head, or a refused push,
  ends the project run as `conflict`. A successful branch delete
  records that the branch does not exist. A push that makes the branch
  again then expects no existing branch.
- The planner task gets the read operations only.
- A dry run makes no external write. Its project runs get the read
  operations and the model call only. The broker does not do a write;
  it records it as "would write", and it gives no made-up answer. The
  write action ends as "would write". Each later action that uses the
  answer of that write (for example the key of a Jira ticket, or the
  pull request of a `followup` stage) is skipped with the result
  "skipped in a dry run". This includes the dry run of a draft. The rule covers the broker only: a
  shell action or a callable can still send data to a host that the
  egress rules of the pod allow.
- The accountable principal of each Imbi API request is the person who
  activated the version. Each project run checks that person again at
  its start.

The limit of this design: all processes of uid `agent` can call the
broker. The broker stops the theft of a token. It does not stop a
hostile repository or an injected prompt from an operation inside the
scope of the task.

### Permissions

| Permission                  | Allows                                                               |
| --------------------------- | -------------------------------------------------------------------- |
| `swarm:read`                | Read swarms, runs, and project runs                                  |
| `swarm:write`               | Edit and activate a swarm                                            |
| `swarm:run`                 | Start, pause, cancel, and retry a run                                |
| `swarm:push_default_branch` | Activate a version that has `create_pull_request = false` and clones |
| `swarm_source:write`        | Add, sync, and remove a source                                       |

A person who activates a version lets it run shell commands and Python
callables in each selected repository. The UI says so at activation.

### Workflow step and CLI

- A new workflow step, `run_swarm`, starts a run and waits for it.
  Ports `Succeeded` and `Failed`. It gives swarms the triggers of
  ADR 0021. It has the checks of `run_workflow`: the `who` of the
  workflow against the activator of the swarm version, and the depth
  and lineage limits. The swarm must be in the organization of the
  workflow.
- The CLI client is a set of commands in `imbi-cli`: start a run,
  follow it, read results, and send a local directory to the server as
  a draft for a dry run. `imbi-automations` gets a last release that
  points to them.

## Consequences

- One copy of the engine code. The server and the CLI client cannot
  behave differently.
- Each run has a record: who started it, the version, each project,
  each action, each commit, each pull request, and the cost.
- A run uses the identity of an agent, not the tokens of a person.
- An author cannot run the engine on a laptop. The local directory dry
  run replaces it and must exist before the CLI engine is retired.
- One pod for each project run. A `followup` stage holds its pod while
  CI runs. Runner capacity sets how fast a large run ends.
- Commits are not signed. A commit that a GitHub App pushes with git
  has no signature. A repository that requires signed commits refuses
  the branch.
- An activated definition is code that runs with the rights of the
  agent in each selected repository, and it can change CI workflows.
  The controls are the permissions, the activation review, and branch
  protection of the source repository.
- A retry of an `interrupted` project run can repeat an external write.
- `update_repository` sends the attributes of the definition to GitHub
  with no list of permitted attributes, as the CLI does. A definition
  can change the visibility or the default branch of each selected
  repository. The activation review shows "Changes repository
  settings" for such a definition.
- A model session in a `claude` action runs with the tool settings of
  the engine. An organization that limits the tools of its agents does
  not limit these sessions.
- "Resume" from a kept workspace needs an archive in object storage
  with a retention limit, and a manifest that the server owns. A copy
  of a repository is then in object storage for that time.
- The protection of `shell` values has accepted limits (2026-12-01): a
  value that a command gives to `eval`, to a here-doc, or to a nested
  `-c` (`bash -c 'sh -c "..."'`) can run as code, and `| raw` has no
  protection.

## Alternatives considered

- **A swarm is a one-project workflow of ADR 0021, with a new
  `repository` step that implements the actions again.** Refused. It
  removed three action types and two stages from the first release, and
  a second implementation does not stay equal to the first.
- **Tokens in the engine configuration, short and narrow.** Refused. A
  shell action or an injected prompt can read them.
- **The engine runs as the runner user.** Not chosen. It needs seams in
  the engine for each shell command, each git command, and each model
  session, and file actions then run as a user that holds secrets.
- **One pod for a whole run.** Refused. There is no isolation between
  projects, and a lost pod loses all the work.
- **A new YAML definition format.** Refused. The definitions exist as
  `workflow.toml`.
