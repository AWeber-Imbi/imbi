# Imbi

Imbi records who owns each project, where it runs and how healthy it is, and it runs the agents and workflows that keep projects in shape.

## Organizations and projects

**Organization**:
The top-level tenant. Teams, projects, environments, integrations, agents and workflows each belong to one organization.
_Avoid_: tenant

**Team**:
A group of people in an organization that owns projects, agents and workflows.

**Project**:
One thing a team builds and runs, such as a service, library, site or job.

**Project Type**:
A classification of projects that decides which blueprints, scoring policies and delivery mode apply. A project can have more than one.

**Environment**:
A place where projects run, such as Testing, Staging or Production.

**Promotion Path**:
The ordered environments that work moves through on its way to production.
_Avoid_: pipeline, release train, environment order

**Promotion Step**:
Two adjacent environments on a promotion path, such as Testing to Staging.
_Avoid_: gap, environment pair

**Terminal Environment**:
An environment marked as the end of a promotion path, usually Production. Work counts as shipped once it reaches one.

**Blueprint**:
An admin-defined schema that adds attributes to a kind of entity, such as projects, tickets or deployments, or to a relationship between two kinds.

**Attribute**:
A named value on an entity, such as a project's name or its framework. An entity has built-in attributes, and blueprints add more.

**Project Fact**:
An attribute on a project that a blueprint defines, such as its framework or test coverage. Every project fact is an attribute, but a project's built-in attributes, such as its name, are not facts.

**Project Dependency**:
A project that another project depends on.

**Catalog**:
All the projects Imbi tracks.

**Tag**:
An organization-defined keyword attached to records such as agents and documents. A version tag in a project's git repository is a release tag.

**Link Definition**:
An organization-defined kind of link that projects can have, such as a GitHub repository or a Grafana dashboard. It can carry a URL template.
_Avoid_: link type

**Link**:
A project's URL for one link definition.

**Relocation**:
Moving the remote resource behind a project, such as moving its GitHub repository to another organization, after the project's type or team changes.
_Avoid_: transfer

## Delivery

**Delivery Mode**:
How Imbi ships a project: deployable (to environments), releasable (as tagged releases only) or disabled. It comes from the project type and can be overridden per project.

**Release**:
A tagged version of a project, with release notes. A release is cut, can be blocked, and is deployed to environments.

**Release Notes**:
The human-editable description of what changed in a release.

**Tag Format**:
The allowed pattern for new release tags: semantic, calendar, git short SHA or any.

**Promote**:
Deploying what one environment runs into the next environment on its promotion path, cutting a release first if needed.

**Release Workflow**:
The CI workflow on a project's code host that Imbi starts to build a release. It is unrelated to Imbi workflows.
_Avoid_: artifact workflow

**Blocker**:
A record that stops a release from being deployed, promoted or published until someone resolves it.

**Deployment**:
One rollout of a project's release or commit into one environment.

**Current Release**:
The release a project runs in one environment right now.

**Unattached Deployment**:
A deployment Imbi recorded before it could match it to a release. Imbi attaches it later.
_Avoid_: early deployment

**Rollback**:
Redeploying an earlier release or commit to an environment.

**Release Period**:
A date window in which deploys to chosen environments need an admin's approval.
_Avoid_: sensitive release period

**Release Approval**:
An admin's permission for one commit of one project to enter one environment during a release period. It ends with the period and can be revoked.

**CI Status**:
The result of CI for one commit, such as pass, fail, pending or unknown.
_Avoid_: check status

**Deployment Verification**:
The CI that a deployment starts when it succeeds, such as acceptance tests against the environment it reached. A deployment can have none.
_Avoid_: post-deploy checks, smoke status

**CI Override**:
A person's recorded decision to deploy, promote or release a commit whose CI or deployment verification failed. Only a person can make one.

**Drift**:
Changes that exist but have not shipped yet. Imbi tracks drift across each promotion step, between a project's latest release and newer commits, and on a release's own commit.

**Environment Drift**:
Drift across a promotion step. Its two environments run different code, and CI has not shown that every commit between them is clean.

**Release Drift**:
Drift between a releasable project's latest release and newer commits that CI has not proven clean.
_Avoid_: commit-to-release drift

**Drift Verdict**:
CI's per-commit answer to whether a commit is drift. A range of commits counts as proven clean only when every commit in it has a "no drift" verdict.

