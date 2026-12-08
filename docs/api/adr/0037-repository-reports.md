# ADR 0037: Repository Reports

Date: 2026-12-04

## Status

Proposed

Related: [ADR 0013](0013-deployment-plugin-type.md) (deployment plugin type), [ADR 0015](0015-cyclonedx-1.7-sbom-standard.md) (SBoM per release), [ADR 0017](0017-autonomous-deployment-principals.md) (autonomous principals), [ADR 0021](0021-workflow-contract.md) (workflows), [ADR 0027](0027-workflow-script-step.md) (script step), [ADR 0032](0032-plugin-workflow-steps.md) (plugin workflow steps), [ADR 0033](0033-drift-classifier.md) (drift classifier).

## Context

A monorepo holds several applications that are built, versioned, and deployed on their own, often with shared libraries that they all use. Each of these applications should be an Imbi project with its own drift, releases, environment state, and deploys.

Several projects can already point at one GitHub repository: the GitHub plugin keeps the default `shareable_service_identifier = True`. But Imbi does not know which part of the repository a project is, so each project on a shared repository sees the whole repository:

| Feature | What a project on a shared repository sees |
|---|---|
| Drift | Release drift counts every commit since the newest version tag, and environment drift counts every commit between two environments, for every application. |
| Latest release | The newest tag that matches `RELEASE_VERSION_RE`. A tag for one application, such as `app-a@1.4.0`, does not match, so Imbi sees no releases. |
| Environment state | The newest successful GitHub Deployment in the environment, for any application. `get_environment_state` filters by environment only. |
| Promote and cut release | One tag for the whole repository. The `_REF` pattern of the release workflow step refuses `@` and `/`, so it cannot name a tag for one application. |
| CI status before promote | Every check run on the commit. A failed check of one application blocks the promote of another unless a person acknowledges the failure. |
| Webhooks and workflows | Each delivery goes to every project with an edge to the repository (ADR 0021). |
| Commits and pull requests | Every commit and pull request in the repository. |
| GitHub doctor, homepage | Each project expects the repository homepage to be its own Imbi page, and the lifecycle plugin and the doctor's fix action write it. Only one project can pass, and a fix for one project breaks another. The `set_homepage` integration option turns the write off for every repository of the Integration, not for one repository. |

Imbi cannot find out by itself which applications a commit changes. The answer comes from the build graph: a change to `libs/button` changes every application that uses it, and a list of folders does not capture that. The tool that knows the graph (turbo, nx, bazel, or a script) runs in the repository's CI. Imbi's workflow steps cannot run it: the script step has no network and no file system (ADR 0027), and plugin steps call remote APIs but do not check out or build a repository (ADR 0032).

Imbi already uses this pattern for drift. CI decides for each commit whether the commit is drift and writes the verdict as a git note on `refs/notes/imbi-drift`, for example `{"drift_detected": true}`. Imbi reads the notes when the notes ref is pushed, and stores one verdict for each commit in the ClickHouse `commit_drift` table. ADR 0033 added the drift classifier as a second writer, and kept the rule that a commit with no verdict shows as drift.

## Decision

### The repository reports, Imbi reads

A repository can publish two reports about itself. CI computes each report once, when the fact becomes true, and stores it next to the commit it describes. Imbi reads the reports. Imbi never asks the repository a question and waits for the answer.

- A **change report** says which units a commit changes. CI writes one for each commit on the default branch, and a pull request report for each open pull request.
- A **release report** says which unit versions a release made. The release workflow writes one after each release.

A **unit** is one thing in the repository that is released and deployed on its own, for example an application such as `app-a` or a library such as `libs/button`. Imbi treats every unit the same way. The repository names its units. Imbi does not interpret the names; it only compares them with the unit a project declares.

A repository without reports, and a project without a unit, work as they do today.

### Change report

The change report extends the drift note on `refs/notes/imbi-drift`, so the webhook, the backfill, and the resync paths stay the same. The note gets a version and a `units` object:

```json
{
  "schema": 1,
  "drift_detected": true,
  "drift_paths": ["apps/app-a/src/index.ts", "libs/button/src/button.tsx"],
  "units": {
    "button": {"drift_detected": true, "checks": ["build button"]},
    "app-a": {"drift_detected": true, "checks": ["build app-a"]},
    "app-b": {"drift_detected": true, "checks": ["build app-b"]}
  }
}
```

