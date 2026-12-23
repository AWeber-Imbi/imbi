# ADR 0042: Deployment Verification

Date: 2026-12-23

## Status

Proposed

Related: [ADR 0039](0039-initiative-processes-and-gates.md) (Imbi promotes
to production, checks reported on a ticket hold its promotions, and a stage
can roll back).

## Context

The Deployments page of a project shows what each environment runs and
what is ready to promote. It does not show whether the tests that run
*after* a deployment are still running. A person can read staging as ready
for production while the staging acceptance tests are still running, or
after they failed.

Imbi already has a CI status for each commit (pass, fail, warn, or
unknown), and the promote gate reads it for the deployed commit. That
gives the wrong answer here, for three reasons:

- **A running build reads as unknown.** The GitHub plugin returns
  `unknown` while any check run on the commit is not complete. Imbi cannot
  tell "still running" from "never ran", and the gate lets `unknown`
  through.
- **These tests belong to a deployment, not to a commit.** The same commit
  is tested again in each environment that it reaches. We saw one API
  commit go to testing, staging, and production in 12 minutes, and each
  environment had its own acceptance run on that commit. Those runs are
  check runs of the commit, so the CI status mixes them. A failed testing
  run blocks a promote from staging to production, and a commit would read
  as running while *any* environment tests it.
- **The gate can miss a failure.** `get_check_status` reads only the first
  page of check runs (30). A commit that reached three environments had
  100.

Imbi also promotes on its own for initiatives (ADR 0039). There, a failed
check sends a ticket back and can roll back, but only for checks that are
reported on the ticket (`check.reported`). A failed acceptance run is not
reported, so Imbi does neither.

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
set of shared, reusable workflows. The job runs only when the state is
`success`, so GitHub also records a `skipped` run for each `queued` and
`in_progress` status. Most deployable projects test nothing after a
deployment, because their checks are in the deploy job itself.

GitHub starts no workflow for an event that a workflow made with its
`GITHUB_TOKEN`. A deploy workflow that posts deployment statuses with that
token starts no verification. The projects above post them with a GitHub
App token.

## Decision

### Deployment verification

The **deployment verification** of a deployment is the CI that the
deployment starts when it succeeds, such as acceptance tests against the
environment that it reached. Each deployment has one verification state:

| State | Meaning |
|---|---|
| `none` | The deployment started no verification, and none is expected. |
| `pending` | A verification run is queued or running, or one is expected and has not started. |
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

### Each result gates once

A verification run is a check run of the deployed commit, so without a
change it gates twice: as the commit's CI status in every environment, and
as the verification of its own environment. Verification runs leave the
CI status:

- The GitHub plugin drops the check runs of `deployment_status` workflow
  runs when it computes a commit's CI status. The commit's CI status is
  then the CI of the commit, and each verification gates only for its
  environment.
- `CheckStatus` gets the value `pending`. The GitHub plugin returns it when
  a check run that remains is not complete, in place of `unknown`. The CI
  status and the deployment verification then use the same values, and
  verification adds `none`.
- `get_check_status` reads every page of check runs, as the commit sync
  does. This fixes the missed failures now, and does not wait for this
  ADR.

The CI status gate does not change otherwise. Only `fail` gates.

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

### An environment that verifies

A project and environment **verifies** after Imbi sees a verification run
for a deployment there. Imbi stores this for the project and environment.
Then:

- A new deployment there with no runs yet is `pending`, not `none`. This
  covers the seconds before a run starts, and a run that waits in a
  concurrency queue.
- If no run starts within 30 minutes of the deployment's success, the
  state is `unknown`.
- A person can clear the flag, for example after the project removes its
  verification workflow.

The first verified deployment of a project and environment reads `none`
until its run starts. After that, Imbi expects a run.

### Plugin contract

`DeploymentCapability` gets an optional method that returns the
verification state of a deployment and the URL of each run. The default
returns `none`, in the same way that `get_check_status` returns `unknown`
by default. Plugins for other code hosts implement it in their own way,
or not at all.

