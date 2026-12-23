# Sentry

The `sentry` plugin connects Imbi to a Sentry organization. It does these
things:

- When you create an Imbi project, it creates a Sentry project with the
  same slug, or links the Sentry project that exists.
- When Sentry sends an issue webhook, it counts the issues of the project
  in Sentry and writes the counts to project facts, for example
  `sentry_open_issues`.
- In the project **Doctor**, it checks the link to the Sentry project and
  the issue-count facts, and offers fixes.
- When Imbi records a release, it creates the release in Sentry.
- On the project **Errors** tab, it shows the Sentry issues and events of
  the project. It does not change anything in Sentry.

## Capabilities

| Capability | Label | Default | Scope |
|---|---|---|---|
| `lifecycle` | Project lifecycle | On | Project-scoped |
| `webhook-actions` | Webhook actions | On | Project-scoped |
| `analysis` | Project doctor | On | Project-scoped |
| `release-tracking` | Release tracking | On | Project-scoped |
| `errors` | Errors | On | Project-scoped |

## Configuration

### Options

| Option | Label | Required | Meaning |
|---|---|---|---|
| `service_url` | Sentry URL | No | The base URL of Sentry. Blank means `https://sentry.io` |
| `organization` | Sentry organization slug | Yes | The Sentry organization of the projects |
| `team_mapping` | Team to Sentry team | No | Maps an Imbi team slug to the Sentry team that owns new Sentry projects. A team that is not in the map uses its own slug |
| `issue_count_facts` | Issue-count facts | No | Maps a project fact name to a Sentry issue search. Default: `sentry_open_issues` = `is:unresolved` |
| `issue_period` | Issue search period | No | The Sentry `statsPeriod` of the counts, for example `14d` or `90d`. Default: `14d` |

Each fact in `issue_count_facts` must be an integer property in a project
blueprint. Add one row for each count that you want. Example:

| Fact | Sentry search |
|---|---|
| `sentry_open_issues` | `is:unresolved` |
| `sentry_unhandled_issues` | `is:unresolved error.unhandled:true` |

### Credentials

| Credential | Required | Secret | Meaning |
|---|---|---|---|
| `auth_token` | Yes | Yes | The token of a Sentry internal integration |

Make an internal integration at **Settings > Custom Integrations** in
Sentry. Give it these permissions:

| Permission | Needed for |
|---|---|
| Project: Admin | The lifecycle and the Doctor fix that create Sentry projects |
| Release: Admin | Release tracking |
| Issue & Event: Read | The issue counts and the Errors tab |
| Project: Read | The Sentry project list of the Errors tab (Project: Admin includes it) |

## Project link

Each Imbi project links to one Sentry project. The link is the
`EXISTS_IN` edge, and its identifier is the Sentry project slug. If the
project has no edge, the plugin uses the Imbi project slug. An identifier
on an existing edge always wins.

Two projects in an organization cannot link to the same Sentry project.
When another project already holds the slug, Imbi refuses the link and
the lifecycle result, Doctor fix, or project services edit (HTTP 409)
shows the name of that project.

The plugin also writes the `sentry` project link. It opens the issues of
the project in Sentry, for the `issue_period`.

## Webhook actions

| Handler | Label | What it does |
|---|---|---|
| `sentry#sync_issue_counts` | Sync Sentry issue counts | Counts the issues for each search in `issue_count_facts` and writes the counts to the project |

The handler has no configuration (`{}`).

To set up the webhook:

1. In Imbi, make a webhook for the Sentry integration (see
   [Webhooks](../admin/webhooks.md)). Set these values:

    | Field | Value |
    |---|---|
    | Identifier Selector | `/data/issue/project/slug` |
    | Event Type Selector | `sentry-hook-resource` |
    | Secret | The **Client Secret** of the internal integration |

2. Add a rule with the handler `sentry#sync_issue_counts`.
3. In the Sentry internal integration, set the **Webhook URL** to the
   webhook URL from Imbi, and select the **issue** webhook.

The gateway verifies the `Sentry-Hook-Signature` header with the secret.
It drops a delivery that has no valid signature.

The action counts the issues in Sentry. It does not count the webhook
events, so a lost delivery does not make a count incorrect. If Sentry
fails, the action logs the error and changes nothing.

## Doctor checks