- The report lists a unit when the commit changes what the unit ships, also through a shared library. Here `button` is listed because it changed, and `app-a` and `app-b` because they use it. For a turbo repository, the list is what `turbo ls --affected` gives for the commit, less the repository's own ignore rules.
- `checks` names the check runs that belong to the unit. A check run that no unit names applies to every unit, so a check for the whole repository, such as lint, still gates every promote.
- A report can also list a unit that the commit does not change, with `drift_detected: false`, to name its checks. CI names the checks of every unit it runs checks for, so a check of an unchanged unit gates only that unit.
- A note with a `units` object is a complete report: a unit that it does not list has no drift from the commit, so `"units": {}` means that the commit changes no unit. A note with no `units` key does not attribute the commit.
- The top-level `drift_detected` and `drift_paths` keep their meaning for projects without a unit.
- A report on a merge commit covers every commit of its pull request, as the classifier's answer does in ADR 0033.
- A pull request report describes the whole pull request against its merge base. CI adds it to the note on the pull request's head commit, under `pull_requests`, keyed by the merge-base SHA. Two pull requests that share a head commit but have different bases each keep their own report, and a pull request whose base moved has no report for its new merge base until CI runs again:

    ```json
    {
      "schema": 1,
      "pull_requests": {
        "9f2c1e7": {"units": {"app-a": {"drift_detected": true, "checks": ["build app-a"]}}}
      }
    }
    ```
- The release workflow also writes a change report for its version-bump commit. Without it, each release of one unit shows as drift on every other unit.

### Release report

The release workflow writes the release report as a note on the release commit, on a second notes ref, `refs/notes/imbi-releases`:

```json
{
  "schema": 1,
  "batch": "rel-41",
  "units": {
    "button": {"version": "1.3.0", "tag": "@acme/button@1.3.0"},
    "app-a": {"version": "1.4.0", "tag": "app-a@1.4.0"},
    "app-b": {"version": "0.10.0", "tag": "app-b@0.10.0"}
  }
}
```

The report records what was released, not what was asked for. If Imbi asked for two versions and one publish failed, the report lists one. `batch` is an identifier that the repository chooses for one run of its release workflow.

A batch comes from the repository's release workflow only. When Imbi starts a release, it asks for one unit and one version, so the batch has one unit unless the workflow itself releases more. Imbi never asks for several units and never chooses the version of another unit.

### Storage

- Unit verdicts go to a new ClickHouse table, `commit_unit_drift`, one row for each commit and unit, with the unit's `checks`. Each row has the `recorded_at` of the commit's `commit_drift` row, so a later note that drops a unit also drops it for readers.
- `commit_drift` gets `units_reported`, true when the note had a `units` object. Classifier rows keep `false`.
- Pull request reports go to a new table, `pull_request_unit_drift`, one row for each head commit, merge base and unit. They never become commit verdicts.
- Release reports go to a new table, `release_unit_reports`, one row for each release commit and unit.
- Rows are keyed by project, as in `commit_drift`. Each project on a shared repository already ingests each notes push on its own.

### Per-project settings

Three options on the project's GitHub deployment binding (`capability_options`, next to `artifact_workflow`) connect the project to its part of the repository:

| Option | Example | Meaning |
|---|---|---|
| `repository_unit` | `app-a` | The unit that is this project in the reports. |
| `tag_prefix` | `app-a@`, `@acme/button@` | Only tags with this prefix are releases of this project. Imbi removes the prefix, parses the rest with `RELEASE_VERSION_RE`, and applies the project's tag formats to the rest. Empty means plain tags, as today. |
| `deployment_match` | `{"unit": "app-a"}` | Only GitHub Deployments whose payload has these keys and values belong to this project. The default is `{"unit": "<repository_unit>"}`, and Imbi adds it to the payload of each Deployment it creates for the project, so a project matches what it sends. A project with a unit never has an empty match. |

Tags and Deployments use settings, not reports, because a naming convention answers them. Only "which units does this commit change" needs the build graph.

Two projects on one repository cannot declare the same `repository_unit`.

Projects with the same empty `tag_prefix` share one version line. A repository that releases all its applications with one version needs nothing more.

### What changes for a project with a unit

