# Imbi Harness

The agent runner pod of ADR 0022. One image, two containers, three users:

| Process | Container | User | Holds |
|---|---|---|---|
| `imbi-harness runner` | `runner` | `runner` | Runner credential, agent tokens, handles, model key |
| `imbi-harness executor` | `executor` | `executor` | Executor credential |
| Claude Code CLI and its tools | `runner` | `agent` | Nothing |
| `run_with_secret` commands | `executor` | `agent` | Only the secrets of that command |

Both processes start as uid 0 with only `CAP_SETUID` and `CAP_SETGID`, and
with `allowPrivilegeEscalation: false`. They drop with `setresuid(u, u, 0)`.
The saved uid 0 is used only to start `agent` processes, to signal them, and
to make `agent` files.

A runner process runs one chain. For its root task it:

1. opens an ADR 0020 session,
2. builds `/work/<chain>`: it clones each project repository and each pinned
   plugin marketplace in the executor, as `agent`, with the token on a file
   descriptor of git's credential helper (`git-credential-fd`); each project
   repository gets, for its host only, a push helper that reads `GH_TOKEN`
   from a `run_with_secret` command (`git-credential-env`),
3. gets the model key through a `model_inference` resolution of
   `secret://imbi/model` (the key of the AI provider that the claim
   pinned), which the executor materializes and releases; it gets a new vendor access token
   (workload identity federation) before the old one expires,
4. starts a loopback model proxy for the task (Anthropic or LiteLLM), which
   reports usage after each call and refuses calls when the budget is spent,
5. writes the task's `CLAUDE_CONFIG_DIR` (`settings.json`, `CLAUDE.md`) and
   the agent's commit identity in the task's `HOME/.gitconfig`,
6. runs the SDK and sends redacted task events (1 MiB parts for large turns
   and tool results), and stops at a cancel or a closed task,
7. sets the outcome.

Each tool call goes through a `PreToolUse` hook (`policy.py`): a tool that is
not allowed or not in the agent's tool map is refused, an environment limit is
checked, a tool that needs approval opens an ADR 0020 approval and waits for a
person, and a rate-limited tool is counted by imbi-api. The model can ask a
person with `request_input`, and give work to another agent with
`create_child_task`: the runner claims the child task of its chain and runs it
as a second SDK instance in the same workspace. `create_child_tasks` does the
same for a list of tasks, which run in parallel. Text from a webhook goes into
`<untrusted>` tags.

The CLI starts through `agent-cli`, which changes to the task directory as
`agent` and refuses a real path outside the chain workspace.

At the end of the chain it kills every `agent` process in both containers,
removes the chain workspace as `agent`, finishes, deletes its own pod with the
projected service account token (read with uid 0 only then), and exits. The
ReplicaSet starts a clean pod.

On `SIGTERM` (an eviction, a node drain) it stops every task, kills every
`agent` process, closes the sessions, removes the workspace, and finishes in 20
seconds; imbi-api then puts the chain back in the queue. If that takes longer,
it fences and exits.

`helm/imbi-harness` deploys a pool.

## Swarm tasks

A ticket of a swarm run (ADR 0029, origin kind `swarm_run`) runs in
`SwarmRun` (`swarm.py`), not `TaskRun`. The task kind is `swarm_planner`
(select the projects) or `swarm` (run one project).

1. The runner gets the ticket from `GET .../tickets/{short_id}/swarm`.
2. For a project run, the runner reads the remote heads, then makes a
   bare clone of the repository in the executor. It records each head
   with `PUT .../swarm/branch-heads` (`by: clone`).
3. The runner starts a broker (`swarm_broker.py`) on
   `<task dir>/broker.sock`, owned by `agent`.
4. The executor runs the engine (`python -m imbi.harness.swarm_engine`)
   as `agent`, as one command with a limit of 24 hours, not 600 s. A
   stop of the task stops it. The engine clones
   the mirror, and runs `select` or `run_project` of `imbi-swarm`.
5. The engine sends each GitHub, Imbi, and git call to the broker. Model
   calls do not go to the broker: they go to the model proxy of the task
   (`configuration.model.base_url`). The broker adds the credential, and
   applies the scope:
    - The planner only reads.
    - A project run writes only to its repository and to
      `imbi-automations/<slug>`. A definition with
      `create_pull_request = false` also pushes to the default branch,
      only as a fast-forward. No delete of the default branch.
    - A `PATCH` of the repository sets only the attributes that the
      `update_repository` actions of the definition declare, each to a
      declared value. A templated value (`{{ ... }}`) is checked by its
      key only, because the value is known only at run time.
    - Each write goes to `POST .../swarm/external-writes` before the
      broker sends it.
    - A push uses `--force-with-lease` on the head of the clone. A head
      that moved is a conflict (409).
    - A dry run gets 202 and the header `X-Swarm-Would-Write: true`.
6. The planner sends the candidates (`PUT .../swarm/candidates`) and the
   selection (`POST .../swarm/selections`, 500 rows for each call). A
   project run sets the structured output of the ticket.
7. With the run option `keep_workspace_on_failure`, the engine writes
   the workspace of a run that fails in an action to
   `<task dir>/tmp/kept.tar.gz`, and the runner uploads it with
   `PUT .../swarm/workspace` (multipart: `archive`, `resume`,
   `engine_version`, `format`). A refused upload does not change the
   outcome.
8. A `resume` attempt downloads the archive with
   `GET .../swarm/workspace` into `<task dir>/tmp/resume.tar.gz`, as
   `agent`, as it arrives. The runner refuses an archive of another
   format (`workspace_format`), of another swarm version
   (`workspace_swarm_version`), with other pushed or deleted branch heads
   than the project run (`workspace_branch_heads`), or with another
   SHA-256 than the manifest (`workspace_checksum`). The engine extracts
   it (no link or path out of the working directory, no device file) and
   continues at the failed action. A
   `rerun_followup` attempt needs no archive: the engine clones the pull
   request branch from the mirror.

`swarm-packages.txt` lists the extra Python packages for `callable`
actions. Each line needs a pinned version and a hash.

## Isolation suite

`isolation/` holds the adversarial tests. They run in a kind cluster against
a test double of imbi-api (`isolation/fake_api.py`) that serves the runner
and executor routes, an Anthropic-compatible model, and a GitHub write route.
Only the `isolation` image target contains this directory; the `runtime`
target and the wheel do not.

```sh
apps/harness/isolation/run-kind.sh
```

The script builds the `isolation` image target, loads it into the cluster,
deploys the fake API and the test pod, runs the in-pod suite, and then runs the
lifecycle suite (`SIGTERM`, partition) from the host.