| Finding | Result | Fix |
|---|---|---|
| `exists-in` | Pass: the edge and the `sentry` link match the Sentry project. Fail: the Sentry project does not exist. Fail or warn: the edge or the link does not match. Warn: the configuration is incomplete or Sentry cannot be reached | **Create / link the Sentry project**, or **Repair the Sentry link** |
| `sentry-team` | Pass: only the expected team owns the Sentry project. Fail: another team, or no team, owns it. Warn: the project has no owning team | **Set the Sentry team** |
| `issue-count:<fact>` | Pass: the fact is equal to the count in Sentry. Warn: the fact is different | **Sync issue counts from Sentry** |
| `issue-counts` | Warn: Sentry cannot count the issues | None |

The fixes:

- **Create / link the Sentry project** creates the Sentry project if it
  does not exist, then writes the edge and the link. You must confirm it.
- **Repair the Sentry link** writes the edge and the link for a Sentry
  project that exists. It never creates a project. When the project has
  no edge, it does not link a Sentry project that only other teams own.
- **Set the Sentry team** makes the expected team (from `team_mapping`,
  or the Imbi team slug) the only owner of the Sentry project. When the
  expected team already owns the project, it removes all other teams, so
  those teams lose access. When no team owns the project, it adds the
  expected team. When only other teams own it, it does nothing: add the
  expected team in Sentry first. You must confirm it, and it is not
  sweepable. It is offered only for the Sentry project with the Imbi
  project slug, linked by the plugin itself or not linked yet. If the
  project has no edge and the expected team shares the Sentry project
  with another team, the fix removes that other team. For an identifier
  that someone set by hand, change the teams in Sentry.
- **Sync issue counts from Sentry** writes each count to its fact. It is
  sweepable, so **Apply Sync Fixes** keeps the facts current.

## Lifecycle

| Event | What it does |
|---|---|
| Created | Creates the Sentry project in the team from `team_mapping`, or links the project that exists. It does not link a Sentry project that only other teams own |
| Deleted | Nothing in Sentry. Imbi removes the edge and the link with the project, and Sentry keeps the issue history |

## Release tracking

When Imbi creates a release for a project, the plugin creates a release
in Sentry for the linked Sentry project. If the Sentry release exists,
Sentry adds the project to it. The plugin uses only a project link that
it wrote itself (verified); it skips the release when the link was set by
hand or no link exists.

| Capability option | Default | Meaning |
|---|---|---|
| `version_format` | `${project_slug}@${tag}` | The Sentry release version. Placeholders: `${project_slug}`, `${tag}`, `${committish}` (short SHA). An unknown placeholder makes the call fail |

The version must be the same as the `release` value that the Sentry SDK
of the application sends. If it is not, Sentry does not connect events to
the release. If the format has `${tag}` and the release has no tag, the
plugin skips the release.

The plugin does not send commits or deploys to Sentry.

## Errors

The plugin reads the issues of the linked Sentry project each time. It
needs the project link: without an `EXISTS_IN` edge, the project is "not
mapped". The plugin does not use the Imbi project slug as a fallback.

| Capability option | Default | Meaning |
|---|---|---|
| `environment_names` | Imbi slug | Maps an Imbi environment slug to the Sentry environment name |

Private data is in the user, request, extra and custom context blocks,
the breadcrumbs and the frame variables. Imbi removes it for a user who
does not have permission. The `user` and `url` tags and breakdowns are
also private. Exception messages and the other tags stay visible.

Limits:

- Sentry counts the affected users of one error over all time.
- Sentry has error trends for 24 hours and 30 days only. The 7 and 14 day
  trends of one error are a part of the 30 day trend.
- A list holds at most 100 errors for a project. The organization page
  reads at most 500 errors for each group of 50 projects, so a project
  with few errors can be incomplete when other projects have many.
- The Errors tab does not show session replays.
- Sentry sorts high to low only. An ascending sort of a list that is cut
  short covers only the errors that were read.

## Known limits

- Sentry gives an approximate count (the `X-Hits` header), with a maximum
  of 1000.
- A change of the project slug does not change the Sentry project. After
  a change of the owning team, the Doctor shows `sentry-team` as failed.
  If the new team already owns the Sentry project, apply **Set the
  Sentry team**. If only the old team owns it, the Doctor does not offer
  the fix: add the new team in Sentry first, then run the Doctor again.
- The lifecycle does not change the teams of a Sentry project that
  exists. It only links the project, and the Doctor reports the team.