| Feature | Behavior |
|---|---|
| Release drift | Commits since the project's latest release that the change report lists for the unit with `drift_detected: true`, plus commits that no report attributes (see below). |
| Environment drift | The same rule for the commits between the commits that two adjacent environments run. |
| Drift on a release's own commit | The unit's verdict for the commit that the release tag points at. |
| Latest release and suggested version | From tags with the project's `tag_prefix`. The suggested bump uses the project's drift commits only. |
| Release notes | From the project's drift commits only. |
| Environment state | The newest successful Deployment in the environment that matches `deployment_match`. GitHub marks a Deployment `inactive` when any later Deployment in the environment succeeds, also one of another unit. For a project with a unit, a Deployment is superseded only when a later matching Deployment exists, its event is not recorded as `rolled_back` for another unit's deploy, and only matching Deployments count toward `active_scan_limit`. |
| Promote and cut release | The dispatch of `artifact_workflow` adds a `unit` input. Imbi expects the tag `<tag_prefix><version>`, and the existing-tag check and version drafting use the prefix. The `_REF` pattern of the release and deploy steps also accepts `<name>@<version>` and `@<scope>/<name>@<version>`. |
| CI status before promote | The unit's checks and the checks that no unit names. A check that the unit names but that has no check run on the commit makes the status unknown. |
| Webhooks and workflows | A tag or release delivery goes only to the projects whose `tag_prefix` the tag has. A deployment delivery goes only to the projects whose `deployment_match` its payload matches. A push delivery goes to every project on the repository, as today, because its report does not exist yet. |
| Commits and pull requests | The lists show the commits that change the unit (its verdict is `drift_detected: true`, or the commit is not attributed and no whole-commit `false` clears it), with a toggle to show the whole repository. A unit listed only to name its checks does not put the commit in its list. A pull request is in the list when its report for its current merge base says the unit changes. When no report matches the merge base, also after the base branch moves, the pull request is in the list if any of its commits is. |
| GitHub doctor, homepage | When several projects point at the repository, the check passes when the homepage is the Imbi page of any of them. The lifecycle plugin and the fix action do not replace a homepage that points at another project on the repository. |
| SBoM | Stored on the unit's release, as ADR 0015 already does for each release. |

### Existing projects do not change

Every change in this ADR applies only to a project that sets `repository_unit`. A project without it takes none of the new paths:

- **Notes.** Imbi reads only `drift_detected` and `drift_paths` from a note without `units`, as today. An Imbi version without this ADR ignores `schema` and `units`, so a repository can write the new notes first.
- **Storage.** The change adds two tables and one column with a default. No existing column, key, or row changes. The drift classifier writes the same rows.
- **Drift, releases, environment state, the CI gate.** Without a unit, each reader uses the whole-commit verdict, the plain tags, every Deployment in the environment, GitHub's `inactive` mark, and every check run, as today.
- **Promote and deploy.** Without a unit, the dispatch has no `unit` input, Imbi adds nothing to the Deployment payload, and no batch is read.
- **Webhooks.** A project without a unit gets every delivery for its repository, also when other projects on the repository have units.
- **`_REF`.** Every value that the pattern accepts today is still accepted. The two new shapes are added, and each path segment is still quoted.
- **A repository with both kinds of project.** A project without a unit sees the whole repository, next to projects with units.

One change reaches projects without a unit: the homepage check. It applies when several projects already share a repository. Today all but one of them fail the check, and the lifecycle plugin of each overwrites the homepage of the others. After this change they all pass and the homepage stays. A repository with one project is not affected.

A project adopts the change when a person sets `repository_unit`, and goes back when the option is cleared. The stored unit verdicts stay and are not read.

### A missing report means unknown

A commit is attributed when its note has a `units` object (`units_reported`). Then a unit that the report lists has the verdict the report gives, and a unit that it does not list has no drift from the commit.

A commit can have a verdict but not be attributed: its note is older than the adoption, its note has no `units`, or its only verdict comes from the drift classifier, which sees the diff but not the build graph. A commit can also have no verdict, because CI failed or has not run yet.

- A `drift_detected: false` verdict for the whole commit, from a note or from the classifier, clears the commit for every unit. When nothing in the commit can change the deployed application, no unit can drift.
- Any other commit that is not attributed counts as drift for every unit on the repository, and Imbi marks it as not attributed. A project with such commits in its drift range shows a warning next to its suggested version.

