# PostHog

The `posthog` plugin receives deliveries from a PostHog webhook
destination. imbi-gateway verifies the signature of each delivery, finds
the project that the event is about, and records the delivery as an
event. You can then add webhook rules that act on the events, for example
start a workflow. It also shows the errors of a project from PostHog
error tracking.

## Capabilities

| Capability | Label | Default | Scope |
|---|---|---|---|
| `webhook-actions` | Webhook actions | On | Project-scoped. Has no actions |
| `errors` | Errors | Off | Project-scoped. Reads only |

## Configuration

Webhooks need no configuration. The `errors` capability uses these
settings:

| Setting | Where | Name | Value |
|---|---|---|---|
| Host | Integration option | `host` | PostHog URL. Default `https://us.posthog.com` |
| Personal API key | Integration credential | `api_key` | Needs the `error_tracking:read` scope |
| Environment projects | `errors` option | `environment_projects` | Imbi environment slug to PostHog project ID |
| Search filters | `errors` option | `filters` | Event property to value |

## Errors

A PostHog project is an Imbi **environment**. An Imbi project is a set of
filters on event properties inside it.

`environment_projects`, for example:

```json
{ "production": "1234", "staging": "5678" }
```

`filters` defaults to:

```json
{ "application": "{project_name}" }
```

- All filters must match. There is no OR.
- A key can end in an operator, for example `application:icontains`. The
  default is `exact`.
- A value can use `{project_name}`, `{project_slug}` and `{team_slug}`.
- A project type or a project can override both options.
- Imbi never sends a list or event query without a filter. With empty
  `filters` or empty `environment_projects`, the project is not mapped.
- After you rename an Imbi project, older events no longer match the
  default filter. Set an override.

With no environment selected, Imbi queries each mapped PostHog project
and labels each row with its environment. It does not add rows together.

### Private data

The user ID, the URLs, frame variables and session replay links are
private. The path and URL breakdowns are also private. Imbi removes
private data without the `error:sensitive:read` permission.
Exception messages stay visible.

### Limits

- PostHog cannot filter the counts of one error. The counts and breakdowns
  of an error include each application that shares it. An error with no
  event that matches the filters is "not found".
- The list reads up to 100 errors for each environment.
- "Recommended" event means the latest event.
- Breakdowns cover 30 days at most.
- PostHog does not always send source lines or variables.

## The delivery

In PostHog, make a webhook destination (**Data pipelines > Destinations >
Webhook**). Set the JSON body to:

```json
{
  "event": "{event}",
  "person": "{person}"
}
```

PostHog expands `{event}` and `{person}` to objects. A delivery looks like
this:

```json
{
  "event": {
    "uuid": "...",
    "event": "$pageview",
    "distinct_id": "...",
    "properties": {},
    "timestamp": "...",
    "url": "https://us.posthog.com/project/1/events/..."
  },
  "person": {
    "id": "...",
    "name": "...",
    "url": "https://us.posthog.com/project/1/person/...",
    "properties": {}
  }
}
```

## Signature

PostHog signs each request per the
[Standard Webhooks](https://www.standardwebhooks.com/) specification. The
destination sends three headers:

| Header | Value |
|---|---|
| `Webhook-Id` | The unique id of the message |
| `Webhook-Timestamp` | The send time, as integer seconds since the epoch |
| `Webhook-Signature` | Space-separated `v1,<base64>` tokens |

Each token is the base64 HMAC-SHA256 of
`<webhook-id>.<webhook-timestamp>.<body>`, keyed by the signing secret.
PostHog signs only when the destination's **Signing secret** is set, so
generate a Standard Webhooks key (a base64 string, optionally prefixed
with `whsec_`), enter it as the **Signing secret** of the PostHog
destination with **Signature format** set to **Standard Webhooks**, and
put the same key in the **Secret** field of the Imbi webhook. The
gateway drops a delivery whose signature is missing or does not match,
and a delivery whose timestamp is more than five minutes from the
gateway clock.

## Webhook

To set up the webhook:

1. In Imbi, enable the `posthog` plugin and make an integration of it. See
   [Integrations and Plugins](../admin/integrations-and-plugins.md).
2. Make a webhook for the integration (see
   [Webhooks](../admin/webhooks.md)). Set these values:

    | Field | Value |
    |---|---|
    | Secret | The key you entered as the PostHog destination's Signing secret |
    | Identifier Selector | The JSON Pointer to the event property that names the project, for example `/event/properties/service` |
    | User Subject Selector | Optional. For example `/person/properties/email` |
    | Event Type Selector | `/event/event` |

3. Link each project to the identifier in **Project settings > Services**,
   or let the identifier selector point at a value that already matches
   the project identifier in this integration.
4. In PostHog, set the destination URL to the webhook URL from Imbi, and
   add the filters for the events that you want to send.

The event type of a recorded delivery is the PostHog event name, for
example `$pageview`. A webhook rule filter can read the body under
`payload`, for example `payload.event.event == "signup"`.

## Webhook actions

None. The capability has no actions. imbi-gateway records PostHog
deliveries as events.

## Known limits

- The signature header, prefix, and scheme are fixed in the plugin. A
  destination that does not sign per Standard Webhooks is not verified,
  and its deliveries are dropped when the webhook has a secret.
- The gateway does not use `Webhook-Id` as an idempotency key. A
  redelivery is recorded as a second event.
