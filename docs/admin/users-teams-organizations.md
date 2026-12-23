# Users, Teams, and Organizations

Imbi has three types of entity for people:

| Entity | What it is | Gives permissions |
|---|---|---|
| Organization | The top-level unit. Projects, teams, agents, workflows, and secrets belong to one organization | Yes. A member has one role in each organization |
| Team | A group of users in one organization. Teams own projects, agents, and workflows | No |
| User | One person. A user is a member of one or more organizations | Only through the role in each organization |

Permissions come only from roles. A user gets a role from a membership in
an organization. A team does not have a role. See
[Roles and Permissions](roles-and-permissions.md).

The **Admin** item in the top bar shows only for platform administrators
(users with `is_admin`). All menu paths on this page start from **Admin**.

## Organizations

An organization holds the data of one unit of your company. Each project,
team, agent, workflow, and secret belongs to one organization.

The top bar has an organization selector. It lists every organization.
The pages for projects, agents, and workflows, and the **&lt;Org&gt; Admin**
menu, show the data of the organization that you select.

### Create an organization

1. Open **Admin > Global Admin > Organizations**.
2. Click **New Organization**.
3. Enter the name and the slug. The slug goes into URLs and agent prompt
   names. Use lowercase letters, digits, and hyphens.
4. Click **Create Organization**.

`imbi-api setup` creates the first organization, with the slug `default`.

### Link a Slack workspace

The [Slack bot](../slackbot/index.md) serves one Slack workspace, and
that workspace belongs to one organization.

1. Find the team ID of the workspace (it starts with `T`, for example
   `T012AB3CD`). In Slack, it is in the URL of the workspace in a
   browser, after `/client/`.
2. Open **Admin > Global Admin > Organizations** and edit the
   organization.
3. Enter the ID in **Slack team ID**, then save.

Only an install admin can set or change the team ID. Two organizations
cannot have the same team ID. When no organization has
the team ID of the bot's workspace, the bot answers no one.

### Membership

A membership connects a user to an organization. Each membership has one
role. A user can be a member of many organizations, with a different role
in each. For example, a user can have `developer` in one organization and
`readonly` in another.