Imbi never reads a missing report as "no drift", because that reading lets a change that was not released look released. ADR 0033 keeps the same rule for verdicts of the whole commit.

When a repository adopts the reports, its CI writes notes for the commits since each unit's latest release. Notes can be added to old commits, and Imbi reads them from the notes push. The commit-sync resync skips a commit that already has a verdict. For a project with a unit it also reads again the note of a commit that has a verdict but no unit verdicts.

### Units released together deploy together

A release report groups the unit versions of one run of the release workflow. When a person promotes or deploys one unit's version to an environment, Imbi reads the release report of that version, finds each other unit in the batch whose project has that environment and runs an older version there, and asks for confirmation:

> Release batch `rel-41` also changed `app-b` (0.9.2 → 0.10.0). Both will be deployed.

On confirmation, Imbi creates one Deployment for each unit, each matching that unit's `deployment_match`. To deploy only the one unit, the request must set `acknowledge_partial_release: true`. The UI offers this behind a warning that the environment will run a combination that was never released together. As with `acknowledge_ci_failure`, an autonomous principal cannot set it (ADR 0017).

A unit that is alone in its batch deploys with no confirmation. So does a rollback: a deploy of a version older than the one the environment runs deploys that unit only.

The confirmation covers other projects, so:

- The person needs the deploy permission on each project in it. When the person lacks it for a project, or the project has an open blocker or a release in flight, Imbi names that project and offers only the partial deploy.
- Each Deployment succeeds or fails on its own. Imbi shows each result and does not roll back the others.
- A unit in the batch that no project declares is ignored.
- An autonomous principal can deploy a batch only when it can act on every project in it. Otherwise Imbi refuses the request.

## Consequences

- A monorepo can have one Imbi project for each application, each with its own drift, releases, environment state, and promote, in place of one project for the whole repository.
- The monorepo build tool stays out of Imbi. A repository that uses nx or bazel writes the same reports with its own tool.
- Imbi trusts the reports as it already trusts drift notes, and for more. A report now also decides which checks gate a unit and which units deploy together. A person who can push to the notes refs can change both.
- Each CI run does more work: one query for the affected units and one notes push for each commit. A repository whose CI already finds the affected units pays only for the push.
- Each project ingests each notes push on its own, so the GitHub API calls and the stored rows grow with the number of projects on the repository.
- The notes ref gets a note for each push to a pull request. The repository must prune notes of commits that no longer exist. CI must retry a notes push that loses a race, and must add its `pull_requests` entry to the note without removing the entries of other bases.
- Existing projects keep their behavior (see "Existing projects do not change").
- The release workflow of a repository that uses units must declare a `unit` input, because `workflow_dispatch` refuses undeclared inputs with a `422`.

## Alternatives Considered

- **Imbi computes the units.** Imbi would clone the repository and run the build tool. Every monorepo tool, its runtime, and its cache would be in Imbi, Imbi would run repository code, and the work would repeat what CI already does.
- **Path globs for each project.** Each project lists its folders, and Imbi filters `drift_paths`. A change to a shared library is missed, or must be listed by hand under each application that uses it, and the lists go out of date with no warning. Globs can be added later as a fallback for a repository with no shared code, with no change to the reports.
- **The drift classifier attributes units.** The classifier sees the diff but not the build graph. It would guess for shared libraries, which is the case that matters, and it gives a probability where the build tool gives a fact.
- **Imbi asks the repository on demand.** Imbi would start a workflow to answer "what changed since X" when a page loads or a promote starts. Each answer takes minutes and needs a workflow run. A report for each commit answers any range as a union, so nothing is asked at read time.
- **One project for each repository.** This is the current state. It has no drift, environment state, or promote for one application, and a promote tags and deploys the whole repository, so delivery must stay off.
- **A release group object.** Projects would join a named group to share a version line. A shared empty `tag_prefix` already does this, and the release report's `batch` records which versions were released together.

## Not decided here

- Whether a project can replace the default `deployment_match`, for Deployments that the repository creates without Imbi.
- Whether the commit and pull request lists show the unit or the whole repository by default.
- Whether a person can cut a release from one project's page when projects share an empty `tag_prefix`, because the release makes the version for every project on that line.
- Whether the release report stays on a notes ref or moves to an asset on the batch's GitHub Release, which Imbi also reads.
