# ADR 0042: Deployment Verification

Date: 2026-12-23

## Status

Proposed

Related: [ADR 0039](0039-initiative-processes-and-gates.md) (Imbi promotes
to production and checks the health).

## Context

The Deployments page of a project shows what each environment runs and
what is ready to promote. It does not show whether the tests that run
*after* a deployment are still running. A person can read staging as ready
for production while the staging acceptance tests are still running, or
after they failed.

Imbi already has a CI status for each commit (pass, fail, warn, or
unknown). That does not answer this question, for two reasons:

- **A running build reads as unknown.** The GitHub plugin returns
  `unknown` while any check run on the commit is not complete. Imbi cannot
  tell "still running" from "never ran".
- **These tests belong to a deployment, not to a commit.** The same commit
  is tested again in each environment that it reaches. We saw one API
  commit go to testing, staging, and production in 12 minutes, and each
  environment had its own acceptance run on that commit. A result for each commit mixes the three. The promote
  gate also reads the commit on the default branch, not the commit of the
  tag, so it never sees these runs.

### How projects verify today

On GitHub, the link between a deployment and its tests already exists.
When a deployment succeeds, GitHub sends a `deployment_status` event, and
workflows with `on: deployment_status` start on the deployed commit. In
December 2026 we looked at about 70 active repositories of one large
installation, by kind of project:

| Kind of project | Deploys | Runs tests after a deployment |
|---|---|---|
| Front-end applications | Yes | Yes, browser acceptance tests |
| APIs | Yes | Yes, in every repository that we looked at |
| Hosted services | Yes | One of eight |
| Infrastructure as code (Terraform) | Yes | No |
| Daemons | Yes | No |
| Database schemas | One deploy tool; the others build artifacts | No |
| Scheduled jobs | Terraform apply after CI, with no GitHub deployment | No |
| Libraries and Docker images | No, release only | No |

All projects that test after a deployment use the same pattern, from one
set of shared, reusable workflows. The job runs only when the
state is `success`, so GitHub also records a `skipped` run for each
`queued` and `in_progress` status. Most deployable projects test nothing
after a deployment, because their checks are in the deploy job itself.

## Decision

### Deployment verification

The **deployment verification** of a deployment is the CI that the
deployment starts when it succeeds, such as acceptance tests against the
environment that it reached. Each deployment has one verification state:

| State | Meaning |
|---|---|
| `none` | The deployment started no verification. |
| `pending` | At least one verification run is queued or running. |
| `pass` | All verification runs passed. |
| `warn` | No run failed, but at least one was cancelled or stale. |
| `fail` | At least one verification run failed or timed out. |
| `unknown` | Imbi could not ask, for example because of a network error or a token that cannot read Actions. |

- `none` and `unknown` are different. `none` means nothing is set up, and
  the page shows nothing. `unknown` means Imbi could not ask, and the page
  says so. This is the same lesson as `not_applicable` for the CI status
  (#211).
- A deployment that did not succeed has no verification. Its own failure
  is the answer.
- A project with no deployments, such as a library or a Docker image, has
  no verification. This needs no special case.

### CI status gets `pending`

`CheckStatus` gets the value `pending`. The GitHub plugin returns it when
any current check run on the commit is not complete, in place of
`unknown`. The CI status and the deployment verification then use the same
values, and verification adds `none`.

The CI status gate does not change. Only `fail` gates.

### Which runs verify which deployment

A deployment's verification runs are found from the code host, and are not
configured in Imbi. For GitHub:

1. List the workflow runs with `event=deployment_status` and the deployed
   commit as `head_sha`.
2. Drop the runs whose conclusion is `skipped`. These are the runs for the
   `queued` and `in_progress` statuses.
3. Give each run to the deployment of that commit whose `success` status
   is the latest one at or before the run's `created_at`.

A run starts a few seconds after its `success` status, so rule 3 gives it
to the correct deployment, also when the run takes longer than the time
to the next deployment. A run that is started again keeps its deployment,
and its latest attempt counts.

A workflow run does not name the deployment that started it, so the link
uses the commit and the time. No other link exists in the GitHub API.

### Plugin contract

`DeploymentCapability` gets an optional method that returns the
verification state of a deployment and the URL of each run. The default
returns `none`, in the same way that `get_check_status` returns `unknown`
by default. Plugins for other code hosts implement it in their own way,
or not at all.

### Keeping it current

Imbi stores the verification state with the deployment's record in the
operations log, and does not ask the code host each time a page loads.

- A `workflow_run` webhook with `event == deployment_status` updates the
  state of the deployment that the run belongs to. Imbi already receives
  `workflow_run` webhooks to sync commits.
- When Imbi records a deployment as succeeded, it asks once for the
  verification runs.
- A deployment that is `pending` is asked again on a schedule, in case a
  webhook is lost.

There is a gap of a few seconds between a deployment's success and the
start of its runs. In that gap, a new deployment reads `none`. If the last
deployment to the same environment had a verification, a new deployment
with no runs reads `pending` for its first five minutes.

### What people see

- On the Deployments page, each deployment shows its verification state,
  with a link to each run. While it is `pending`, the page says what is
  running, for example "Verifying: Playwright acceptance (staging)".
- `none` shows nothing.

### The promote gate

A promote reads the verification of the deployment that the source
environment runs now:

- `fail` needs a person to acknowledge it. Imbi records the decision as a
  CI override.
- `pending` needs a person to acknowledge it.
- An agent or a workflow cannot acknowledge either state. On `pending` it
  gets a `409` with `Retry-After` and waits. On `fail` it stops.
- `pass`, `warn`, `none`, and `unknown` do not gate. A failure to ask must
  never read as a failed verification.

## Consequences

- Projects that test after a deployment get the feature with no change.
  Projects that do not see no change.
- A project can add verification by adding a workflow with
  `on: deployment_status`. Imbi needs no configuration.
- Every workflow that starts on `deployment_status` counts as
  verification. Today every such workflow that we found is a test suite.
  If a team adds another kind, for example a Slack notification, it will
  show as verification, and we will need a way to exclude it.
- The link depends on the time, not on an id. If two deployments of the
  same commit succeed in the same second, rule 3 can give a run to the
  wrong one.
- Each check costs one or two more GitHub API calls for each deployment.
  Webhooks do most of the work, so the cost stays small.
- Scheduled jobs that deploy from a workflow chain create no GitHub
  deployments. They get no
  verification until Imbi records their deployments in another way. That
  is a separate problem.

## Alternatives

- **Read the commit's CI status.** The runs are on the deployed commit, so
  the CI status would include them. But it mixes the runs of every
  environment that the commit reached, so staging would read green after
  only testing passed.
- **Read a test results dashboard.** A QA dashboard can collect the same
  results from GitHub. It would be a second source of truth, and a
  dependency on a service that other Imbi installations do not have.
- **Match runs by the environment in their name.** The workflows put the
  environment in the run name, for example `[staging] Playwright
  acceptance`. That is a convention of these workflows, not of GitHub, and
  it breaks when a team renames a workflow.
- **Ask each workflow to post a status on the deployment.** That would
  give an exact link, but a status after `success` changes what the
  deployment itself reports, and every workflow would need a change.
- **Configure the verification workflows in Imbi.** Exact, but every
  project would need configuration to get what the convention already
  gives.

## Open questions

- Should `warn` gate? A cancelled acceptance run means the deployment was
  not verified. The CI status does not gate on `warn`, and this ADR keeps
  the two the same.
