# imbi-swarm

The engine of Imbi Swarm (ADR 0029). It runs one `workflow.toml`
definition for one project: conditions, clone, actions, commits, and
a pull request or a push. The swarm runner calls it. It has no CLI.

## Install

- `imbi-swarm`: the definition models, `imbi.swarm.validation`, and the
  result models. These have light dependencies (pydantic). imbi-api
  uses them to validate a definition.
- `imbi-swarm[engine]`: the engine (Claude Agent SDK, Anthropic, httpx).

## Entry points

```python
from imbi.swarm import entrypoints, validation

result = validation.validate(data, allowed_marketplaces={'imbi'})
# -> WorkflowConfiguration, or a list of error messages

schema = validation.json_schema()

selection = await entrypoints.select(
    workflow, configuration, project_type='apis'
)
# -> Selection(candidates, selected, not_selected)

result = await entrypoints.run_project(
    workflow, configuration, project_id,
    clone_url=None, reporter=None, cancel_check=None,
    resume=None, archive=None, keep_workspace=None,
)
# -> ProjectRunResult(state, outcome, pull_request_url, pushed_commit,
#                     patch, diff_stat, error, resume)
```

- `reporter(event)` gets each `ProjectEvent`: `action_started`,
  `action_finished`, `commit`, `external_write`,
  `possible_external_write`, `pull_request`, `followup_cycle`, and
  `error_handler`.
- `possible_external_write` comes just before a `shell` or `callable`
  action runs (after its filter and conditions pass). The runner cannot
  see the egress of these actions, so it records each start as a
  possible external write. It does not change the dry-run result.
- `external_write` comes from one place, `broker.report_write`, for each
  write request of a client and each `/git/` operation. A 4xx answer
  (also 429) is not reported: nothing was written, and a retry is not
  counted again.
- One process runs one project at a time: `run_project` raises
  `RuntimeError` when a run is active.
- `cancel_check()` is called before each action, commit, push, pull
  request, and followup cycle. When it returns True, the run stops with
  the `cancelled` state.

## Resume and followup re-run

- With `keep_workspace=<path>`, a run that fails in an action (with no
  recovery) writes its working directory to that gzip tar archive, and
  the result has `resume`: a `ResumePoint` with the stage, the index and
  name of the failed action, the starting commit, and the pull request
  number. A failure out of an action (the clone, the push, the pull
  request) gives no archive.
- `resume=<point>, archive=<path>` extracts the archive into a new
  working directory and continues with no condition check: at the
  failed action of the `primary` stage, or with the whole `followup`
  stage on the pull request.
- `resume=ResumePoint(stage='followup', pull_request_number=N)` with no
  archive is a followup re-run: a new clone of the pull request branch,
  then the followup stage.
- `imbi.swarm.workspace` makes and extracts the archive. It keeps the
  links in the working directory. `create` stops when the compressed
  archive gets to the size limit. `extract` uses the `data` filter of
  `tarfile`: it refuses a link or a path out of the directory and a
  device file. It also refuses the `workflow` path, and an archive over
  the size and member limits. Change `workspace.FORMAT` when the archive
  layout or the meaning of `ResumePoint` changes.

## Broker wire protocol

The engine holds no credential. `Configuration.broker` is a `Broker`;
`UnixSocketBroker(path)` sends HTTP/1.1 over a unix socket to the runner.
The host of each URL is `broker`. The runner adds the credential, does
the request, and returns the answer with no change.

