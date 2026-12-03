# Webhook Actions Capability

`WebhookActionsCapability` is the contract base for a capability that
reacts to inbound webhook payloads. Bind it with a
`Capability(kind='webhook-actions', handler=...)` in the plugin's
manifest. The host (typically `imbi-gateway`) receives the webhook,
resolves the matching project(s) from the payload, and routes each match
to a named **action**.

Surfaces: **webhook**.

See [Authoring Plugins](index.md) for the manifest, capabilities,
context, credential decryption, and error conventions shared by every
plugin.

## The action-catalog contract

A webhook-actions capability does not implement a dispatch method.
Instead it advertises a static catalog of actions via the `actions()`
classmethod, returning one `ActionDescriptor` per action. Each descriptor
names the action and points (via `pydantic.ImportString`) at:

- a **callable** — a module-level `async` function with the uniform
  signature described below, and
- a **config model** — a `pydantic.BaseModel` subclass the host uses to
  validate the rule's `handler_config` *before* dispatch and to render
  the rule editor from its JSON Schema.

The host parses `WebhookRule.handler` as `"<plugin_slug>#<action_name>"`,
looks the plugin up in the registry, selects the matching descriptor,
validates `handler_config` against `config_model`, and invokes
`callable`. The capability class itself carries no runtime dispatch
logic.

```python
# imbi/plugins/sonarqube/plugin.py (abridged)
from imbi.common.plugins import (
    ActionDescriptor,
    WebhookActionsCapability,
)


class SonarQubeWebhookActions(WebhookActionsCapability):
    @classmethod
    def actions(cls) -> list[ActionDescriptor]:
        return [
            ActionDescriptor(
                name='update_project_from_webhook',
                label='Update project from webhook',
                description='Pull the latest analysis onto the project.',
                callable='imbi.plugins.sonarqube.actions'
                ':update_project_from_webhook',
                config_model='imbi.plugins.sonarqube.actions:UpdateConfig',
            ),
        ]
```

```python
# imbi.plugins.sonarqube/actions.py
import pydantic

from imbi.common.plugins import PluginContext


class UpdateConfig(pydantic.BaseModel):
    metric_keys: list[str] = ['coverage', 'bugs']


async def update_project_from_webhook(
    *,
    ctx: PluginContext,
    credentials: dict[str, str],
    external_identifier: str,
    action_config: UpdateConfig,
    event: object,
) -> None:
    ...
```

## The callable signature

The host invokes the action callable with keyword-only arguments:

- **`ctx`** — a `PluginContext` carrying the resolved project's identity
  plus resolved options.
- **`credentials`** — the Integration's decrypted credential blob keyed
  by the manifest's `CredentialField.name`. Plugins that declare no
  credentials always receive `{}`.
- **`external_identifier`** — the value the gateway resolved from
  `IMPLEMENTED_BY.identifier_selector` (e.g. a SonarQube `/project/key`
  JSON pointer); an empty string when not in play.
- **`action_config`** — a **pre-validated instance** of the action's
  `config_model`, never a raw JSON string. Operators set the underlying
  `handler_config` on the rule; the host validates and constructs the
  model before dispatching.
- **`event`** — the event context for the delivery, mirroring the
  project-independent fields of the `Event` row the host records:
  `type` (resolved event type, e.g. a GitHub `X-GitHub-Event`),
  `integration` (Integration slug), `attributed_to` (resolved Imbi user,
  `''` when unattributed), `metadata.headers` (request headers, keys
  lower-cased and sensitive values redacted), and `payload` (the raw
  webhook body). `config_model` JSON-Pointer selectors resolve against
  this object, so the body lives under `/payload`; CEL expressions read
  `payload.<field>` (plus `type`, `metadata`, …). Most actions rely on
  `ctx` and `external_identifier` instead.

An `ActionDescriptor` with `project_scoped=False` can run with no project
(`ctx.project_id == ''`), for a webhook with no integration. The default
`True` makes the gateway skip the action for such a webhook.

## Delivery signatures

A remote that signs its deliveries declares how with the `signature()`
class method. It returns a `WebhookSignature`:

- `header` — the request header, lower case (`x-hub-signature-256`)
- `prefix` — the prefix of each token (`sha256=`)
- `secret` — `webhook` for the `Webhook.secret`, or `edge` for the
  `webhook_secret_enc` that the plugin writes to each project's
  `EXISTS_IN` edge
- `scheme` — `hmac-hex` (the default): each token is the HMAC of the raw
  body, with the hash `algorithm` (`sha1`, `sha256` (the default), or
  `sha512`) and the token `encoding` (`hex` (the default) or `base64`).
  `standard-webhooks`: the remote follows the
  [Standard Webhooks](https://www.standardwebhooks.com/) specification
  (`webhook-signature` header, `v1,` prefix, base64 tokens over the
  `webhook-id`, `webhook-timestamp`, and body)

The gateway verifies the signature before it dispatches an action. The default `None` means that the remote does not sign. See
[Signature verification](../../gateway/index.md#signature-verification).

```python
@classmethod
def signature(cls) -> WebhookSignature:
    return WebhookSignature(
        header='x-hub-signature-256', prefix='sha256=', secret='webhook'
    )
```

## Delivery ids

The `delivery_id()` class method returns the id of a delivery from its
request headers (look a header up by its lower-case name) and its raw
body. A retry of a delivery must give the same id, and a new delivery a
new id. The id must match `[A-Za-z0-9._:-]{1,128}`. The gateway puts it
at `metadata.delivery_id`, and the actions that must not run two times
for one delivery read it there. The default `None` means that the remote
sends no id. See [Delivery ids](../../gateway/index.md#delivery-ids).

```python
@classmethod
def delivery_id(
    cls, headers: abc.Mapping[str, str], body: bytes
) -> str | None:
    return headers.get('x-github-delivery')
```

## Rules of thumb

- Keep one action per public verb (`update_project_from_webhook`,
  `notify_release`, …) rather than overloading a single action with
  branching config. Action names become part of the operator-facing rule
  string (`sonarqube#update_project_from_webhook`). Action `name` must
  match `^[a-z][a-z0-9_]*$` and be unique within the plugin; the registry
  rejects duplicates.
- Treat the host's "best effort" guarantee seriously: a call may run
  after a related `events`-table insert has failed, and the host will
  not retry on its own. Make actions idempotent so manual rerun is safe.
- Return a fresh list from `actions()` each call so callers can mutate
  the result safely. The host validates each descriptor's `callable` and
  `config_model` import strings at registry-load time, so misconfigured
  paths fail loud during load rather than at request time.

## Hints

- **`cacheable`** — the host may cache reads from this capability.

## API reference

::: imbi.common.plugins.WebhookActionsCapability

::: imbi.common.plugins.ActionDescriptor

::: imbi.common.plugins.WebhookSignature

::: imbi.common.plugins.WebhookActionCallable
