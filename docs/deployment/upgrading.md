# Upgrading

This page tells you what to do when you upgrade Imbi. The first part is the
procedure for every upgrade. The second part has one section for each
release that needs manual steps, newest release first.

Use 2.41.0 or later for a new install.

## Upgrade procedure

1. Read the release sections below, from the release after your current
   version up to the target release. If you skip releases, you must do the
   steps of each release that you skip.
2. Set the image tag to the target release. Do not use `latest` in
   production.
3. Do the steps that the release sections tell you to do before you deploy.
4. Deploy the new image.
5. Run the setup commands that the release sections name, in this order:

    ```bash
    imbi-api setup-permissions
    imbi-api setup-service-accounts
    imbi-api setup-clickhouse
    imbi-api setup-prompts
    ```

    All four commands are idempotent. If you skip releases, run each command
    one time. One run applies the changes of all the releases.
    `setup-permissions` must run before `setup-service-accounts`, because
    `setup-service-accounts` gives each internal service account a role by
    name. When more than one organization exists, run
    `imbi-api setup-service-accounts --organization <slug>`.
    [Applying Upgrades](../getting-started/setup.md#applying-upgrades)
    tells what each command does.

6. If a release adds an Iggy stream, restart the Iggy connectors runtime
   (iggy-connect) after `setup-clickhouse`. The runtime reads its sink
   configuration one time, at startup. The sink writes to the ClickHouse
   table that has the same name as the stream, so the table must exist
   first.
7. Do the other steps of the release sections, for example the maintenance
   operations.

imbi-api applies the PostgreSQL graph schema and the relational schemas
(`tickets`, `workflows`, `workflow_runtime`, `secrets`, `harness`,
`ai_runtime`, `preferences`, `swarms`, `memory`) at startup. You do not run a
command for them.

### Where to run the commands

Run each command in a container of the new release that has the imbi-api
environment.

| Deployment | Command |
|---|---|
| Kubernetes | `kubectl -n <namespace> exec deploy/<deployment> -- imbi-api <command>` |
| Docker Compose | `docker compose exec imbi imbi-api <command>` |
| Docker | `docker exec <container> imbi-api <command>` |

On Kubernetes, the Deployment name is the release name, or
`<release>-imbi` when the release name does not contain `imbi`. Use the
`all` mode release, or the `api` mode release when you run the services
separately.

To restart iggy-connect:

| Deployment | Command |
|---|---|
| Kubernetes | `kubectl -n <namespace> rollout restart deployment/<deployment>-connect` |
| Docker Compose | `docker compose restart iggy-connect` |
| Docker | `docker restart <iggy-connect container>` |

## Releases with no manual steps

These releases need only the new image: 2.92.0, 2.82.0, 2.76.0, 2.39.1, 2.37.0,
2.35.1, 2.34.0, 2.30.0, 2.29.0 to 2.29.4, 2.27.0, 2.26.1, 2.21.0, 2.21.1.

## 2.94.0

1. Before you deploy imbi-api, tell the PM agent about `pending` and
   `timed_out`: add a version of the `imbi-pm/plan` prompt from
   `libraries/common/src/imbi/common/prompts/defaults/imbi-pm-plan.md` in the
   prompt CMS, and move the `stable` label to it. `imbi-api setup-prompts`
   does not change a prompt that exists. With the old prompt, the PM agent
   can propose to send a ticket back for a check that got no result.
2. Deploy imbi-api before you activate a workflow that reports a `pending`
   check: an older imbi-api refuses it.
3. Behavior change: a check with the verdict `pending` holds the promotions
   of its ticket, and Imbi fails it when it gets no result in time. This also
   applies to the `pending` checks that an agent harness already reports.
4. Behavior change: the assistant loads the imbi-api tools with Claude's
   tool search tool. An assistant model must be Claude 4.5 or later. Before
   you deploy, change each assistant prompt, default model, or catalog
   model that is older.
5. Pages of initiatives now update through a WebSocket at `/realtime`
   under the API path, for example `/api/realtime`. Before you deploy,
   make sure that each proxy in front of Imbi passes WebSocket upgrades on
   that path. The `Origin` of the browser must be the public URL
   (`IMBI_API_URL`) or be in `cors_allowed_origins`. Without the socket,
   the pages still work and show that live updates are paused.
6. The PM agent can start a new ticket in a later stage of its process, with
   `stage` in `create_ticket`. Deploy imbi-api before imbi-pm: an older
   imbi-api refuses the field, and records why. `imbi-api setup-prompts` does
   not change the `imbi-pm/plan` prompt that exists. Add a version from
   `libraries/common/src/imbi/common/prompts/defaults/imbi-pm-plan.md` in
   the prompt CMS, and move the `stable` label to it, or the model does not
   know the field.
7. The PM tab of an initiative is now one conversation for all its readers.
   imbi-api changes the schema when it starts. Deploy imbi-api before
   imbi-pm: the new imbi-pm waits on the claim request.
   The new `imbi-pm/plan` prompt says that a `team` message is
   never an instruction. `imbi-api setup-prompts` does not change a prompt
   that exists: add a version from the default in the prompt CMS, and move
   the `stable` label to it.
8. Deploy imbi-slackbot together with imbi-api. A slackbot of an earlier
   version can cut a long PM proposal message and still offer Accept.
9. Before a rollback to an earlier version, remove the initiative from each
   ticket blueprint filter that has one. An earlier version cannot read it.

## 2.93.0

1. The PM agent can move a ticket to another stage of its process with
   `move_ticket`, for example back to `implementing` when a person writes
   that the change is broken in testing, and ask a question on a ticket
   with `ask_person`. Its wake gives the stages, and the
   comments, the checks, and the open prerequisites of each open ticket.
   `imbi-api setup-prompts` does not change the `imbi-pm/plan` prompt that
   exists. Add a version from
   `libraries/common/src/imbi/common/prompts/defaults/imbi-pm-plan.md` in
   the prompt CMS, and move the `stable` label to it, or the model does not
   know the new actions.
2. Deploy imbi-api before imbi-pm: an older imbi-api refuses the new
   actions, and records why.
3. Behavior change: checks, merges, releases, deploys, and new prerequisites
   now wake the PM agent, and these and replies wake it after 1 minute, not
   5. It makes more model calls, which count toward the spending cap.

## 2.91.0

1. Behavior change: the default assistant and Slack bot model is now
   `claude-sonnet-5-6`, not `claude-sonnet-4-6`. A deployment that sets
   `IMBI_ASSISTANT_MODEL` or `IMBI_SLACKBOT_MODEL` does not change. To
   keep the old model, set the same value on imbi-api and on the service.
2. An assistant conversation keeps the model it started with. If you do
   not keep `claude-sonnet-4-6` as the assistant model and it is not in
   the [model catalog](../admin/ai-models.md) of an organization, its old
   conversations refuse new messages. Before you deploy, add the model to
   the catalog.
3. Claude Sonnet 5.6 refuses a request that sets a temperature. Before you
   deploy, remove the temperature from each assistant and Slack bot prompt
   that uses Claude Sonnet 5.6 or names no model. A prompt version cannot
   be edited: save a new version without the temperature, then move the
   label that the service reads (by default `stable`) to it. Do this for
   organization overrides too. A prompt or override that does not have
   that label uses its own default label: move the default label. A
   reference that names a version number, such as
   `imbi-assistant/system@1`, reads no label: change
   `IMBI_ASSISTANT_PROMPT_REF` or `IMBI_SLACKBOT_PROMPT_REF` to name a
   label.
4. Deploy imbi-api, imbi-assistant and imbi-slackbot together. When the
   model is not in the catalog, imbi-api accepts only the default model
   that it has for the service.
5. Before you activate a workflow with the new `slack_reaction` trigger,
   deploy imbi-api, imbi-workflows, the harness image, and imbi-slackbot.
   The Slack app needs the `reactions:read` scope and the `reaction_added`
   event. Update the app with the
   [manifest](../slackbot/slack-app-manifest.md#workflow-triggers-on-reactions)
   and reinstall it.
6. Behavior change: the Slack bot loads the imbi-api tools with Claude's
   tool search tool. A Slack bot model must be Claude 4.5 or later. Before
   you deploy, change each Slack bot prompt or default model that is older.

## 2.90.0

1. Run `imbi-api setup-prompts`. Then add a version of the `imbi-pm/plan`
   prompt from
   `libraries/common/src/imbi/common/prompts/defaults/imbi-pm-plan.md` in
   the prompt CMS, and move the `stable` label to it. This prompt answers
   the messages on the new **PM** tab and follows the rules of the cadence.
   Until then, the PM agent can ignore a message. Do this before you set a
   cadence: the old prompt does not create a ticket while one is open.
2. Deploy imbi-api before imbi-pm.
3. At the first start, Imbi adds the columns and the table that this release
   needs, and converts the stored initiative targets. You do not run a
   command for them.
4. Behavior change: the API no longer accepts `target.project_type` on an
   initiative. Send `target.project_types`, which is a list.
5. Behavior change: a new version of an `imbi-pm` prompt that names a model
   without structured output is refused.

## 2.89.0

1. After you deploy, run `imbi-api setup-permissions`. It adds `error:read`
   and `error:sensitive:read` for the Errors tab. The Administrator,
   Developer, Default and Read Only roles get `error:read`. Only the
   Administrator and Developer roles get `error:sensitive:read`.
2. At the first start, Imbi adds the table `tickets.ticket_errors`.
3. To show errors, enable the `errors` capability on the Sentry or PostHog
   integration. For PostHog, also set the host, a personal API key and the
   `environment_projects` option. The default filter is
   `application = {project_name}`. Change it if your events use the project
   slug.
4. Behavior change: the CI status now reads all check runs of a commit,
   not only the first 30. A promote, deploy or release that passed before
   can now ask you to acknowledge a failed run.
5. Behavior change: the team API refuses a new `slack_channel` value that is
   not a channel ID or name. A stored value stays.

## 2.88.1

- To show imbi-pm in the System Health report, set `IMBI_INTERNAL_PM_URL` on
  imbi-api to the in-cluster URL of imbi-pm. With the Helm chart, this is
  `http://imbi-pm:8080` for a release named `imbi-pm`. For direct access to
  the container, use port 8007. Empty: the report shows it as down, `not
  configured`.

## 2.87.0

1. Deploy imbi-slackbot immediately before imbi-api. A request or a
   handoff can now have no recipient, and the slackbot of 2.86.0 cannot
   read it.
2. Behavior change: the service account of an agent owns a ticket that a
   workflow makes for the agent when no person started or caused the run.
   Before, the person who activated the workflow owned it. Requests and
   reviews of such a ticket go to the Slack channel of a team. See
   [Tickets that an agent owns](../admin/tickets.md#tickets-that-an-agent-owns).
    - Before you deploy, find the workflows that use the `owner` of a
      ticket as an email address. The owner can now be the slug of a
      service account.
    - Tickets that exist keep their owner.
3. After you deploy, run `imbi-api setup-permissions`. It adds
   `initiative:override`, which lets an administrator move a ticket past the
   approver of a stage (ADR 0039), and `initiative:plan`, which lets imbi-pm
   claim the work of the PM agent (ADR 0040). Only the Administrator role
   gets them.
4. At the first start, Imbi adds the table `tickets.initiative_proposals`,
   and the column `propose_only` to `tickets.pm_agents` and to
   `tickets.initiatives`. Propose only is on for each organization, also
   one that turned on the PM agent before. Turn it off with
   `PUT /organizations/{org}/pm-agent` only when proposals can apply with
   no person. After you deploy,
   run `imbi-api setup-prompts`. It adds the `imbi-pm/plan` prompt, which
   tells the model the kinds of action that Imbi applies. It does not
   change a prompt that exists: if you ran a build of this release that
   had the prompt before, add a version from
   `libraries/common/src/imbi/common/prompts/defaults/imbi-pm-plan.md` in
   the prompt CMS.
5. At the first start, Imbi adds the columns `stages` to
   `tickets.initiatives`, `approves` and `stage` to `tickets.sessions`, and
   `deciding` and `work_schema` to `tickets.tickets`. Set the stages
   of an initiative only when all the pods have the new release: a pod of the
   earlier release does not stop a ticket at a gate.
6. The guidance of an initiative now replaces the base prompt of the
   organization for the agents that work its tickets. Before, Imbi only
   kept it. Examine the initiatives that have guidance.
7. At the first start, Imbi adds the columns `facts` and `skipped_gates`
   to `tickets.tickets`, and `record_only` to `tickets.initiatives`. A stage
   that waits for a fact moves the tickets each minute. To compare it with the
   workflows that do this now, first select **Only record** in the process.
8. Before you deploy, run `imbi-api setup-clickhouse` from the image of the
   new release, in a one-off container with the environment of imbi-api. It
   adds the column `head_sha` to `pull_requests`. An approval of an open pull
   request that Imbi stored before the pull request synced again does not
   count: approve the pull request again after it syncs. A gate now refuses a
   deployment or a release that has a change with no approval.
9. At the first start, Imbi adds the table `tickets.merge_checks`. Before you
   set a gate before a merge, give the GitHub App of Imbi **Commit statuses:
   Read and write**, and accept the new permission on each installation.
10. At the first start, Imbi adds the table `tickets.deploy_approvals`. An
   environment needs a deploy approval only after a person sets its
   **Approval Team**, so nothing changes until you do. Set it only after
   every imbi-api replica runs this release: an older replica does not
   check the approval.
11. Workflow `slack` steps now post through imbi-slackbot. **Before you
   deploy imbi-api**, do these steps:
    - If imbi-slackbot does not run, deploy it and connect it to Slack:
      see [Settings](../slackbot/index.md#settings) and
      [the Slack app manifest](../slackbot/slack-app-manifest.md). Before,
      a slack step needed only `SLACK_BOT_TOKEN` on imbi-api. Without
      imbi-slackbot, a slack step fails with `slack_not_configured`. If
      imbi-slackbot runs and is connected to Slack, skip this step.
    - Make sure that the Slack app has the `files:write` bot scope. If you
      add the scope, reinstall the app to the workspace. imbi-slackbot
      sends a block of text over 12,000 characters as a file. Without the
      scope, that file fails, but shorter messages post.
    - Set `IMBI_INTERNAL_SLACKBOT_URL` on imbi-api to the in-cluster URL of
      imbi-slackbot (Helm: `service.internalSlackbotUrl`). imbi-slackbot
      must have the same `IMBI_AUTH_JWT_SECRET` as imbi-api.
    - Deploy imbi-slackbot before imbi-api.

   imbi-api no longer reads `SLACK_BOT_TOKEN`: remove it from imbi-api
   after the deploy. The messages are now Markdown, and each one starts
   with a line that names the workflow and links to the run. Text written
   in Slack mrkdwn renders differently: `*bold*` is now italic, so change
   it to `**bold**`.
12. At each start, imbi-api gives each team membership that has no join time
   the time of the start. After the deploy, the approvals of team members
   from before the upgrade do not count: the members must approve the
   pending commits again.
13. After you deploy, run `imbi-api setup-permissions`. It adds the
   permissions of agent memory (ADR 0036). Each person role can view
   memory, and the Developer role can edit it. Only the Administrator role
   can edit the files of agents, and remove a file with its history. A
   person needs no permission for their own folder.
14. Deploy imbi-api before the new agent runner image. An agent uses
   memory only when its settings turn it on. See
   [Memory](../admin/agents.md#memory).
15. Deploy imbi-api before imbi-workflows. The engine runs the new
    `memory_read` and `memory_edit` steps through imbi-api.
16. A new service, `imbi-pm`, does the work of the PM agent (ADR 0040). It
    is optional: without it, the wakes of the PM agent wait, and nothing
    else changes. After you deploy imbi-api, run `imbi-api setup-prompts`.
    It adds the `imbi-pm/plan` prompt. Then run `imbi-api setup-permissions`
    and `imbi-api setup-service-accounts`. They add the `imbi-pm` role and
    service account, and its client credential. A platform administrator
    makes the account a member of each other organization that uses the PM
    agent. Then deploy imbi-pm: see [PM Agent Service](../pm/index.md).
    If an organization has a service account with the slug `imbi-pm`,
    delete or rename that account first. `setup-service-accounts` does not
    give it the role. It skips `imbi-pm` with a warning, or fails when
    `IMBI_PM_SA_CLIENT_SECRET` is set. In `all` mode, only imbi-pm stays
    off.
17. At the first start, Imbi adds the columns `spending_cap`, `pm_cost`,
    `ticket_limit`, and `slack_channel` to `tickets.initiatives`, and
    `ticket_limit` to `tickets.pm_agents` (20 by default). An initiative
    has no spending cap until a person sets one. For the status digest of
    the PM agent, set `IMBI_INTERNAL_SLACKBOT_URL` on imbi-api, and set
    the `slack_channel` of each initiative that gets one.
18. A stage that waits for `deployed` can now promote (ADR 0039). After you
    deploy, run `imbi-api setup-permissions` and then
    `imbi-api setup-service-accounts`. They add `initiative:promote` and give
    it to the `imbi-workflows` role. At the first start, Imbi adds the table
    `tickets.promotions`. Deploy imbi-api before imbi-workflows: the
    promotion loop of imbi-workflows claims promotions through imbi-api.
    Nothing changes until a person selects **Imbi promotes** on a stage.
    Imbi promotes as the `imbi-workflows` service account. If another
    process also promotes, for example a Deploybee workflow, add
    `imbi-workflows` to the principals that it trusts, or it can hold on a
    promotion by Imbi. See
    [Imbi promotes](../admin/tickets.md#imbi-promotes).
19. A stage that waits for `released` can now promote, and a stage that
    promotes can have a review agent (ADR 0039). At the first start, Imbi
    adds the column `review_task_id` to `tickets.promotions` and the
    statuses `reviewing` and `declined` to its check. Deploy imbi-api
    before imbi-workflows: the new imbi-workflows needs the `kind` of a
    claim (item 21). Only the release step of the new imbi-workflows can
    cut a release, so select **Imbi releases** only after both run the
    new release. Nothing changes until a person selects **Imbi releases**
    or a review agent on a stage.
20. **Behavior change: a promotion whose deployment fails is now
    `failed`.** Before, imbi-workflows marked it `succeeded` when the deploy
    step ran but the deployment failed. Now the promotion fails, with the
    status of the deployment as its reason. Deploy the new imbi-workflows,
    after imbi-api (item 21), to get this fix.
21. Agents, workflows, and people can report checks on a ticket
    (`POST /organizations/{org}/tickets/{short_id}/checks`, or the new
    **Report check** workflow step, D9). After you
    deploy, run `imbi-api setup-permissions`. It adds `ticket:check` and
    gives it only to the Administrator role, because a failed check can
    roll back a deploy. Give it
    to the role of each service account or agent that reports checks, for
    example the one that watches the health of deploys. A failed check
    holds the promotions of its ticket. At the first start, Imbi adds the
    column `kind` to `tickets.promotions`, replaces the unique key
    `promotions_commit_key` with `promotions_commit_kind_key`, and adds
    three partial indexes (`events_checks_idx`,
    `events_promotion_payload_idx`, `tickets_closed_done_idx`). An older
    imbi-api pod cannot queue a promotion after the key changes, so replace
    all imbi-api pods together. Deploy imbi-api before imbi-workflows: the
    new imbi-workflows needs the `kind` of a claim. Imbi watches a ticket
    that the deploy closed for 24 hours more, and opens it again when a
    check fails. Select **Roll back the deploy** only after both run the
    new release: an older imbi-workflows ships a rollback as a promotion
    of the same commit. See
    [Signals and checks](../admin/tickets.md#signals-and-checks).
22. The PM agent can assign and hand off tickets of an initiative with
    `change_ticket`, and state a conflict between two initiatives. Its wake
    gives the actual and due shares and the ticket that blocks the most
    others. Deploy imbi-api before imbi-pm: an older imbi-api refuses the
    new action, and records why. `imbi-api setup-prompts` does not change
    the `imbi-pm/plan` prompt that exists. Add a version from
    `libraries/common/src/imbi/common/prompts/defaults/imbi-pm-plan.md` in
    the prompt CMS, or the model does not know the new actions.
23. At the first start, Imbi adds the column `target` to
    `tickets.initiatives`. An initiative has no target until a person sets
    one. The PM agent gets the coverage of the target in each wake. An
    existing `imbi-pm/plan` prompt does not describe the new field: to
    describe it, copy the new paragraph about `coverage` from the default
    prompt into it. See
    [Targets of an initiative](../admin/tickets.md#targets-of-an-initiative).
24. The packaged prompts of the assistant and the Slack bot now tell the
    model to answer questions about initiatives, the order of work, and
    the log with the read tools of initiatives. Both prompts get that
    section from the new variable `initiatives_section`. `setup-prompts`
    does not change a prompt that is already in the CMS. To get the new
    text, do these steps for each prompt below. If
    `IMBI_ASSISTANT_PROMPT_REF` or `IMBI_SLACKBOT_PROMPT_REF` names
    another prompt, do them for that prompt.
    1. Open the prompt on **Settings > System > Default prompts**.
    2. Make a new version that declares the variable
       `initiatives_section`, contains `{{ initiatives_section }}`, and
       has the **Initiatives** line of **Imbi Domains**.
    3. Move the label that the service renders to the new version. A
       new version does not move the label. The label is the one in
       the reference, or the default label of the prompt when the
       reference has none or names a label that the prompt does not
       have. Do not pin a version number, such as
       `imbi-assistant/system@1`: an organization override of the
       prompt has its own version numbers. Use a label, and move it
       on each prompt and override that you update.
    4. If `IMBI_ASSISTANT_SYSTEM_PROMPT` or `IMBI_SLACKBOT_SYSTEM_PROMPT`
       is set, it replaces the CMS prompt. Add the same text to it, or
       remove it.

    The prompts:
    - `imbi-assistant/system`, from
      `libraries/common/src/imbi/common/prompts/defaults/imbi-assistant-system.md`
    - `imbi-slackbot/system`, from
      `libraries/common/src/imbi/common/prompts/defaults/imbi-slackbot-system.md`
25. Agent requests on tickets of an initiative can follow its approval
    setting (PRD H10). At the first start, Imbi adds the columns
    `answerer_kind` and `answerer` to `tickets.requests`, with the index
    `requests_person_open_idx`, and the column `agents_answer_requests`
    to `tickets.initiatives`. The setting is off on each initiative, so
    requests go where they went before. When you turn it on for an
    initiative with no approver agent and no approver role, Imbi approves
    each approval request at once, and the PM agent answers each
    question. With the PM agent off or paused, the person on the ticket
    answers the question. Add a new version of the `imbi-pm/plan` prompt
    again, as in item 22, for the `answer_request` action.
26. At the first start, Imbi adds the table `tickets.team_review_limits`
    and the index `tickets_team_status_idx` on `tickets.tickets`. Writes
    to tickets wait until the index build finishes, and the build time
    grows with the size of the table. To avoid the wait on a large
    table, build it first with `CREATE INDEX CONCURRENTLY IF NOT EXISTS
    tickets_team_status_idx ON tickets.tickets (organization_id,
    team_id, status)`; Imbi then skips it. If that build fails, it can
    leave an invalid index that both commands skip. Before the deploy,
    make sure that `SELECT indisvalid FROM pg_index WHERE indexrelid =
    'tickets.tickets_team_status_idx'::regclass` gives true. If it
    gives false, drop the index and build it again. A team with no review limit works as before. A person
    can now set working hours and time off, and the PM agent cannot give
    a ticket to a person who is off. The wake of the PM agent gives
    `people`. Add a version of the `imbi-pm/plan` prompt from
    `libraries/common/src/imbi/common/prompts/defaults/imbi-pm-plan.md`
    in the prompt CMS. Deploy imbi-api before imbi-pm.
27. Behavior change: `GET /events/` and `GET /events/{event_id}` move to
    `GET /organizations/{org_slug}/events/` and
    `GET /organizations/{org_slug}/events/{event_id}` (#1536). They return
    only the events of that organization. Before, they returned the events
    of every organization. These two routes and
    `GET /organizations/{org_slug}/projects/{project_id}/events/` do not
    show an event row with no `organization_id`. Run the
    `clickhouse-org-backfill` maintenance operation to fill it in on the
    rows of a project. A delivery to a webhook with no integration from
    before that column stays hidden. Change a client that calls the old
    paths. Run `imbi-api setup-permissions` to update the description of
    `admin:events:read`.
28. Behavior change: a value that a template prints in a `slack` step is now
    escaped (#1639). Markdown in a payload or in agent output shows as plain
    text. Examine the workflows that depend on it.
29. Behavior change: a caller without `initiative:read` (a custom role, a
    service account, or the account of an agent) no longer gets the
    initiative fields and events of a ticket. The `initiative` filter and
    `tickets/{id}/place` return 403. Give the permission to each role that
    needs these.
30. Behavior change: without `memory:read`, the payload of a child workflow
    run is empty, and grouped ticket lists hide its subject.
31. Behavior change: a release cut returns 409 when the tag already names
    another commit.
32. Behavior change: to delegate from a ticket that an agent owns, the
    service account of the agent needs `ticket:create`.
33. At the first start, writes to `tickets.events` wait until the new indexes
    of item 21 build.
34. Saved **Schedule** filter values with the old words no longer match. Set
    the filter again.

## 2.86.0

1. After you deploy, run `imbi-api setup-permissions`. It adds the
   permissions of initiatives (ADR 0038). Each person role can view
   initiatives, and the Developer role can create and edit them. Only the
   Administrator role can set a level, change the guidance and the
   approval setting, cancel an initiative, or change the weights of the
   levels. The weights are in **Settings** > **Order of work**.
2. At the first start, Imbi adds the columns `initiative_id` and
   `rank_placed_by`, and a foreign key, to `tickets.tickets`. When all the
   pods have the new release, an agent can no longer move a ticket that a
   person ranked. For the ranks from before the upgrade, Imbi finds the
   person in the `rank.changed` events. A ticket with a rank and no such
   event stays free for agents to move. For a rank that a person sets on
   an old pod during the rollout, restart one pod after the rollout.
3. Behavior change: agent runners follow the backlog rank, which they
   ignored before. They take Critical (`urgent`) tickets first. Then the
   initiatives take turns, and the tickets with no initiative take turns as
   one initiative. Inside each, ranked tickets go first in rank order, then
   the others by priority and age. Look at the **Queued** group before you
   deploy: a ticket with an old rank now goes before a ticket of the same
   initiative, or with no initiative, that has a high priority and no rank.
4. Behavior change: the **Queued** group shows this calculated order. Inside
   an initiative, tickets with no rank are by priority, then oldest first.
   Before, they were newest first. A runner skips a ticket that it cannot
   start, for example because its agent is at the task limit.
5. Tickets in an initiative do not ask for a go or no-go decision in To do.
   The level of the initiative changes the To do targets of its tickets:
   High halves them, and Low doubles them.
6. **Home** shows **Work next** when nothing in To do is past its target.
7. At the first start, Imbi adds the table `tickets.starts`. The share of
   an initiative over time starts from this release.
8. Before you set `initiative` on a **Create ticket** step or on the
   `create_ticket` webhook action, deploy imbi-api, imbi-workflows, and
   imbi-gateway.
9. Behavior change: new tickets get ids with other prefixes than `T`
   (ADR 0041). A ticket that a person makes for a person or for nobody is
   `IMBI-<n>`, the tickets of a swarm run are `SWARM-<n>`, and a ticket in
   an initiative starts with the key of the initiative. Tickets that exist
   keep their ids. See [Ticket ids](../admin/tickets.md#ticket-ids).
    - Before you deploy, find the tools that expect `T-<n>`, such as GitHub
      autolink references and scripts, and add the other prefixes.
    - Deploy all the Imbi services. A workflow step or a link preview of the
      previous release does not accept the new ids.
    - Choose the keys of initiatives and teams with care: a key cannot
      change after a ticket uses it.
10. Behavior change: the Tickets page starts with the **Assignee is Me**
    filter. A person removes the filter to see all tickets. Tell the people
    who use the page to look at the work of a team.

## 2.85.0

1. **Before you deploy**, run `imbi-api setup-clickhouse` in a one-off
   container of the new release with the imbi-api environment. It adds
   the `merge_commit_sha` column to `pull_requests` (#1560), which the
   `deployment_recorded` and `release_recorded` workflow triggers and the
   **Get ticket** step read. Without the column, a run starts with an
   empty `pull_requests` list, and keeps it, and the **Get ticket** step
   fails.
1. After you deploy, run `imbi-api setup-permissions`. It gives
   `ticket:create`, `ticket:manage`, and `ticket:resolve` to the Default
   role (#1559), and `workflow:run` to the `imbi-slackbot` role (#1565).
1. If you use Sentry with Imbi, check whether your existing events hold
   tokens or OAuth codes, and delete those events (#1558). Earlier
   releases sent the local variables of each stack frame, URL query
   strings, and the address of the OAuth callback, which has the access
   token. If you find a credential that is still valid, revoke it.
1. Behavior change: Imbi gives the Default role to each new user, so each
   user with that role can now start an agent, and can reassign, cancel,
   and approve the requests of every ticket in the organization (#1559).
   Give the Read Only role to the people who must not do this.
1. Behavior change: when a ticket trigger starts a workflow, the owner of
   that ticket now owns the agent tasks and the new tickets of the run,
   if they can make agent tasks (#1561). Before, the person who activated
   the workflow owned them. This does not apply when a person changed the
   state, a field, or a label, or when another person wrote the comment.
1. Before you activate a workflow with the new `slack_message` trigger
   (#1565), deploy imbi-api, imbi-workflows, the harness image, and
   imbi-slackbot. The `imbi-slackbot` service account must be a member of
   the organization of the Slack workspace. The Slack app needs the
   `message.channels` and `message.groups` events. See the
   [manifest](../slackbot/slack-app-manifest.md).
1. Optional: resync the pull request history of the projects whose
   workflows read `pull_requests` (#1560). Until a pull request syncs
   again, the triggers find it by its merge time, which can put it in the
   next deployment.
1. Optional: to let MCP clients subscribe to events (#1563), set
   `IMBI_MCP_EVENTS=true` on imbi-mcp after imbi-api runs this release.
   See [Events](../mcp/index.md#events).

## 2.84.0

No step is required. Read the behavior changes before you deploy.

1. Behavior change: in tools mode, the MCP server now refuses a tool call
   that has an argument the tool does not define (#1532). Before, it
   dropped the argument and sent the call. Correct a client that sends
   extra arguments, such as fields inside `body`.
1. Behavior change: `GET /events/` takes `webhook_id`, not `integration`
   (#1535). A client that still sends `integration` gets an unfiltered
   list.
1. Behavior change: the MCP server no longer logs mistakes of an agent,
   or 4xx answers from imbi-api other than 429, at ERROR (#1532). It also
   no longer logs a line for each API request and each MCP session
   (#1528). Change an alert or a dashboard that counts these lines.
1. Behavior change: a run of a decision prompt returns 422, not 409, when
   the provider has no stored key (#1524).
1. Behavior change: `POST /tickets/{id}/reply` on a closed ticket now adds
   a comment and returns no 409 (#1539). The comment starts workflows that
   use the `ticket_commented` trigger. Check these workflows if they must
   not run for a closed ticket.
1. Optional: to show a blueprint field on the To do and Tickets rows
   (#1531), turn on **Show on ticket rows** for the field, for example
   `stage` in the Delivery Stage blueprint, and give it a `color-map`.
1. Optional: to require a ticket for some operations log entry types
   (#1525), select them in **Settings > Defaults**. The API then refuses
   an entry of those types with no ticket. First check the scripts and
   agents that write entries.

## 2.83.0

Check the model settings before you deploy. Read the behavior changes.

1. Behavior change: the default model (`IMBI_ANTHROPIC_DEFAULT_MODEL`) is
   now `claude-haiku-5-5`, not `claude-haiku-4-5-20251001` (#1520). JSON
   completions now ask for up to 128,000 output tokens. If you set
   `IMBI_ANTHROPIC_DEFAULT_MODEL` to a model with an output cap below
   128K, such as Haiku 4.5 (64K), the API refuses each request, and every
   AI draft falls back with `degraded_reason` `error`. Before you deploy,
   remove the setting or set it to a model with a 128K output cap.
1. Behavior change: the CMS prompts `imbi-api/ticket-subject`,
   `imbi-api/workflow-description` and `imbi-api/agent-description` now
   use 128,000 as `max_tokens` when the prompt version sets none, not
   200 (#1520). If a version of one of these prompts names a model with
   an output cap below 128K, also set its `max_tokens` in the CMS, or
   that call falls back. Haiku 5.5 thinks by default, and thinking
   tokens count against `max_tokens`, so a low value can stop the reply
   before any text.
1. Optional: the PagerDuty `pagerduty.on_call` workflow step (#1518)
   needs the **Workflow steps** capability. A PagerDuty integration made
   before 2.83.0 has it off, and the step fails until you turn it on.
   Open the integration page and turn on **Workflow steps**.
1. Behavior change: a hand-off to the person who already holds a ticket
   now sends them a Slack message when it has a note and `notify` is on
   (#1517). Before, it did nothing. A workflow that hands a ticket to
   its holder with a note, such as `ticket-pull-request-watch`, now
   tells that person.
1. Optional: the `update_ticket` workflow step takes `status` (#1519).
   After the deploy, set `in_progress` in the ticket workflows while
   agents work, and `needs_review` when it is a person's turn, so the To
   do list shows the ticket correctly. A status change starts
   `ticket_state_changed` runs. Check workflows that trigger on
   `in_progress` or `needs_review` before you add it.
1. Optional: to show a blueprint field as a Markdown card on the ticket
   page (#1513), add `contentMediaType: text/markdown` to the field, for
   example `design` in the Delivery Stage blueprint.

## 2.81.0

No step is required.

1. Optional: a workflow can now comment on the ticket that started a run
   when the run fails or times out (#1500). The setting is off by
   default. After the deploy, turn on **Comment on the ticket that
   started the run** for `analysis` and the ticket-flow workflows. See
   [Tell the ticket of a failed run](../admin/workflows.md#tell-the-ticket-of-a-failed-run).
   Deploy imbi-api and the workflow engine together: an engine that calls
   an older API logs a warning and posts no comment.

## 2.80.0

No step is required. Read the behavior changes before you deploy.

1. Behavior change: the scheduler run-history API (`GET /runs`,
   `GET /runs/{id}`) now returns `fired_at`, `started_at` and
   `finished_at` with a UTC offset (#1380). A client that added its own
   offset must stop.
1. Scheduler: after the deploy, the scheduler marks runs that no replica
   holds as `failed` with `error_type` `lost` (#1380). A run must be
   without a lease in two sweeps, 5 minutes apart, so runs stranded in
   the last 7 days change about 10 minutes after the deploy. Runs
   stranded before that stay `running` until the 90-day TTL. A real
   terminal row now has `_row_version` 3, and a `lost` row has 2. A query
   on `imbi.scheduler_runs` that expects version 2 for a terminal row
   must change.
1. Behavior change: a deployment that the gateway records through
   `POST /releases/{id}/environments/{env}` now has `origin` `gateway`,
   not `api` (#1390). A report or rule that reads `origin = 'api'` to
   find gateway writes must change.
1. Behavior change: deleting an agent now also deletes its documents,
   their comment threads and their comments (#1469).
1. Behavior change: the **Deployment recorded** and **Release recorded**
   triggers now include the ancestors of each linking ticket in
   `ticket_keys` (#1488). A workflow on these triggers now also acts on
   the parent tickets.
1. Optional: the score-recompute consumer has a new name for each process
   (#1389). The old consumer `worker-0` stays in the `score-recompute`
   group, and `XAUTOCLAIM` takes its idle entries. To remove it, run
   `XGROUP DELCONSUMER <stream> <group> worker-0` after its pending list
   is empty.
1. Optional: swarm commits now set the committer. If a swarm workflow
   runs `git config user.name` and `git config user.email` in a first
   shell action as a workaround, you can remove that action.

## 2.79.0

1. Egress destinations are per organization (#1436). After you deploy
   imbi-api:
    1. Run `imbi-api setup-permissions`. It adds `egress_destination:read`
       (given to the Developer, Default, and Read Only roles, so the agent
       editor can list destinations) and `egress_destination:write` (only
       Administrator). Give `egress_destination:write` to the roles of the
       people who manage destinations.
    2. Run the maintenance operation **Copy Egress Destinations to Each
       Organization** (`egress-destination-org-copy`) right away. Until it
       runs, no claim gives a destination that was made before the
       upgrade, and the agent editor shows none (runner pods get no
       internal egress: fail closed). A destination for one organization
       goes to that organization. A global destination, or one for all
       or for several organizations, is copied to each of them, with the
       same slug, so the agents keep working. The first organization by
       ID that has no conflict (step 3) keeps the original row and its
       network policies. A CIDR copy in each other organization gets a
       new policy: it is pending until the next round of `egress-sync`.
       A host name copy works at once. For each destination that it
       moves, the change history in the organization starts at the move:
       the older changes stay in the database but are not shown. A
       destination for no existing organization stays and is logged.
    3. Read the result of the operation. If someone made a destination
       in an organization after the deploy and before the copy, with the
       slug of an old destination, that organization does not get the
       old one. The result lists each such conflict as
       `<slug>/<organization id>`, and imbi-api logs a warning for each.
       The other destinations are copied. The organization keeps its
       own destination with that slug, and its agents use it. There are
       two cases:
        - The old destination went to other organizations, and only some
          conflicted. A later run does not show these conflicts again and
          does not copy them, also after you delete the conflicting
          destination. Keep the list. Compare the two destinations in
          **Settings > Organization > Egress destinations**. If the
          organization needs what the old destination had, change its
          destination by hand (its slug cannot change).
        - Every organization of the old destination conflicted. The old
          destination keeps no organization, and no claim gives it. A
          later run shows the conflicts again. Delete the conflicting
          destination in each organization, then run the copy again: it
          copies the old destination. If you delete it in only some of
          them, the first case applies to the others.

       A delete fails with `409 egress_destination_in_use` when agents
       name the destination. The error lists them. Then:
        1. Write down the agents that the error lists.
        2. Remove the destination from each of them in the agent editor.
           Until you add it again, their chains do not get it.
        3. Delete the destination, and run the copy.
        4. Add the destination to the agents again. If the old
           destination is global, do not: every chain of the organization
           gets it, and the agent editor refuses a global destination.

       When no agent names the destination, the delete works at once.
       Run the copy right after the deploy, before people create
       destinations, to prevent conflicts.
1. Workflows: the lineage limit is now 25 runs per hour instead of 25
   runs over the life of a lineage, so long-lived tickets keep starting
   runs. A change that the limit stops now also gets a comment on its
   ticket, at most once per UTC clock hour. At startup, imbi-api rebuilds the five
   lineage indexes (`workflow_runtime.runs_lineage_idx`,
   `runs_fields_lineage_idx`, `runs_labels_lineage_idx`,
   `runs_workflow_lineage_idx`, and `swarms.runs_lineage_idx`) with
   `created_at` as their last column. Each is dropped and built again
   `CONCURRENTLY`, so run writes do not wait, but lineage counts are
   slower until its build ends. No manual step.
1. Behavior change: the routes moved from `/harness/egress-destinations`
   to `/organizations/{org_slug}/egress-destinations/`. The `organizations`
   field is gone, and `agents` is now a list of agent slugs of the
   organization. `/harness/egress-sync` and `/harness/egress-sync/status`
   do not change.
1. Behavior change: `GET /admin/dashboard/metrics` is removed (#1443).
   Use `GET /organizations/{org_slug}/dashboard/metrics`. It needs
   `operations_log:read` in the organization, and it does not return the
   deployment fields.
1. Behavior change: to create an agent for a team, or to move an agent
   to a team, the caller must be a member of that team or an
   administrator (#1442). Other callers, service accounts included, get
   `403 owner_team_forbidden`. `agent:delete` does not bypass this check.
   A move also still needs what it needed before: membership in the
   current owner team, `agent:delete`, or administrator. If the caller
   fails that check, the move also gets `403 owner_team_forbidden`.
1. The gateway matches a Grafana delivery only by the `EXISTS_IN`
   identifier, not also by the bare project ID (#1421). Until the edge
   of a project changes from the old `{slug}-{id}` identifier to the
   project ID, the gateway drops its deliveries. The
   `project_id_service_identifier` plugin manifest field is removed.
   From this release on, each run of the **Apply Sync Fixes**
   maintenance operation (`sync-fixes`) also rewrites each Grafana edge
   that is not verified or does not match the integration options, for
   example after you change the `label` option. Do the 2.77.0 Grafana
   steps first.

   Rule: right before the new imbi-gateway takes deliveries, this query
   must return no rows. Run it at that time in every path, also when an
   earlier run returned no rows. The gateway drops each delivery of a
   listed project that carries only the bare ID, and Grafana does not
   send it again. The query uses the graph name `imbi`. If you set
   `POSTGRES_GRAPH_NAME`, use that name instead:

    ```sql
    SET search_path = ag_catalog, public;
    SELECT * FROM cypher('imbi', $$
      MATCH (p:Project)-[e:EXISTS_IN]->(i:Integration {plugin: 'grafana'})
      WHERE e.identifier <> p.id
      RETURN p.id, p.slug, i.slug, e.identifier
    $$) AS (id agtype, slug agtype, integration agtype, identifier agtype);
    ```

   To fix one row, use the Doctor fix or **Sync Lifecycle** on the
   project. A link made by hand, on a project type without the Grafana
   `lifecycle` and `analysis` capabilities, does not change with them.
   For such a link, edit it in the **Integrations** card of the project
   and set the identifier to the project ID
   (`PUT /organizations/{org_slug}/projects/{project_id}/services/{integration_slug}`).
   In the same edit, change the label value in **API URL**
   (`canonical_url`) and **Dashboard URL** (`dashboard_url`) to the
   project ID, or they still find only the rules with the old value.

   If imbi-gateway runs as its own release (`service.mode: gateway`):
    1. Deploy only imbi-api. Keep imbi-gateway on the current release.
    1. Run **Apply Sync Fixes**. It rewrites each Grafana edge and link
       to the project ID. It also applies the other sweepable fixes of
       every project, for example the PagerDuty escalation policy
       repoint.
    1. Fix the rows that remain.
    1. Run the query. When it returns no rows, deploy imbi-gateway.

   If you use the `all` mode, imbi-gateway changes with imbi-api:
    1. From a release before 2.77.0, upgrade to 2.78.0 first. Before
       2.77.0, the Doctor fix and **Sync Lifecycle** write `{slug}-{id}`.
    1. On the current release, fix each row.
    1. Run the query right before the deploy. When it returns no rows,
       deploy.
1. One tag is on one release of a project (#1402). Every write that
   creates a release or sets its tag now takes the project's release
   lock. A race before this release can have put one tag on two
   releases. After you deploy imbi-api:
    1. Run the maintenance operation **Report Duplicate Releases (dry
       run)** (`release-duplicate-check`). Read the logs: for each tag on
       more than one release, they show the release that is kept and the
       releases that are merged into it.
    2. Before the merge, copy what you need from the releases that the
       logs say are merged: their notes, their links, and their SBOM. The
       merge deletes them, and does not move these to the kept release.
       An SBOM upload replaces the SBOM of the kept release. If you need
       the components of both, do not upload the SBOM of a merged release
       by itself: upload one SBOM that combines it with the SBOM of the
       kept release.
    3. Run **Merge Duplicate Releases** (`release-duplicate-merge`) when no
       promote is running. The oldest release of each tag is kept. It gets
       the deployments, blockers and environment links of the others, and
       the others are deleted. A tag where any release has a promote that
       is building or deploying is left alone, and the result counts it
       as skipped. A promote status with no update for 75 minutes counts
       as finished and does not stop the merge.
    4. For each tag that the merge left alone, wait until its promote
       finishes. Then do steps 1 to 3 again: the dry run shows which
       releases the merge now deletes, so copy from those before you
       merge.
1. The agent editor moves the `stable` label of the agent prompt in the
   transaction of the agent save (#1450). An older imbi-api ignores the
   new `move_prompt_label` field, so a prompt change saved from the new
   UI through an old imbi-api does not move `stable`.
    - If imbi-api and the UI are separate releases, deploy imbi-api
      first.
    - In the `all` mode, a save during the rollout can reach an old pod.
      After the rollout, check each agent with a save during the rollout
      that changed a field on the **System prompt** or **Model** tab of
      the agent editor (the system prompt, the model, effort, **Max
      tokens**, **Prompt caching**). Each such save writes a prompt
      version. For each agent:
        1. Read its `prompt_ref` from
           `GET /organizations/{org_slug}/agents/{slug}`. The UI does
           not show it, and it does not change when the agent slug
           changes.
        2. Read the prompt version that the agent saved: the
           **Version history** tab of the agent editor shows it as
           `prompt v<N>` on the current version.
        3. Open that prompt on **Automate > Prompts**. If the label of
           the `prompt_ref` (`stable`) is not on version N, use
           **Promote** to move it to version N. **Promote** needs
           `prompt:promote` in the organization. Right before you
           promote, reload the **Version history** tab and read
           `prompt_ref` again: if the current version no longer shows
           `prompt v<N>`, or `prompt_ref` no longer ends in `@stable`,
           skip this agent.
1. Behavior change: release writes (#1402). `POST /deployments`
   (`action: promote`) and `POST /deployments/releases/cut` return `422`
   for an empty tag. `POST /releases` with a tag, on a commit that has two
   or more untagged releases, creates a new tagged release instead of
   adopting the first one. A `PATCH /releases/{id}` that does not change
   the tag no longer returns `409` for a duplicate tag.
1. Behavior change: in an agent task with `permission_mode: plan`, the
   runner refuses the write tools of the Imbi relay and of plugin relays,
   even when the Claude settings allow them (#1424).
1. GitHub plugin: pull requests now sync on the `ready_for_review`,
   `converted_to_draft` and `edited` events. If a webhook rule filters
   `pull_request` actions, add these three actions to it, or the draft
   flag and title of a pull request stay stale.

## 2.78.0

1. GitHub plugin, GitHub App installs: Home's To do list can request
   reviewers on a pull request. The App needs **Pull requests: Read and
   write**. Before you deploy, change the permission in the App settings,
   then accept the new permission on each installation. With only
   **Read**, pull request sync still works, but a reviewer request fails
   with `409 github_permission_missing`. Token installs need no change.
1. The navigation moved many pages (Home, Catalog, Work, Automate,
   Reports, one Settings area). Old paths redirect to the new ones, so
   bookmarks and links in Slack keep working. You do not do anything.
1. The `tickets` schema gets two nullable columns, `return_step` and
   `progress_note`. imbi-api adds them at startup.
1. Behavior change: a GitHub `403` that is a rate limit (its body says
   "rate limit") is now a `503` with `Retry-After`, not a `403`. A client
   that treats that `403` as a permission error now gets a retryable
   error. Browser clients can now read `Retry-After` (CORS).
1. Behavior change: the Workflows menu entry shows only to people with
   `workflow:read`.
1. Ticket labels changed trigger (#1441): during a rolling deploy, a
   label change can start no run, because an old pod writes no labels
   and its sweep can clear a labels-only row. Until the deploy
   completes, do not change labels that must start a run.

## 2.77.0

1. Grafana plugin: the identifier of a project is now the bare project
   ID, not `{slug}-{id}`. The default **Project label** is now `imbi`,
   not `service`. An integration with no `label` option now uses
   `imbi`; set `label` to `service` to keep the old label. The edge and
   the alert rules link of each project change at its next lifecycle
   run (a project edit, the lifecycle sync, or the doctor fix). Before
   you deploy:
    1. In Grafana, add the label with the project ID to the alert
       rules, for example `imbi=V1StGXR8_Z5jdHi6B-myT`. The gateway
       already accepts the bare ID. After the edge changes, a delivery
       that has only `{slug}-{id}` does not match the project.
    1. Update the webhook Identifier Selector to read the new label,
       for example `/commonLabels/imbi`.
    1. In workflow steps, `$project` is now the project ID. Update the
       PromQL queries that expect `{slug}-{id}`.
1. Swarms: the `jira` action is removed. Swarms have no Jira access;
   use Imbi tickets to track work. The broker refused each Jira request,
   so a `jira` action did not work before. Imbi now refuses to save,
   sync, or activate a definition with a `jira` action, with the error
   `jira action not supported (<action names>)`. Before you deploy,
   find the versions that have one:

    ```sql
    SELECT s.organization_id, s.slug, v.version, v.state
      FROM swarms.swarm_versions AS v
      JOIN swarms.swarms AS s
        ON s.organization_id = v.organization_id AND s.id = v.swarm_id
     WHERE v.definition->'actions' @> '[{"type": "jira"}]'
       AND v.state IN ('draft', 'active');
    ```

    For each swarm, remove the `jira` actions in the editor (or in the
    source repository of a synced swarm), then activate the new
    version.

1. Swarms: each Claude Code session of a swarm ticket now runs in the
   runner under the configuration of the swarm's agent: its denied
   tools, approvals, rate limits and pause. A swarm fails at a tool that
   its agent does not allow; for example, the AI commit fails when the
   agent denies `Bash`. Before you deploy, make sure the agent of each
   active swarm allows the tools that the swarm's actions use.
1. Tickets API: the ticket list (and its `/counts` and
   `/{short_id}/position`) now matches `owner` and `mine` together with AND. Before, a ticket
   matched when it had either one. `mine` now matches the person who has
   the ticket (the new `assignee` parameter), not the owner. Update API
   clients that send `owner` and `mine` together.
1. Workflows: when `stage_from` of an **Update ticket** step does not
   allow the ticket's stage, the step now changes nothing (no fields,
   labels, comment, reopen or hand-off) and takes the new
   **Stage refused** port. Before, it skipped only the stage move. If a
   workflow relied on the other writes of a refused step, move them to
   their own step.

## 2.75.0

1. Promotes: the promote status of each tag is now kept on the
   `Release` nodes of that tag, not only on the `Project` (UI-6). The
   in-flight check of a promote and the orphan-release purge read the
   `Release` record. A promote that is building or deploying when you
   deploy has its `Release` node, but no promote state on that node. A
   2nd promote of the same tag is then not refused, and the
   orphan-release purge does not see the build. The watcher of the old
   promote can write that state at a later poll, but this is not
   certain. Deploy when no promote is building or deploying.
1. Slack bot: the bot can answer a reply without a mention in a channel
   thread where it answered before. A TypeSafe decision model decides if
   the reply is for the bot. This is off until you set
   `IMBI_SLACKBOT_FOLLOWUP_MODEL` on imbi-slackbot to the slug of a
   decision model in the AI model catalog of the organization of the
   Slack workspace. To turn it on:
    1. Deploy imbi-api before imbi-slackbot. The bot calls the model
       through the new `POST /ai/v1/decide` of imbi-api.
    1. In the Slack app, add the `message.channels` bot event (*App
       Manifest* in the app settings), then reinstall the app. Without
       it, the bot gets no reply in a public channel.
       `message.groups` already gives it replies in private channels.
    1. Set `IMBI_SLACKBOT_FOLLOWUP_MODEL`. Optionally set
       `IMBI_SLACKBOT_FOLLOWUP_MIN_CONFIDENCE` (default `0.9`).

   Each reply in an active thread costs one decision call, which counts
   against the spend cap of the model.
1. Workflows: the new `release_recorded` trigger starts a run when a
   releasable project (a library) is released. imbi-api creates its
   `workflows.release_outbox` table and partial index at startup, so
   there is no manual step. Activate a workflow with this trigger only
   after imbi-api and imbi-workflows both run the new release: an older
   imbi-workflows marks the binding `failed` until a new one syncs it.
1. Workflows: a key template can now name alternatives
   (`{{ a or b }}`) and list items (`pull_requests.0.number`) (#1392).
   Optional: after the deploy, set the concurrency key of
   `code-change-follow-up` to the line below, so that it runs one at a
   time per pull request, not per repository:

    ```text
    {{ trigger.payload.repository.full_name }}#{{ trigger.payload.pull_request.number or trigger.payload.issue.number or trigger.payload.workflow_run.pull_requests.0.number }}
    ```

1. API clients: these routes can now refuse a request that they
   accepted before.

   Behavior changes:

    - `POST /mfa/setup` returns `409` while MFA is enabled. Disable MFA
      first (#1382).
    - A TOTP code works one time, at login, `/mfa/verify` and
      `/mfa/disable`. `/mfa/verify` returns `409` when a new setup
      replaced the secret that it checked (#1387).
    - `POST /tickets/{short_id}/reopen` returns `409 swarm_ticket` for a
      swarm run ticket (#1385).
    - A gating dependency that makes a cycle returns `409 gate_cycle`
      (#1384).
    - A release-period `PATCH` returns `409` when another write changed
      the period after the read (#1388).
    - An organization delete returns `409` while the organization has
      scheduled jobs. An organization rename moves its scheduled jobs
      to the new slug (#1386).

## 2.74.0

1. Release periods: a promote that uses a release workflow no longer
   ships the version-bump commit of its build on an approval of the
   promoted commit only (#1134, #1292). The approval must also name the
   Release tag that the build cuts, and the tagged commit must be
   exactly one commit after the approved commit. Otherwise an admin
   approves the tagged commit after the build. Approvals granted before this release keep
   working for deploys and for promotes of existing tags. During an
   active period, approve again with the Release tag each change that
   a release workflow promotes. To do this, revoke the approval that
   has no tag, and then approve the change again with the tag.
1. Tokens: at startup imbi-api schedules the pg_cron job
   `imbi-token-metadata-cleanup` (daily at 04:17 UTC). It deletes the
   `TokenMetadata` nodes that expired more than a day ago, and their
   `ISSUED_TO` edges. The first run can delete many rows. To do it at a
   time that you select, run the job command from the graph schemata
   before you deploy. The database role of imbi-api must be able to run
   `cron.schedule`. If it cannot, imbi-api logs a warning and does not
   schedule the job. imbi-api replaces a job of the same name only when
   that job belongs to the database role of imbi-api. The replace
   changes only the schedule, the command and the database. It keeps the
   jobid and the active flag. If a different role owns a job of that
   name, remove that job with `cron.unschedule` before you deploy.
   Otherwise imbi-api adds a second job.
1. `POST /ai-providers/token` is removed (#1078). The assistant and the
   Slack bot call models through `POST /ai/v1/messages` since 2.66.0.
   Upgrade imbi-assistant and imbi-slackbot to 2.66.0 or later before
   you deploy this imbi-api. Older images of these services cannot get
   a model token from this imbi-api.
1. Scheduler: imbi-api now reads the `X-Imbi-Scheduled-Task-Accountable`
   header only from the `imbi-scheduler` service account (#1316). Before,
   any service account could send it and act as the user that it named.
1. Scheduler: the `IMBI_SCHEDULER_SA_SLUG` setting is removed (#1318).
   imbi-scheduler always uses the `imbi-scheduler` service account. If
   you set `IMBI_SCHEDULER_SA_SLUG` to a different slug, do these steps:
    1. Before you deploy, pause each task whose identity names the old
       slug. A task with another service account fails each time that
       it fires.
    2. Remove `IMBI_SCHEDULER_SA_SLUG` from the imbi-scheduler
       environment.
    3. Set `IMBI_SCHEDULER_SA_CLIENT_ID` and
       `IMBI_SCHEDULER_SA_CLIENT_SECRET` to a client credential of the
       `imbi-scheduler` service account. Otherwise imbi-api ignores the
       accountable header, and scheduled tasks run with all the
       permissions of the scheduler's service account, not those of
       their accountable person.
    4. After you deploy, change the identity of each paused task to
       `imbi-scheduler`, then resume the task. Do not change it before
       you deploy: the earlier imbi-scheduler refuses an identity that
       is not its configured slug.
1. Run `imbi-api setup-permissions` so `imbi-scheduler` gets
   `admin:maintenance:deployment-state-backfill`. Then restart
   imbi-scheduler: at its next start it creates the hourly
   `deployment-state-backfill` system task. The task repairs the stored
   deployment state of each project where a failed refresh left it
   stale. Before, the state stayed stale until the next deployment
   write or a manual run of **Backfill Deployment State**.
1. Swarms: imbi-api now records each workspace archive that no manifest
   names (an archive that a repeat upload replaced, or an archive of a
   deleted swarm) in the new table `swarms.orphaned_archives`, in the
   same transaction that removes the manifest. The hourly purge deletes
   these archives and tries a failed delete again. A replaced archive
   now stays until the next purge (up to about one hour). imbi-api adds
   the table at startup. Keep the bucket lifecycle rule on
   `swarms/*/workspaces/` from 2.73.0 (8 days or more) as a second
   safeguard: an object that a failed delete left before this release
   has no record, and an upload whose manifest write and cleanup both
   fail while the database is not available cannot be recorded.
1. Scheduler: task templates now render in the prompt CMS sandbox
   (#179), with its
   [render limits](../common/api/prompts.md#render-limits). Before, a
   template such as a large nested loop stalled imbi-scheduler. A
   template that uses a filter, a `str` method, a global (for example
   `namespace`), or a macro that the sandbox does not allow now fails
   to render, and its run is `failed`. A create or a patch that changes
   a template gets a 422 only when the template does not compile (for
   example a macro, loops nested too deep, or an unknown filter outside
   a conditional). A global, a `str` method, or a filter inside a
   conditional that is not allowed saves, and fails only when the
   template renders. Existing tasks still load and can be paused. The
   dry run uses the scheduler that is deployed, so it cannot find these
   templates before the deploy. Pause the tasks that use templates
   before you deploy. After you deploy, do a dry run of each paused
   task, then resume the tasks that pass.
1. Workflows: the lineage cap of 25 runs now also counts the swarm runs
   of `run_swarm` steps, and each run of a lineage is counted under a
   lock, so runs that start at the same time cannot pass the cap
   (#1290). imbi-api adds the index `swarms.runs_lineage_idx` at
   startup, built `CONCURRENTLY`, so run writes do not wait for it. No
   manual step.
1. The Iggy topics now have a message expiry. The default is 7 days. Set
   `IGGY_MESSAGE_EXPIRY` to change it. Before, a topic kept its messages
   for the server default. The services set the expiry only on the topics
   that they create. After you deploy, make sure that the ClickHouse sink
   consumers have no lag, then run `imbi-api setup-iggy` to set the
   expiry on the existing topics. `imbi-api setup` also sets this
   expiry, so do the same lag check before you run it. Iggy then
   deletes the older messages,
   so a message that the sink did not read before its expiry can be lost.
   Iggy deletes whole segments, so a message can stay longer than the
   expiry (see [Apache Iggy](operations.md#apache-iggy)).
1. After you deploy imbi-api, run **Repair Release-Action Entries**
   (`opslog-released-backfill`, before named **Mark Library Release
   Actions as Released**) again from **Admin > Global Admin >
   Maintenance** (#1300). It now also repairs the old
   release-action entries of services (and of other projects that are
   not libraries): a blocker removal becomes a **Released** entry, and
   a cut or a publish is deleted, because the **Deployed** entry of the
   deployment records it. A project with no **Deployed** entry in an
   environment keeps all its entries as **Released**. Before, these entries stayed **Deployed** with
   no environment, so the operations log, the deployment counts and the
   user activity showed them as deployments. Safe to re-run.
1. Graph indexes: at the first start after the upgrade, imbi-api builds
   new indexes with `CREATE INDEX` (#1326): `project_id_idx`,
   `release_id_idx`, and a GIN index `<label>_properties_gin` for
   `Component`, `Project`, `Release` and `TokenMetadata`. Each build
   blocks writes to its table until it completes. On a large `Release`
   table this can take some seconds. To prevent this, build the indexes
   with `CREATE INDEX CONCURRENTLY` before you deploy. imbi-api then
   skips them. `CREATE INDEX CONCURRENTLY` cannot run in a transaction
   block, so send each statement separately with autocommit on (not
   all in one `psql -c`). The schema name is the graph name. The
   statements in this item use the default, `imbi`. If your graph has a
   different name, replace `imbi` with it in the `CREATE`, query and
   `DROP` statements:

    ```sql
    CREATE INDEX CONCURRENTLY IF NOT EXISTS project_id_idx ON imbi."Project" (ag_catalog.agtype_access_operator(properties, '"id"'::ag_catalog.agtype));
    CREATE INDEX CONCURRENTLY IF NOT EXISTS release_id_idx ON imbi."Release" (ag_catalog.agtype_access_operator(properties, '"id"'::ag_catalog.agtype));
    CREATE INDEX CONCURRENTLY IF NOT EXISTS component_properties_gin ON imbi."Component" USING gin (properties ag_catalog.gin_agtype_ops);
    CREATE INDEX CONCURRENTLY IF NOT EXISTS project_properties_gin ON imbi."Project" USING gin (properties ag_catalog.gin_agtype_ops);
    CREATE INDEX CONCURRENTLY IF NOT EXISTS release_properties_gin ON imbi."Release" USING gin (properties ag_catalog.gin_agtype_ops);
    CREATE INDEX CONCURRENTLY IF NOT EXISTS tokenmetadata_properties_gin ON imbi."TokenMetadata" USING gin (properties ag_catalog.gin_agtype_ops);
    ```

    A failed or interrupted concurrent build can keep an invalid index
    with that name. `IF NOT EXISTS` (here and in imbi-api) then skips it,
    and queries do not use it. After each prebuild, also when all
    statements succeed, find invalid indexes with this query:

    ```sql
    SELECT c.relname FROM pg_index i
      JOIN pg_class c ON c.oid = i.indexrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = 'imbi' AND NOT i.indisvalid
       AND c.relname IN ('project_id_idx', 'release_id_idx',
                         'component_properties_gin', 'project_properties_gin',
                         'release_properties_gin', 'tokenmetadata_properties_gin');
    ```

    For each index that it shows, run `DROP INDEX CONCURRENTLY imbi.<name>`,
    then run its `CREATE INDEX CONCURRENTLY` statement again.
1. Workflows: deploy imbi-api before imbi-workflows (#1336). imbi-api
   adds the `workflow_runtime.runs.failed_step` column at startup, and
   imbi-workflows writes it when it closes a failed run. Until imbi-api
   has added it, imbi-workflows cannot close a failed or timed-out run.
   No backfill: a run closed before the upgrade gets its failed step
   from the step rows or from ClickHouse, as before.
1. Swarms: deploy imbi-slackbot before imbi-api (#1195). imbi-api now
   tells the owner team of a swarm, in the Slack channel of the team,
   when a run finishes or pauses. An earlier imbi-slackbot does not
   know this entry: it logs an error and drops the notice. In `all`
   mode, imbi-api and imbi-slackbot use the same image and pod, so
   you cannot deploy the bot first: a notice can be lost while old and
   new pods run together. If this is not acceptable, run the bot as a
   separate release with `service.mode: slackbot` and deploy it before
   imbi-api.
1. Swarms and workflows: an internal account (such as `imbi-scheduler`)
   can no longer be accountable for a swarm or a workflow (#1310,
   #1335). An activation or a swarm run start with an internal
   accountable principal gets `403 internal_accountable`, and an active
   swarm version whose `activated_by` is an internal account cannot
   start a run. Before you deploy, find the active swarm versions and
   workflows whose `activated_by` is an internal account, and activate
   each one again as a person. A scheduled task that activates a
   workflow or starts a swarm needs an accountable person.
1. Workflows: a `run_workflow` or `run_swarm` step now checks the
   person who started the parent run, not only its activator (#1293).
   A step that starts a workflow or a swarm that this person cannot
   start directly now fails with `forbidden`. No manual step.

## 2.73.0

1. Platform permissions: the `admin` role no longer gives the
   [platform permissions](../admin/roles-and-permissions.md#platform-permissions),
   for example `user:update`, `role:update`, `organization:delete`,
   `auth_providers:write` and `admin:maintenance:*`. Only a platform
   administrator (`is_admin`) has them. Imbi ignores them on all roles
   that do not have `platform = true`, from the moment that you deploy.
   Each new imbi-api process applies this rule at once. After a later
   change to a role, an API key can keep its old permissions for up to
   60 seconds (the API-key cache).
   Thus an organization `admin` without `is_admin` can no longer
   create, update or delete users.
   `/login-providers/*`, `GET /roles/{slug}/users` and
   `GET /roles/{slug}/service-accounts` are for platform administrators
   only.
    1. Before you deploy imbi-api, find the users without `is_admin`
       whose role in an organization (or a role that it inherits from)
       grants a platform permission. This includes the `admin` role and
       custom roles:

        ```cypher
        MATCH (u:User)-[m:MEMBER_OF]->(o:Organization)
        WHERE u.is_admin IS NULL OR u.is_admin = false
        MATCH (r:Role {slug: m.role})
        OPTIONAL MATCH (r)-[:INHERITS_FROM*1..]->(a:Role)
        WITH u, o, r, collect(DISTINCT a) + [r] AS roles
        UNWIND roles AS role
        MATCH (role)-[:GRANTS]->(p:Permission)
        WHERE p.name STARTS WITH 'admin:maintenance:' OR p.name IN [
          'user:create', 'user:update', 'user:delete',
          'role:create', 'role:update', 'role:delete',
          'organization:create', 'organization:delete',
          'service_account:create', 'service_account:update',
          'service_account:delete',
          'auth_providers:read', 'auth_providers:write',
          'admin:plugins:manage', 'admin:dashboard:read',
          'admin:events:read',
          'blueprint:write', 'blueprint:delete',
          'scoring_policy:write', 'scoring_policy:delete',
          'scoring_policy:rescore_all']
        RETURN DISTINCT u.email, o.slug, r.slug
        ```

       These users lose the platform functions. Set **Account type** to
       **Administrator** on each user that must keep them.
    2. After you deploy imbi-api, run `imbi-api setup-permissions`. It
       sets `platform` on the roles of the Imbi service accounts and
       removes the platform permissions from every role without
       `platform = true`.

2. Service accounts now have an owner organization (`org_id`). Org
   admins manage the service accounts of their organization, with
   their API keys and client credentials, under
   `/organizations/<slug>/service-accounts`. The UI page moved from
   the Global admin section to the organization section. The
   organization routes use the new organization permission
   `service_account:manage` (create, change, delete, keys and
   credentials) and `service_account:read`. Run `imbi-api
   setup-permissions` after you deploy imbi-api: it gives
   `service_account:manage` to the `admin` role. A caller can give a
   service account only a role whose permissions they hold, and can
   change, delete, or add a key or a credential to an account only when
   they hold the permissions of its current role (`403`). A
   service account slug stays unique in the install, because the slug
   identifies the account in tokens.

   Manual step: stop all imbi-api pods of the earlier release before a
   pod of this release starts, as in step 7 of 2.71.0. The startup
   backfill below runs only while the `(org_id, slug)` index of
   `ServiceAccount`
   is missing. A service account that an earlier pod makes after that
   has no owner, and only a platform operator can manage it.

    - At startup, imbi-api gives each service account that is a member
      of exactly one organization the id of that organization, then
      makes the unique index `serviceaccount_org_id_slug_unique_idx`.
      The internal service accounts (`imbi-scheduler`, `imbi-gateway`,
      `imbi-workflows`, `imbi-assistant`, `imbi-slackbot`) and the
      accounts in more than one organization get no owner.

   Behavior changes:

    - A service account that `POST /service-accounts` or an agent makes
      is owned by its organization.
    - `POST /service-accounts/{slug}/organizations` adds an owned
      account to a second organization and removes its owner. Only a
      platform operator then manages it.
    - The organization routes refuse a role with `platform = true` and
      the roles of the internal services (`403`).
    - The UI no longer manages the memberships of a service account in
      other organizations. Use the `/service-accounts/*` API for an
      account with no owner.

3. Organization members: members with the new organization permission
   `organization:members:manage` manage the members of their
   organization under `/organizations/{org_slug}/members` (invite,
   change the role, remove). The UI has a new **Members** page in the
   organization section of Admin. `imbi-api setup-permissions` gives
   `organization:members:manage` to the `admin` role. The routes
   `/users/{email}/organizations/*` are for platform administrators
   only.

   An invite of a new email creates the user with no password. Set
   `IMBI_UI_URL` on imbi-api: Imbi builds the invite link to the new
   `/reset-password` page from it, and without it Imbi sends no invite
   email. See [Users, teams and
   organizations](../admin/users-teams-organizations.md).

   Behavior change: `GET /organizations` and `GET /users` return only
   the caller's organizations and the users who share one with the
   caller, and `GET`/`PATCH /organizations/{slug}` and
   `GET /organizations/{slug}/members` need membership (`403`).
   Platform administrators still see all of them.

4. PgBouncer: if you change `POSTGRES_URL` to a PgBouncer in
   transaction mode, also set `POSTGRES_DIRECT_URL` to the PostgreSQL
   server itself on imbi-api, imbi-scheduler and imbi-workflows.
   `LISTEN`, the migration locks and the graph retry on a new backend
   use it. Without PgBouncer, make no change: it defaults to
   `POSTGRES_URL`.

## 2.72.0

1. imbi-mcp serves [code mode](../mcp/index.md#code-mode) by default: `tools/list` has five tools instead of one tool for each operation. The agent runner of this release asks for the tools mode with the `X-Imbi-MCP-Mode: tools` header, but an older runner does not, and its agents get no Imbi tools (the runner logs `none of the N mapped tools`). Upgrade imbi-harness (the `imbi-harness` chart) before imbi-mcp, or set `IMBI_MCP_MODE=tools` on imbi-mcp until every runner is upgraded. Other MCP clients that call operations by name need `?mode=tools` or the header.
2. Organization log search: new `/organizations/{org_slug}/logs` routes
   and the new `logs:read` permission. After you deploy imbi-api, run
   `imbi-api setup-permissions`. It gives `logs:read` to the `admin` and
   `developer` roles. Set `adhoc_log_group_names` on each AWS integration
   that must serve the search. Until you do, the integration is not a
   source of the search. See
   [Organization log search](../plugins/index.md#organization-log-search).
   Logz.io fills the **Service** column only after you set the new
   `service_field` option on the integration.
3. Rescoring one project has a new route,
   `POST /organizations/{org_slug}/projects/{project_id}/score/rescore`,
   that checks membership of the project's organization.
   `POST /scoring/rescore` now needs `scoring_policy:rescore_all` for every
   form, so an API client that has only `scoring_policy:rescore` and sends
   a `project_id` to it gets `403`. Change it to the new route.
4. A webhook with an integration now needs an `identifier_selector`. The
   API refuses a create or update without one (`422`). imbi-gateway
   fails each delivery to an older webhook that has none (`500`) and logs
   an error. These deliveries also failed before this release. Set an
   `identifier_selector` on each such webhook.

## 2.71.0

1. Swarms (ADR 0029, phase P2): imbi-api stores swarm definitions and
   runs in the new `swarms` relational schema. imbi-api creates the
   schema, and the new `tickets.tickets.external_write_at` column, at
   startup. After you deploy imbi-api:
    1. Run `imbi-api setup-permissions`. It adds `swarm:read`,
       `swarm:write`, `swarm:run`, `swarm:push_default_branch`, and
       `swarm_source:write`. The `developer` role gets `swarm:read`,
       `swarm:write`, and `swarm:run`; the `default` and `readonly`
       roles get `swarm:read`; `admin` gets all five. `swarm:write`
       lets a person activate a version that runs shell commands as the
       agent in each selected repository, so give it with care.
    2. Run `imbi-api setup-clickhouse`. It adds the `swarm_runs` and
       `swarm_project_runs` tables.
    3. Restart iggy-connect (step 6 of the upgrade procedure). The new
       Iggy streams are `swarm_runs` and `swarm_project_runs`.

   A change to the swarm settings of an organization (`swarm` on the
   organization) needs `swarm_source:write`. The ticket list, counts,
   and position routes leave out the tickets of swarm runs unless the
   request has `swarm_runs=true`.
2. Swarms (ADR 0029, phase P3): runners now run swarm tickets. Deploy
   imbi-harness and imbi-api together: an older runner does not know a
   swarm ticket, and the new runner needs the swarm routes of imbi-api.
   Before the first swarm run:
    1. Give the GitHub App of the agent of each swarm these repository
       permissions, and accept them on each installation: **Contents**
       write, **Pull requests** write, **Workflows** write,
       **Administration** write, **Actions** read, **Checks** read.
       A swarm that has no `github` action does not need
       **Administration**.
    2. Add a grant to the agent's `github_app` binding with the
       purposes `swarm_read`, `swarm_write`, and `swarm_admin`, and the
       delivery mode `file_descriptor`. See
       [Swarm tasks](agent-runners.md#swarm-tasks).
3. The `run_swarm` workflow step (Swarm phase P8). Deploy imbi-api
   and imbi-workflows together, imbi-api first: the engine calls the new
   `.../steps/{node_id}/swarm-run` route of imbi-api. imbi-api adds the
   `swarms.runs.origin` column at startup.
4. Swarms (ADR 0029, phase P7): "Resume" and "Re-run followup" of a
   project run. imbi-api adds the columns `mode`, `resume_from`, and
   `workspace` to `swarms.project_runs` at startup. With the run option
   `keep_workspace_on_failure`, a failed project run tries to store its
   workspace archive (up to 100 MiB) in the object storage bucket of
   imbi-api, under `swarms/<organization>/workspaces/`, for 7 days. This
   is best effort: if the upload fails, the run records a notice and
   stays failed with no archive, so "Resume" is not available for it. If the
   delete of an archive that a new upload replaced fails, imbi-api logs
   it and the object stays; add a lifecycle rule on that prefix (8 days
   or more) to remove such objects.
   `PUT .../tickets/{short_id}/swarm/workspace` gets a multipart body:
   the archive (up to 100 MiB) and some small form fields. Only a proxy
   that limits the body size, such as nginx with
   `client_max_body_size`, needs a change: set it to 101 MiB or more, so
   that a 100 MiB archive and the multipart fields pass. The AWS ALB needs no change. Deploy
   imbi-harness and imbi-api together.

5. Release actions (cut, publish, blocker removal) of a releasable
   project (a library) now write **Released** operations-log entries.
   A deployable project (a service) gets no entry for a cut or a
   publish: its **Deployed** entry records the deployment. A blocker
   removal writes a **Released** entry for every project. Before, all
   of them wrote
   **Deployed** entries with no environment. After you deploy
   imbi-api, run **Mark Library Release Actions as Released**
   (`opslog-released-backfill`) one time from **Admin > Global Admin >
   Maintenance**. It changes the old entries of libraries to
   **Released**. The old entries of services are not changed. Here, a
   library is a project that releases and does not deploy, as its
   resolved delivery mode tells. A project's own delivery mode wins
   over its project type: a library-type project set to deploy is a
   service, and a service-type project set to release only is a
   library. Entries
   queued before the upgrade can arrive after the first run, so make
   sure the `operations_log` sink consumer has no lag, then run it
   again. Until it runs, the **Releases** tile on the admin overview
   counts only the releases cut after the upgrade.

6. Uploads (icons and avatars) now belong to one organization.
   **Breaking API change:** the upload routes move from `/uploads` to
   `/organizations/{org_slug}/uploads` (create, list, file, `meta`,
   `thumbnail`, delete). The old `/uploads` paths return 404. The
   `upload:*` permissions are checked in the organization in the path,
   and an upload of another organization is not found (404). A client
   of the old routes must use the new ones. New files go to S3 keys
   that start with `organizations/<org_id>/uploads/`. Existing files
   keep their keys; no S3 object is copied.

   Deploy imbi-api and the UI together. Right after the deploy, run
   **Link Uploads to their Organization** (`upload-org-backfill`) one
   time from **Admin > Global Admin > Maintenance**. Until it runs, the
   icons and avatars uploaded before the upgrade do not show: their
   stored `/uploads/<id>` values point to the removed routes. Caddy
   (and the Vite dev server) no longer send `/uploads/*` to imbi-api. For each upload it
   finds the objects that show it (an `icon`, or the `avatar_url` of a
   service account), links the upload to their organization, and
   changes their value from `/uploads/<id>` to
   `/organizations/<slug>/uploads/<id>`. It logs, and does not change:

    - an upload that objects of more than one organization show (a
      service account in more than one organization counts as each of
      them). Upload the image again in each organization.
    - an upload whose uploader is not a member of the organization of
      the objects that show it. Before this release any user could set
      an icon to the upload of another organization, so the backfill
      does not trust the objects alone. Decide who owns such an upload,
      or upload the image again in that organization. When the uploader
      no longer exists, the backfill cannot check this: it links the
      upload and logs that it did not check.
    - an upload that no object of an organization shows. The
      `orphan-purge` operation deletes such an upload (its node and S3
      objects) `IMBI_PURGE_GRACE_DAYS` days after it first finds it,
      if no object shows it then.

   The `org-purge` operation now also deletes the uploads (nodes and
   S3 objects) of a deleted organization. The profile activity of a
   user shows uploads again, only those of the caller's
   organizations.

7. The slugs of teams, webhooks, link definitions, integrations, and
   scheduled tasks are now unique in each organization, not in the
   install. Two organizations can use the same slug.

   Manual step: stop all imbi-api pods of the earlier release before a
   pod of this release starts. For example, scale the imbi-api
   Deployment to zero, then deploy. Do not do a rolling update. The
   startup backfill below runs only while an `(org_id, slug)` index is
   missing. An earlier pod that creates a team, webhook, link
   definition, or integration after a new pod made the index makes a
   node without `org_id`. Later startups do not repair that node, and
   the lookups of its organization do not find it.

    - At startup, imbi-api copies the organization id (`org_id`) onto
      the `Team`, `Webhook`, `LinkDefinition`, and `Integration` nodes,
      drops the old unique slug indexes, and makes unique
      `(org_id, slug)` indexes. Startup stops with
      `Cannot create unique index <label>_org_id_slug_unique_idx` if
      one organization has two nodes with the same slug. The old
      indexes did not let this occur. An integration that is a global
      login provider has no organization. Its slug is unique among the
      global login providers.
    - At startup, imbi-scheduler drops `tasks_slug_key` and makes the
      unique index `tasks_slug_organization_id_key`.

   Behavior changes:

    - The `/tasks/{slug}` routes of imbi-scheduler take an
      `organization` query parameter (the organization slug). It selects
      the task of that organization, else the task of no organization
      (a system task) with the slug. The UI sends the selected
      organization. When the caller can see more than one task with the
      slug and does not give it, the route returns `409`. A patch that
      moves a task to an organization that has a task with the same
      slug returns `409`.
    - The slug of a login provider must be unique in the install,
      because the OAuth callback URL and the stored identities use it.
      To make an integration a login provider when a different login
      provider has the same slug returns `409`.
    - imbi-gateway matches the project of a delivery only through the
      integrations of the organization of the webhook. It sends the
      organization to `GET /users/by-identity` (new `org_id` query
      parameter), so an identity of a different organization does not
      attribute a delivery. `org_id` is required: deploy imbi-gateway
      before or with imbi-api. An older imbi-gateway gets `422` from
      the new imbi-api and does not attribute deliveries to users.

8. Scheduled jobs are now per organization. A caller sees and changes
   only the jobs of the organizations that they are a member of, and
   must give the organization of the job when they make a job. The
   path of an API job of an organization is now always relative to
   `/organizations/<slug>`: imbi-scheduler adds that prefix. Only a job
   with no organization (a system job) calls the path from the root of
   the API. An API target has no `organization` field now: a create
   that sends one gets a `422`. Deploy imbi-workflows with
   imbi-scheduler: an older imbi-workflows sends that field and cannot
   make the job of a new schedule trigger. The `scheduled_task:*` permissions count only in
   the organization of the role that gives them. A token bound to one
   organization works only in that organization. Only a platform
   admin, `imbi-scheduler` and `imbi-workflows` see all jobs, also the
   jobs with no organization (the system tasks), when the token is not
   bound to an organization and the request is not on behalf of a
   different principal. **Before you deploy**,
   run `imbi-api setup-clickhouse`. It adds the `organization_id`
   column to `scheduler_runs`. At startup, before it fires a job,
   imbi-scheduler adds the `organization_id` column to its `tasks`
   table, moves the organization of each API target to its job (the
   organization of the target wins, as before), and removes
   `/organizations/<slug>` of the job from the front of its path. Right
   after you deploy imbi-scheduler, run **Backfill Organization IDs to
   Scheduled Jobs** (`scheduler-org-backfill`). It fills in
   `organization_id` on each job from the organization slug of the
   job, and then on its runs in `scheduler_runs`. It logs each job of
   an organization whose path does not match an imbi-api route under
   `/organizations/<slug>` (for example a global route), and does not
   change it: such a job fails when it runs, so change its path or make
   it again. It checks only a path that has no template (no `{{` or
   `{%`): examine each templated path of a job of an organization
   yourself. Until the backfill runs, only the callers that see all
   jobs (a platform admin, `imbi-scheduler` and `imbi-workflows`, as
   above) see the jobs from before the upgrade. It logs each job that
   has no organization, or the slug of a deleted organization: only
   these callers see such a job. Do not change a system job that
   intentionally has no organization: an organization changes its API
   path, and a system job that calls a global route then fails. Give
   an organization only to a job that must be in an organization, or
   make that job again in its organization. A run that starts before this
   operation and ends after it, and a run row that Iggy queued before
   it, can arrive with no organization ID. Thus, when each run that
   started before the operation has ended and the ClickHouse sink
   consumer of `scheduler_runs` has no lag, run the operation again.
   The second run gives each of these runs the organization that its
   job has at that time. Thus, from the deployment until the second
   run of the operation is complete, do not move a job to a different
   organization, or its runs from before the move go to the new
   organization. Also, do not rename an organization in this period.
   The operation finds the organization of a job by the slug that the
   job keeps, and a rename does not change that slug, so the job keeps
   no organization. For the same reason, do not make an organization
   with the old slug of a renamed organization in this period: the
   operation gives the jobs that keep that slug to the new
   organization. Before you run the operation the first time, find
   each job whose slug is the old slug of a renamed organization and
   that a different organization now has. Such a job already runs in
   that different organization, because imbi-scheduler sends the slug
   of the job. Delete the job, then make it again in its organization.
   Do not change the slug of the job: the operation then gives the runs
   that the job made in the different organization to its organization.
   The `org-purge` operation of
   2.70.0 step 1 now also deletes the `scheduler_runs` rows of a deleted
   organization. It finds the rows only by organization ID. The
   operation does not change the runs of a job that was deleted before
   it ran, or of a job that it logged with no organization, so these
   runs keep no organization ID and `org-purge` does not delete them.
   Only the callers that see all jobs see these runs, and ClickHouse
   deletes them 90 days after they fired. To delete them before then,
   delete their rows from `scheduler_runs` in ClickHouse by `task_id`.

## 2.70.0

1. The analytics data of a deleted organization (its ClickHouse rows,
   the `operations_log`, `email_audit`, and `secret_audit_events`
   audit rows included) is now deleted
   `IMBI_PURGE_GRACE_DAYS` days (default 30) after the
   organization delete, by the new **Purge Deleted Organizations**
   (`org-purge`) maintenance operation. Run `imbi-api
   setup-permissions` after you deploy imbi-api: it adds the
   `admin:maintenance:org-purge` permission and gives it to the
   `imbi-scheduler` role. The new `org-purge` system task of
   imbi-scheduler runs the operation daily at 03:15 UTC. The first run
   also purges each organization deleted before this release more
   than the grace period ago. The purge finds rows by organization ID
   only. It does not delete a row with no organization ID, so run
   **Backfill Organization IDs to Project Analytics**
   (`clickhouse-org-backfill`, 2.69.0 step 4) and **Backfill
   Organization IDs to Document Analytics**
   (`document-clickhouse-org-backfill`) before you delete an
   organization. `organizations.deleted` gets the `purged_at` column at
   the start of imbi-api.
2. The analytics data of deleted projects and documents is now deleted
   too, by the new **Purge Deleted Projects and Documents**
   (`orphan-purge`) maintenance operation. It deletes the project rows
   (events, pull requests and their reviews, commits, commit drift,
   tags, scores, operations log, maintenance log, release components)
   and the document rows (versions and reads) of each project or
   document that the graph does not have,
   `IMBI_PURGE_GRACE_DAYS` days after the first run that
   found it. It also deletes rows with no organization ID, so it
   reaches the rows that step 1 does not. The `setup-permissions` run
   of step 1 also adds `admin:maintenance:orphan-purge` to the
   `imbi-scheduler` role, and the new `orphan-purge` system task runs
   the operation daily at 03:30 UTC. So the rows of the projects and
   documents deleted before this release go about
   `IMBI_PURGE_GRACE_DAYS` days (30 by default) after the deploy. The
   rows that have the ID of an organization deleted more than that
   many days ago can go sooner, on the first `org-purge` run. The
   `organizations.orphans` table is created at the start of imbi-api.

## 2.69.0

1. **Before you deploy**, run `imbi-api setup-clickhouse` in a
   one-off container of the new release with the imbi-api environment.
   It adds the `head_ref` and `merged_by` columns to `pull_requests`,
   which the `deployment_recorded` workflow trigger reads. A run that
   starts before the columns exist has an empty `pull_requests` list,
   and keeps it.
2. Optional: resync the pull request history of the projects whose
   workflows read `branch` from a `deployment_recorded` run. Rows that
   pr-sync recorded before this release have an empty `branch` until
   the pull request syncs again. A resync does not fill `merged_by`:
   the GitHub list endpoint that it reads does not have it. Only a
   webhook event of the pull request fills it.
3. The `setup-clickhouse` run of step 1 also adds the
   `organization_id` column to `events`, `pull_requests`,
   `pull_request_reviews`, `pull_request_review_requests`,
   `score_history`, `commits`, `commit_drift`, `tags`,
   `maintenance_log`, and `email_audit`. Run it before you deploy
   imbi-api and imbi-gateway, which write the column. It also replaces
   the `score_latest_data` materialized view with
   `score_latest_org_data`, which has the organization, copies the
   score history into it, points the `score_latest` view at it, and
   drops `score_latest_data`. `score_latest` no longer has the
   `avg_score` column. Each `setup-clickhouse` run copies the score
   history again; the result does not change.
4. After you deploy imbi-api and imbi-gateway, run **Backfill
   Organization IDs to Project Analytics** (`clickhouse-org-backfill`).
   It fills in `organization_id` on the rows of those tables from
   before the upgrade, from the organization that owns each project
   now, and copies the score history into `score_latest_org_data`
   again. It does not change a row of a deleted project or a row with
   no project. In `email_audit` it **deletes** the workflow email rows
   (`template_name = 'workflow'`) that have no organization: every
   workflow email sent after the upgrade has one, so only rows from
   before the upgrade match. Welcome and password reset emails are to
   a user, not to an organization. They keep an empty
   `organization_id` before and after the upgrade, and the operation
   does not delete them. Rows queued in Iggy before the upgrade can
   arrive after this run, so when the ClickHouse sink consumers have
   no lag, run the operation again.
5. The organization score reports moved to organization paths:
   `GET /scores/rollup`, `/scores/monthly-improvement`,
   `/scores/history-by-team`, and `/scores/history-feed` with
   `?org=<slug>` are now `GET /organizations/<slug>/scores/rollup`,
   `.../monthly-improvement`, `.../history-by-team`, and
   `.../history-feed`. The new routes refuse a caller that is not a
   member of the organization. The old paths return 404, so change
   API clients of the old paths when you deploy imbi-api. The UI of
   this release uses the new paths.
6. The dashboard metrics (events and pull requests) and the activity,
   contributions and stats of a user profile (events) now read only
   the rows of the caller's organizations, by `organization_id`. A row
   with no organization does not show. These reads ship in the same
   imbi-api and imbi-gateway release as the backfill operation, so do
   the steps in this order: step 1, deploy, then step 4 right after
   the deploy. From the deploy until the first run of step 4 ends,
   these views do not show the rows from before the upgrade. Until
   the second run of step 4 (when the ClickHouse sink consumers have
   no lag) ends, they do not show the rows that Iggy queued before the
   upgrade.
7. **Before you deploy**, when the consumers of the
   `document_read_events` and `document_read_sessions` topics have no
   lag, run **Backfill Organization IDs to Document Analytics**
   (`document-clickhouse-org-backfill`) again. Document analytics now
   read rows by organization ID only, so a row with no `org_id` does
   not show. If you skip 2.68.0, run `imbi-api setup-clickhouse` before
   you deploy and the operation right after the deploy; until it runs,
   reads from before 2.68.0 do not show.
8. **Before you deploy imbi-slackbot**, change the Slack app for the
   code channels of tickets: turn on `features.code_channels`, add the
   `code_channels:manage`, `channels:write.invites` and
   `groups:write.invites` bot scopes and the `message.groups` and
   `agent_session_stopped` bot events (see
   [the Slack app manifest](../slackbot/slack-app-manifest.md)), and
   reinstall the app. Deploy imbi-api before imbi-slackbot. imbi-api
   adds the `tickets.slack_channel_id` column at startup.

## 2.68.0

1. **Before you deploy**, make sure that **Link Documents to an
   Organization** (`document-org-backfill`) ran after the 2.67.0
   upgrade (step 9 of 2.67.0). This release finds the organization of
   a document only by its `BELONGS_TO` edge, so a document without the
   edge is hidden. If you upgrade from a release before 2.67.0, run
   the operation right after you deploy; until it runs, documents made
   before 2.67.0 are hidden.
2. **Before you deploy**, run `imbi-api setup-clickhouse`. It adds the
   `org_id` column to the `document_read_events` and
   `document_read_sessions` tables.
3. After you deploy imbi-api, run **Backfill Organization IDs to
   Document Analytics** (`document-clickhouse-org-backfill`). It fills
   in `org_id` on the document read rows from before the upgrade, so
   that an organization rename does not hide them. Read events queued
   before the upgrade can arrive after this run. Before the first
   organization rename, make sure that the consumers of the
   `document_read_events` and `document_read_sessions` topics have no
   lag, then run the operation again.
4. After you deploy imbi-api, run **Link Prompts to their
   Organization** (`prompt-org-backfill`) again. An agent prompt with
   no slug prefix that agents of more than one organization use now
   gets one copy for each of those organizations, and their agents use
   the copy. It logs each original that no agent uses after the copy;
   an installation administrator deletes those. Until it runs, such a
   prompt is a default prompt: only an installation administrator can
   change it.
5. The `/prompts` routes now serve only the default prompts. An API
   client that reads or writes an agent or workflow prompt through
   `/prompts` gets 404; change it to use
   `/organizations/{org_slug}/prompts`. The org routes cannot change
   the metadata of an organization's prompt (`PATCH`) yet.

## 2.67.0

1. **Before you deploy**, scale imbi-api to zero and wait until no pod
   of the earlier release runs (see step 1 of 2.62.0). Then make sure
   that no organization has two environments with the same slug.
   imbi-api now builds a unique `(org_id, slug)` index on `Environment`
   at startup, and startup stops with
   `Cannot create unique index environment_org_id_slug_unique_idx`
   when duplicates exist. The earlier release does not set `org_id`.
   If one of its pods creates an environment after the first new pod
   starts, that environment has no `org_id` and the index does not
   find its duplicates. Scaling to zero first prevents this.

   To find duplicates, run this in the database. The queries in this
   step use the graph name `imbi`. If you set `POSTGRES_GRAPH_NAME`,
   use that name instead:

    ```sql
    SET search_path = ag_catalog, public;
    SELECT * FROM cypher('imbi', $$
      MATCH (e:Environment)-[:BELONGS_TO]->(o:Organization)
      WITH o.slug AS org, e.slug AS slug, count(e) AS n
      WHERE n > 1 RETURN org, slug, n
    $$) AS (org agtype, slug agtype, n agtype);
    ```

   Do not use the UI or the API to fix a duplicate: they find an
   environment by organization and slug, so they change or delete all
   the duplicates together. Instead, list the duplicates with their
   graph vertex ids. Replace `<org>` and `<slug>` with the values from
   the query above:

    ```sql
    SELECT * FROM cypher('imbi', $$
      MATCH (e:Environment {slug: '<slug>'})
            -[:BELONGS_TO]->(:Organization {slug: '<org>'})
      OPTIONAL MATCH (p:Project)-[:DEPLOYED_IN]->(e)
      RETURN id(e), e.name, count(p)
    $$) AS (vertex_id agtype, name agtype, projects agtype);
    ```

   Keep one environment, usually the one with the most projects. Give
   each of the others a new slug that is unique in the organization.
   Replace `<vertex_id>` with its `vertex_id` and `<new-slug>` with
   the new slug:

    ```sql
    SELECT * FROM cypher('imbi', $$
      MATCH (e:Environment) WHERE id(e) = <vertex_id>
      SET e.slug = '<new-slug>'
      RETURN e.slug
    $$) AS (slug agtype);
    ```

   Blueprint filters (`filter.environment`) and deployment status
   scoring policies (`environment_slug`) name environments by slug.
   For each blueprint or policy that names the old slug, add the new
   slug where it must also apply to the renamed environment.
   Scripts and integrations that use the old slug also continue to
   address the environment that you kept, not the renamed one. Examine
   them and change the slug where they must address the renamed
   environment.

   Deploy, then make sure that the imbi-api Deployment has its usual
   count of replicas again. After the upgrade, you can delete an
   environment that you do not need in
   **Admin > &lt;Org&gt; Admin > Environments**.
2. Run `imbi-api setup-permissions`. It adds `release_period:read`,
   `release_period:write`, `release_approval:read`, and
   `release_approval:write` for sensitive release periods. Only the
   `admin` role gets them.
3. An organization now has a time zone (`timezone`, default `UTC`). The
   dates of a release period are days in that zone. Before you create a
   release period, set the time zone of the organization, for example
   `America/New_York`.
4. The environment routes (`/organizations/{org_slug}/environments`)
   and the plugin environment edge list
   (`/admin/plugins/{slug}/edges`) now refuse a caller that is not a
   member of the organization (`403 organization_forbidden`). On the
   environment routes, the caller's permissions are those of their role
   in that organization only. Give an integration or a script that
   uses these routes a membership in the organization.
5. After you deploy imbi-api, run **Link Prompts to their
   Organization** (`prompt-org-backfill`) one time. It links each agent
   and workflow prompt to its organization (ADR 0035). Until it runs,
   those prompts act as default prompts and keep working. It logs each
   prompt that it cannot place; an installation administrator moves
   or deletes those.
6. Each user approves their MCP clients one more time, and picks the
   organization on the consent page. An MCP token now works in that one
   organization only. A token issued before the upgrade is not limited
   to one organization, and its refreshes are not either. To limit a
   client now, sign out of it and sign in again.
7. Organization admins can now override a default prompt (the
   assistant and slackbot system prompts, the helper prompts, and the
   skills) for their organization only, through
   `/organizations/{org_slug}/prompts`. An installation administrator
   still owns the default prompts.
8. **Before you upgrade**, make sure that PostgreSQL is version 15 or
   later. The new unique index on prompts uses `NULLS NOT DISTINCT`. On
   PostgreSQL 14 or older, schema initialization fails when imbi-api
   starts. The `ghcr.io/aweber-imbi/postgres` image is PostgreSQL 18.
9. After you deploy imbi-api, run **Link Documents to an
   Organization** (`document-org-backfill`) one time. It adds a
   `BELONGS_TO` edge from each document to the organization of its
   project, project type, or user. Examine its log for documents that
   it cannot place: a document with no attachment, or a user document
   whose user is in no organization or in more than one. Run it before
   you upgrade to the next release, which reads documents through this
   edge.
10. Deploy the imbi-harness image together with imbi-api. A harness
    of an earlier release does not stop on the new `needs_review`
    ticket status after a budget or timeout review, and its agents
    have no route for the new `add_link` tool. Deploy imbi-gateway
    together with imbi-api too, so that Grafana alerts labelled with
    the bare project ID route to their project.
11. The seeded `developer` role no longer has `blueprint:write`.
    `imbi-api setup-permissions` only adds grants, so on an existing
    install remove `blueprint:write` from the `developer` role in
    **Admin > Global Admin > Roles** if developers must not change blueprints.

## 2.66.0

1. **Before you upgrade from a release older than 2.65.0**, upgrade to
   2.65.0 first. If your install is on 2.28.x or older and did not run
   **Migrate Deployment History** (`deployment-migration`), upgrade to
   2.28.x and run it before you upgrade past 2.28.x. 2.29.0 removed it,
   and **Remove Legacy Deployment Arrays** (`deployment-array-drop`)
   discards the deployment entries that it did not copy.
   Do the steps of each release up to 2.65.0 in the order
   that the upgrade procedure gives, including the steps that you must
   do before you deploy. This release removes these maintenance
   operations:
    - **Repair Deployments Mislabelled Rolled Back**
      (`deployment-status-repair`, 2.28.0)
    - **Report Re-stamped Commit Push Times (dry run)** and **Repair
      Re-stamped Commit Push Times** (`commit-pushed-at-check`,
      `commit-pushed-at-repair`, 2.33.0)
    - **Backfill Organizations to Operations Log**
      (`opslog-organization-backfill`, 2.63.0)
    - **Purge Agent Task Entries from Operations Log**
      (`opslog-agent-task-purge`, 2.64.0)

    The `imbi.api.backfill_embeddings` script is removed: use **Reindex
    Search** (`search-reindex`).
2. **Before you upgrade from 2.65.0 or an older release**, examine the
   startup log of imbi-api 2.65.0. imbi-api no longer gives an id to
   organizations and users that have none, or links old user documents
   to an organization, at startup. imbi-api 2.65.0 does both when it
   starts. If its startup log shows
   `Failed to give ids to organizations and users` or
   `Failed to link user documents to organizations`, start 2.65.0
   again before you upgrade: the two backfills do not change a record
   that they updated before. A user document that no rule can link to
   an organization stays unlinked after each start.
3. **Before you upgrade from 2.64.0 or 2.65.0**, if you did not run
   **Purge Agent Task Entries from Operations Log**
   (`opslog-agent-task-purge`), run it on 2.65.0. The operations log no
   longer accepts the `Agent Task` entry type. A retained `Agent Task`
   entry makes the operations log fail to load.
4. **When you deploy**, change `IMBI_AI_PROVIDER_API`,
   `IMBI_AI_PROVIDER_ASSISTANT`, and `IMBI_AI_PROVIDER_SLACKBOT` (if you
   set them) from a provider id to `<org-slug>/<provider-slug>`, for
   example `acme/anthropic`. Put the new values only in the
   configuration of the new release (for example, the same Helm release
   or Deployment change that sets the new image). A container of the
   previous release reads a value as a provider id: with a slug value,
   it has no AI provider and does not use `ANTHROPIC_API_KEY`. If a
   container of the previous release must start after the change (for
   example, a rollback), first remove these values from its
   configuration, or set the provider ids again if the copy below has
   not run (the copy deletes the old ids). The AI model catalog is now per organization
   (ADR 0018). **Before you deploy**, if an AI provider has a base URL
   whose host is not a public address (for example an in-cluster LiteLLM
   gateway), set `IMBI_AI_ALLOW_PRIVATE_ENDPOINTS=true` on imbi-api and
   imbi-workflows. Imbi now refuses calls to such a base URL (model
   discovery, prompt runs, and decision steps fail), and imbi-api closes an
   agent task whose model uses it (`model_endpoint_refused`): agent
   runners that use an in-cluster gateway need the setting on imbi-api
   too. Also, if the installation has more than
   one organization, set `IMBI_AI_CATALOG_OWNER_ORG` on imbi-api to the
   slug of the organization that keeps the stored provider keys. Without
   it, the copy fails and copies nothing. **Right after you deploy**, run
   the maintenance operation
   **Copy the AI Model Catalog to Each Organization**
   (`ai-catalog-org-copy`). Until it runs, the AI features see an empty
   catalog. It copies each provider and model to every organization, with
   new ids, and deletes the global ones. Only the copy of a provider in
   the owner organization keeps the stored key. In each other
   organization, the copy has no key (the AI Models page shows that it
   needs credentials): set a key or workload identity there, or the
   models of that copy cannot be called. An AWS Bedrock provider now uses
   the AWS credentials of imbi-api (its IAM role) only when its new flag
   **Use the platform AWS credentials** is on, and only a platform
   administrator can change the flag. The copy turns the flag on for a
   Bedrock provider with no key and no workload identity in the owner
   organization only. In each other organization, the copy of that
   provider needs a key or workload identity, or a platform administrator
   to turn the flag on. The old ids then do not exist. The slugs do not change. A copy of a restricted
   model keeps only the teams of its organization: in an organization
   where no team was allowed, nobody can use the copy until you allow a
   team or delete it. A provider with workload identity keeps it only in
   the organization of the identity. In each other organization, the
   copy has no credentials: set up workload identity or a key there. If the organization of the
   identity no longer exists, no copy keeps the identity. The AI Models
   page is now at **Admin > &lt;Org&gt; Admin > AI Models**. If the
   operation fails, run it again: the copy is one transaction. If you
   use model discovery for an AWS Bedrock provider without a stored
   key, give `bedrock:ListInferenceProfiles` to the runtime IAM role
   (in addition to `bedrock:ListFoundationModels`). Without it,
   discovery fails.
4. Run `imbi-api setup-permissions`. It adds
   `admin:maintenance:deployment-sweep` and gives it to the
   `imbi-scheduler` role. imbi-scheduler now creates the
   `deployment-sweep` system task, which runs **Close Out Stuck
   Deployments** every 6 hours. Until you run the command, the task
   fails with a 403.
4. **Before you deploy**, upgrade Iggy to `ghcr.io/aweber-imbi/iggy:0.10.0-0`
   (Apache Iggy 0.10.0). This release uses `apache-iggy` 0.10.0, which
   speaks wire protocol 0.12.0. It cannot connect to an older Iggy server,
   and an older client cannot connect to the new server. Iggy 0.10.0 also
   changes its storage format and has no migration, so you must remove the
   Iggy data directory:
    1. Stop the services that publish to Iggy (imbi-api, imbi-gateway,
       imbi-scheduler, imbi-workflows).
    2. Let iggy-connect write the remaining messages to ClickHouse. A
       message that is still in Iggy when you remove the data directory is
       lost. A topic is drained when the stored offset of its consumer
       group is the same as the current offset of partition 0. In the Iggy
       server container, for each stream and topic:

        ```bash
        iggy --credentials-username <user> --credentials-password <password> \
          consumer-offset get <stream> <stream> <topic> 0 --kind consumer-group
        ```

        The consumer group has the name of the stream. The output shows
        the two offsets: the stored offset is the offset of the consumer
        group, and the current offset is the offset of the last message of
        partition 0. Use these CLI offsets for the comparison. Do not use
        the **Iggy topics** card or the `imbi_iggy_topic_current_offset`
        metric: imbi-api samples them every 30 seconds and is stopped, so
        they can show an old current offset.

        The same offsets do not prove that the rows are in ClickHouse.
        When an insert fails, the sink can store the new offset without
        the rows (see the warning in
        [Read a stream again](operations.md#read-a-stream-again-replay)).
        Before you continue, examine the iggy-connect log for failed
        inserts. If a stream has one, replay it. A replay restarts
        iggy-connect, and iggy-connect gets its sink configuration from
        imbi-api when it starts. Thus start the publishers again, do the
        replay, and then go back to step 1. A
        replay reads the stream again from the start, so do the offset
        check and the log check again. Continue only when the offsets are
        the same and the log shows no new failed inserts.
    3. Back up the Iggy data directory. Keep the backup until you have
       validated that the rows are in ClickHouse.
    4. Stop iggy-connect and the Iggy server, and delete the Iggy data
       directory (on Kubernetes, the PersistentVolumeClaim).
    5. Start the Iggy server with the new image. Iggy 0.10.0 does not
       generate a root password, so `IGGY_ROOT_USERNAME` and
       `IGGY_ROOT_PASSWORD` must be set (see
       [Run the Iggy server](operations.md#run-the-iggy-server)).
    6. Deploy this release, then start iggy-connect with the new image.
       imbi-api creates the streams and topics again at startup.
5. Run `imbi-api setup-prompts`. It adds the `imbi-api/agent-description`
   prompt to the prompt CMS. A model now writes the description of an
   agent when a save changes its name, system prompt, tools, or
   subagents, or when the description is empty; edit the prompt and
   choose its model on **Agents > Platform**. Without the prompt,
   imbi-api uses the packaged prompt and its default Anthropic model. A
   save keeps the description that the agent had when no model answers
   (no Anthropic key, an error, or an empty reply). The agent create,
   update, and patch API no longer take `description`; a sent value is
   ignored.
6. **Deploy imbi-api before imbi-workflows.** imbi-api adds the
   `used_seconds` column to `workflow_runtime.step_runs` at startup.
   imbi-workflows of this release reads and writes the column, so its
   steps fail until the column exists. The step timeout now limits all
   the attempts of a step in total, so a retry no longer gets a full
   timeout. A step that uses all of its timeout fails and is not
   retried.
6. **Before you deploy imbi-slackbot**, link its Slack workspace to an
   organization: enter the workspace's team ID in **Slack team ID** of
   the organization (see
   [Link a Slack workspace](../admin/users-teams-organizations.md#link-a-slack-workspace)).
   The bot now serves only the members of that organization. Until an
   organization has the team ID, the bot answers no one.
7. MCP servers and assistant conversations now belong to an
   organization. After you deploy imbi-api, run **Link MCP Servers to an
   Organization** (`mcp-server-org-backfill`) and **Put Assistant
   Conversations in an Organization** (`conversation-org-backfill`) one
   time each. Until then, no organization shows the older servers and
   conversations.
    - When the install has one organization, each MCP server goes to
      it. Otherwise imbi-api logs each server and moves none: create
      them again in the correct organization (**Admin > &lt;Org&gt;
      Admin > MCP Servers**).
    - Each conversation goes to the organization of its owner, or the
      first by slug when the owner is in more than one.
    - After the backfill, and after you create the servers again in an
      install with more than one organization, restart imbi-assistant
      and imbi-slackbot. An organization loads its MCP servers at its
      first turn and keeps that list until a restart.
8. Run `imbi-api setup-permissions`. It adds `mcp_server:credential` and
   gives it to the `imbi-assistant` and `imbi-slackbot` roles. An MCP
   server can now take its secret from a secret binding (see
   [A binding for MCP servers](../admin/secrets.md#a-binding-for-mcp-servers)).
   To use one, set `IMBI_ASSISTANT_API_TOKEN` and `IMBI_SLACKBOT_API_TOKEN`
   to API keys of those service accounts.
7. **After you deploy**, set **Grafana organization ID** (`org_id`) on
   each Grafana Integration. The option is now required. Until you set
   it, the Grafana lifecycle, doctor, and workflow steps fail with a
   configuration error. Then run **Sync lifecycle** on each Grafana Integration:
   the project links now open the alert rules list in that
   organization (`orgId=<org_id>`), and the doctor reports an old link
   until it is written again.
8. Give each organization that runs agents a model in the AI catalog
   (ADR 0022 amendment). The agent harness no longer uses
   `model_upstream` of the platform configuration or the **Model key**
   of an agent; imbi-api ignores both. A claim now resolves the model of
   a task: the model of the agent's prompt version, then the default of
   the owner team, then the default of the organization. The catalog of
   an organization is empty until `ai-catalog-org-copy` (step 4) runs,
   so do this setup after the copy, and stop the claims until it is
   complete:
    1. **Before you deploy imbi-api**, stop the agent runners: scale each
       runner release to 0 (`pool.replicas=0` in `deployment` mode), or
       uninstall it.
    2. Deploy imbi-api and run `ai-catalog-org-copy` (step 4).
    3. In each organization, do the steps below.
    4. Start the runners again with the agent-runner image of this
       release.

   In each organization:
    1. In **Admin > &lt;Org&gt; Admin > AI Models**, have an enabled
       provider with the driver `anthropic`, or `openai_compatible` for a
       gateway such as LiteLLM, with a key or a workload identity. For
       agents, an `openai_compatible` gateway must serve the Anthropic
       Messages API (`/v1/messages`) at the root of its URL. A provider
       that serves only chat completions is valid for other features,
       but agent tasks cannot use it. The old model key is in a secret
       provider, so copy it into the AI provider yourself.
    2. Set the default model of the organization.
    3. The provider URL must use `https://`, unless the provider is
       `openai_compatible` and has **Allow http:// for agents**
       (`allow_insecure_http`). If the organization used
       `model_upstream.allow_insecure_http` for an in-cluster gateway, set
       this flag on its new provider; it needs `ai_model:credentials`.

   Without a model, each task closes with `model_not_configured` when a
   runner claims it. A task needs no `model_inference` grant for the
   model key: you can remove those grants. Start the runners with the
   agent-runner image of this release, not an older image: an older
   runner works with the new imbi-api, but uses `IMBI_HARNESS_MODEL` for
   a task whose agent has no prompt, not the model that imbi-api
   resolved. `IMBI_HARNESS_MODEL` stays only as the fallback of a
   runner that talks to an older imbi-api.
9. **After you deploy imbi-api**, run **Remove Legacy Deployment Arrays**
   (`deployment-array-drop`) one time. It removes the old `deployments`
   array from each `DEPLOYED_TO` edge. Nothing reads the array. The
   operation deletes no edge and no node, and it is safe to run again.
   - The operation does not copy array entries into `Deployment` nodes.
     It discards each entry that only the array holds, and a rollback
     cannot restore it.
   - **Migrate Deployment History** (`deployment-migration`, 2.26.0 to
     2.28.x) copied the entries of each project into `Deployment` nodes.
     Step 1 tells an install on 2.28.x or older to run it first. An
     install on 2.29.0 or later that did not run it cannot run it now,
     and this operation discards those entries.
   - That operation did not copy the entries of a release that no project
     owns. This operation discards them.
10. Each Slack workspace bot now reads ticket requests with its own
    Valkey consumer group (`imbi-slackbot:<team ID>`), so more than one
    bot can share a Valkey instance. No step is necessary. The new group
    starts where the old `imbi-slackbot` group stopped, so a request is
    not posted again, with one exception: if an old bot posted a form
    but did not acknowledge its entry before it stopped, the entry is
    added again, and the new bot can post that form a second time. The
    first bot that starts adds the pending entries of the old group to
    the stream again, at most 1000 entries. If the old group has more
    pending entries than that, the other entries are not posted. The
    first bot also keeps the position of the old group in
    `imbi:ticket-requests:migrated` for the other bots. The old group
    stays, so an old bot that still runs during a rolling update keeps
    its position. While an old and a new bot run at the same time, both
    post each new request. To prevent that (optional), scale
    imbi-slackbot to zero before you deploy, then scale it back to its
    earlier replica count after the deploy
    (`kubectl scale deployment/imbi-slackbot --replicas=<count>`). A form that the bot posted before the upgrade
    does not change to show the decision when its request is resolved.
    An answer in that form still works, or tells the person that the
    request is resolved.
11. **After you deploy imbi-api**, change each client that creates
    operations log entries with `POST /operations-log/` to use
    `POST /organizations/{org_slug}/operations-log/`. No release serves
    both routes: an older imbi-api returns `405` for the new route, and
    this release returns `404` for the old route. Change the clients
    immediately after the deploy. Between the deploy and the change, the
    API rejects each entry that a client creates. The project of the
    entry must belong to the organization in the path, or the API returns
    `404`. Deploy imbi-api and imbi-ui together.
12. **Immediately after you deploy imbi-api**, run **Copy Package
    Governance to Each Organization** (`component-governance-org-copy`)
    one time. A package
    mark (deprecated or forbidden), note, and advisory is now the data of
    one organization; before, every organization that used the package
    saw it. Until the operation runs, no organization sees the marks,
    notes, and advisories made before the upgrade, and the Problem
    Packages report does not show them.
    - The operation copies each one to every organization whose projects
      use that package (a package mark) or version (the others), then
      removes the old one. It is safe to run again.
    - The operation does not replace a mark or advisory that an
      organization set after the deploy. But if an organization clears
      a mark or removes an advisory before the operation runs, and a
      record from before the upgrade exists for it, the operation copies
      that record back. Run the operation before users change package
      governance, or tell them to make such a change again after it runs.
    - A mark, note, or advisory that no organization uses stays as it
      is, and the operation logs it. No organization sees it.
    - imbi-api drops the indexes `component_status_idx` and
      `componentrelease_status_idx` at start.
13. **Deploy imbi-api before imbi-workflows, imbi-assistant, and
    imbi-slackbot.** imbi-api creates the table `ai_runtime.decision_spend`
    at start. The spend cap check reads it. Until imbi-api creates it, a call to a model that has
    a **Monthly spend cap** fails in the other services, and the cost of
    a Model decision step is not recorded.
14. **Deploy imbi-api before imbi-assistant and imbi-slackbot.** The
    assistant and the Slack bot now call each AI model through imbi-api
    (`POST /ai/v1/messages`), which uses the credential of the provider of
    the model: a stored key now works for them too (see
    [Imbi services](../admin/ai-models.md#imbi-services)). An older
    imbi-api does not have the route, so each model call of a new
    assistant or Slack bot fails until imbi-api is updated.
    - The assistant and the Slack bot no longer use `ANTHROPIC_API_KEY`.
      Each needs the API key of its service account:
      `IMBI_ASSISTANT_API_TOKEN` and `IMBI_SLACKBOT_API_TOKEN`. Without
      it, the assistant stays off, unless you set
      `IMBI_ASSISTANT_ENABLED=true`. Then the assistant starts, but it
      logs `AI assistant enabled but IMBI_ASSISTANT_API_TOKEN is not set`
      and each new conversation and message gets `503` (`AI assistant is
      not available`). The Slack bot cannot call a model without its
      key, and the `all` mode of the image does not start it.
    - In the `all` mode of the image, the entrypoint makes both keys when
      they are not set, and writes them on the accounts. Each account
      needs its role, so run `imbi-api setup` (permissions and service
      accounts) first. Until you do, the container starts, but the
      assistant and the Slack bot stay off: the entrypoint removes the
      two keys that it made, seeds the other service accounts again,
      and logs a warning that tells you to run `imbi-api setup` first
      (`imbi-assistant disabled: could not seed its service account;
      run 'imbi-api setup' first`, and the same for `imbi-slackbot`).
      imbi-scheduler, imbi-workflows, and imbi-gateway are not affected.
      To recover, run `imbi-api setup` (or `imbi-api setup-permissions`,
      then `imbi-api setup-service-accounts`), then restart the
      container. The entrypoint seeds the keys only at start, so the
      assistant and the Slack bot stay off until the restart. To prevent
      this, run `imbi-api setup-permissions` of the new release before
      its first start.
    - This applies only to a key that the entrypoint made. If you set
      `IMBI_ASSISTANT_API_TOKEN` or `IMBI_SLACKBOT_API_TOKEN` yourself and
      its role is missing, the seed fails for all accounts: imbi-scheduler
      and imbi-workflows stay off. The entrypoint keeps the key that you
      set, so the assistant starts, and the Slack bot starts when
      `SLACK_APP_TOKEN` and `SLACK_BOT_TOKEN` are set. Each of their
      model calls then gets `401`, because the key is not on an account.
      Recover in the same way: run `imbi-api setup`, then restart the
      container.
    - In other modes, run `imbi-api setup-permissions`, then
      `imbi-api setup-service-accounts`. For an account that has no
      credential, the command prints its key one time. For an account
      that already has a credential, the command keeps it and prints no
      key. Then get a key in one of these ways:
        - In the UI, open **Admin > Global Admin > Service Accounts**, open
          `imbi-assistant` (or `imbi-slackbot`), and click **Create API
          Key** under **API Keys**. Imbi shows the key one time only.
        - Set the variable to a key of the form `ik_<key id>_<secret>` (no `_` in the key id)
          that you make, and run `imbi-api setup-service-accounts` with it
          in the environment. The command writes that key on the account.
    - Set the keys on the two services (with Helm, use `extraEnv` or
      `extraEnvFrom`). You can remove `ANTHROPIC_API_KEY` from them.
    - A configured model (`IMBI_ASSISTANT_MODEL`, `IMBI_SLACKBOT_MODEL`)
      that is not in the catalog now uses the `ANTHROPIC_API_KEY` of
      imbi-api, or the provider in `IMBI_AI_PROVIDER_ASSISTANT` and
      `IMBI_AI_PROVIDER_SLACKBOT`. Keep `ANTHROPIC_API_KEY` on imbi-api if
      you use such a model. If you set `IMBI_ASSISTANT_MODEL` or
      `IMBI_SLACKBOT_MODEL` on a service, set the same value on imbi-api:
      imbi-api calls only that model at this level, else `403`.
    - `POST /ai-providers/token` is deprecated. The assistant and the
      Slack bot of the previous release use it until they are replaced.
      The next release removes it.
    - A new assistant conversation stores its AI model; each message uses
      that model. Conversations from before the upgrade need no step:
      they find the model by its model id, as before.
15. **Deploy imbi-api before imbi-assistant and imbi-slackbot.** The
    assistant and the Slack bot get two new tools:
    `count_projects_organizations` (`GET
    /organizations/{org_slug}/projects/count`) and
    `bulk_update_projects_organizations` (`POST
    /organizations/{org_slug}/projects/bulk-update`). The packaged
    prompts of both now tell the model to use them to count and to
    change many projects. `setup-prompts` does not change a prompt that is
    already in the CMS. To get the new rule, open each prompt on
    **Agents > Platform** and add its **Changing or Counting Many
    Projects** section to a new version:
    - `imbi-assistant/system`, from
      `libraries/common/src/imbi/common/prompts/defaults/imbi-assistant-system.md`
    - `imbi-slackbot/system`, from
      `libraries/common/src/imbi/common/prompts/defaults/imbi-slackbot-system.md`.
      The Slack section differs: the bot posts the filters, the change,
      and the `match_token` in the thread, because it sees only the text of the thread
      in later messages.
16. **Drift classifier** (ADR 0033). Run `imbi-api setup-clickhouse`
    to add the `source` column to `commit_drift`. This step is
    required: without the column, the read of known drift verdicts
    fails, imbi-api logs the error, and it reads every note again on
    each call. Drift results stay correct.

    **Optional: turn on the classifier.** Run
    `imbi-api setup-permissions` so `imbi-scheduler` gets
    `admin:maintenance:drift-classify`; the scheduler then creates the
    hourly `drift-classify` system task at its next start. Then:
    1. Add a TypeSafe decision model to the AI model catalog.
    2. Set `IMBI_DRIFT_CLASSIFIER_MODEL` on imbi-api to its slug, and
       optionally `IMBI_DRIFT_CLASSIFIER_MIN_PROBABILITY` (default
       `0.9`). Redeploy imbi-api.
    3. Run **Classify All Commits for Drift** (`drift-classify-all`)
       from **Admin > Global Admin > Maintenance** to classify older
       commits. It asks about at most 200 changes for each project on
       each run; run it again until no project records verdicts.

    With `IMBI_DRIFT_CLASSIFIER_MODEL` unset, the classifier does not
    run.

## 2.65.0

1. After you deploy imbi-api, run **Backfill Deployment State**
   (`deployment-state-backfill`) one time. Each project now stores the
   current and latest deployment of each environment, and every
   deployment write keeps that state current. The operation writes it
   for the deployments recorded before the upgrade. Run **Report Stale
   Deployment State** (`deployment-state-check`) afterwards: it must
   report no project. A deployment write that cannot refresh the state
   logs the failure and leaves the state stale; run the check and the
   backfill again to repair it. imbi-api creates a unique index on
   `Deployment.id` at start.

## 2.64.0

1. After you deploy imbi-api, run **Purge Agent Task Entries from
   Operations Log** (`opslog-agent-task-purge`) one time. Tickets no
   longer write Agent Task entries to the operations log. The operation
   deletes the entries that earlier releases wrote. Until you run it,
   the old entries still show in the log.
2. Run `imbi-api setup-prompts`. It adds the
   `imbi-api/workflow-description` prompt to the prompt CMS. A model now
   writes the description of a workflow when a save changes its name,
   steps, or connections, or when the description is empty; edit the
   prompt and choose its model on **Agents > Platform**. Without the
   prompt, imbi-api uses the packaged prompt and its default Anthropic
   model. A workflow with no steps makes no model call, and a save keeps
   the description that the workflow had when no model answers (no
   Anthropic key, an error, or an empty reply). The workflow create and
   save API no longer take `description`; a sent value is ignored.

## 2.63.0

1. Deploy the runner (imbi-harness) image with imbi-api, or right after
   it. A runner on an older image ignores the MCP server checkboxes and
   secrets of **Tools and plugins**: a server that someone turned off
   still loads, and a server that someone gave secrets connects without
   them.
2. The operations log now belongs to an organization. Each entry records
   the organization that owns its project in the new ClickHouse column
   `operations_log.organization_id`, and the list, get, change, and
   delete routes moved to `/organizations/{org_slug}/operations-log/`.
   The global `GET /operations-log/` and the global
   `GET`, `PATCH`, and `DELETE /operations-log/{entry_id}` are removed.
   `POST /operations-log/` stays. Do these steps in this order:
    1. **Before you deploy**, run `imbi-api setup-clickhouse` from the
       **new** imbi-api image, for example in a one-off pod
       (`kubectl run --rm -it --image=<new imbi-api image> ...`) with
       the imbi-api environment. Do not run it in a pod of the previous
       release: its packaged schema does not have the column. The
       command adds the column (`ALTER TABLE ... ADD COLUMN IF NOT
       EXISTS`). Read its log: it continues after a failed statement.
    2. Deploy imbi-api and imbi-ui together. The new UI reads only the
       new routes.
    3. Run **Backfill Organizations to Operations Log**
       (`opslog-organization-backfill`) from
       **Admin > Global Admin > Maintenance**. Until it completes, the
       entries written before the deploy do not show in the operations
       log. Then run it again, until it writes nothing: an entry that
       changes during a run keeps that change, and the next run fills
       its organization in. Archived projects are included. Entries of
       a project that is no longer in the graph keep no organization
       and do not show.
3. **Before you deploy**, make sure that no organization has two tags
   with the same slug. imbi-api now builds a unique `(org_id, slug)`
   index on `Tag` at startup, and startup stops with
   `Cannot create unique index tag_org_id_slug_unique_idx` when
   duplicates exist. To find them, run this in the database:

    ```sql
    SET search_path = ag_catalog, public;
    SELECT * FROM cypher('imbi', $$
      MATCH (t:Tag)-[:BELONGS_TO]->(o:Organization)
      WITH o.slug AS org, t.slug AS slug, count(t) AS n
      WHERE n > 1 RETURN org, slug, n
    $$) AS (org agtype, slug agtype, n agtype);
    ```

   For each duplicate, keep one tag, connect its `TAGGED_WITH` edges to
   the other nodes, and `DETACH DELETE` the others. After the upgrade,
   use **Admin > &lt;Org&gt; Admin > Tags > Merge** for tags with
   different slugs.
4. **Before you deploy**, scale imbi-api to zero and wait until no pod
   of the earlier release runs (see step 1 of 2.62.0). The first new
   pod copies the organization id onto each tag as `org_id`, then
   builds the unique index. It does this only one time. A pod of the
   earlier release creates tags with no `org_id`, and the unique index
   does not apply to them. If you cannot stop the service, run this
   after the rollout is complete:

    ```sql
    SET search_path = ag_catalog, public;
    SELECT * FROM cypher('imbi', $$
      MATCH (t:Tag)-[:BELONGS_TO]->(o:Organization)
      WHERE t.org_id IS NULL SET t.org_id = o.id
    $$) AS (n agtype);
    ```

   If it stops with a unique violation, remove the duplicate tags as
   step 3 tells you, then run it again.
5. Run `imbi-api setup-permissions`. It adds the permission
   `integration:workflow-step:run` to the role of the `imbi-workflows`
   service account. Without it, every plugin workflow step fails with
   `403`.
6. Deploy imbi-workflows with imbi-api. Both must load the same plugin
   versions, because the engine reads the step catalog and imbi-api runs
   the steps.
7. Deploy imbi-api before the UI and imbi-slackbot. imbi-api now
   calculates project drift and sends it in the projects list as
   `drift_pairs` and `release_drifted`; the Projects page, the project
   page, and the Slack cards and Home tab only read these fields. The
   list no longer sends `drift_range_oldest`; each pair in
   `drift_pairs` has its `oldest` date. A client of an earlier release
   that runs against the new imbi-api shows no drift dates. A new client
   that runs against an earlier imbi-api shows no drift.
8. Slack link previews are now Work Objects. In the Slack app settings,
   open **Work Object Previews**, turn it on, and select the **Task** and
   **Item** entity types. Until you do this, Slack shows no previews.

## 2.62.0

1. **Before you deploy**, make sure that every imbi-api pod runs 2.59.0
   or later. This release drops the columns `tickets.tickets.close_id`
   and `tickets.trigger_outbox.close_id`. Only 2.58.0 writes them. A
   2.58.0 pod that starts after the drop adds the columns again.
   The first new pod drops the columns when it starts. After the drop,
   ticket requests on a pod of an earlier release can fail with
   `cached plan must not change result type`, because its pooled
   connections keep prepared statements that read `tickets.tickets`
   with `t.*`. A rollback does not clear these statements; they stop
   only when the pod stops. To prevent these errors, scale imbi-api to
   zero before you deploy, for example with
   `kubectl scale deployment/<name> --replicas=0`, and wait until no
   imbi-api pod of the earlier release runs. After you deploy, make sure
   that the Deployment has its usual count again: `service.api.replicas`
   of the Helm chart, or `replicaCount` when `service.mode` is `all`.
   `helm upgrade` usually sets this count again; if it is still zero,
   scale it up. If you cannot stop the service, restart all remaining
   pods of the earlier release as soon as the first new pod is ready.
   This does not prevent the errors, but it makes the error period
   shorter.
2. To show the version history of SSM configuration parameters, allow
   `ssm:GetParameterHistory` in the IAM Identity Center permission sets
   (roles) that the AWS configuration capability uses. Without it, the
   **History** dialog shows an access error; reading and writing values
   still work. A role that is missing any SSM action now gets `403`
   (`identity_access_denied`) instead of `503`.
3. To use the `/create-ticket` slash command of the Slack bot, add the
   slash command and the `commands` scope to the Slack app, then
   reinstall the app to the workspace. The
   [Slack app manifest](../slackbot/slack-app-manifest.md) has both. A
   reinstall keeps the bot token, so the Slack bot does not need a
   restart. Until you do this, Slack does not show the command.
4. The slackbot now sends a ticket request as a direct message to the
   person on the ticket, not to the agent's Slack channel. A request goes
   to a team Slack channel immediately only when Slack rejects the
   direct message. After an ambiguous failure, such as a timeout, the
   bot does not post to the channel immediately, because Slack can have
   sent the message. A request also goes to the channel when it is
   still open after the agent's **Human response SLA**. Set an SLA on
   each agent that needs one. The API selects the channel in this
   order: the team that owns the first project of the ticket, then the
   agent's **Slack channel**, then the team that owns the agent. Thus,
   when the project has no owner team and the agent has a Slack
   channel, the post goes to the agent's channel, not to the channel of
   the agent's team. The API stores the channel when the request opens.
   A later change to a team or agent channel does not move the requests
   that are already open. Set **Slack channel** on each team whose
   channel name is not the team slug. Invite the bot to every channel
   that can get these posts, including the channels that have the team
   slug as their name and the channels that open requests already
   store. The `channels:read` and `groups:read` scopes of 2.61.0 are
   still necessary for the channel posts.
5. To show previews of Imbi ticket and project links in Slack, add the
   `links:read`, `links:write`, and `mpim:read` scopes, the `link_shared`
   event, and `unfurl_domains` (the host of `IMBI_UI_URL`) to the Slack
   app, then reinstall the app to the workspace. The
   [Slack app manifest](../slackbot/slack-app-manifest.md) has all of
   them. Until you do this, Slack shows no previews.
6. **Before you deploy**, look for blueprints that use `pattern`,
   `minLength`, `maxLength`, `multipleOf`, or the formats `uuid`,
   `ipv4`, and `ipv6`. Imbi now enforces these
   [value rules](../admin/blueprints.md#value-rules); before, it stored
   them and did not check them. A record whose stored value breaks a
   rule fails its next update with `422` until someone corrects the
   value. A blueprint with a `pattern` or a `patternProperties` key, at
   any depth, that does not compile, or that has a lookaround or a
   backreference, can no longer be saved. Until you correct it, Imbi
   skips that `pattern` and logs a warning; such a `patternProperties`
   key refuses each non-empty object value with `422`. Also look for
   blueprints that use `unevaluatedProperties` together with
   `patternProperties`. Imbi refuses to save that pair, and a field
   that evaluates `unevaluatedProperties` refuses each value with `422`.
   Remove or replace the pair before you change the blueprint's schema.
7. To show the Slack App Home tab, deploy imbi-api before
   imbi-slackbot, because the tab reads new imbi-api routes. Then add
   `features.app_home` and the `app_home_opened` event from
   [Slack App Setup](../slackbot/slack-app-manifest.md#home-tab) to the
   Slack app, or reinstall the app from the new manifest. Until you do
   this, Slack shows no Home tab.

## 2.61.0

1. **Before you deploy**, if the egress of the imbi-api pods is
   restricted, allow `raw.githubusercontent.com`. imbi-api now reads
   the files of public `github.com` repositories from that host. It
   still reads refs and commits from `api.github.com`.
2. After you deploy, run **Sync Agent Marketplaces**
   (`marketplace-sync`) from **Admin > Global Admin > Maintenance**. It
   reads the MCP servers of every plugin and stores them with their
   type and URL. Until it runs, or until the scheduler runs it within
   6 hours, the **Tools and plugins** section shows each server of an
   earlier sync by name only, as `stdio`.
3. Run `imbi-api setup-permissions`. It gives the `imbi-workflows` role
   `project:logs:read`, which the new **Search logs** workflow step needs.
   Without it, the step fails with `forbidden`.
4. To get the Slack forms of tickets that need input, add the bot
   scopes `channels:read`, `groups:read`, and `im:write` to the Slack
   app, and install the app again. Invite the bot to the Slack channel
   of each agent that has one. imbi-api and the slackbot must use the
   same Valkey server and database (`VALKEY_URL`), because imbi-api adds
   the requests to a Valkey stream that the slackbot reads. Without the
   scopes, the slackbot logs an error and posts no form; the request is
   still in the UI. See
   [Slack App Setup](../slackbot/slack-app-manifest.md).
5. Every route under `/organizations/{org}/projects` now requires
   membership of the organization. A platform administrator who is not a
   member of an organization gets 403 on its project list and project
   pages. Before you deploy, add each administrator who needs those
   pages to the organization. The `imbi-gateway` service account must
   be a member of each organization that gets webhooks, as the
   deployment routes already required.

## 2.60.0

1. Deploy the new image of imbi-api first, then imbi-gateway and the
   harness runner image. There is no setup command. At start, imbi-api
   adds the ticket columns `team_id` and `custom_fields`, and the GIN
   index `tickets_custom_fields_idx`. The index build stops writes to
   `tickets.tickets` while it runs. A row of the earlier release gets
   no team and no custom fields.
2. Add a `Ticket` blueprint with a required field that has no default
   only after every pod and every runner runs this release. imbi-api
   then refuses each ticket create that does not give the field, with
   `422 custom_fields_invalid`. An earlier gateway or runner does not
   send `custom_fields`, so its webhook tickets and child tickets fail.
   An earlier imbi-api pod ignores `custom_fields` in a request; it
   does not refuse it.
3. Run `imbi-api setup-permissions`. It gives the `developer` role
   `secret_grant:read` and `secret_grant:write`, so a developer can see
   and add the secret grants of an agent on the **Access** tab. It also
   gives the `developer` role `secret_provider:read`, so a developer can
   choose a GitHub App on that tab.
   A developer can grant only to agents of their own teams, and only
   bindings marked **Grantable**. At start, imbi-api adds the column
   `secrets.bindings.grantable` with the value `false`, so no binding is
   grantable until an administrator marks it. A developer can now also
   delete an agent or a workflow of their own team without
   `agent:delete` or `workflow:delete`.
4. Before you deploy imbi-slackbot, turn on **Interactivity** in the
   Slack app settings (Socket Mode needs no request URL), or set
   `settings.interactivity.is_enabled: true` in the app manifest. The
   agent can now post forms, and Slack sends their buttons and modal
   submissions only to an app with interactivity on. Make sure the
   imbi-slackbot pod gets `VALKEY_URL`: the bot keeps posted forms in
   Valkey for seven days.

## 2.59.0

1. **Before you deploy**, deploy 2.58.0 everywhere and let its rollout
   finish.
2. Deploy the new image. At start, imbi-api:
    - adds the ticket columns `type`, `due_date`, `labels`, `roles`, and
      `backlog_rank`, and the label index. A row of 2.58.0 gets the
      defaults;
    - changes `tickets.trigger_outbox` to one row per ticket change for
      the `ticket_state_changed` trigger: it adds the columns `id` (a
      random UUID on each row that exists), `from_state`, `to_state`
      (default `closed`), `outcome`, and `agent_id`. Then it moves the
      primary key from `(ticket_id, close_id)` to `(ticket_id, id)`, one
      time. The table holds only the changes whose workflow runs have
      not started, so the step is short. It stops writes to the table
      while it runs;
    - keeps `tickets.tickets.close_id` and `tickets.trigger_outbox.close_id`
      for 2.58.0 pods. This release does not read or write them;
    - adds the partial index `trigger_bindings_ticket_state_changed_idx`
      on `workflows.trigger_bindings` and the index `runs_lineage_idx` on
      `workflow_runtime.runs`, and drops
      `runs_closed_ticket_idempotency_key`. `runs_lineage_idx` is built
      `CONCURRENTLY`, so run writes do not wait for it.
3. Run `imbi-api setup-prompts`. It adds the `imbi-api/ticket-subject`
   prompt to the prompt CMS, where you can edit it and choose its model.
   Without it, imbi-api uses the packaged prompt and its default
   Anthropic model. With no Anthropic key, the subject is the first
   line of the description without its links, cut to 96 characters,
   or `Work from a link` when no text remains.
4. Activate a workflow with the `ticket_state_changed` trigger or an
   **Assign ticket to role** step only after every imbi-api and
   imbi-workflows pod runs this release. A 2.58.0 pod does not know the
   step. During a rolling deploy, the workflow sweep of a 2.58.0 pod
   deletes outbox rows by `ticket_id` and `close_id`. A row of this
   release has the nil `close_id`, so that sweep can delete the pending
   change of a ticket before its runs start.

This release removes the `ticket_closed` and `task_completed` triggers.

A 2.58.0 pod that restarts during the rollout does not change the
`tickets` schema back. Its schema file declares the
`(ticket_id, close_id)` key of `trigger_outbox`, but its step that
sets that key runs only when the key does not have two columns, and the
initializer does not drop columns.

While pods of both releases run, a 2.58.0 pod writes a `trigger_outbox`
row only for a close, with `ticket_id` and `close_id`. The row gets a
new `id` and the `to_state` `closed`.

Optional: imbi-slackbot no longer needs the `canvases:write` Slack scope,
and a GitHub App that must let agents edit `.github/workflows/` needs
Workflows: Read and write on its installations.

## 2.58.0

1. **Before you deploy**, deploy 2.57.0 everywhere and let its rollout
   finish.
2. Deploy the new image. There is no setup command. At start, imbi-api:
    - adds the column `tickets.tickets.period_started_at` and two indexes for
      Waiting on me, `tickets_owner_open_idx` and
      `tickets_assignee_open_idx`. The index build stops writes to
      `tickets.tickets` while it runs. A 2.57.0 pod does not use or drop
      them. A handoff writes values that 2.57.0 reads already: the
      request status `withdrawn` and the event types `handed_off`,
      `assignee.changed`, and `request.withdrawn`;
    - adds `tickets.tickets.archived_seq` (NULL),
      `tickets.tickets.close_id`, and `tickets.trigger_outbox.close_id`.
      Both `close_id` columns have the nil UUID as default, so every row
      that exists gets it. The nil UUID marks the first close cycle of a
      ticket; a reopen gives the ticket a new one;
    - changes the primary key of `tickets.trigger_outbox` from
      `(ticket_id)` to `(ticket_id, close_id)`, one time. The table holds
      only the closes whose workflow runs have not started, so the step
      is short. It stops writes to the table while it runs;
    - gives `chain_id` to each child ticket that was made before
      `chain_id` existed, from its origin ticket. A child whose origin
      ticket was deleted becomes the root of its own chain (it is
      closed, because a delete needs every child closed). This changes
      no ticket that a release since ADR 0022 made, and a later start
      finds no such child, so the step runs one time.
3. Deploy the runner image when you like, before or after imbi-api. An
   agent gets the `hand_off` tool from the new runner. Against an older
   imbi-api, the tool tells the agent that the handoff failed, and the
   ticket stays with the agent.
4. Do not reopen tickets until every imbi-api pod runs this release.
   Only a new pod can reopen a ticket. A reopened agent ticket that had
   sessions has the same task timeout risk as a handoff back to an agent
   (see below): the new release counts the timeout from the reopen.

A 2.57.0 pod that restarts during the rollout does not
change the schema back. Its schema file declares the old primary key of
`trigger_outbox`, but the initializer never changes the primary key of a
table that exists, and it does not drop the new columns.

While pods of both releases run:

- A pod of the previous release reads a handed-off ticket as a plain
  agent ticket or person ticket. A withdrawn request is not open for it,
  and its history of a new session shows the request as withdrawn.
- Do not hand a ticket back to an agent until the rollout is done when
  the ticket had agent sessions before. A pod of the previous release
  counts the task timeout from the first session of the ticket, so its
  heartbeat can close the ticket with `exceeded_ceiling`
  (`task_timeout`). The new release counts from the first session after
  the last handoff.
- The new UI shows **Hand off** on a ticket. When a pod of the previous
  release takes the request, it fails with `404`; try again.
- When an agent hands off its ticket, the runner keeps the chain until
  it finishes. The chain then has an open ticket, so it goes to
  `fencing`, as for a paused ticket.
- `GET /tickets/waiting` now counts what waits on the caller, and
  returns the three lists with `?lists=true`. Before, it
  counted every ticket of the organization with an open request. While
  pods of both releases run, the badge can show either count, and the
  new **Waiting on me** page shows empty lists when a pod of the
  previous release answers. The **Waiting on people** tile of the agent
  dashboard keeps the count for the organization.
- A 2.57.0 pod writes tickets and `trigger_outbox` rows
  without `close_id`. They get the nil UUID, which is the value of a
  first close, so the trigger of either release starts the same runs.
- No 2.57.0 pod fails with 500 on a reopened ticket. Each one
  reads it as an open ticket with no outcome. The `ticket_closed` runs
  of the first close of a ticket keep their idempotency key, so a sweep
  of either release that retries them starts no second run.
- A 2.57.0 pod shows only the events after `archived_seq` for
  a ticket that was archived and then reopened. It reads the events of
  a ticket that is not archived from Postgres only. The new pods show
  the whole log. The new-session history of the reopened ticket, when a
  2.57.0 pod serves it, does not have the comments from before
  the archive.
- A 2.57.0 pod that closes a reopened ticket again writes the
  nil `close_id` to `trigger_outbox`, and its trigger uses the key of
  the first close. So no `ticket_closed` run starts for that close. A
  new pod that closes it starts the runs. A new-pod sweep that retries
  such a row uses the `close_id` of the row, so it deletes the row.
- A claim that a 2.57.0 pod serves does not take a reopened child
  ticket: its claim query reads an origin kind, not the chain. A new pod
  claims it.

## 2.57.0

This release adds person tickets and removes the old names of ADR 0028
that 2.56.0 (release B) kept for the pods of 2.55.0. No pod of 2.56.0
uses them.

1. **Before you deploy**, deploy 2.56.0 everywhere and let its
   rollout finish. A pod older than 2.56.0 uses the objects that this
   release drops.
2. **Before you deploy**, make sure that 2.56.0 copied every event of
   `agent_task_events` to `ticket_events`. This release drops the old
   table. The result must be `0`:

    ```sql
    SELECT uniqExact(task_id, seq) FROM imbi.agent_task_events
     WHERE (task_id, seq) NOT IN (SELECT ticket_id, seq FROM imbi.ticket_events)
    ```

   If it is not `0`, run `imbi-api setup-clickhouse` in a 2.56.0 pod,
   then run the query again.
3. **Before you deploy**, change each scheduled task whose `api` target
   path has `/agent-tasks` to use `/tickets`. This release removes the
   `/organizations/{org}/agent-tasks` paths, so a run of such a task
   gets `404` and fails. Find the tasks in PostgreSQL (the schema is
   `IMBI_SCHEDULER_SCHEMA`, default `scheduler`):

    ```sql
    SELECT slug, organization, target ->> 'path' AS path
      FROM scheduler.tasks
     WHERE target ->> 'kind' = 'api'
       AND (target ->> 'path' LIKE '%/agent-tasks%'
            OR target ->> 'path' LIKE '%{{%'
            OR target ->> 'path' LIKE '%{\%%')
    ```

   The path is a Jinja2 template, so the query also returns each path
   that has a template expression (`{{` or `{%`). Such a path can render
   a different path on each run. Read its template: check each branch
   and each value that the task gets when it runs (for example `now`),
   not only one rendered path. If any of them can render an
   `/agent-tasks` path, change the task too. If the query returns no
   rows, no task uses the old path. To change a
   task, send a JSON Patch of `/target/path` to
   [`PATCH /tasks/{slug}`](../scheduler/tasks.md) on imbi-scheduler.
   Also change the scripts that call the old path.
4. Deploy imbi-api first, then imbi-mcp, the harness runners,
   imbi-gateway, imbi-slackbot, and imbi-workflows. At its first start,
   imbi-api:
   - moves the primary keys of `harness.chains` and `harness.claims` to
     `root_ticket_id` and `ticket_id`, and drops the old columns
     (`root_task_id`, `task_id`), the trigger that kept them equal, and
     the function `harness.mirror_ticket_id()`,
   - changes the origin kind `task` to `ticket` in each child ticket that
     a 2.55.0 pod made after the last start of a 2.56.0 pod, and
   - adds `tickets.tickets.assignee_kind` (default `agent`) and
     `tickets.tickets.assignee`, makes `agent_id`, `agent_version`, and
     `service_account_id` nullable, and adds three checks: the assignee
     kind, the columns of each kind, and the statuses of each kind.
     Every existing ticket is an agent ticket.

   You do not run a command for this. The harness change locks
   `harness.chains` and `harness.claims` while it builds the two new
   primary keys. The person ticket step reads the whole tickets table to
   validate the checks, and stops writes to `tickets.tickets` while it
   runs.
5. Run `imbi-api setup-clickhouse` in a new imbi-api pod (pick the pod by
   name, as for 2.54.0). It drops the `agent_task_events` table. There
   is no iggy-connect restart: 2.56.0 removed the old stream.
6. Do not make person tickets until every imbi-api pod runs this
   release. Only a new pod can make one. A 2.56.0 pod reads one, but
   some of its writes fail on one (see below).

While pods of both releases run:

- If you run `setup-clickhouse` in a 2.56.0 pod, it makes an empty
  `agent_task_events` table again. Run it again in a new pod to drop it.

If a person ticket exists while pods of both releases run:

- A 2.56.0 pod reads a person ticket: the ticket list, the ticket,
  and its relations show it with no agent. 2.56.0 makes the agent
  columns optional in its responses for this reason.
- A 2.56.0 pod that closes a ticket with a `done_*` outcome, and the
  ticket gates a held person ticket, tries to move the person ticket to
  `queued`. The check refuses that, so the whole close fails with 500,
  also when the agent of the ticket reports its outcome. The close
  works when a new pod takes the retry.
- A 2.56.0 pod that pauses, resumes, or cancels a person ticket fails
  with 500, and the ticket does not change.
- No runner claims a person ticket: the claim query reads only `queued`
  tickets, and a person ticket is never `queued`.
- The events of a person ticket go to ClickHouse with an empty
  `agent_id` and `agent_version` 0, from pods of both releases.
- The 2.56.0 UI shows a person ticket with no agent name. It cannot
  make one.

## 2.56.0

This release is release B of ADR 0028. It removes the old names that no
pod of 2.55.0 uses, and adds parent tickets and gating dependencies. The
old objects that 2.55.0 still reads stay until the next release removes
them.

1. **Before you deploy**, deploy 2.55.0 everywhere and let its rollout
   finish.
2. **Before you deploy**, make sure that no MCP client calls a tool with
   an old name (`*_agent_task_*`). imbi-mcp gets its tools from the API
   document. This release removes the `/organizations/{org}/agent-tasks`
   paths from that document and removes the `/harness/tasks` paths, so
   the old tools go. Use the `*_ticket_*` tools.
3. Deploy imbi-api first, then imbi-mcp, the harness runners,
   imbi-gateway, imbi-slackbot, and imbi-workflows. At its first start,
   imbi-api:
   - drops the `agent_runtime` schema and its views, which only 2.53.0
     used,
   - makes the child origin kinds `task` and `ticket` one kind in the
     unique index of ticket idempotency keys, and changes `task` to
     `ticket` in every ticket (each start does this again for a child
     ticket that a 2.55.0 pod made during the rollout), and
   - adds a unique index that makes the run origin kinds
     `task_completed` and `ticket_closed` one kind,
   - adds `tickets.tickets.parent_id` and its foreign key. Before it
     adds the key, it sets the parent of each child ticket that an agent
     made from its own ticket. This runs one time. A trigger gives the
     parent to a child that a 2.55.0 pod makes during the rollout, and
   - adds `tickets.ticket_dependencies.gates` (default `false`), so
     existing dependencies stay links only.

   You do not run a command for this. The index changes lock writes to
   `tickets.tickets` and `workflow_runtime.runs` while they run.
4. As soon as the first new imbi-api pod is up, run
   `imbi-api setup-permissions` in that pod (step 5), then
   `imbi-api setup-clickhouse` in the same pod (pick the pod by name, as
   for 2.54.0). `setup-clickhouse` copies the events of
   `agent_task_events` that `ticket_events` does not have. No pod writes
   to the `agent_task_events` stream since 2.54.0, but iggy-connect reads
   it until step 6, so step 6 checks the copy again. This release reads
   only `ticket_events`, so until the copy is done a new pod shows an
   incomplete log for a ticket that was archived before 2.54.0. The old
   table has no TTL, so the copy can be large. Before you deploy, count
   its rows:

    ```sql
    SELECT count() FROM imbi.agent_task_events
    ```

   Then make sure that every event was copied. The result must be `0`:

    ```sql
    SELECT uniqExact(task_id, seq) FROM imbi.agent_task_events
     WHERE (task_id, seq) NOT IN (SELECT ticket_id, seq FROM imbi.ticket_events)
    ```

5. `imbi-api setup-permissions` runs first because the copy can be
   slow, and 2.55.0 pods accept the new names. It gives each role that
   has an `agent_task` permission, custom roles too, the `ticket`
   permission with the same action, then removes the `agent_task` permissions. An API key scope
   that names an `agent_task` permission keeps working. A new pod does
   not accept an `agent_task` permission of a role, so until this
   command runs, a custom role that has only the `agent_task` name of a
   permission (2.54.0 gave the `ticket` names to the default roles only)
   cannot use the tickets in the UI. Before you deploy, find such roles:

    ```cypher
    MATCH (r:Role)-[:GRANTS]->(p:Permission)
    WHERE p.name STARTS WITH 'agent_task:'
      AND NOT EXISTS { MATCH (r)-[:GRANTS]->(q:Permission)
                       WHERE q.name = 'ticket:' + substring(p.name, 11) }
    RETURN r.slug, p.name
    ```

   If the query returns no rows, nobody loses access.
6. When the imbi-api rollout is complete, restart iggy-connect. The
   `agent_task_events` stream is not in its configuration anymore.
   After the restart, run the check of step 4 again. If the result is
   not `0`, an event that was still in the stream arrived after the
   copy: run `imbi-api setup-clickhouse` again in an imbi-api pod. The
   copy adds only the missing events.
7. Change each scheduled job whose `api` target path has `/agent-tasks`
   to use `/tickets`. The old path still works in this release, but the
   next release removes it.

While pods of both releases run:

- A new pod writes `ticket` as the origin kind of a child ticket, and
  `ticket_closed` as the origin kind of a run that a closed ticket
  starts. 2.55.0 reads both. When a 2.55.0 workflow sweep retries a
  closed ticket whose run a new pod started, the unique index stops a
  second run. The 2.55.0 pod then logs that the task did not start the
  workflow, until a new pod takes the retry.
- The harness tables keep `chains.root_task_id` and `claims.task_id`,
  which 2.55.0 reads. This release uses only `root_ticket_id` and
  `ticket_id`; a trigger fills the old columns. The next release moves
  the keys and drops the old columns, the trigger, the
  `agent_task_events` table, and the `/agent-tasks` paths.
- Do not add gating dependencies until every imbi-api pod runs this
  release. A 2.55.0 pod does not release the dependents of a ticket
  that it closes, so they stay `held`. To release such a ticket, remove
  the gating dependency, or add it again as a link only.

## 2.55.0

1. **Before you deploy**, deploy 2.54.0
   everywhere and let its rollout finish. This release writes a value
   that only 2.54.0 and later can read: the event type
   `ticket.created`.
2. Deploy the new image. There is no setup command and no schema
   change.

This release also reads ticket statuses (`held`, `open`,
`in_progress`), the request status `withdrawn`, and event types
(`reopened`, `assignee.changed`, `parent.changed`, `handed_off`,
`request.withdrawn`) that no release writes yet. A later release writes
them, and a pod of this release can then read its rows during that
rollout. Child tickets keep the origin kind `task`, and workflow runs
that a closed ticket starts keep the origin kind `task_completed`, until
release B.

## 2.54.0

1. **Before you deploy**, deploy 2.53.0 everywhere
   and let its rollout finish. That release skips a relational table
   that is a view. Without it, an imbi-api pod of an older release that
   restarts during this rollout cannot start.
2. Deploy imbi-api first, before the harness runners, imbi-gateway,
   imbi-slackbot, imbi-mcp, and imbi-workflows. At its first start,
   imbi-api moves the `agent_runtime` tables to the new `tickets` schema
   with new names, in one transaction, and leaves views under the old
   names for the pods of the previous release. It also adds
   `root_ticket_id` to `harness.chains` and `ticket_id` to
   `harness.claims`, with a trigger that keeps them equal to the old
   columns. You do not run a command for this. The move holds an
   exclusive lock on the task tables while it runs; it moves no rows.
3. As soon as the first new imbi-api pod is up, run
   `imbi-api setup-clickhouse` in that pod to create the
   `ticket_events` table. Pick the pod by name, from the new
   ReplicaSet: `kubectl exec deploy/imbi-api` can select a pod of the
   previous release, which does not know the table. Until the table
   exists, a new pod cannot read the log of an archived ticket.
4. When the imbi-api rollout is complete, restart iggy-connect (see
   [Where to run the commands](#where-to-run-the-commands)): the
   `ticket_events` stream (topic `tickets`) is new, and the sink reads
   the stream list only at startup. Ticket events now go to
   `ticket_events`. Imbi reads `agent_task_events` and `ticket_events`
   together until a later release copies the old table.
5. Run `imbi-api setup-permissions`. It adds the `ticket:read`,
   `ticket:create`, `ticket:manage`, `ticket:resolve`, and
   `ticket:delete` permissions and gives them to each default role that
   has the `agent_task` permission with the same action. Every check
   accepts either name, so a custom role with only `agent_task`
   permissions keeps working.
6. **Until the imbi-api and imbi-workflows rollouts are complete**, do
   not activate a workflow with a **Ticket closed** trigger:
   - A pod of the previous release can take a ticket closure from the
     trigger outbox and start only the **Task completed** workflows.
     The **Ticket closed** run then never starts.
   - An imbi-workflows pod of the previous release does not know the
     **Ticket closed** step. It cannot start such a run, and the run
     stays queued until a new pod claims it.

   Also, while pods of both releases run, a pod of the previous release
   can show an incomplete log for a ticket that a new pod archived,
   because it reads only `agent_task_events`. No events are lost; the
   full log shows once the rollout is complete.
7. The API serves tickets at `/organizations/{org_slug}/tickets` and
   `/harness/tickets`. The `/agent-tasks` and `/harness/tasks` paths
   still work, with the same operation ids, and are marked deprecated. A
   later release removes them.

## 2.53.0

imbi-api creates the `ai_runtime` schema, which records each AI model
call, when it starts.

1. Run `imbi-api setup-permissions`. It adds `prompt:run` and gives it to
   the `admin`, `developer`, and `imbi-workflows` roles. The engine needs
   it to run an LLM Call step, and a person needs it to activate a
   workflow with one. It also adds
   `admin:maintenance:ai-model-calls-prune` and gives it to the
   `imbi-scheduler` role. The new `ai-model-calls-prune` system task runs
   daily at 02:30 UTC, and without the permission each run gets a `403`.
2. In **Admin > Global Admin > AI Models**, set **Structured output** on
   each generative model that supports it. The switch is off for every
   existing model. An LLM Call step with output fields cannot use a
   model with the switch off. See
   [Structured output](../admin/ai-models.md#structured-output).
3. To use Gemini on Google Vertex AI in an LLM Call step, set an API key
   on the Vertex provider. The runtime IAM role does not work for these
   calls.
4. **Before you deploy**, find each agent whose model has no enabled
   catalog entry, or is restricted to teams that do not include the
   agent's owner team. When a runner claims a task of such an agent,
   imbi-api now closes the task with `failed_external` and the reason
   `model_not_allowed`. Enable a catalog model with that model ID, add
   the owner team to the model, or point the agent at a prompt version
   with another model. Decision prompt runs now check the teams of a restricted model
   too. See [Team access](../admin/ai-models.md#team-access).
5. imbi-assistant now checks the model of each new conversation. A user
   who is not an admin gets `403 model_not_allowed` for a model that is
   not an enabled catalog model, or that is restricted to teams the user
   is not in. `IMBI_ASSISTANT_MODEL` still works when it is not in the
   catalog. When the model of the system prompt of the assistant or the
   Slack bot is restricted, they use it only for members of an allowed
   team. Other users get the configured model. An enabled model that is
   not restricted is used for all users.
6. Archiving or deleting a project now deletes its SonarQube project only
   when the linked key is `<owning-team-slug>:<project-slug>`, and only
   when no other Imbi project links the key. Imbi skips any other key.
   Do not delete a skipped key that another Imbi project links: that
   project still uses it. For other skipped keys, make sure that no
   other project uses the SonarQube project, then delete it in
   SonarQube yourself.
   Linking a SonarQube key that another project holds in the same
   integration now gets a `409`,
   and only an admin can change a verified SonarQube key. See
   [SonarQube lifecycle](../plugins/sonarqube.md#lifecycle).
7. When the request of imbi-api to the provider gets no answer (a read
   timeout or a lost connection), imbi-api now returns
   `provider_outcome_unknown`, and the LLM Call step fails and is not
   retried. Before, the engine retried it, and the provider could bill
   a second call. When the engine loses the response of imbi-api, it
   asks again with the same idempotency key and gets the recorded
   result. It does not make a second call. See
   [LLM Call](../admin/workflows.md#llm-call).
8. Renaming an organization now moves its `agents/` and `workflows/`
   prompts to the new slug, and updates the agents and LLM Call steps
   that use them. A prompt that an earlier rename left under an old slug
   is not moved. If you renamed an organization that has agents, check
   that each agent still resolves its prompt. An agent can no longer
   use an org-owned prompt of another organization (`422` on save,
   `409` on restore).
9. AI Models has a new **Forced tool choice** switch. It is on by
   default, so existing models do not change. Turn it off for an
   Anthropic or Bedrock model that refuses a forced tool choice, for
   example a model with extended thinking. See
   [Forced tool choice](../admin/ai-models.md#forced-tool-choice).

## 2.51.0

1. A task whose agent stops without calling `report_outcome` now fails
   with `failed_external` and the reason `no_outcome_reported`. Before,
   it closed as `done_acted` when the agent called a tool that changes
   data, else as `done_nothing_to_act_on` (`no_mutating_tool_call`). A
   workflow `agent` step on such a task now takes `Failed`. Check the
   prompts of agents that do not call `report_outcome`.

## 2.50.0

1. Scheduled tasks now run with only the permissions of the person
   accountable for them (who last changed the task, else who made it),
   and only in organizations where that person is a member. A task whose
   person has left an organization, lost a permission, or been
   deactivated now gets a `403` there. After you deploy, look for failed
   scheduler runs with a `403`. Have a current member of the organization
   take over each task that is still needed. An admin who changes or
   resumes a task becomes accountable for it, and an admin's task is not
   limited, so read its target before you resume it. See
   [Targets](../scheduler/tasks.md#targets).
2. Run `imbi-api setup-permissions`. It adds
   `admin:maintenance:marketplace-sync` and gives it to the
   `imbi-scheduler` role. The new `marketplace-sync` system task starts
   that maintenance operation every 6 hours, and without the permission
   each run gets a `403`. See
   [System tasks](../scheduler/tasks.md#system-tasks).
3. **Before you deploy**, delete every scheduled task whose `api` target
   path is under `/auth`. The scheduler now refuses those paths, and one
   such task stops `GET /tasks` from listing any task. Find them with
   the query below. It uses the default schema `scheduler`. If you set
   `IMBI_SCHEDULER_SCHEMA`, use that schema instead.

    ```sql
    SELECT slug FROM scheduler.tasks
     WHERE target->>'kind' = 'api'
       AND target->>'path' ~ '^/auth([/?#]|$)';
    ```
4. imbi-api now refuses a request body larger than 10 MiB with a `413`
   (`payload_too_large`). File uploads keep their own limit,
   `S3_MAX_FILE_SIZE` plus 1 MiB. If a client sends larger bodies, for
   example a very large SBoM, set `IMBI_API_MAX_REQUEST_BODY_BYTES`.
5. Run `imbi-api setup-clickhouse` to create the `cves` table, and
   `imbi-api setup-permissions` to add `admin:maintenance:cve-sync` and
   give it to the `imbi-scheduler` role. Then restart iggy-connect (see
   [Where to run the commands](#where-to-run-the-commands)): the `cves`
   stream is new, and the sink reads the stream list only at startup.
6. Give the API pods temporary disk for the CVE import. The first
   `cve-sync` imports the full CVE List (about 425 000 records) and needs
   about 1.5 GB of temporary disk in the API pod; later runs need the same
   disk but write only the changed records. In the hosted chart, mount an
   `emptyDir` with a `sizeLimit` of about 3 GiB at the temporary
   directory (`/tmp`, or the directory in `TMPDIR`).
7. imbi-gateway now refuses a request body larger than 25 MiB with a
   `413` (`payload_too_large`). GitHub caps a webhook payload at 25 MB,
   so no GitHub webhook is refused. If a service sends larger webhook
   bodies, set `IMBI_GATEWAY_MAX_REQUEST_BODY_BYTES`. An SBoM that the
   gateway sends on to imbi-api must also fit
   `IMBI_API_MAX_REQUEST_BODY_BYTES` (10 MiB by default).
8. Start the first `cve-sync` from **Admin > Maintenance**. Do not wait
   for the `cve-sync` system task, which runs daily at 01:30 UTC. See
   [CVE catalog](../user-guide/pull-requests-and-dependencies.md#cve-catalog).
9. If the organization's `allowed_tools` lists `Skill` or `Task`, those
   tools no longer go to every agent. Turn on `Skill` or `Agent` in the
   **Built-in** group of the Tools tab of each agent that needs them.

## 2.49.0

1. **Deploy imbi-workflows together with imbi-api.** An older reconciler
   marks the new task-completed trigger bindings `failed`. The trigger
   still works, but it shows as failed.
2. Run `imbi-api setup-permissions`. It adds `workflow:recover` and gives
   it to the `admin` role. The new **Calls with an unknown outcome**
   section on the Workflows page needs it. See
   [Workflows](../admin/workflows.md#calls-with-an-unknown-outcome). It
   also gives the `developer` role `secret_binding:read`.

## 2.47.0

No setup command is required.

1. **Deploy the `imbi-harness` chart together with the runner image.**
   The runner container gets a writable `/tmp` emptyDir (`tmp.sizeLimit`,
   default `1Gi`), and a runner of this release fails at start when
   `/tmp` is not writable. A deployment that does not use the chart and
   has a read-only root filesystem must mount a writable `/tmp` in the
   runner container.
2. **Sentry integrations now create a Sentry release for each new Imbi
   release.** The `release-tracking` capability is on by default. Give
   the Sentry token the **Release: Admin** scope, and set
   `version_format` to the `release` value that the Sentry SDK of the
   application sends. If you do not want Sentry releases, turn the
   capability off on the Integration. See
   [Sentry](../plugins/sentry.md#release-tracking).

## 2.46.0

Run `imbi-api setup-permissions`. It gives the `developer` role
`role:read` and the 13 permissions of production's `default` role that
the seed did not have. imbi-api adds the new `agent_runtime` task columns
and the `task_projects` table when it starts, and moves the project of
each existing task into that table.

1. **Deploy imbi-api before the harness runners.** A runner of this
   release sends the project set of a task, and an older imbi-api refuses
   its secret materializations for project tasks. A resolution made
   before the deploy and materialized after it fails one time.
2. **Deploy the `imbi-harness` chart together with the runner image.**
   The runner pod gets a new `plugins` emptyDir (`plugins.sizeLimit`,
   default `1Gi`), and a runner of this release fails at start when
   `/run/plugins` is missing.

## 2.45.0

No setup command is required. imbi-api adds the `hostnames` column of
`harness.egress_destinations` when it starts.

1. **The `imbi-harness` chart in `deployment` mode needs Kubernetes 1.32
   or later.** Admission policies now let a runner delete and patch only
   its own pod. Check the cluster version before you upgrade the chart.
2. The egress proxy for host name egress destinations is optional and
   off. To turn it on, follow
   [Agent runners](agent-runners.md): put the token key in a Secret, set
   `egressProxy.enabled` and `egressProxy.secret.existingSecret` in every
   harness release, and set `IMBI_HARNESS_EGRESS_PROXY_SECRET` on imbi-api
   to the same key. To roll back, set `egressProxy.enabled: false` in
   every release.
3. The MCP servers in **Admin > Assistant** no longer reach agents, and
   the `mcp_server` secret purpose is retired. The broker refuses each
   request for it. Optionally, delete the grants that still name
   `mcp_server` in **Admin > Secrets**, and switch off agent tools such as
   `zoekt.*` under **Not in the catalog** on the agent **Tools** tab.

## 2.44.0

imbi-api, imbi-assistant, and imbi-slackbot can use the short-lived token
of an AI provider (workload identity) to call Anthropic. All of these steps
are optional. If you do not do them, each service continues to use
`ANTHROPIC_API_KEY`.

1. Run `imbi-api setup-permissions`. It adds the `ai_provider:token`
   permission and the `imbi-assistant` and `imbi-slackbot` roles.
2. `imbi-api setup-service-accounts` creates the `imbi-assistant` and
   `imbi-slackbot` service accounts. It stores the values of
   `IMBI_ASSISTANT_API_TOKEN` and `IMBI_SLACKBOT_API_TOKEN` on imbi-api as
   their API keys. If a value is not set, the command makes a key and
   prints it one time only: copy the key from that output. A later run
   does not change the key and does not print it again. Set the same
   values on imbi-assistant (`IMBI_ASSISTANT_API_TOKEN`) and
   imbi-slackbot (`IMBI_SLACKBOT_API_TOKEN`). If you lose a key, rotate
   it or create a new one on the service account page
   ([API keys](../admin/service-accounts.md#api-keys)).
3. Set `IMBI_AI_PROVIDER_API`, `IMBI_AI_PROVIDER_ASSISTANT`, and
   `IMBI_AI_PROVIDER_SLACKBOT` on imbi-api to the AI provider IDs. See
   [AI Models](../admin/ai-models.md#imbi-services).

By default, agent runners do not send the model key to an `http://` model
upstream.
If the **Base URL** in **Agents > Settings > Platform** of an organization
uses `http://`, its tasks fail with `model_upstream_insecure` after the
upgrade. In each such organization, change the URL to `https://`. For a
protected in-cluster upstream only, turn on **Allow http://** instead. Then
click **Save version**. See
[Agent runners](agent-runners.md#5-configure-the-model).

The **Opened** and **Reviewers** columns of the Open Pull Requests report
need these steps:

1. Run `imbi-api setup-clickhouse`. It adds the
   `pull_request_review_requests` and `pull_request_reviews` tables.
2. Restart iggy-connect, so that the sink reads the two new streams.
3. Subscribe the GitHub webhook or App to **Pull request reviews** events,
   and add a webhook rule that runs `github#sync_pull_request_reviews`. If
   an existing `pull_request` rule filters actions, add
   `review_requested` and `review_request_removed`.
4. Optional: click **Sync Pull Requests** on a project to fill in the
   reviewers of its open pull requests.

Optional: to remove pull request rows that GitHub no longer lists, resync
the pull request history of the affected projects.

## 2.43.0

1. Run `imbi-api setup-permissions`. It gives the `admin` role
   `agent_task:delete`, which the new **Delete** button on a closed agent
   task needs.
2. Optional: to show old drift in red on the projects list, set
   `VITE_DRIFT_STALE_AFTER` (for example `7d`) on the UI service, or the
   Helm value `service.ui.driftStaleAfter`. When it is empty, drift stays
   amber.
3. Remove `IMBI_OAUTH_ALLOW_INSECURE_URLS` from your environment, if it is
   set. Imbi does not have this setting now.

## 2.41.0

Upgrade from 2.40.0 as soon as you can. In 2.40.0, each Imbi service stored
only its first Iggy message after it started. Iggy discarded the others
without an error, so ClickHouse got no new webhook events, pull requests,
tags, commits, SBOM components, or operations log rows.

1. Deploy the 2.41.0 image to every Imbi service.
2. Check that Iggy stores new messages. Compare the gateway's
   `imbi_iggy_published_total{stream="events",topic="gateway"}` with the
   offset from `iggy message poll --last events gateway 0` for two minutes.
   Both must increase by the same number.
3. Run **Sync PRs** and **Sync Commits & Tags** again for each project, to
   restore the rows that 2.40.0 lost. Webhook events and SBOM uploads from
   that period cannot be restored.

Do not install 2.40.0 on a new system.

## 2.40.0

1. Run `imbi-api setup-permissions`. It gives the `developer` role
   `project:deployment:read`, `project:deployment:write`,
   `project:commits:read`, `project:commits:write`,
   `project:pull-requests:read`, `project:pull-requests:write`, and
   `operations_log:read`. It gives the `default` and `readonly` roles
   `project:deployment:read`, `project:commits:read`, and
   `project:pull-requests:read`.
2. Make sure that each platform administrator who manages deployments is a
   member of each organization of those projects. The deployment,
   commit-sync, and pull-request-sync routes now use only the role in the
   organization of the path. A platform administrator who is not a member
   gets `403 organization_forbidden`. See
   [Roles and Permissions](../admin/roles-and-permissions.md#permissions-across-organizations).
3. Examine the `IMBI_AUTH_PASSWORD_*` and `IMBI_AUTH_RATE_LIMIT_*` values
   in your environment. Imbi now reads them. Before, it used the defaults.
   Remove `IMBI_AUTH_RATE_LIMIT_API_KEY`. Imbi does not have this setting
   now. The password rules now also apply when an administrator creates a
   user with a password.
4. Examine the `allowed_domains` option of your login provider. Imbi now
   rejects a sign-in from a domain that is not in a list that is not empty.
   See [Authentication](../admin/authentication.md#sso-login-providers).
5. Check each client credential that has scopes, and each client that
   sends `scope` to `POST /auth/token`. A client-credentials token now
   gets only the permissions in its scopes, as an API key does. Before,
   it got all the permissions of the roles of the service account. The
   seeded `imbi-scheduler` and `imbi-workflows` credentials have no
   scopes, so they do not change.
6. **Helm chart: the chart now runs in production mode.** The new
   `environment` value defaults to `production`, and the chart sets
   `ENVIRONMENT` and `IMBI_API_ENVIRONMENT` to it. In production mode Imbi
   does not generate `IMBI_AUTH_JWT_SECRET`, `IMBI_AUTH_ENCRYPTION_KEY`, or
   `IMBI_CONFIG_ENCRYPTION_KEY` and fails without them, and the auth cookies
   get the `Secure` flag. Before you upgrade:
    - Set `auth.configEncryptionKey` to a new Fernet key, or add a
      `config-encryption-key` key to your `existingSecret`. The chart
      refuses to render without it. Before this release, each process of a
      chart install generated its own key, so Imbi cannot decrypt the
      configuration secrets saved before the upgrade (AI provider keys, MCP
      server credentials). Enter them again after the upgrade.
    - Set `service.publicApiUrl` in `all` and `ui` mode. The chart sets
      `VITE_API_URL` to it and refuses to render without it.
    - `iggyConnect.enabled` now defaults to `true`. Set `iggyConnect.apiKey`,
      `iggyConnect.iggy.address`, and `iggyConnect.iggy.password`, or set
      `iggyConnect.enabled: false` if you run the connectors runtime
      yourself.
    - In `gateway` mode, set `gateway.serviceAccount.token` (or the
      `gateway-sa-token` key of `existingSecret`).
    - In `slackbot` mode, set `slackbot.botToken`, `slackbot.appToken`, and
      `assistant.anthropicApiKey`, or the matching `existingSecret` keys.

    New chart values: `environment`, `auth.configEncryptionKey`,
    `externalValkey.url`, `extraEnv`, `extraEnvFrom`, `slackbot.*`,
    `iggyConnect.extraEnv`, and `iggyConnect.extraEnvFrom`. See
    [Kubernetes Deployment](kubernetes.md).
7. **Container entrypoint.** `gateway` mode now also requires
   `CLICKHOUSE_URL`, `IGGY_URL`, `IMBI_AUTH_ENCRYPTION_KEY`, and
   `IMBI_GATEWAY_API_TOKEN`. `slackbot` mode now also requires
   `IMBI_AUTH_JWT_SECRET`. The image no longer exposes port 2019.
8. **`setup-clickhouse` exits with status 1** when a DDL statement fails. It
   still runs the other statements first. An upgrade script must check
   this status, for example with `set -e`, and stop the upgrade when it
   is not 0.
9. Optional: the **Semantic versioning** format now accepts a leading `v`
   (`v1.2.3`). An organization or a project type that turned it on before
   this release keeps the old pattern. To store the new pattern, click
   **Save changes** on **Default Settings**. For a project type, turn
   **Semantic versioning** off and on again, then save it. See
   [Catalog settings](../admin/catalog-settings.md).
10. If you use a `config.toml` file, examine it against your environment
    variables and `.env` entries. An environment variable or `.env` entry
    now wins over the same key in `config.toml`. Before, a `[server]` or
    `[storage]` key in the file won.
    Before you upgrade, correct or remove each `[server]` and `[storage]`
    value that is not valid for its setting. Before, Imbi ignored the file
    when such a value failed validation. Now the service does not start,
    or storage fails. An environment variable or `.env` entry for the same
    key replaces the file value, so the file value is then not checked.
    Also, every service now reads the `[auth]`, `[clickhouse]`,
    `[embeddings]`, `[plugins]`, `[postgres]`, `[releases]`, `[ssl]`, and
    `[valkey]` sections, and imbi-api reads `[email]`. Before, the services
    ignored them. Remove the keys that you do not want to apply. See
    [`config.toml`](../api/configuration.md#configtoml).
11. AWS is no longer a login provider. An AWS login provider does not show
    on the login page after the upgrade. Before you upgrade, make sure that
    no user signs in only through AWS. Users still connect AWS at
    **Settings > Connections**.
12. Find the webhook rules whose handler is in the old dotted form. The
    gateway skips these rules, and a PATCH of their webhook gets 400 until
    you correct or remove each one:

    ```cypher
    MATCH (r:WebhookRule) WHERE NOT r.handler CONTAINS '#'
    RETURN r.handler, count(*)
    ```

    Change each handler to the `<plugin>#<action>` form, or delete the rule.

## 2.39.1

No manual steps. These changes can affect you:

- Imbi now refuses password logins when local authentication is off on the
  **Auth Providers** page. Before 2.39.1, users with a password could still
  log in. If single sign-on fails while local authentication is off, call
  `PUT /admin/local-auth` with `{"enabled": true}` with an admin API key or
  a service account token. See [Authentication](../admin/authentication.md).
- The Google auth provider now rejects a sign-in when the `hd` claim does
  not match `hosted_domain`. Personal Google accounts have no `hd` claim, so
  Imbi rejects them when `hosted_domain` is set.

Do not install 2.39.0 on a new system. Its image cannot create the Iggy
topics, and imbi-api exits at startup. 2.39.1 corrects this.

## 2.39.0

No setup commands. These changes can affect you:

- A request to an organization route gets the permissions of the role in
  the organization of the path only. Before 2.39.0, it got the union of the
  roles in all the organizations of the user. Examine the roles of users
  that are members of more than one organization. See
  [Roles and Permissions](../admin/roles-and-permissions.md#permissions-across-organizations).
- The GitHub Doctor check `homepage-url-match` needs `IMBI_UI_URL` on
  imbi-api. Without it, the check gives one warning and no repair.
  Repository homepages that the lifecycle sync wrote before 2.39.0 are dead
  links. The check reports them as **fail**, and its **Fix** rewrites them.

## 2.38.1

Set `IMBI_INTERNAL_WORKFLOWS_URL` on imbi-api to the in-cluster URL of
imbi-workflows, for example `http://imbi-workflows:8006`. Without it, the
**System health** card on the admin overview shows Workflows as "not
configured".

## 2.38.0

Before you deploy:

- Change each `IMBI_ASSISTANT_SYSTEM_PROMPT` and
  `IMBI_SLACKBOT_SYSTEM_PROMPT` override to Jinja syntax, for example
  `{{ display_name }}` instead of `{display_name}`. Imbi ignores an override
  that it cannot parse.
- Update the API clients of the AI model catalog. The routes moved from
  `/organizations/{org}/ai-providers` and `/organizations/{org}/ai-models`
  to `/ai-providers` and `/ai-models`.

After you deploy:

1. Run `setup-permissions`, `setup-service-accounts`, `setup-clickhouse`,
   and `setup-prompts`.
    - `setup-permissions` adds the `prompt:*`, `agent:*`, `agent_task:*`,
      `workflow:*`, `secret_*`, `harness_pool:read`, and
      `agent_platform_config:write` permissions. It also changes the grants
      of the `imbi-scheduler` and `imbi-gateway` roles and adds the
      `imbi-workflows` role.
    - `setup-service-accounts` adds the `imbi-workflows` service account. In
      `all` mode the container does this step at startup.
    - `setup-clickhouse` adds the `agent_task_events`, `agent_usage`,
      `workflow_runs`, `workflow_run_events`, and `secret_audit_events`
      tables.
    - `setup-prompts` adds the default prompts of imbi-assistant and
      imbi-slackbot. Until you run it, both use their packaged prompts.
2. Restart iggy-connect. The release adds five streams, with the same names
   as the new tables.
3. Edit and save each webhook one time. A webhook made before 2.38.0 has no
   owner, and its `create_agent_task` rules cannot start a task.
4. If an install has a CMS copy of `imbi-slackbot/system`, publish the new
   "Agent Tasks" section of the packaged prompt in that copy.

The release notes also tell you to run `imbi-api setup` again, to give the
organization that setup made an id. You do not have to do this. imbi-api
gives an id to each organization and user that has none, at startup.

Steps for the new features, when you use them:

- **Workflows.** imbi-workflows runs in `all` mode. To run it as its own
  release, see [Kubernetes: Workflows](kubernetes.md#workflows) and set
  `workflows.schedulerUrl`. For schedule and webhook triggers, add the
  `imbi-scheduler` and `imbi-gateway` service accounts to each organization
  that uses them. The `imbi-workflows` role does not include
  `integration:act-as-service`. Give it to the service account if workflows
  deploy projects. See [Workflows](../admin/workflows.md).
- **Agent runners.** Install the `helm/imbi-harness` chart for each runner
  pool. See [Agent Runners](agent-runners.md).
- **Secrets.** The AWS secrets provider uses the AWS identity of imbi-api.
  The Helm chart does not give imbi-api an AWS identity. Add one, for
  example with IRSA or EKS Pod Identity. See [Secrets](../admin/secrets.md).
- **Metrics.** The Helm chart adds Prometheus scrape annotations. If you do
  not use the chart, add the annotations yourself. See
  [Operations: Metrics](operations.md#metrics).

## 2.36.0

Run `setup-clickhouse`. It adds the `email_audit` table. Before 2.36.0,
Imbi stored no password-reset email audits.

## 2.35.0

Restart iggy-connect. The release moves every ClickHouse write to Iggy and
adds 14 streams. Without the restart, Imbi publishes to the new streams and
nothing writes them to ClickHouse.

## 2.33.0

After you deploy, run these maintenance operations from
**Admin > Global Admin > Maintenance**, in this order:

1. **Report Re-stamped Commit Push Times (dry run)**
   (`commit-pushed-at-check`)
2. **Repair Re-stamped Commit Push Times** (`commit-pushed-at-repair`)

They restore the commit push times that the commit sync overwrote.

## 2.32.3

`IMBI_API_URL` must include the scheme, for example
`https://imbi.example.com/api`. A value without a scheme stops the service
at startup.

## 2.32.2

On Docker and Docker Compose, rename `ACTIONS_IMBI_TOKEN` to
`IMBI_GATEWAY_API_TOKEN`. The Helm chart sets the new name from the
existing `gateway-sa-token` secret key, so Helm installs need no change.

## 2.32.1

imbi-gateway reads the URL of imbi-api from `IMBI_INTERNAL_API_URL`. Set it
when the gateway runs as its own service. 2.32.2 removes the
`ACTIONS_IMBI_URL` fallback.

## 2.32.0

This release adds Apache Iggy. Before you deploy:

1. Deploy an Apache Iggy server. See [Operations: Apache Iggy](operations.md#apache-iggy).
2. Set `IGGY_URL` on every service. The Helm value is `externalIggy.url`.
3. Run the Iggy connectors runtime and set `IMBI_IGGY_CONNECTORS_API_KEYS`
   on imbi-api. On Kubernetes, set `iggyConnect.enabled`. Without the
   runtime, gateway events do not get to ClickHouse. See
   [Kubernetes: The connectors runtime](kubernetes.md#the-connectors-runtime)
   or [Docker: The Iggy connectors runtime](docker.md#the-iggy-connectors-runtime).

After you deploy, run `setup-permissions`. It adds the five `ai_model:*`
permissions.

## 2.31.0

The gateway uses `publish_release` as a service account with no user. From
2.31.0, a service account must have `integration:act-as-service` to use the
credential of an integration. Without it, `publish_release` gets
`403 service_credential_forbidden`.

1. Run `setup-permissions`. It adds `integration:act-as-service`.
2. Give the permission to the `imbi-gateway` service account. You cannot
   change a built-in role, so create a custom role that has the permissions
   of `imbi-gateway` and `integration:act-as-service`. See
   [Roles and Permissions](../admin/roles-and-permissions.md#create-a-custom-role).
3. Give the service account that role in each organization that owns the
   projects it deploys.

A service account API key with an explicit `scopes` list keeps its scopes.
Issue a new key if the scopes do not include the permission. Imbi caches
API key authentication for 60 seconds, so a grant can take one minute to
apply.

To let autonomous deployments into an environment, turn on
`allow_autonomous` on that environment. It is off by default.

## 2.28.0

After you deploy, run **Repair Deployments Mislabelled Rolled Back**
(`deployment-status-repair`) from **Admin > Global Admin > Maintenance**.
It restores the `success` status that an earlier release overwrote on
deployment nodes.

## 2.26.2

Run `setup-clickhouse`. It adds the `commit_drift` table.

## 2.26.0

Run `setup-permissions` and `setup-clickhouse`.

- `setup-permissions` adds `component:read` and `component:write`.
- `setup-clickhouse` adds the `release_component_batches`,
  `release_components`, and `maintenance_log` tables.

## 2.25.0

No setup commands.

- A direct API call that promotes or cuts a release from a commit with a
  `fail` CI status now gets `409`. Send `acknowledge_ci_failure` on the
  request to continue.
- Examine the rule order of each webhook that you edited in the admin UI
  before 2.25.0. `create_release` must come before
  `add_deployment_event`, and `publish_release` must come after both.
- On the `add_deployment_event` rule, set
  `"external_run_url_selector": "/payload/deployment_status/log_url"` and
  `"external_run_id_selector": "/payload/deployment/id"`.
- The `mainline_branches` option of an integration replaces the default
  branches (`main`, `master`). List every mainline branch.

## 2.24.0

No setup commands. If you set the `artifact_workflow` capability option on
a project, connect the `deployment_status` webhook to the
`publish_release` and `block_release` actions. Without them, a promoted tag
does not become a release.

## 2.23.0

- Run `setup-clickhouse`. In 2.22.0, the `scheduler_runs` table failed to
  create on some ClickHouse versions. 2.23.0 corrects the DDL.
- Set `IMBI_INTERNAL_SCHEDULER_URL` on imbi-api to the in-cluster URL of
  imbi-scheduler, for example `http://imbi-scheduler:8005`. Without it, the
  **System health** card shows the scheduler as not configured.

## 2.22.0

This release adds imbi-scheduler.

1. Run `setup-permissions`. It adds the `scheduled_task:*`,
   `scheduler:impersonate`, and document analytics permissions. It also
   writes all the grants of the built-in roles. Before 2.22.0, the built-in
   roles got only one grant.
2. Run `setup-service-accounts`. It adds the `imbi-scheduler` and
   `imbi-gateway` service accounts. In `all` mode the container does this
   step at startup.
3. Run `setup-clickhouse`. It adds the `scheduler_runs`,
   `document_read_events`, and `document_read_sessions` tables.
4. Run **Reindex Search** (`search-reindex`) one time from
   **Admin > Global Admin > Maintenance**.

## 2.20.0

After you deploy, run **Backfill Deployments to Operations Log**
(`opslog-backfill`) one time from **Admin > Global Admin > Maintenance**.
For the best result, run **Sync Deployments** and **Sync Commits & Tags**
first.