**Drift Classifier**:
A decision model that gives a drift verdict for commits CI left without one. It can clear only documentation, CI, test or metadata changes, and a verdict from CI always overrides it.

**Pull Request**:
A proposed change on a code host, synced into Imbi. Imbi uses this name for every code host's equivalent.
_Avoid_: merge request, change request

**Pending Deploy**:
A merged pull request whose change has not reached a terminal environment yet.
_Avoid_: merged not deployed

**SBOM**:
The software bill of materials Imbi ingests for a release, in CycloneDX format, listing the components the release includes.

**Component**:
A piece of third-party software that a release includes, as listed in its SBOM.
_Avoid_: package

**Component Version**:
One version of a component.
_Avoid_: component release, package version

**Component Status**:
A governance flag, such as deprecated or forbidden, on a component or on one component version.
_Avoid_: mark, governance mark

**Ecosystem**:
The packaging system a component comes from, such as npm, PyPI or Maven.
_Avoid_: package type

**Advisory**:
A published security advisory, such as a CVE or GHSA, recorded against component versions.

**CVE Catalog**:
Imbi's daily copy of the public CVE List, which supplies advisory severity and descriptions.

## Health

**Scoring Policy**:
An admin-defined rule that rates one aspect of a project from 0 to 100 and carries a weight.

**Project Health Score**:
A project's score from 0 to 100, the weighted average of the scoring policies that apply to it.
_Avoid_: quality score

**Stack Health Score**:
The average of all project health scores.

**Score Band**:
One of the named ranges that group project health scores, such as Healthy or At risk.
_Avoid_: score bucket

**Rescore**:
Calculating a project's health score again.
_Avoid_: recompute

**Doctor**:
Per-project checks that a project is set up correctly in Imbi and in its integrations, with one-click fixes for some failures.

**Finding**:
One result of a Doctor check, rated Pass, Warn or Fail.

**Remediation**:
A plugin's offer to fix a finding, and running that fix. A finding with a remediation is fixable.

**Operations Log**:
The human-readable record of operational changes to projects, such as deployments, restarts and migrations.

**Operations Log Entry**:
One record in the Operations Log.
_Avoid_: event

**Maintenance Operation**:
An admin-run job that acts across every project at once, such as applying sync fixes or reindexing search.

## Integrations

**Plugin**:
An installable package that connects Imbi to an external platform, such as GitHub, AWS or PagerDuty, and offers capabilities.

**Integration**:
A configured instance of a plugin, with its own options and credentials. One plugin can back many integrations.
_Avoid_: third-party service, service application

**Capability**:
One kind of work a plugin offers through an integration, such as deployment, logs or identity. Each capability is turned on per integration.
_Avoid_: plugin type

**Capability Assignment**:
Turning on an integration's capability for a project type or for one project.
_Avoid_: capability binding

**Project Service**:
The record that a project exists in an integration's remote system, such as its GitHub repository or PagerDuty service, with its identifier there.
_Avoid_: service connection, integration link

**Integration-wide Capability**:
A capability, such as identity, that applies to a whole integration rather than through capability assignments.
_Avoid_: organization-wide capability

**Plugin Entity**:
A record of a kind that a plugin adds to Imbi, such as an AWS account.

**Token Exchanger**:
The part of a plugin that trades Imbi's signed identity token for a short-lived access token from a vendor such as Anthropic or OpenAI.

**Workload Identity**:
An organization-level signer that issues short-lived credentials for external vendors.
_Avoid_: identity source

**Identity Connection**:
A person's link to their own account on an external platform, through one integration, so Imbi can act as them there.
_Avoid_: OAuth identity

**Error**:
One group of like exceptions that an error tracking system reports for a project.
_Avoid_: issue, incident

**Error Event**:
One occurrence of an error.

**Webhook**:
An inbound endpoint that receives notifications from one integration.

**Webhook Rule**:
A filter and a webhook action that Imbi runs, in order, on each request a webhook receives.

**Webhook Action**:
An operation that a plugin offers for webhook rules to run, such as creating a release.

**Webhook Event**:
One inbound request that a webhook receives.
_Avoid_: delivery

**MCP Server**:
A server that offers tools over the Model Context Protocol. Organizations register MCP servers for the assistant and the Slack bot, Imbi runs its own, and agent plugins bring theirs.