### Keeping it current

Imbi stores the verification state and the runs on the `Deployment` node,
which the deployment pages and the initiative code read. It does not ask
the code host each time a page loads.

- A `workflow_run` webhook with `event == deployment_status` updates the
  state of the deployment that the run belongs to. Imbi already receives
  `workflow_run` webhooks to sync commits.
- When Imbi records a deployment as succeeded, it asks once for the
  verification runs.
- A deployment that is `pending` is asked again on a schedule, in case a
  webhook is lost.

### Verification is a check on the ticket

When a deployment's verification settles, Imbi reports it as a check
(`check.reported`) on the tickets whose work the deployment ships, with
the environment and the commit. The check passes on `pass` and fails on
`fail`. ADR 0039's handling then applies with no new code: a failed check
holds the promotions of the ticket, sends the ticket back to the stage
that builds the work, and rolls back when the stage has the `rollback`
option. Automatic rollback stays opt-in, so a flaky acceptance test does
not roll back production unless a team asked for that.

A `deployed` stage waits for the verification too: the `deployed` fact
counts when the deployment succeeded and its verification is `pass` or
`none`. A ticket does not close before its tests fail.

### The promote gate

A promote reads the verification of the deployment that the source
environment runs now. People and Imbi get different rules, because a
person can judge a cancelled or unreadable run, and Imbi cannot:

| State | A person promotes | Imbi or an agent promotes |
|---|---|---|
| `pass`, `none` | Yes | Yes |
| `pending` | After acknowledging it | Holds, and checks again each round |
| `warn`, `unknown` | Yes, with a warning | Holds until a person promotes |
| `fail` | After acknowledging it, recorded as a CI override | Never |

- For initiatives, `initiative_promote.check()` tests the verification
  before Imbi queues a promotion, as it tests failed checks. A `pending`
  source holds the promotion and is checked again in the next round. It is
  not refused, so it does not wait 15 minutes to be tried again.
- The promote route also refuses an agent or a workflow on `pending`,
  `warn`, `unknown`, and `fail`, for callers that do not go through
  `check()`. An agent or a workflow cannot acknowledge.

### What people see

- On the Deployments page, each deployment shows its verification state,
  with a link to each run. While it is `pending`, the page says what is
  running, for example "Verifying: Playwright acceptance (staging)".
- `none` shows nothing.

## Consequences

- Projects that test after a deployment get the feature with no change.
  Projects that do not see no change.
- A project can add verification by adding a workflow with
  `on: deployment_status`. Imbi needs no configuration.
- A commit's CI status no longer includes the acceptance runs. A failed
  testing run no longer blocks a promote from staging to production; it
  fails the testing deployment's verification instead.
- Every workflow that starts on `deployment_status` counts as
  verification. Today every such workflow that we found is a test suite.
  If a team adds another kind, for example a Slack notification, it will
  show as verification, and we will need a way to exclude it.
- The link depends on the time, not on an id. If two deployments of the
  same commit succeed in the same second, rule 3 can give a run to the
  wrong one.
- A project whose deploy workflow posts statuses with `GITHUB_TOKEN` reads
  `none`, because GitHub starts no verification for it.
- Imbi promotes less on its own: `warn` and `unknown` need a person. That
  is the cost of never shipping an unverified deployment unattended.
- Each check costs one or two more GitHub API calls for each deployment.
  Webhooks do most of the work, so the cost stays small.
- Scheduled jobs that deploy from a workflow chain create no GitHub
  deployments. They get no verification until Imbi records their
  deployments in another way. That is a separate problem.

## Alternatives

- **Keep the verification in the commit's CI status.** The runs are on the
  deployed commit, so the CI status already includes them. But it mixes the
  runs of every environment that the commit reached, so staging would read
  green after only testing passed, or red because testing failed.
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
- **A fixed wait after each deployment for runs to start.** Simple, but
  every project that does not verify would read `pending` for that time,
  and a run that starts late would still be missed.
