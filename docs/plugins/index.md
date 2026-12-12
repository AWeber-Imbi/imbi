# Plugins

These plugins ship with Imbi. Each page tells you what the plugin does,
how to configure an integration of it, and what its Doctor checks.

| Plugin | Slug | What it does |
|---|---|---|
| [AWS](aws.md) | `aws` | IAM Identity Center sign-in, CloudWatch Logs search, and SSM Parameter Store configuration |
| [GitHub](github.md) | `github` | Identity, deployments, repository lifecycle, commit and pull request sync, and repository Doctor checks |
| [Google](google.md) | `google` | Sign in with a Google or Google Workspace account |
| [Grafana](grafana.md) | `grafana` | Links each project to its labelled alert rules, receives Grafana Alerting webhook deliveries, records them as events, and adds workflow steps that read Prometheus metrics |
| [Logz.io](logzio.md) | `logzio` | Log search on the project **Logs** tab |
| [OIDC](oidc.md) | `oidc` | Sign in with any OpenID Connect provider |
| [PagerDuty](pagerduty.md) | `pagerduty` | One PagerDuty service for each project, incidents, escalation policy, service dependency sync, and a workflow step that finds who is on call |
| [PostHog](posthog.md) | `posthog` | Receives PostHog webhook destination deliveries and records them as events |
| [Sentry](sentry.md) | `sentry` | Sentry projects for new projects, issue-count facts, and Doctor checks |
| [SonarQube](sonarqube.md) | `sonarqube` | Project facts from SonarQube measures, component Doctor checks, and project deletion on archive or delete |

## Organization log search

A person with the `logs:read` permission can search the logs of an
organization with no project, for example to find a request ID when you do
not know which service wrote it. Only a `logs` integration whose plugin
supports it can serve this search: [Logz.io](logzio.md) (option
`adhoc_base_query`) and [AWS](aws.md) (option `adhoc_log_group_names`).

| Route | What it does |
|---|---|
| `GET /organizations/{org_slug}/logs/sources` | Lists the integrations that can serve the search |
| `GET /organizations/{org_slug}/logs/` | Searches the logs |
| `GET /organizations/{org_slug}/logs/histogram` | Returns the event counts in time buckets |
| `GET /organizations/{org_slug}/logs/schema` | Returns the log fields |

The parameters are the same as those of the project log routes. `q` is a
native query of the plugin, which the plugin adds as an AND clause. When
the organization has more than one such integration, give `source` (the
integration slug or ID). A query that the plugin does not accept returns
`400` with the message of the plugin. An AWS integration is not a source
until you set its `adhoc_log_group_names` option.

The search uses the user identity of the integration when its `identity`
capability is on. To use the identity of a different integration of the
organization, select it in the **Identity integration** field under the
`logs` capability of the integration form. The API field is
`capabilities.logs.identity_integration_slug` in the integration create or
update request. It must name an integration of the same organization that
has the `identity` capability on, and the plugin of the `logs` capability
must require an identity (AWS does). Project and project type assignments
have their own **Identity integration** field for calls made for a project.

To enable a plugin and add an integration, see
[Integrations and Plugins](../admin/integrations-and-plugins.md). To write
a plugin, see [Authoring Plugins](../common/plugins/index.md).
