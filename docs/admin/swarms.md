# Swarms

A swarm runs one `imbi-automations` definition (a `workflow.toml`
directory) across many projects. A run selects the projects, and each
selected project gets one agent ticket. See
[ADR 0029](../api/adr/0029-automations.md) for the design.

The API, the runner support, and the UI (Agents > Swarms) are ready.
A runner works the planner and project run tickets of a swarm run.

## How the parts connect

| Part | What it is |
|---|---|
| Swarm | A slug, a name, an owner team, an agent, and its versions. It is in one organization |
| Version | A definition and its other files (`prompts/`, `templates/`). It is a `draft`, `active`, or `retired` |
| Run | One execution of one version. It has a target, options, and a planner ticket |
| Selection row | The result of the planner for one project: selected, or the reason it is not |
| Project run | One attempt for one selected project. It has one ticket |

The agent and the owner team must be in the organization of the swarm.
Only an admin or a member of the owner team can change, activate, or
delete a swarm. A sourced swarm is read-only: it cannot be changed or
deleted in Imbi while its source exists (see [Sources](#sources)).
Only its Slack notice settings can change (see
[Resume and followup re-run](#resume-and-followup-re-run)).

## Versions

Each save writes the draft. The first save after an activation starts a
new draft. Activation makes the draft the active version, and the old
active version becomes `retired`. A version does not change after its
activation.

An activated version runs shell commands and Python callables as the
agent in each selected repository. Give `swarm:write` with care.

A version that clones and has `create_pull_request = false` pushes to
the default branch. To activate it, a person needs
`swarm:push_default_branch` too.

Limits: 1 MiB for each file, 10 MiB for each version. A file path must
be relative and normal: no `.` or `..` part, no `//`, no backslash, and
not `workflow.toml` (in any case).

The `task_prompt`, `planning_prompt`, and `validation_prompt` of a
`claude` action are file paths, not prompt text. Each one is the path of
a file of the version, for example `prompts/task.md` (a `.j2` file is a
Jinja2 template). Put the prompt text in that file. A save, an
activation, and a source sync refuse a prompt that is not the path of a
file of the version, with the error at the action
(`actions.<n>.task_prompt: ...`). In the editor, select the file in
the action; add the file in the Files section first.

## Sources

A source is a git repository that holds swarm directories. Each child
directory of the source `path` with a `workflow.toml` is one swarm. The
slug of the swarm is the directory name in lower case, with `_` changed
to `-`. The swarms of a source are owned by the team of the source and
run as its agent.

Add a source on **Agents > Swarm Sources**, or with
`POST /organizations/{org}/swarm-sources/`. A person needs
`swarm_source:write` to add, sync, or remove a source.

!!! warning "A source is trusted"

    A person who can merge to the repository can change what runs in
    each selected repository, after a person activates the new version.
    Protect the branch of the source.

Imbi reads the repository through the GitHub integration of the
organization, as for the plugin marketplaces. A public repository on
github.com needs no integration.

### Sync

A sync resolves the ref (the default branch when it is empty) to a
commit, and reads each `workflow.toml` at that commit. A directory
gets a new draft version when its git tree changed. A draft of an older
commit that no person activated becomes `retired`. A sync never
activates a version.

A sync starts when a person adds a source, on **Sync now**
(`POST .../swarm-sources/{slug}/sync`), and every hour. To test a
repository before you add it, use **Test**
(`POST .../swarm-sources/test`): it reads and validates, and saves
nothing.

| Result | What it means |
|---|---|
| `sync_error` | Imbi cannot read the repository, the ref, or the path, the repository tree is too large to list, or the `workflow.toml` files to read are larger than 64 MiB in total. The last good commit stays in use |
| An error on a directory | The definition is not valid (`<file>: <field>: <message>`), `workflow.toml` is not UTF-8 text or has a NUL character, a file is too large, or the slug is in use by a swarm that is not of the source |
| `config.toml: rename it to workflow.toml` | The directory has the old name of the definition file |

A sync does not read a commit or a directory tree again when it did
not change. When the allowed marketplaces of the organization change,
the next sync reads each directory again.

The other files of a sourced version stay in git. The runner reads
them at the commit of the version.

### Activation

`GET .../swarms/{slug}/versions/{version}/diff` compares a version with
the active version (or `?base=`). It gives the diff of `workflow.toml`
and of each file that changed (a change of the git mode, or a binary
file, shows as one line), and the list of what the version can do:
Python callables, shell commands, repository settings changes, plugins,
and a push to the default branch. Each item that the active version
does not have is marked `new`. Read the diff, then activate the version
with `POST .../swarms/{slug}/activate`.

### Duplicate and remove

`POST .../swarms/{slug}/duplicate` copies a version (by default the
active version) into a new swarm that Imbi owns, with the files read
from git. Use it to change a sourced swarm in Imbi. Imbi keeps the
files of a swarm as text, so it refuses a version with a binary file.
The export (`.../versions/{version}/export`) keeps a binary file.

To remove a source does not remove its swarms. They stay read-only,
and their versions still run from git. After the source is removed, a
person can delete them.

## Migrate a CLI definition

A definition of the `imbi-automations` CLI runs as a swarm with these
changes:

1. Rename `config.toml` in the definition directory to `workflow.toml`.
   A sync refuses the old name.
2. Remove the tokens. The CLI configuration file (GitHub, Imbi, Jira,
   and model credentials) is not used: the runner uses the agent of the
   swarm and the integrations of the organization.
3. Clone over https only. `clone_type` has no effect, and the runner
   clones through the GitHub integration. A shell command gets no
   GitHub token: to clone, it uses `{{ github_repository.clone_url }}`
   (not `ssh_url`), and `git` and `gh` cannot use a private repository
   or the GitHub API as the agent.
4. Put each `{{ }}` value of a `shell` command outside double quotes,
   as the [shell placeholder rules](https://github.com/AWeber-Imbi/imbi/blob/main/libraries/swarm/README.md#differences-from-the-imbi-automations-cli)
   say.
5. Remove the `mcp_servers` section; validation refuses it. Use a
   plugin that brings the MCP server. A plugin marketplace must be in
   the allowed marketplaces of the organization. A run start checks
   this again: when an admin removes a marketplace, an active version
   that uses it cannot start a run (422 `invalid_definition`). A
   ticket that a run starts after the removal gets no plugin of that
   marketplace. A ticket started before the removal keeps the
   organization configuration that it was pinned to, as an agent
   ticket does. A handoff to an agent pins the ticket to the current
   organization configuration, so after such a handoff the next claim
   gets no plugin of a removed marketplace.
6. Remove each `jira` action; validation refuses it. Swarms have no
   Jira access. Use Imbi tickets to track work.

Also apply the changes of the CLI 2.0 line, which the server uses too:
`[filter] github_integration_required` (not `github_identifier_required`),
`[git] clone` (not `checkout`), and the Imbi v2 project fields in
templates (`project_types`, `team`, blueprint attributes). The CLI
document "Migrating from Imbi v1" lists them.

The runner image has `git`, `gh`, Python, and `crane`. A shell action
that needs another tool (for example `pandoc`, `taplo`, or
`pre-commit`) must install it, and the egress allowlist must permit the
download. See also [what the runner cannot do](https://github.com/AWeber-Imbi/imbi/blob/main/libraries/swarm/README.md#not-available).

## Runs

`POST /organizations/{org}/swarms/{slug}/runs` starts a run. The body has
one target (`project_ids`, `project_type`, `all_projects`, or
`repository_url`) and the options (`concurrency`, `exit_on_error`,
`cost_limit`, `dry_run`, `include_archived`, `keep_workspace_on_failure`,
`log_level`). A dry run can use the draft. Because the draft then runs
shell commands as the agent, the starter needs the gates of an
activation too: `swarm:write`, the owner team (or admin), a valid
definition, and `swarm:push_default_branch` for a version that pushes
to the default branch. No run can use a retired version.

To run only the content that you saved, send the `updated_at` of the
save response (or of the version that you read) as `updated_at`. When a
later save changed the version, the start fails with 409
`draft_changed`. The field is optional. The Run dialog in the UI sends
the `updated_at` of the version that it shows. When it gets
`draft_changed`, it reads the version again: review the dialog, then
start again.

1. The run starts in `selecting`, with a planner ticket. The run page
   links to it: when the run fails in `selecting`, the ticket has the
   reason.
2. The planner sends the candidate projects, then a selection row for
   each project.
3. Each selected project gets a project run. A swarm has at most one open
   project run for each project. A project that has one in another run
   gets the reason `active_project_run`.
4. Imbi makes the ticket of a project run when the run and the
   organization have a free place.
5. The run is `finished` when the selection is done and each project run
   has ended.

The starter must be able to read projects, and the planner acts for the
starter, so it selects only projects that the starter can read. The
project runs act for the person who activated the version (the starter,
for a dry run of the draft).

A request from a scheduled task acts for the principal accountable for
the task: that principal is the starter. A task that only Imbi's own
service accounts are accountable for cannot start a swarm run (403
`internal_accountable`).

The start pins the enabled plugins of the definition to the synced
marketplaces of the organization. The claim gives them to the runner
with the plugins of the agent and the organization.

Claude Code in a swarm ticket gets the system prompt of the agent: the
system prompt prefix of the organization and the rendered prompt of the
agent. The runner puts them after the instructions of the engine and
before the `prompt` of the definition. When the prompt of the agent does not
render, the ticket fails with `prompt_render_failed`.

The runner, not the engine, runs each Claude Code session of a project
run: the `claude` actions and the AI commit messages. It runs the session as a task session of the
agent, so the session gets the whole configuration of the agent:

- The allowed tools, the opt-in built-in tools, and the denied tools.
  The session runs in the `dontAsk` permission mode (or `plan`, when
  the configuration sets it), so a tool that the agent does not allow
  does not run.
- The Claude Code settings of the organization and the agent.
- The Imbi tools of the agent and the plugin MCP servers that the
  runner relays.
- The effort, the `max_tokens`, and the prompt cache TTL of the prompt.
- The tool policy: approvals, rate limits, the pause of the ticket, and
  the comments on the ticket. The conversation and each tool call, with
  its policy decision, are events of the ticket.

The tool of the engine (`submit_agent_response`) is not a tool of the
agent. The tool policy of the agent does not apply to it, and its events
have no policy decision. The pause of the ticket applies to it: a call
waits while the ticket is paused.

In a dry run, the runner refuses each relayed Imbi or plugin tool that
writes (a tool that the server does not mark as read only). In a run
that is not a dry run, imbi-api records each call of such a tool as an
external write before the runner sends it, so that a lost runner does
not send the write again.

The model calls of a session go through the model proxy of the
ticket, so their tokens and cost count in the totals of the ticket and
for the `cost_limit` of the run.

The relays, each tool decision, and the system prompt of the agent stay
in the runner. The engine and the model only send the session request,
and the runner runs one session at a time: a second request gets `409`. The session does not get the
harness tools of a task session (`report_outcome`, `request_input`,
`create_child_task`, and the others), because the engine decides the
outcome of the ticket. Thus the subagents of the agent, which only
`create_child_task` uses, are not available. The session keeps the
tools of the engine, for example `submit_agent_response`. The planner
runs no Claude Code session.

The engine gets no exception from the tool policy. When the policy
denies a tool, the tool call fails. The action then fails or tries
again by its own rules. For example, an AI commit message needs `Bash`:
when the agent denies `Bash`, the call of `Bash` fails. Allow the tool
for the agent, or change the definition.

| Action | Route | Effect |
|---|---|---|
| Pause | `POST .../runs/{id}/pause` | No new project run starts. Queued tickets wait |
| Resume | `POST .../runs/{id}/resume` | Project runs start again |
| Cancel | `POST .../runs/{id}/cancel` | Cancels the planner and each open project run. On a `failed` run, cancels the project runs that still run; the run stays `failed` |
| Retry failed | `POST .../runs/{id}/retry-failed` | Adds an attempt for each `failed` or `interrupted` project run |
| Resume a project run | `POST .../runs/{id}/project-runs/{pr}/resume` | Adds an attempt that starts at the failed action, in the kept workspace |
| Re-run followup | `POST .../runs/{id}/project-runs/{pr}/rerun-followup` | Adds an attempt that runs the followup stage again on the pull request |

A ticket of a run does not reopen (409 `swarm_ticket`): use the actions
above.

When a run stays in `selecting` with no planner ticket for 10 minutes
(its start stopped before it linked the planner), it fails with the
reason `planner_not_linked`. Start the run again.

## Find why a run failed

The run page shows the details of the tickets, so you do not have to
read `imbi.ticket_events` in ClickHouse:

- When the run has a reason (for example `planner_failed_external`),
  the page shows the last warning notice of the planner ticket below
  the reason. If the ticket has no notice, it shows the outcome reason
  of the ticket. Example: `The selection failed: Client error '405 ...'`.
- Each project run row shows its ticket ID as a link, and the last
  warning notice of the ticket below its state. If the ticket has no
  notice, the row shows the outcome and the outcome reason of the
  ticket. Example: `FileNotFoundError: ... workflow/Analyze this
  project`.

To see all the turns and notices, open the ticket from its link. The
API reads the notices of all the project runs of a run in one
ClickHouse query. If ClickHouse does not answer, the page shows no
notices and the API writes a warning to its log.

## Resume and followup re-run

With the run option `keep_workspace_on_failure`, a project run that
fails in an action (with no recovery) keeps its workspace. The runner
uploads it as a gzip tar archive, and Imbi stores it in object storage
with a manifest on the project run: size, SHA-256, archive format,
engine version, swarm version, the failed action and stage, the pull
request, and the branch heads. The archive expires 7 days after the upload, and
an hourly purge deletes it after that time. A cleanup backlog can delay
the delete. Imbi also deletes the archive when the swarm is deleted.
The limit is 100 MiB. A failure
out of an action (the clone, the primary push, the pull request) keeps
no archive. When the archive is too large or the upload fails, the
runner adds a notice to the ticket and the attempt has no archive, so
**Resume** is not available for it, also with the option on. An archive
is a stored copy of the repository, with its uncommitted changes: do
not use the option for a repository that must not be copied.

A swarm delete deletes the archives after the swarm. When such a delete
fails, the API keeps a record of the archive, and the hourly purge tries
the delete again. A repeat upload records the archive that it replaces,
and the next purge deletes it, within about an hour.

- **Resume** needs the last attempt of the project, in the `failed`
  state, with an archive that has not expired. The new attempt (mode
  `resume`) extracts the archive and starts at the failed action, with
  no condition check. The actions before it do not run again: the
  variables that they set come from the archive (not from the
  manifest, which the API returns). A followup
  commit that the broker did not accept is pushed first. It keeps
  the recorded branch heads, so a branch that changed since the failure
  gives `conflict`. An archive of another archive format (a later
  engine) is refused (`workspace_format`): use "Retry failed". The
  runner also fails the attempt when the swarm version of the archive
  is not the version of the run (`workspace_swarm_version`), or when the
  pushed and deleted branch heads of the archive are not the recorded
  heads (`workspace_branch_heads`).
- **Re-run followup** needs the last attempt of the project, ended, with
  a pull request number in its result, and a version with a followup
  action. The new attempt (mode `rerun_followup`) clones the pull
  request branch, reads the pull request, and runs the followup stage.
  It reads the branch heads again, so it takes the commits that people
  pushed to the pull request.

The archive keeps the links in the repository. The extraction refuses a
link or a path out of the working directory, a device file, and an
archive over the size and file limits. The refusals:

| Code | Action | Cause |
|---|---|---|
| `run_not_open` | Both | The run is paused, cancelled, or failed |
| `project_run_open` | Re-run followup | The attempt has not ended |
| `not_last_attempt` | Both | The project has a later attempt or an open project run, or the run was cancelled or failed during the request |

An agent token cannot call them.

A run pauses by itself when its cost reaches `cost_limit` (reason
`cost_limit`), and when a ticket ends with `spend_cap` or
`model_not_configured`. With `exit_on_error`, a failed project run
cancels the project runs that are not claimed.

When a run finishes or pauses (for any reason, also a pause by a
person), the Slack bot posts one notice to the Slack channel of the
swarm. When the swarm has no Slack channel, it posts to the channel of
the owner team: the team's Slack channel, else a channel with the slug
of the team. The notice names the swarm and links the run, and shows the
reason of a pause, the number of project runs in each state, and the
cost. A run that fails or that a person cancels sends no notice.

To set the notices, open the swarm editor (**Agents > Swarms**, then
**Edit**) and go to **Settings**:

- **Post to Slack when a run finishes or pauses**: turn it off to stop
  the notices of the swarm. It is on by default.
- **Slack channel**: the channel of the notices, for example
  `#bump-runs`. Keep it empty to use the channel of the owner team.

The API fields are `slack_notify` and `slack_channel`. The same people
that can change the swarm can change them. A sourced swarm is
read-only, but you can change these two settings: its editor shows them
with a **Save Slack settings** button. The route
`PUT /organizations/{org_slug}/swarms/{slug}/slack` changes only these
two fields, for every swarm. A sync of the source keeps them.

The start refuses a model that the runner cannot call
(`unsupported_driver`).

## Lost runner pods

The runner records each external write (a push, a pull request) before
it sends it. It also records the start of each `shell` and `callable`
action, because such an action can write. It records the head of each
branch too: at the clone, after a push, and after a delete. The heads
stay across attempts, and a clone head does not replace a head that a
push or a delete recorded. When a pod is lost:

- With no recorded write, the ticket goes back to the queue and starts
  again from a clean clone.
- With a recorded write or action start, the project run ends as
  `interrupted`. A person
  decides. A retry of it can repeat the write.

## Organization settings

The `swarm` field of the organization holds the limits and the commit
identity. To change it, a person needs `swarm_source:write`.

| Setting | Default |
|---|---|
| `max_projects_per_run` | 500 |
| `max_concurrent_project_runs` | 5 |
| `max_cost_per_run` | none |
| `ai_commits` | false |
| `git_user_name`, `git_user_email` | the CLI defaults |
| `links` | the CLI defaults |

The engine finds the repository of a project from the GitHub host of
the agent: the name comes from the repository link, and the repository
must have the id that the GitHub plugin verified for that host (the
service whose canonical URL is on that host, whatever the integration
slug is).

## Tickets

The tickets of swarm runs have the origin kind `swarm_run`. The ticket
list, counts, and position routes leave them out. Send `swarm_runs=true`
to include them.

## History

The run and project run history goes to the ClickHouse tables
`swarm_runs` and `swarm_project_runs`. The rows of a deleted
organization are purged with the other analytics rows.
