# Catalog Settings

The catalog settings describe the projects of one organization. They are
in the **&lt;Org&gt; Admin** group of the Admin menu. &lt;Org&gt; is the
organization that you select in the top bar. Each setting belongs to that
organization.

| Page | Menu path | What it defines |
|---|---|---|
| Environments | **Admin > &lt;Org&gt; Admin > Environments** | Where projects run, and the order of promotion |
| Project Types | **Admin > &lt;Org&gt; Admin > Project Types** | The kinds of project, and whether they deploy or release |
| Link Definitions | **Admin > &lt;Org&gt; Admin > Link Definitions** | The types of link that a project can have |
| Default Settings | **Admin > &lt;Org&gt; Admin > Default Settings** | The version formats of the organization, and the operations log entry types that need a ticket |
| Document Templates | **Admin > &lt;Org&gt; Admin > Document Templates** | Starter content for new documents |
| Tags | **Admin > &lt;Org&gt; Admin > Tags** | Labels for documents and agents, and their colors |

The **Admin** item shows only for platform administrators. A
[blueprint](blueprints.md) can add fields to environments and project
types. The forms show those fields below the standard fields.

## Permissions

<!-- BEGIN GENERATED: scripts/docs_permissions_subset.py environment: project_type: link_definition: document_template: tag: organization:update -->

| Permission | Lets you | Roles that have it |
|---|---|---|
| `organization:update` | Update organizations | `admin`, `developer` |
| `link_definition:create` | Create link definitions | `admin` |
| `link_definition:read` | View link definitions | `admin`, `developer`, `default`, `readonly`, `imbi-scheduler` |
| `link_definition:write` | Update link definitions | `admin`, `developer` |
| `link_definition:delete` | Delete link definitions | `admin` |
| `environment:create` | Create environments | `admin` |
| `environment:read` | View environments | `admin`, `developer`, `default`, `readonly`, `imbi-scheduler` |
| `environment:update` | Update environments | `admin` |
| `environment:delete` | Delete environments | `admin` |
| `project_type:create` | Create project types | `admin` |
| `project_type:read` | View project types | `admin`, `developer`, `default`, `readonly`, `imbi-scheduler` |
| `project_type:update` | Update project types | `admin` |
| `project_type:delete` | Delete project types | `admin` |
| `tag:create` | Create tags | `admin`, `developer` |
| `tag:read` | View tags | `admin`, `developer`, `default`, `readonly`, `imbi-scheduler` |
| `tag:write` | Update tags | `admin`, `developer` |
| `tag:delete` | Delete tags | `admin`, `developer` |
| `document_template:create` | Create document templates | `admin` |
| `document_template:read` | View document templates | `admin`, `developer`, `default`, `readonly`, `imbi-scheduler` |
| `document_template:write` | Update document templates | `admin` |
| `document_template:delete` | Delete document templates | `admin` |

<!-- END GENERATED -->