## Tickets and agents

**Ticket**:
A tracked item of work assigned to an agent or a person. It keeps its identity as it passes between assignees, and it can be reopened after it closes. Each ticket has a type, such as task, bug or feature.
_Avoid_: agent task, and "task" for a ticket of any type

**Agent Ticket**:
A ticket whose assignee is an agent.

**Person Ticket**:
A ticket whose assignee is a person.

**Child Ticket**:
A ticket an agent creates from its own ticket to hand part of the work to another agent. Its parent is the ticket that created it.
_Avoid_: delegation, child task

**Subagent**:
An Imbi agent that another agent may hand work to through a child ticket. A subagent that Claude Code starts inside a session is a Claude Code subagent.

**Memory**:
The folder of markdown files that agents, workflows and people keep about one person, project, team, organization or agent between sessions.
_Avoid_: knowledge, context

**Memory File**:
One markdown file in a memory, about one topic.

**Chain**:
A root ticket and the child tickets under it, which one runner works together. A reopened agent ticket starts a new chain.
_Avoid_: ticket tree

**Lineage**:
The tickets and workflow runs that start one another, beginning with one ticket or workflow run that nothing in the lineage started.

**Assignee**:
The agent or person currently working a ticket.

**Handoff**:
Giving a ticket to another assignee: from an agent to a person, from a person to an agent, or from one person to another.

**Ticket Owner**:
The person accountable for a ticket, or the service account of the agent when no person started the workflow run that made it. A person answers the requests of their ticket, and it appears on their Waiting on Me list; the team answers the requests of a ticket that an agent owns. The ticket owner can be someone other than the assignee.

**Ticket Role**:
A named role on a ticket, such as product owner, held by one person in the organization.

**Ticket Check**:
A named result about the work of a ticket, such as the error rate after a deploy. It is pending from its start until it passes, warns, or fails, and only the latest report of each name counts. The checks that GitHub runs on a pull request are not ticket checks.

**Summary Field**:
A custom field that a Ticket blueprint marks to show on ticket rows, such as the delivery stage, so people see it without opening the ticket.

**Stage**:
Where a ticket is in delivery, such as building, in review or released. It is separate from the ticket's status, and workflows move it forward.
_Avoid_: phase, delivery status

**Request**:
A question or approval request that an agent puts to a person while working a ticket.
_Avoid_: ask

**Reply**:
A person's message to the agent on a ticket.
_Avoid_: turn, message

**Outcome**:
How a closed ticket ended, such as completed, failed, over budget or cancelled. Reopening the ticket clears it.

**Control**:
The run, pause or cancel setting that people put on an agent ticket. The runner applies it at the next turn boundary.

**Blocked**:
The status of a ticket that is waiting on an open request.
_Avoid_: needs input

**Held**:
The status of a ticket waiting on a gating prerequisite. It is released when every gating prerequisite closes successfully.

**Needs Review**:
The status of a ticket that a person gave to an agent, after the agent finished or failed. The ticket goes back to its owner, who closes it, takes it over or hands it back.

**Prerequisite**:
A ticket that another ticket, its dependent, depends on. A gating prerequisite holds its dependent until it closes.

**Backlog**:
The tickets that have not started, in the order in which work starts. Critical tickets are first, then initiatives take turns. People set the order inside an initiative.

**To do**:
The tickets that wait on a person, each with one action (answer, review, verify, merge, ship, or go / no-go) and the hours that it can wait. The level of the ticket's initiative changes the hours.
_Avoid_: stage, for the action

**Work next**:
The first ticket in the order of work that a person can start. Home shows it when nothing in To do is past its target.

**Initiative**:
A named body of work in an organization that tickets belong to. Its level decides how much capacity its tickets get, and it does no work itself.
_Avoid_: epic, program

**Key**:
The short name of an initiative or a team, such as `CSLEAD`. It is the prefix of the ids of its new tickets.

**Level**:
The priority of an initiative: Low, Medium or High. Each level has a weight.

**Stream**:
An initiative that never ends, such as incoming support requests. A bounded initiative ends and has a target date.

**Pool**:
The workers that initiatives compete for: a team's people, or all the agents of an organization. A harness pool is a set of runners, not a pool.