| Path | Meaning |
|---|---|
| `/github/<path>` | GitHub REST API, `https://api.<host>/<path>`. The runner follows redirects. |
| `/imbi/<path>` | Imbi API, as the agent of the run. |
| `/jira/<path>` | Jira REST API of the Jira integration of the agent. |
| `POST /git/push` | Body `{"repository": <path>, "branch": <name>, "commit": <sha>}`. Push `commit` of the local repository at `path` to `branch`. |
| `POST /git/delete-branch` | Body `{"branch": <name>}`. Delete the branch (a push of an empty ref). |
| `POST /swarm/session` | Run one Claude Code session in the runner, as a task session of the agent of the run. The body has the prompt, the engine's system prompt, the role, the timeout, the engine's own tools, and `cwd` (required: an absolute path in the home of the run). The reply is `200` with one of: `{"calls": [...]}` (the captured calls of the own tools), `{"timed_out": true}`, or `{"error": <reason>}` (for example, a request that is not valid). The runner returns `409` for a second session while one runs. This route also runs in a dry run: it does not get the `202` reply of the next section. |

- The engine pushes to the branch of the pull request, or, with no pull
  request, to the default branch of the repository.
- The runner returns `409` when it refuses a push or a delete (for
  example, a protected branch or a lease conflict). The run then ends
  with the `conflict` state.

## Dry run

With `Configuration.dry_run`, the runner does no write. For each request
that is not `GET`, `HEAD`, or `OPTIONS`, and for each `/git/` operation,
it returns `202` with the header `X-Swarm-Would-Write: true` and an empty
body.

- An action that issues a write finishes with the result `would_write`.
- An action that reads the answer of a write finishes with the result
  `skipped_in_dry_run`. These are:
  - `jira` `create_ticket` with `variable_name` (the ticket key), and each
    later use of that variable
  - `imbi` `request` with a write method and `variable_name`, and each
    later use of that variable
  - each `followup` stage action (it reads the pull request)
- The run makes no commit push and no pull request. The result has the
  `dry_run` outcome, a `patch` (`git diff --binary`), and a `diff_stat`
  of the commits since the clone.

## Differences from the imbi-automations CLI

- A `shell` action does not put `{{ }}` values into the command text.
  Each value goes into an environment variable for that command
  (`IMBI_SWARM_0`, `IMBI_SWARM_1`, ...). The engine reads the quote
  state of the command at each placeholder:

  | Placeholder is   | Command gets                                  |
  |------------------|-----------------------------------------------|
  | outside quotes   | `"${IMBI_SWARM_<n>}"`                          |
  | inside `'...'`   | `"${IMBI_SWARM_<n>}"` (literal text)           |
  | inside `"..."`   | refused at render, unless the value uses `raw` |

  Outside quotes, the value is one shell word. `$(...)`, backticks,
  `;`, spaces, and `*` in the value do not run, split, or expand.

  Inside `'...'`, the outer shell keeps the text as it is. An inner
  shell (`bash -c '... {{ v }} ...'`) reads a quoted expansion, so the
  value is one word there and does not run.

  Inside `"..."`, the outer shell would put the value into the text,
  and an inner `bash -c "..."` would then parse it. Put the placeholder
  outside the double quotes, or use a single-quoted inner script.

  A value must reach an inner script only through a single-quoted
  script or a positional argument (`bash -c '... "$1"' _ {{ v }}`).

  Known limits:
  - `{{ value | raw }}` is not protected. It inserts the plain value,
    and the shell parses it. Use `raw` only for trusted values.
  - The shell can parse a value as code when the command gives it to
    `eval`, to a here-doc, or to a second level of `-c` (for example
    `bash -c 'sh -c "{{ v }}"'`, `sh -c "$1"`, or `ssh host cmd`).
  - Inside double quotes that the author puts in a single-quoted inner
    script (`bash -c 'echo "{{ v }}"'`), the value can split into
    words.
  - Inside `'...'` with no inner shell, for example `echo '{{ v }}'`,
    the command shows the literal text `"${IMBI_SWARM_0}"`.
  - The scan knows only `'`, `"`, and `\`. It does not know `$'...'`,
    heredocs, comments, or quotes inside `$(...)`.

  File templates and prompts do not change.

## Not available

- `docker build`, `pull`, and `push`: the runner has no Docker daemon.
  `docker extract` uses `crane export`, so `crane` must be on the path.
- The `mcp_servers` section of a definition: use a plugin that brings
  the MCP server (D16).
