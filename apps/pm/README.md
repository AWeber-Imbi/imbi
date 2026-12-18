# Imbi PM

The PM agent service (ADR 0040). For each organization of its service
account, it claims the next work of the PM agent from imbi-api, runs the
`imbi-pm/plan` prompt one time with the facts of the claim, logs the
proposal, and marks the claim done. It has no public API, only `/status`.

imbi-api finds the model (the default generative model of the
organization) and its credential, and records the cost of the call. So
imbi-pm holds no provider credential and does not read the database. A
claim that is not done in 10 minutes opens again.

The service account must be a member of each organization, with a role
that has `organization:read`, `initiative:plan`, and `prompt:run`.

## Settings

| Variable | Purpose | Default |
|---|---|---|
| `IMBI_INTERNAL_API_URL` | In-cluster origin of imbi-api | `http://localhost:8000` |
| `IMBI_API_URL` | imbi-api's public URL, whose path is its route prefix | |
| `IMBI_PM_SA_CLIENT_ID` | Client id of the service account | |
| `IMBI_PM_SA_CLIENT_SECRET` | Client secret of that account | |
| `IMBI_PM_POLL_INTERVAL` | Seconds between two rounds over the organizations | `60` |

## Developer Quickstart

```shell
moon run root:setup
uv run pytest apps/pm/tests
```