**Share**:
The part of a pool's starts that an initiative is due, from its weight.

**Process**:
An initiative's guidance for agents and its ordered table of stages, which says who holds a ticket at each stage and what moves it on.
_Avoid_: initiative workflow, playbook

**Gate**:
A stage that a ticket leaves only by the decision of its approver. The approver is an agent or a person in a role, and an administrator can override it.

**PM Agent**:
The organization's agent that plans and coordinates work across initiatives. It returns proposals and changes nothing itself.

**Proposal**:
A set of changes that the PM agent asks for. Imbi checks them against the limits that people set, then applies or refuses them.

**Waiting on Me**:
The list of things one person must act on. It holds their open requests, the person tickets assigned to them, and held tickets whose prerequisite closed unsuccessfully.

**Inbox Group**:
One of the groups the ticket list sorts tickets into, such as input required, running, paused, queued or recently closed.

**Ticket Session**:
One period in which a runner works an agent ticket. A ticket can have many sessions.

**Budget**:
The hard USD limit on an agent ticket's model cost. A ticket that exceeds it closes as over budget.
_Avoid_: task budget

**Agent**:
An organization's configured AI worker, with an owner team, model, prompt, tools and limits.

**Agent Version**:
An immutable snapshot of an agent's configuration, saved on each change. A ticket keeps the version that was current when it was created.

**Cost Cap**:
An agent's advisory monthly USD limit on model cost.

**Agent Platform Configuration**:
Organization-wide agent settings that each agent can only narrow.
_Avoid_: base configuration

**Tool Catalog**:
The tools an agent can be given.

**Agent Plugin**:
A Claude Code plugin that agents load from a marketplace. It is unrelated to Imbi plugins.

**Agent Marketplace**:
A git repository of Claude Code plugins that an organization registers, so its agents can load agent plugins from it.
_Avoid_: plugin marketplace

**Runner**:
A worker that executes agent tickets.

**Harness Pool**:
A platform-managed group of runners that serves one or more organizations.
_Avoid_: runner pool

**Egress Destination**:
An internal host or address range, with ports, that runners may connect to when egress is locked down. Each belongs to one organization. Some apply to every chain of the organization, and others are added per agent.

## Workflows

**Workflow**:
A versioned graph of steps, owned by an organization, that Imbi runs each time its trigger fires.

**Step**:
One element of a workflow graph, such as a condition, a script or an LLM call. Its step type says which kind it is.
_Avoid_: node

**Edge**:
A link in a workflow graph from one output of a step to the next step.
_Avoid_: connection

**Trigger**:
A step that starts a workflow run, such as a manual start, a schedule, a webhook or a ticket's state changing.

**Agent Step**:
A step that gives an agent a ticket and waits for its outcome.
_Avoid_: agent task

**For-each Step**:
A step that runs its body once for each item of a list, one item after another, inside the same workflow run.
_Avoid_: loop

**Body**:
The steps after the Each port of a for-each step. They run once per item.

**Workflow Version**:
An immutable saved revision of a workflow. Only the active version runs.

**Activator**:
The person who activated a workflow or automation version. Their permissions cap what it can do.

**Accountable Principal**:
The person or service account whose permissions cap what work running on its own can do. It is the activator of a workflow or automation, and the creator of a webhook or scheduled task.

**Run**:
One execution of something. Always say what ran, such as a workflow run or a scheduled task run.

**Workflow Run**:
One execution of a workflow's active version.

**Child Run**:
A workflow run that a Run workflow step of another workflow run started. The run that started it is its parent run.
_Avoid_: sub-workflow, nested workflow

**Origin**:
What started a ticket or a workflow run, such as a person, a schedule, a webhook or another ticket.
_Avoid_: trigger

**Stale Side Effect**:
A step's call to an outside system that may or may not have taken effect. A person must resolve it.
_Avoid_: unknown outcome

**Test Run**:
Walking a workflow's graph with sample step outputs, without running the steps.

**Preview**:
Running one script or LLM step for real, without storing its result.

**Automation**:
An organization's versioned definition of a change, written as a `workflow.toml` directory, that Imbi applies to many selected projects with one agent ticket per project. Work that no person started is not an automation.

**Dry Run**:
Running a maintenance operation or an automation with its writes suppressed.

## Scheduler

