# MCP Server

`imbi-mcp` is a [Model Context Protocol](https://modelcontextprotocol.io/)
server. It gives an AI client, for example Claude Code, the Imbi API as a set
of tools. The client acts as you: each tool call uses your credential, and
imbi-api applies your permissions.

The server runs on port 8001 and uses the streamable HTTP transport. The
all-in-one image serves it at `https://<imbi host>/mcp`.

## Tools

At startup, imbi-mcp reads the OpenAPI spec of imbi-api and makes one tool
for each operation. That is more than 500 tools, and their definitions are
about 1.7 MB, too large for the context of an agent. So by default imbi-mcp
serves them in code mode.

### Code mode

In code mode, `tools/list` has five tools, about 5.5 KB:

| Tool | What it does |
|---|---|
| `tags` | Lists the tool groups (the API tags) and the number of tools in each, or each tool with the first paragraph of its description |
| `search` | Finds tools by a query, for example `archive a project`. A word in a tool's name counts most, a plural also finds the singular, and a verb finds its synonyms, so `add a team` finds `create_team`. Shows 8 tools, each with the first paragraph of its description, unless the agent asks for more |
| `get_schema` | Shows the full description and the parameters of the named tools, with each parameter's description |
| `exec_read` | Runs Python that calls read-only tools. Read only, so a client can allow it without asking |
| `exec_write` | Runs Python that calls any tool, including tools that create, change, or delete data. Destructive |

The agent finds a tool with `search`, reads its parameters with
`get_schema`, and then sends code like this to `exec_read`:

```python
projects, teams = await asyncio.gather(
    call_tool('list_projects_api_organizations', {'org_slug': 'acme'}),
    call_tool('list_teams_api_organizations', {'org_slug': 'acme'}),
)
return {'projects': len(projects), 'teams': len(teams)}
```

- `call_tool` is a normal tool call: it uses your credential and your
  permissions, and imbi-api checks them.
- The code runs in [Monty](https://github.com/pydantic/monty), a Python
  sandbox with no file, network, or environment access. It has a subset of
  Python and of its standard library.
- A run can make 50 tool calls. The sandbox stops after 30 seconds of
  Python time or 100 MB of memory, and the whole run stops after 120
  seconds.
- `exec_read` refuses a tool that is not read only and names
  `exec_write` instead. `search` lists such a tool as `name (changes data, exec_write only)`, and `get_schema` ends its entry with **Changes data**: call it from `exec_write`; `exec_read` refuses it. The agent picks the right tool before it calls.
- `asyncio` is already imported. Monty's `asyncio.gather` takes no keyword arguments, so there is no `return_exceptions`. The descriptions tell the agent to catch errors in an `async def` around each call instead.
- The fields of a request body are top-level parameters of the tool, not a `body` key.
- A tool that returns a list gives the list itself, so `projects[0]` is the first project.
- A parameter the tool does not define fails the call and lists the valid parameters, so a misspelled filter is not silently dropped.
- A tool name that does not exist fails the call and names the closest tool names. `search`, `get_schema`, and `tags` are tools of the server, not tools for `call_tool`, and the error says so.
- A result over 50 KB, measured as JSON, is refused with its size: the agent filters or counts in the code instead. Changes an `exec_write` run made before the end stand.
- A run that returns nothing says so, and a syntax error names its line and column.
- imbi-mcp logs each `search` query, each `call_tool` with its time and outcome, and how each run ended, under `imbi.mcp.code_mode`.
- A run that fails because of its code (a syntax error, an exception, an unknown tool or parameter, a result over the limit) is the agent's mistake: the agent gets the error, and imbi-mcp logs it under `imbi.mcp.code_mode` at INFO, with no traceback.

### Tools mode

A client that needs one tool for each operation asks for the tools mode:

- add `?mode=tools` to the URL, for example
  `https://imbi.example.com/mcp?mode=tools`, or
- send the header `X-Imbi-MCP-Mode: tools`.

Over the `sse` transport only the header works: the client posts each message to a session URL that does not carry the `?mode=` of the connect URL.

The agent runner relay sends the header, so agents in the harness still
get each Imbi tool by name. `IMBI_MCP_MODE=tools` makes the tools mode the
default for all clients.

In the tools mode too, a parameter the tool does not define refuses the call before it reaches imbi-api, and the error lists the valid parameters. Body fields are top-level parameters, so a call that wraps them in a `body` parameter is refused rather than sent with an empty body.

In both modes, a tool call that imbi-api answers with a 4xx other than 429, such as a ticket that does not exist, is logged at INFO: the agent gets the API's answer as the tool result. A 429, a 5xx, or a dropped connection is still logged at ERROR.

imbi-mcp inlines the `$ref` references of each tool's schemas once, at startup. FastMCP would otherwise inline them for every tool on every `tools/list`, which blocked imbi-mcp's event loop for most of a second on each listing.

### Which operations are tools

These operations are not tools, in either mode:

- the auth, MFA, and status routes, and the thumbnail routes
- each operation that imbi-api marks as not for AI, for example project
  configuration values

Each tool has MCP annotations. A `GET` tool is read only. A `DELETE` tool is
destructive.

imbi-mcp reads the spec one time. When imbi-api adds or changes an
operation, restart imbi-mcp. When imbi-api is not reachable at startup,
imbi-mcp does not start.

### Making a new endpoint easy to find

An agent in code mode finds a tool with `search`, which ranks a match in the tool's name highest, then its tags, then its description. These choices in imbi-api decide whether an agent finds the endpoint:

- **Name the handler verb then noun.** The tool name comes from the operation id, which FastAPI builds from the handler's function name, so `archive_project` is found by "archive a project". Use the verbs `list`, `get`, `create`, `update` and `delete` where they fit: `search` maps synonyms onto them, so "add a team" finds `create_team` and "remove" finds `delete_*`.
- **Use a plural noun for a list.** `list_projects`, not `list_project`. `search` reduces most plurals to the singular, so both "project" and "projects" find it. It misses some: irregular plurals ("person" does not find `list_people`), `-ies` words that are not `-y` words ("movie" does not find `list_movies`), and doubled-`z` plurals ("quiz" does not find `list_quizzes`). For those, put the singular in the first paragraph of the docstring, the only part `search` reads.
- **Make the first paragraph of the docstring say what the endpoint does.** `tags` and `search` show only that paragraph. Put details, caveats and examples after the first blank line, where `get_schema` shows them.
- **Tag the router.** The tag is the tool group in `tags` and counts in `search`. A new router gets a tag that names its area, like the existing ones.
- **Describe each parameter.** `get_schema` shows each parameter's description, and `search` matches parameter names.
- **Keep names unique.** When two operations get the same name, FastMCP adds a number to the second one, which tells an agent nothing about which route it calls. `test_tool_names_are_unique` in `apps/api/tests/test_agent_tools.py` fails on that.
- **Decide whether an agent token may call the route.** An agent API token works only on the routes in `ALLOWED_ROUTES` (`apps/api/src/imbi/api/auth/agent_api_routes.py`). Some routes are refused without an entry: every route of a module in `REFUSED_MODULES`, and every write of a module in `READ_ONLY_MODULES` (`apps/api/src/imbi/api/auth/agent_api.py`). Those cannot be allowed. Add any other new route to `ALLOWED_ROUTES` or `REFUSED_ROUTES`; `test_agent_api.ClassificationTests` fails until you do. An allowed route with no organization in its path also needs an entry in `GLOBAL_SAFE` with a reason. The guard checks the organization only in the path, not in the query or the body. Add the entry only if the route neither returns nor changes data of another organization; otherwise put the organization in the path and have the handler act only on that organization, checking any other organization reference against it, or refuse the route.

### Tools are filtered for each caller

`tools/list` in tools mode, and `search`, `get_schema`, and `call_tool` in
code mode, show only the tools that you can call:

1. imbi-mcp gets your profile from imbi-api (`/users/me`) with your
   credential. For a service account, it gets `/users/me/permissions`, and later lookups for that credential go straight there.
2. It keeps each tool whose required permissions you hold. An admin gets
   all the tools. A tool that only an admin can call is hidden from all
   other callers.
3. It keeps the result for 60 seconds for each credential. A role change
   shows within that time.

The filter is advisory. imbi-api is the only enforcement point.

- When imbi-mcp cannot get your profile, it shows all the tools.
- The profile has your permissions in all your organizations. A call in one
  organization can still get `403`, because imbi-api uses your role in that
  organization.

## Authentication

imbi-mcp sends your `Authorization` header to imbi-api with each call. It
has two modes.

| Mode | When | What happens |
|---|---|---|
| Pass-through | `IMBI_MCP_PUBLIC_URL` or `IMBI_MCP_AUTH_SERVER_URL` is not set | imbi-mcp does not check the token. imbi-api checks it on each call. The client must send a bearer token |
| OAuth | Both are set | imbi-mcp is an OAuth 2.0 resource server. It checks the token, and a client can sign in through the browser |

In OAuth mode, imbi-mcp accepts these tokens:

- An Imbi access token (a JWT). imbi-mcp verifies it with
  `IMBI_AUTH_JWT_SECRET`.
- An `ik_` API key. imbi-mcp cannot verify it, so it sends it to imbi-api.
- An agent API token, from an agent runner.

For another token, imbi-mcp returns `401` with a `WWW-Authenticate`
challenge. That starts OAuth discovery in the client.

### OAuth discovery

1. The client calls `/mcp` and gets `401`.
2. The client reads the protected resource metadata from imbi-mcp, under
   `/.well-known/oauth-protected-resource`. It names Imbi as the
   authorization server.
3. The client reads the authorization server metadata from imbi-api at
   `/.well-known/oauth-authorization-server`. The proxy also serves it at
   `/mcp/.well-known/oauth-authorization-server`.
4. The client registers itself with dynamic client registration. Imbi
   registers public clients only.
5. The client opens the browser. You sign in to Imbi, when you are not
   signed in already.
6. You approve the client. When you are in more than one organization,
   you also pick the organization. The token works only in that
   organization (ADR 0035), and the skills are that organization's
   skills. Imbi remembers the approval and the organization for 90
   days, while you are still a member of it. During that time, a new
   sign-in gets the same organization and does not show the consent
   page. To use another organization, register the client again (for
   example, remove the MCP server from the client and add it again).
   The approval is kept for each client registration, so a new
   registration shows the consent page.
7. The client gets a token with the authorization code flow and PKCE
   (`S256`). The scope is `imbi`. A refreshed token keeps the
   organization, and the refresh fails when you left it.

The authorization code flow needs Valkey. When imbi-api has no Valkey, the
authorize step returns `503`.

## Connect a client

### Claude Code with OAuth

1. Run this command:

    ```shell
    claude mcp add --transport http imbi https://imbi.example.com/mcp
    ```

2. In Claude Code, run `/mcp`, select `imbi`, and authenticate. Claude Code
   opens the browser.

### Claude Code with an API key

Use this when OAuth mode is off, or for a script.

1. Make an API key. See [Your Settings](../user-guide/settings.md).
2. Run this command:

    ```shell
    claude mcp add --transport http imbi https://imbi.example.com/mcp \
      --header "Authorization: Bearer ik_..."
    ```

The tools act with the permissions of the API key.

### Other clients

Give the client the URL `https://<imbi host>/mcp` and the streamable HTTP
transport. If the client supports OAuth, it finds the sign-in flow by
itself. If not, give it the header `Authorization: Bearer <API key>`.

The assistant and the Slack bot do not use imbi-mcp. Each builds the same
tools in its own process.

## Events

With the [MCP Events](https://modelcontextprotocol.io/extensions/events/overview)
extension, a client subscribes to changes in Imbi and an agent acts when one
arrives, for example when a deployment completes. The extension and its
clients are in beta, so events are off by default. To turn them on, set
`IMBI_MCP_EVENTS=true`.

| Event | When | Arguments |
|---|---|---|
| `ticket.changed` | A ticket was created, its status changed, a person commented (type `turn`), and so on. The turns, tool calls, and usage of an agent session send no event | `organization`, and optionally `ticket` (such as `T-12`) and `types` (such as `["state.changed"]`) |
| `operation.logged` | An operations log entry was added or changed, such as a deployment that started or completed. A write more than 7 days after the operation, such as a backfill, sends no event | `organization`, and optionally `project`, `environment` (slugs), and `entry_type` (such as `Deployed`) |

- An event arrives about 10 to 30 seconds after the change.
- Delivery is best effort. A change that reaches ClickHouse late, after the
  subscription moved past its time, sends no event, and an operations log
  entry that changes two times in a few seconds can send one event. When a
  change matters, also read the ticket or the entry with the tools.
- An event has the ids, the type, and the status, but no text that a person
  wrote. The agent reads the rest with the tools.
- imbi-api checks your permissions on each read. The events need
  `ticket:read` or `operations_log:read`. When you lose access, the
  subscription ends.
- A push subscription keeps the token it started with, so it ends when an
  OAuth access token expires (1 hour by default). For a longer
  subscription, use an API key.
- Clients can poll or hold a stream open. Webhook delivery is not available.
- An agent that changes the tickets it watches gets an event for its own
  changes.

To use events in Claude Code, connect with an API key as above and start it
with `CLAUDE_CODE_EXPERIMENTAL_MCP_EVENTS=1`. Then ask, for example,
`Subscribe to ticket.changed for T-12 in acme`. See the
[requirements](https://code.claude.com/docs/en/mcp#subscribe-to-events-from-an-mcp-server).

## Settings

The full list is in [Configuration](../api/configuration.md).

| Variable | Default | What it is |
|---|---|---|
| `IMBI_INTERNAL_API_URL` | `http://localhost:8000` | Where imbi-mcp connects to imbi-api |
| `IMBI_MCP_PUBLIC_URL` | none | The public URL of the host, **without** `/mcp`, for example `https://imbi.example.com`. imbi-mcp adds `/mcp`. A value with `/mcp` breaks discovery |
| `IMBI_MCP_AUTH_SERVER_URL` | none | The Imbi OAuth issuer, for example `https://imbi.example.com` |
| `IMBI_AUTH_JWT_SECRET` | none | Verifies access tokens in OAuth mode. Use the same value as imbi-api |
| `IMBI_MCP_MODE` | `code` | The tools of a request that does not ask for a mode: `code` or `tools` |
| `IMBI_MCP_EVENTS` | `false` | Let clients subscribe to [events](#events) |

The `imbi-mcp serve` command also takes `--transport` (`stdio`, `http`,
`sse`, or `streamable-http`), `--host`, and `--port`.

## Endpoints

| Path | What it is |
|---|---|
| `/mcp` | The MCP endpoint |
| `/.well-known/oauth-protected-resource*` | Protected resource metadata, in OAuth mode |
| `/status` | The health check. It needs no token |

To show imbi-mcp in the **System health** card of the Admin overview, set
`IMBI_INTERNAL_MCP_URL` on imbi-api, for example `http://imbi-mcp:8001`.
