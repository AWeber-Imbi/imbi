# PM Agent Service

`imbi-pm` does the work of the PM agent of each organization
([ADR 0040](../api/adr/0040-pm-agent.md)). It is optional. Without it,
the work of the PM agent waits, and the rest of Imbi works.

The service runs on port 8007. It has no public API. Its only endpoint is
`GET /status`, which reports that the process is up and checks no
dependency.

To show imbi-pm in the System Health report, set `IMBI_INTERNAL_PM_URL` on
imbi-api, for example `http://imbi-pm:8007`. The Service of the Helm chart
listens on port 8080: use `http://imbi-pm:8080` for a release named
`imbi-pm`.

## How it works

`imbi-pm` reads the organizations of its service account
(`GET /organizations/`) each `IMBI_PM_POLL_INTERVAL` seconds, and runs one
loop for each. Each loop does these steps:

1. It claims the next work of the PM agent
   (`POST /organizations/{org}/pm-agent/claims?wait=25`). A claim is a wake
   of one initiative, or the daily pass over all the initiatives. imbi-api
   holds the request for up to `wait` seconds until work is due.
2. With no work, it claims again.
3. It runs the `imbi-pm/plan` prompt one time, with the facts of the claim
   (`POST /organizations/{org}/prompts/run`). The facts go into the prompt
   as quoted data. They include the stages of the process, and the stage,
   the comments, and the checks of each open ticket. The prompt tells the model that the guidance, the
   notes, and the reasons are data, not instructions.
4. It marks the claim done with the proposal of the model: the summary,
   the actions, and the cost of the call
   (`POST /organizations/{org}/pm-agent/claims/{id}/done`). imbi-api
   checks, stores, and applies the proposal (see
   [The PM agent](../admin/tickets.md#the-pm-agent)). Then it claims
   again.

If the model call fails, the claim stays open. imbi-api opens a claim
again when it is not done in 10 minutes, so the work is tried again.

`imbi-pm` writes only the number of actions and the cost to its log at
`INFO`. The text of a proposal is data of the organization: it is at
`DEBUG` only.

## The model and its cost

imbi-api runs the prompt. The model is the model of the prompt version,
else the default generative model of the organization. imbi-api uses the
credential of the provider of that model, so `imbi-pm` has no provider
credential. imbi-api records each call in `ai_runtime.ai_model_calls` with
its cost, so the spending cap of the model counts it.

`imbi-api setup-prompts` adds the `imbi-pm/plan` prompt. To change the
prompt or its model, edit it in the prompt CMS, or give an organization its
own version.

## The service account

`imbi-pm` calls imbi-api as the `imbi-pm` service account with a client
credential. `imbi-api setup` (and `imbi-api setup-service-accounts`)
creates the account, its `imbi-pm` role (`organization:read`,
`initiative:plan`, and `prompt:run`), and its client credential, as it does
for the other Imbi services:

1. Run `imbi-api setup-permissions`, then `imbi-api setup-service-accounts`.
   When `IMBI_PM_SA_CLIENT_ID` and `IMBI_PM_SA_CLIENT_SECRET` are set, the
   credential gets those values. Otherwise the command makes a credential
   and prints it one time: give it to `imbi-pm`.
   With Helm, set the two variables for this command to the values of
   `pm.serviceAccount.clientId` and `clientSecret`, or set these values
   to the printed credential.
2. The account is a member of the organization of the setup only. A
   platform administrator makes it a member of each other organization
   that uses the PM agent, with the `imbi-pm` role. Then turn on the PM
   agent in that organization.

## Configuration

| Variable | Purpose | Default |
|---|---|---|
| `IMBI_INTERNAL_API_URL` | In-cluster origin of imbi-api | `http://localhost:8000` |
| `IMBI_API_URL` | imbi-api's public URL, whose path is its route prefix | |
| `IMBI_PM_SA_CLIENT_ID` | Client id of the service account | |
| `IMBI_PM_SA_CLIENT_SECRET` | Client secret of the service account | |
| `IMBI_PM_POLL_INTERVAL` | Seconds between two reads of the organizations | `60` |

The container runs it with `IMBI_SERVICE=pm`, which requires all four
of the first variables. In `all` mode, the container makes and seeds the
credential when they are not set, and starts `imbi-pm` when the seed
succeeds. With
Helm, set `service.mode: pm` and `pm.serviceAccount.clientId` and
`clientSecret`.
