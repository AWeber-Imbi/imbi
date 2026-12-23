# Errors Capability

`ErrorsCapability` is the contract base for error tracking integrations
(Sentry, PostHog). Bind it with a
`Capability(kind='errors', handler=...)` in the plugin's manifest. The
provider stays the source of truth: the host reads errors on demand and
stores only the link from an error to its ticket.

Surfaces: **ui, api**.

See [Authoring Plugins](index.md) for the manifest, capabilities,
context, credential decryption, and error conventions shared by every
plugin.

## Method contracts

- **`list_errors`** — the grouped errors of the project that
  `ErrorQuery` asks for. When `query.environment` is `None`, read every
  environment. Apply `query.direction` when the provider can sort
  ascending.
- **`list_errors_bulk`** — the lists of many projects, keyed by project
  id, with the exception as the value of a project that failed. Override
  it when the provider can answer for many projects in one call. Limit
  each call to `call_timeout` seconds, and give each result to
  `on_result` as it arrives.
- **`get_error`** — one error with its trend and breakdowns.
  `ctx.environment` is the environment of the row, or `None`.
- **`get_event`** — one occurrence. `selector` is `recommended`,
  `latest`, `oldest`, or an event id.
- **`list_provider_projects`** — the provider projects that an Imbi
  project can be linked to.

## Private data

A caller without `error:sensitive:read` does not get: sections with
`private=True`, event tags and breakdowns with `private=True`,
breadcrumbs, replays, and frame variables. A plugin must set `private`
on each section, tag, and breakdown that can hold personal data or
secrets, for example a URL or a user.

## Exceptions

The API gives each failure a `detail.error` code.

| Exception | Status | Code |
|---|---|---|
| no integration for the project | 404 | `not_connected` |
| `PluginProjectNotMapped` | 409 | `not_mapped` |
| `PluginResourceNotFound` | 404 | `not_found` |
| `PluginAuthenticationFailed`, `PluginCredentialsMissing`, `PluginPermissionMissing` | 502 | `credentials` |
| `PluginTimeoutError`, or no answer in 10 seconds | 504 | `timeout` |
| `PluginRateLimited` | 503 | `rate_limited` (with `retry_after`) |
| `PluginUnavailableError` | 502 | `unavailable` |
| `PluginQueryInvalid` | 400 | `query_invalid` |
| any other exception | 502 | `provider_error` |

## API reference

::: imbi.common.plugins.ErrorsCapability

::: imbi.common.plugins.ErrorQuery

::: imbi.common.plugins.ErrorList

::: imbi.common.plugins.ErrorDetail

::: imbi.common.plugins.ErrorEvent