**Scheduled Task**:
A timed call to the Imbi API or a gateway webhook that runs on a cron, interval, calendar or one-off schedule.
_Avoid_: scheduled job

**System Task**:
A scheduled task that Imbi creates for itself, such as the nightly CVE sync. It comes back if deleted, and only its schedule and execution policy can change.
_Avoid_: system job

**Execution Policy**:
A scheduled task's rules for each run, such as its timeout, retries, backoff, how late a run may start, and how many runs may overlap.
_Avoid_: failure policy

**Scheduled Task Run**:
One execution of a scheduled task.
_Avoid_: firing, occurrence

## Secrets

**Secret Provider**:
An organization's connection to an external secret store. Imbi reads secrets through it and stores none itself.

**Secret Reference**:
A `secret://<scope>/<path>[#<field>]` name for one secret.

**Secret Binding**:
The record that ties a secret reference to one secret at a secret provider. It limits which fields, delivery targets and secret delivery modes requests may use.

**Secret Grant**:
Permission for specific agents or workflows, and projects, to resolve specific secret bindings for stated purposes.

**Secret Purpose**:
A short name for what a requested secret is for, such as `github_write`. A secret grant lists the purposes it allows.

**Secret Resolution**:
One short-lived issuance of a secret to a ticket on a runner. It can be released or revoked.

**Secret Materialization**:
One fetch of a secret resolution's value by a runner. A resolution can be materialized a limited number of times.

**Secret Delivery Mode**:
How a secret's value reaches the process that uses it, such as through a file descriptor, stdin, a file or an environment variable.

## AI

**AI Provider**:
A configured, credentialed account with an LLM vendor.

**AI Model**:
A model in Imbi's catalog, served by an AI provider, with its price and the teams allowed to use it.

**Spend Cap**:
An AI model's monthly USD limit. Imbi refuses calls to the model once the month's spend reaches it.

**Generative Model**:
An AI model that returns text.

**Decision Model**:
An AI model that returns probabilities over a fixed set of choices. Workflows use it to pick a branch.

**Prompt CMS**:
Imbi's store of versioned prompts, with their labels and namespaces.
_Avoid_: prompt library

**Prompt**:
A versioned template in the Prompt CMS.

**Prompt Label**:
A named pointer, such as `stable`, to one version of a prompt.

**Assistant**:
The chat interface that answers questions and acts in Imbi as the signed-in person.

## Access

**Service Account**:
A non-human principal used for automation. Each agent acts as its own service account.

**Autonomous Principal**:
A principal acting with no person behind it, such as an agent's service account deploying on its own.
_Avoid_: userless principal, machine principal

**Membership**:
A person's or service account's link to one organization. A principal can belong to many organizations, with a different role in each.

**Role**:
A named set of permissions. Each membership carries one role.

**System Role**:
A role that Imbi creates. Nobody can change its permissions or delete it.
_Avoid_: built-in role

**Permission**:
The right to do one action on one kind of resource, such as `project:write`.

**API Key**:
A long-lived secret that a person or service account sends to call the Imbi API. Scopes can narrow it, and it can be rotated or revoked.

**Client Credential**:
A service account's client ID and secret, which it trades for short-lived access tokens. Scopes can narrow it, and it can be rotated or revoked.

**MFA**:
A second sign-in step for password logins, using a code from an authenticator app or a backup code.
_Avoid_: two-factor authentication, 2FA

**Login Provider**:
An integration used to sign in to Imbi.
_Avoid_: auth provider, SSO provider

## Memory

**Memory**:
A folder of memory files about one subject: a person, a project, a team or the organization. Each agent also has a folder of its own. Agents, workflows and people read and edit it.

**Memory File**:
A markdown file about one topic in a memory.
_Avoid_: document

**Memory Revision**:
One edit of a memory file, with its author, source and trust. A person can revert it.

**Trust**:
Who a line of memory came from: the person it is about, another member, an agent, or a source outside Imbi.

## Documents

**Document**:
Markdown content attached to a project, a project type, a person or an agent, with versions and comments.

**User Document**:
A document attached to one person.
_Avoid_: personal document

**Document Template**:
Starter content for new documents.

**Comment Thread**:
A discussion on a document, about the whole page or one quoted span of text. It can be resolved.

**Readership**:
Statistics on who viewed and read a document.
_Avoid_: document analytics