**Default Settings** saves to the organization, so it needs
`organization:update`. These routes are not organization routes. They use
the union of your roles in all your organizations. See
[Permissions across organizations](roles-and-permissions.md#permissions-across-organizations).

## Environments

An environment is a place where a project runs, for example `testing`,
`staging`, or `production`. Deployments, the release train, and the
promotion pipeline use environments. Each organization has its own
environments. Only the members of an organization can see them.

### Create an environment

1. Select the organization, then open **Admin > &lt;Org&gt; Admin >
   Environments**.
2. Click **New Environment**.
3. Enter the fields in the table below.
4. Click **Create Environment**.

| Field | What to enter |
|---|---|
| Environment Name | Required. Imbi makes the slug from the name |
| Slug | Required. Unique in the organization. You cannot change the slug later |
| Sort Order | The display order. Lower numbers show first. The promotion pipeline also goes from one environment to the next by this order |
| Allow Direct Deploys | On by default. Lets people deploy a commit or an existing release into this environment. Clear it to make promotion the only way in |
| Allow Promotion | Off by default. Lets people promote what the previous environment runs into this environment, which cuts a new release tag |
| Terminal Environment | Ends the promotion pipeline. Imbi makes no promotion step from this environment to the next one. The next environment starts a new pipeline |
| Allow Autonomous Deployments | Lets a service account that acts with the integration's own credential deploy or promote into this environment. Off by default. It does not change what people can do |
| Description | Optional |
| Icon | An icon, or an image that you upload |
| Label color | The color of the environment label, as a hex value |

**Allow Autonomous Deployments** is one of the bounds of
[ADR 0017](../api/adr/0017-autonomous-deployment-principals.md). The
deploy and rollback steps of [workflows](workflows.md) need it.

### Deploy and promote flags

**Allow Direct Deploys** and **Allow Promotion** are the `can_deploy` and
`can_promote` fields of the environment:

| Flag | Default | Effect |
|---|---|---|
| `can_deploy` | `true` | The API accepts a deploy into this environment. When it is off, the **Deployments** tab disables the deploy and roll-back buttons and says why |
| `can_promote` | `false` | The API accepts a promote into this environment. When it is off, the **Deployments** tab disables the promote form and says why |

### Delete an environment

Click the delete action in the environment list. Imbi does not check if
projects use the environment. It removes the environment and every
relationship to it.

## Project types

A project type is a kind of project, for example `REST API` or `Library`.
Each project has a project type. Blueprints, scoring policies, document
templates, and version formats can apply to some project types only.

### Create a project type

1. Open **Admin > &lt;Org&gt; Admin > Project Types**.
2. Click **New Project Type**.
3. Enter the fields in the table below.
4. Click **Create Project Type**.

| Field | What to enter |
|---|---|
| Project Type Name | Required. Imbi makes the slug from the name |
| Slug | Required. You cannot change the slug later |
| Description | Optional |
| Deployable | Projects of this type deploy into environments. They get deployment tracking and the release train |
| Releasable | Projects of this type publish a tag and a GitHub release, with no deploy step. They get the **Releases** tab |
| Icon | An icon, or an image that you upload |
| Version formats | Optional. See [Version formats](#version-formats) |

**Deployable** and **Releasable** are mutually exclusive. A project type
can have one of them, or neither.

### Delete a project type

Click the delete action in the list. Imbi does not check if projects use
the project type. It removes the project type and every relationship to
it, so those projects have no type.

## Link definitions

A link definition is a type of link that a project can have, for example
`GitHub Repository` or `Grafana Dashboard`. The **Links** card of a
project offers each link definition of the organization.

1. Open **Admin > &lt;Org&gt; Admin > Link Definitions**.
2. Click **New Link Definition**.
3. Enter the fields in the table below.
4. Save.

| Field | What to enter |
|---|---|
| Organization | Required |
| Name | Required. Imbi makes the slug from the name |
| Slug | Required. Lowercase letters, digits, hyphens, and underscores. You cannot change it later |
| Description | Optional |
| Icon | The icon that the project page shows next to the link |
| URL Template | Optional. For example `https://github.com/{organization}/{project}` |
| Allow query parameters | On by default. Turn it off to refuse a link with a query string, such as `?var-env=testing` |
| Allow authorization segment | Off by default. Turn it on to accept a link with a `user:password@` segment |
| Require HTTPS | On by default. Refuses a link that does not use `https` |

The project link editor shows the **URL Template** as the placeholder
text of the URL field. Imbi does not replace the placeholders in curly
braces. The user enters the full URL.

Imbi refuses a new or changed project link that breaks the rules of its
link definition. A link definition made before these rules existed
restricts nothing: it allows query parameters and the authorization
segment, and does not require HTTPS.

When you save a link definition that tightens a rule, Imbi rewrites the
stored links of that definition to follow its rules: it removes the
query string and the authorization segment, and changes `http` to
`https`, each only when the rules call for it. Turning the rule back
off does not restore what was removed. The rewrite is best-effort: if
Imbi cannot rewrite a link, the save still succeeds, and the
[Project Doctor](../user-guide/doctor.md#link-rules-built-in) reports the
link with a fix. Turn off **Allow query parameters** on a Grafana
dashboard link definition, for example, so that the dashboard's own
variable defaults apply instead of the variables in each link.
Links that plugins write, such as the Grafana alert rule links, are not
checked.

A [scoring policy](scoring-policies.md) of the type **Link Presence**
checks that a project has a link of one link definition.

Imbi does not check if projects use a link definition before it deletes
it.

## Operations log tickets

An organization can make the ticket of an operations log entry
mandatory for some entry types. For example, a **Deployed** entry must
have a ticket, but a **Restarted** entry does not. By default, no entry
type needs a ticket.

1. Open **Admin > &lt;Org&gt; Admin > Default Settings**.
2. Under **Operations log tickets**, select the entry types that need a
   ticket. Each change saves immediately.

The **New Ops Log Entry** form then marks **Ticket** as required for
those types. The API refuses (HTTP 400) a create without a ticket for
those types, and an update that changes the entry type or the ticket so
that the entry has no ticket. The API applies the rule to all clients:
the UI, MCP tools, and agents. Entries that Imbi writes itself (for
example the **Deployed** entry of a deploy) do not need a ticket.

## Version formats

A version format is a regular expression that a release tag must match.
Imbi checks the tag when a user cuts a release or promotes a release. The
draft of the release notes also uses the formats to suggest the next
version.

The organization has a list of formats on **Admin > &lt;Org&gt; Admin >
Default Settings**. A project type can override the list, and one project
can override it again.

### Organization formats

1. Open **Admin > &lt;Org&gt; Admin > Default Settings**.
2. Under **Supported version formats**, turn on the formats to accept.
3. Optional: click **Add custom format**. Enter a name, and a pattern or
   a calendar scheme (see [Calendar schemes](#calendar-schemes)). Use the
   test field to try a version. Click **Save format**.
4. Click **Save changes**.

The built-in formats are:

| Format | Example | Pattern |
|---|---|---|
| Semantic versioning | `2.11.5` | `MAJOR.MINOR.PATCH` with optional pre-release and build metadata. A leading `v` is optional, so `v2.11.5` is also accepted |
| Calendar versioning | `2026.09.17-0` | Year, month, and day, with an optional suffix |
| Git short SHA | `7d4f2a3b` | 7 to 40 lowercase hexadecimal characters |
| Any format | `nightly-build` | Any text that is not empty |

A format list saved before this release keeps the old semantic
versioning pattern, which rejects a leading `v`. The list shows it as
the built-in row with the new pattern, and **Save changes** is enabled.
Until you save, Imbi uses the old pattern, but the test field uses the
new one. To store the new pattern, click **Save changes**. For a project
type, turn **Semantic versioning** off and on again, then save the
project type.

A format list saved before this release can also keep the old calendar
versioning pattern. The new pattern rejects tags such as `2026.09` that
the old pattern accepts, so Imbi does not change it. The list shows the
old pattern as a custom row, and the built-in **Calendar versioning**
row is off. A save keeps the old pattern. To use the new pattern, turn
on **Calendar versioning**, delete the custom row, and save.

Use **Test a version string** to see which enabled formats accept a
version.

### Calendar schemes

The built-in **Calendar versioning** format accepts year, month, and
day, with an optional suffix. For a different calendar scheme, add a custom format and
enter the scheme in [calver.org](https://calver.org/) notation in
**Calendar scheme**. Imbi then makes the pattern from the scheme and
uses the scheme to suggest the next tag.

| Token | Value | Example |
|---|---|---|
| `YYYY` | Full year | `2026` |
| `YY` | Year minus 2000 | `6`, `26` |
| `0Y` | Year minus 2000, two digits or more | `06`, `26` |
| `M` / `0M` | Month, unpadded or zero-padded | `4` / `04` |
| `W` / `0W` | ISO 8601 week, unpadded or zero-padded | `7` / `07` |
| `D` / `0D` | Day, unpadded or zero-padded | `9` / `09` |
| `MINOR` | A counter | `0`, `3` |
| `MICRO` | A counter | `0`, `12` |
| `MODIFIER` | A text tag, such as `rc1` or `acacia` | `rc.1` |

Separate the tokens with `.`, `-`, or `_`. You can put the last segment
in brackets to make it optional, for example `YYYY.0M.0D[.MICRO]`.

The rules are:

- A scheme has one year token.
- A day needs a month. A week cannot have a month or a day.
- Each token can occur one time only.
- `MODIFIER` must be the optional last segment, for example
  `YYYY-0M-0D[.MODIFIER]`.
- Only `MINOR`, `MICRO`, or `MODIFIER` can be optional.
- `MM`, `WW`, and `DD` are old spellings of `M`, `W`, and `D`.

The next tag that Imbi suggests:

- In a new calendar period (a new year, month, week, or day of the
  scheme), the counters go back to `0`. An optional counter is left out.
- In the same period, a minor or major bump increments `MINOR` when the
  scheme has it. Else the last counter in the scheme increments, and the
  counters after it go back to `0`.
- Imbi does not suggest a `MODIFIER`.
- A scheme with no counter gives the same tag for two releases in one
  period.

Examples, for a release on 17 April 2026:

| Scheme | Used by | Last tag | Next tag |
|---|---|---|---|
| `YY.0M.MICRO` | Ubuntu | `26.03.2` | `26.04.0` |
| `YY.0M[.MICRO]` | | `26.04` | `26.04.1` |
| `YY.MINOR.MICRO` | pip | `26.1.4` | `26.1.5` (patch), `26.2.0` (minor) |
| `YYYY.M.MICRO` | Home Assistant | `2026.4.0` | `2026.4.1` |
| `YYYY.0M.0D[.MICRO]` | yt-dlp | `2026.04.17` | `2026.04.17.1` |
| `YYYY.M.D_MICRO` | fusefs-ntfs | `2026.4.17_1` | `2026.4.17_2` |

### Project type formats

1. Open the project type.
2. Under **Version formats**, turn on the override switch.
3. Turn on the formats to accept, or add custom formats.
4. Save the project type.

When the switch is off, the project type uses the formats of the
organization.

### Project formats

1. Open the project and click the **Settings** tab.
2. Under **Version formats**, turn on the override switch. The list starts
   with the formats that the project inherits.
3. Turn on the formats to accept, or add custom formats. Imbi saves each
   change immediately.

When the switch is off, the project uses the formats of its project types,
or of the organization.

### How Imbi applies the formats

1. If the project has formats, Imbi uses them.
2. If not, and one or more project types of the project have formats, Imbi
   uses the formats of all those project types together.
3. If not, Imbi uses the formats of the organization.
4. If none has formats, Imbi accepts any tag.

Imbi ignores a stored format that is not valid. If all the formats at one
level are not valid, Imbi goes to the next level.

A tag is valid when it matches one of the formats. Imbi matches the whole
tag with [RE2](https://github.com/google/re2/wiki/Syntax), so a pattern
cannot use backreferences (`\1`) or lookaround assertions (`(?=…)`,
`(?<!…)`). The API refuses such a pattern with `400`. A tag longer than
128 characters matches no format. When a user cuts a release with a tag that matches no format, Imbi
refuses it with `400`. A promote accepts a Git commit SHA (7 to 40 lowercase
hexadecimal characters) as well as a matching tag.

## Document templates

A document template is starter content for a new document. When a user
creates a document from a template, Imbi copies the title, the content,
and the tags of the template.

1. Open **Admin > &lt;Org&gt; Admin > Document Templates**.
2. Click **New Document Template**.
3. Enter the fields in the table below.
4. Click **Save**.

| Field | What to enter |
|---|---|
| Name | Required. For example `Architecture Decision Record` |
| Slug | Required. You cannot change it later |
| Description | Optional |
| Icon | Optional |
| Default Document Title | The title of a new document |
| Content | The Markdown body of a new document |
| Default Tags | Tags that Imbi adds to a new document. The tags must exist in the organization |
| Project Types | Offer the template only for projects of these types. Leave empty to offer it for every project type |
| Sort Order | The order in the template menu |

A template also has a `type`. It sets where Imbi offers the template:

| Type | Offered for |
|---|---|
| `project` | Project documents. This is the default |
| `user` | User documents |
| `project_type` | Project type documents |
| `agent` | Agent documents |
| `global` | All documents |

The form does not show the type. A template that you make in the form has
the type `project`. To set another type, send it in
`POST /organizations/{org}/document-templates` or change it with
`PATCH`. The organization documents page offers templates of every type.

## Tags

Tags label documents and agents. Users create them from the tag field of
a document or the label field of an agent. Each slug is unique in the
organization. If two users create the same tag at the same time, the
second user gets the tag that exists.

**Admin > &lt;Org&gt; Admin > Tags** shows each tag with its color, its
slug, and the number of documents and agents that use it.

Documents, agents, and workflows show a tag in its color. A tag with no
color shows as a neutral chip.

- **Edit** changes the name, the description, and the color.
- **Merge** moves all documents and agents of a tag to another tag, then
  deletes the first tag. Use it for two tags with the same meaning, for
  example `experiments` and `experiment`.
- **Delete** removes the tag from all documents and agents.

An agent version that you saved before a merge or a delete still names
the old tag. Imbi cannot restore that version: the restore fails with
`422`, because the tag does not exist.

## Related pages

- [Blueprints](blueprints.md)
- [Scoring Policies](scoring-policies.md)
- [Releases and Deployments](../user-guide/releases-and-deployments.md)
- [Documents and Reports](../user-guide/documents-and-reports.md)