To use the agents, agent tasks, workflows, and secrets of an
organization, a user must be a member of that organization. This is also
true for a platform administrator. For how Imbi combines the roles of a
user who is a member of many organizations, see
[Permissions across organizations](roles-and-permissions.md#permissions-across-organizations).

The `organization:create`, `organization:read`, `organization:update`, and
`organization:delete` permissions control the organization API.

`GET /organizations/` returns only the organizations of the caller.
`GET` and `PATCH /organizations/{slug}` and
`GET /organizations/{slug}/members` require a membership, and use only
the role of the caller in that organization. `GET /users/` returns only
the users who share an organization with the caller. A platform
administrator gets all organizations and all users, and can read and
change every organization without a membership.

Imbi deletes only an empty organization. It refuses the delete with `409`
while the organization has teams, agents, integrations, or other items,
secret providers, an identity source, workflows, or scheduled jobs.
Delete those first.
It also refuses while a secret resolution is active or a provider lease
is not revoked yet: wait for the broker to release or revoke it. The
memberships, the agent tasks, the workflow runs, the AI model calls, the
`workflows/<org>.*` and `agents/<org>.*` prompts, the secret grants, and
the settled secret resolutions of the organization are deleted with it.
The delete finds the prompts by the current slug of the organization. A
rename moves the `workflows/<org>.*` and `agents/<org>.*` prompts to the
new slug. So the delete removes the prompts that a rename moved, and a
later organization with the same slug does not get them. A rename also
moves the scheduled jobs of the organization to the new slug, so that
they call the API of the organization under its new slug.

The analytics data of the organization (its ClickHouse rows, the
operations log and the email and secret audit rows included) stays for
`IMBI_PURGE_GRACE_DAYS` days (default 30) after the
delete. Then the `org-purge` maintenance operation, which the scheduler
runs daily, deletes it. A row with no organization ID stays. When it
is in a project or document table of the `orphan-purge` operation (see
below) and belongs to a deleted project or document, that operation
deletes it. The ticket, agent usage, and secret audit rows are not in
those tables.

The analytics data of a deleted project or document (project events,
pull requests, commits, scores, operations log, release components,
document versions and reads) stays for the same number of days after
the first daily `orphan-purge` run that finds the delete. Then that
operation deletes it. The agent memory of a deleted project, team, or agent
has the same delay. See [Maintenance](maintenance.md).

A rename before Imbi moved the prompts left them under the earlier slug.
The delete does not remove these prompts. An organization that later
gets that earlier slug gets these prompts, and its delete removes them.
Before you give an earlier slug to an organization, look for
`workflows/<slug>.*` and `agents/<slug>.*` prompts that you do not want
it to get:

- Delete an `agents/<slug>.*` prompt with
  `DELETE /prompts/agents/<slug>.<name>`.
- The prompt API cannot delete a `workflows/<slug>.*` prompt. It refuses
  each delete with 409, also for an administrator. An operator must
  remove these prompts and their versions in the graph database.

The archived task events and usage records in ClickHouse stay as the
audit trail.

### Manage the members of an organization

A member with `organization:members:manage` manages the members of the
organization on **Admin > Members**. Only the `admin` role has this
permission. These routes require a membership, also for a platform
administrator:

| Route | Use |
|---|---|
| `POST /organizations/{org_slug}/members/invite` | Add a user (`email`, `display_name`, `role_slug`). For a member, this changes the role. Returns `202` with `email`. |
| `PATCH /organizations/{org_slug}/members/{email}` | Change the role. The body is one JSON Patch `replace` of `/role_slug`. |
| `DELETE /organizations/{org_slug}/members/{email}` | Remove the membership. |

The invite is the only way to add a member. Its response body is the
same for a new email and for an existing account. But an invite adds an
existing account to the organization immediately, so the caller can then
see that account in the member list and read its profile. This
disclosure is an accepted risk. An invite for a new email creates the user
with no password and without platform administrator rights. When
`IMBI_UI_URL` is set, Imbi also sends an email:

- A new user, with local (password) login enabled, gets a link to
  `/reset-password`. The user sets a password there, then signs in. See
  [Set a password from an email link](authentication.md#set-a-password-from-an-email-link).
- A new user, with local login disabled, gets the welcome email with a
  link to the login page. The user signs in with SSO.
- An existing user gets a short notice that they are a member of the
  organization now, with a link to the login page.
- An existing user with no password, with local login enabled, gets the
  link to `/reset-password` again.

If the email fails, the invite still succeeds, and Imbi logs the
failure. To send a new link to set a password, invite the user again.

These routes refuse (`403`) these changes:

- A role with `platform = true`, and the roles of the internal service
  accounts (`imbi-scheduler`, `imbi-gateway`, `imbi-workflows`,
  `imbi-assistant`, `imbi-slackbot`). A platform administrator uses
  `/users/{email}/organizations` to give these roles.
- A role that has a permission which the caller does not have in the
  organization. Inherited permissions count.
- A change to, or the removal of, a member whose current role has a
  permission which the caller does not have. For example, a manager
  with a custom role cannot demote or remove an `admin`.
- A change to, or the removal of, the caller's own membership.

A platform administrator is not limited by the permission rules.

## Users

A user account has these fields:

| Field | What it is |
|---|---|
| Email | The sign-in name. Imbi also sends notifications to it |
| Display name | The name that the UI shows |
| Account type | **Regular user** or **Administrator**. See [Platform administrators](#platform-administrators) |
| Account active | An inactive account cannot sign in or use the API |
| Email notifications | Send notifications by email |
| Memberships | The organizations of the user, and the role in each |

### How Imbi creates users

Imbi creates users in three ways:

1. **Initial setup.** `imbi-api setup` creates the first user. This user
   is a platform administrator, with the `admin` role in the `default`
   organization.
2. **Manual creation.** A platform administrator creates the user from
   **Admin > Global Admin > User Management**.
3. **First sign-in with a login provider.** When a person signs in with a
   login provider for the first time, Imbi creates the user. To stop this,
   set `IMBI_AUTH_OAUTH_AUTO_CREATE_USERS=false`.

When a user without a membership signs in, Imbi adds the user to an
organization with the `default` role. If there is only one organization,
Imbi uses it. If there are more, Imbi uses the organization with the slug
`default`. If there are more organizations and none has the slug
`default`, or if the `default` role does not exist, Imbi does not add a
membership. The user can sign in but has no permissions. Add the
membership manually.

### Create a user

1. Open **Admin > Global Admin > User Management**.
2. Click **New User**.
3. Enter the display name and the email.
4. Select the account type.
5. Under **Membership**, select an organization and a role. A regular
   user without a membership has no permissions. A platform administrator
   passes the permission checks without a membership.
6. If local passwords are enabled, enter a password.
7. Click **Create User**.

Imbi does not send an invitation. Give the password to the user, or tell
the user to sign in with a login provider. A user without a password can
sign in only with a login provider.

### Change a user

1. Open **Admin > Global Admin > User Management**.
2. Click the user.
3. Click **Edit User**.
4. Change the fields. Under **Memberships**, select the organizations of
   the user and select a role for each.
5. Click **Save Changes**.

You can also add a membership from the user page. Under
**Organization Memberships**, click **Add to Organization**.

### Deactivate a user

In the user list, click the **Active** badge of the user. The user becomes
inactive and cannot sign in or use the API. Imbi keeps the data and the
history of the user.

The user list hides inactive users. To see them, turn on
**Show inactive users** above the table. To activate a user again, click
the **Inactive** badge of the user.

### Platform administrators

A platform administrator is a user with **Account type** set to
**Administrator** (`is_admin` in the API). This is not the same as the
`admin` role.

| | Platform administrator (`is_admin`) | `admin` role |
|---|---|---|
| Where you set it | On the user account | On a membership in one organization |
| Scope | The full installation | The routes of its organization. Other routes use the union of all the roles of the user, so the role also applies there. See [Permissions across organizations](roles-and-permissions.md#permissions-across-organizations) |
| Permission checks | Passes every permission check | Has every permission, but not the [platform permissions](roles-and-permissions.md#platform-permissions) |
| **Admin** menu in the UI | Shows | Does not show |
| Membership | Still necessary for the agents, agent tasks, workflows, and secrets of an organization | Is a membership |
| Service accounts | Cannot be one | Can have it |

Only a platform administrator can make a user a platform administrator, or
change a platform administrator. Only a platform administrator can change
runner pools.

## Teams

A team is a group of users in one organization. Teams do not give
permissions. Use teams for ownership:

- Each project has an owner team.
- Each agent has an owner team. See [Agents](agents.md).
- Each workflow has an owner team. A workflow trigger can let only the
  members of the owner team start the workflow. See
  [Workflows](workflows.md).
- An AI model can be limited to some teams. See [AI Models](ai-models.md).

The `team:create`, `team:read`, `team:update`, and `team:delete`
permissions control the team API. `team:update` also lets you add and
remove members.

### Create a team

1. In the top bar, select the organization.
2. Open **Admin > &lt;Org&gt; Admin > Teams**. &lt;Org&gt; is the name of the
   organization that you selected.
3. Click **New Team**.
4. Complete the form. **Slack channel** (a channel ID or name) gets the
   ticket requests that wait past an agent's response SLA. Empty uses the
   team slug. A workflow [Slack message](workflows.md#slack-message) step
   with `team_of` also posts to it. See
   [Slack](../slackbot/index.md#answer-a-ticket-that-needs-input).
5. Click **Create Team**.
6. Optional: open the team and set **Ticket key**, the start of the ids of
   its tickets. See [Ticket ids](tickets.md#ticket-ids).
7. Optional: open the team and set **Review limit**. When this many
   tickets of the team wait for a review (**Needs Review**), new agent
   work of the team waits in the queue. It is not refused: it starts in
   its place when the queue has room again. Work that started goes on.
   Clear the field for no limit.

### Change the members of a team

1. Open **Admin > &lt;Org&gt; Admin > Teams**.
2. Click the team.
3. Under **Team Members**, click **Add Member**.
4. Enter the email of the user.
5. Click **Add**.

To remove a member, click the remove button on the row of the member.

## Service accounts

A service account is a principal for a machine, not for a person. Like a
user, a service account gets permissions from its role in each
organization that it is a member of. A service account is never a platform
administrator.

To manage the service accounts of an organization, their API keys, and
their client credentials, select the organization and open **Admin >
Service Accounts**. The organization owns these accounts. See
[Service Accounts](service-accounts.md). Imbi also creates a
service account for each agent. See [Agents](agents.md).
