# Slack App Setup

`imbi-slackbot` connects to Slack over **Socket Mode**, so it needs no public
URL. Create a Slack app from the manifest below (Slack → *Your Apps* →
*Create New App* → *From an app manifest*), install it to the workspace, then
provide the two tokens to the service.

## Tokens

| Env var | Where to find it |
|---|---|
| `SLACK_BOT_TOKEN` | *OAuth & Permissions* → *Bot User OAuth Token* (`xoxb-…`) after install |
| `SLACK_APP_TOKEN` | *Basic Information* → *App-Level Tokens* → create one with the `connections:write` scope (`xapp-…`) |

The bot also needs `IMBI_SLACKBOT_API_TOKEN`, the shared `IMBI_AUTH_JWT_SECRET`, and
`IMBI_INTERNAL_API_URL` / `POSTGRES_URL`.

## Required scopes & why

- `app_mentions:read` — receive `@imbi` mentions in channels.
- `chat:write` — post replies and the transient "thinking…" status message.
- `users:read` + `users:read.email` — **the identity bridge**: resolve the
  Slack user to their email, which is matched against the Imbi `User` record.
  `users:read` also resolves display names for thread attribution.
- `im:history`, `im:read` — read and respond in direct messages.
- `channels:history`, `groups:history` — read thread context
  (`conversations.replies`) when mentioned in public/private channels.
- `reactions:write` — add/remove the status-emoji reaction shown while a
  request is being processed.
- `reactions:read` and `reaction_added` (event) — a reaction that matches a
  Slack reaction trigger
  [starts a workflow](index.md#start-a-workflow-from-a-message).
- `files:read` — download files a user attaches (images, PDFs, text) so they
  can be passed to the model.
- `files:write` — upload a single code block or table that is too long
  for one message as a file.
- `channels:read`, `groups:read` — find the Slack channel of an agent by
  name, to post the forms of tickets that need input.
- `im:write` — send those forms, and the handoff messages of tickets, as
  direct messages.
- `commands` — the `/create-ticket` slash command. It opens the New ticket
  dialog of the UI as a modal and creates the ticket as the Slack user who
  ran it. The text after the command fills in the description.
- `links:read`, `links:write` — receive `link_shared` for Imbi ticket,
  project, and initiative URLs and add a preview card (`chat.unfurl`). The bot reads each
  item as the Slack user who posted the link.
- `code_channels:manage` — make the Slack code channel of a ticket
  (`agents.conversations.create`), and archive it when the ticket
  closes. The bot posts the conversation of the ticket to the channel
  and sets its session status (`agents.sessions.setStatus`, which
  `chat:write` covers).
- `channels:write.invites`, `groups:write.invites` — invite the person
  who asked for a code channel to it.
- `message.groups` (event) and `groups:history` — a message in a code
  channel is a reply to its ticket, written as the Slack user.
- `message.channels` and `message.groups` (events) — a reply without a
  mention in a thread where the bot answered goes to the
  [follow-up decision](index.md#follow-ups-without-a-mention), and a
  message that matches a Slack message trigger
  [starts a workflow](index.md#start-a-workflow-from-a-message).
- `agent_session_stopped` (event) — the Stop button of a code channel
  pauses its ticket.
- `mpim:read` — `conversations.info` for group DMs, so link previews work
  there. The bot checks every channel and makes no preview in a Slack
  Connect channel. The scope gives access only to group DMs that include
  the bot, so add `@imbi` to a group DM to get previews there.

## Link previews

Set `features.unfurl_domains` to the host of `IMBI_UI_URL` for the install
(`imbi.aweber.io` in production). Slack does not accept an Okteto dev host,
so a dev Slack app cannot show link previews. See
[Link previews](index.md#link-previews) for when the bot makes a card.

For an existing app, apply this manifest first (*App Manifest* in the app
settings), then reinstall the app. A reinstall alone does not add the
scopes or the `link_shared` event. A change to `unfurl_domains` also needs
a reinstall, even when the scopes do not change.

The cards are Slack Work Objects. In the
app settings, open **Work Object Previews**, turn it on, select the **Task**
and **Item** entity types, and save. Without this, Slack shows no card.

## Workflow triggers on reactions

An app that you made from an older manifest does not send reactions to the
bot. Update the app configuration with this manifest (*App Manifest* in the
app settings), then reinstall the app to approve the `reactions:read` scope.

## Home tab

The `features.app_home` block and the `app_home_opened` event turn on the
[Home tab](index.md#home-tab). The tab needs no new scope: `views.publish`
and `views.open` use the bot token. Interactivity must be on, for the
buttons and the Customize Home dialog.

An app that you made from an older manifest does not show the Home tab.
Update the app configuration with this manifest (*App Manifest* in the app
settings) first. Then reinstall the app if Slack asks you to. A reinstall
alone does not apply the manifest, and the Home tab stays disabled.

## Manifest

```yaml
display_information:
  name: Imbi
  description: Query and manage Imbi from Slack
features:
  app_home:
    home_tab_enabled: true
    messages_tab_enabled: true
    messages_tab_read_only_enabled: false
  bot_user:
    display_name: imbi
    always_online: true
  unfurl_domains:
    - imbi.aweber.io
  code_channels:
    enabled: true
  slash_commands:
    - command: /create-ticket
      description: Create an Imbi ticket
      usage_hint: "[describe the work]"
      should_escape: false
oauth_config:
  scopes:
    bot:
      - app_mentions:read
      - chat:write
      - users:read
      - users:read.email
      - im:history
      - im:read
      - channels:history
      - groups:history
      - reactions:read
      - reactions:write
      - files:read
      - files:write
      - channels:read
      - groups:read
      - im:write
      - commands
      - links:read
      - links:write
      - mpim:read
      - code_channels:manage
      - channels:write.invites
      - groups:write.invites
settings:
  event_subscriptions:
    bot_events:
      - app_mention
      - app_home_opened
      - link_shared
      - message.im
      - message.channels
      - message.groups
      - reaction_added
      - agent_session_stopped
  interactivity:
    is_enabled: true
  socket_mode_enabled: true
  org_deploy_enabled: false
  token_rotation_enabled: false
```
