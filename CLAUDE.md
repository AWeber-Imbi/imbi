# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working
with code in this repository.

## What This Repo Is

The Imbi platform monorepo — a [uv workspace](https://docs.astral.sh/uv/concepts/projects/workspaces/)
containing every Imbi service, library, and first-party plugin, plus the
production Docker image, Helm chart, and docs site. (Per-developer
remote-dev orchestration, e.g. Okteto, lives outside this repo.) Imbi is
the open-source service catalog that tracks every service's ownership,
deployments, and health, and runs the AI agents and workflows that fix
them (FastAPI, PostgreSQL + Apache AGE graph, ClickHouse analytics, React
UI).

## Layout

| Path | Distribution | Import path |
|---|---|---|
| `libraries/common/` | `imbi-common` | `imbi.common` |
| `apps/api/` | `imbi-api` (:8000) | `imbi.api` |
| `apps/assistant/` | `imbi-assistant` (:8002) | `imbi.assistant` |
| `apps/gateway/` | `imbi-gateway` (:8003) | `imbi.gateway` |
| `apps/mcp/` | `imbi-mcp` (:8001) | `imbi.mcp` |
| `apps/pm/` | `imbi-pm` (:8007) | `imbi.pm` |
| `apps/scheduler/` | `imbi-scheduler` (:8005) | `imbi.scheduler` |
| `apps/slackbot/` | `imbi-slackbot` (:8004) | `imbi.slackbot` |
| `apps/workflows/` | `imbi-workflows` (:8006) | `imbi.workflows` |
| `ui/` | npm package (Vite :5173) | — |
| `plugins/<name>/` | `imbi-plugin-<name>` | `imbi.plugins.<name>` |
| root `pyproject.toml` | `imbi` meta-package (installs everything) | — |

`imbi` is an implicit namespace package spanning members — there is no
`src/imbi/__init__.py` anywhere. Every member carries its own tests
(`libraries/common/tests/`, `apps/api/tests/`, `plugins/github/tests/`);
pytest runs them all in one session using `--import-mode=importlib` +
namespace packages, and test helpers import rootdir-anchored
(`apps.api.tests.support`). Docs are one Zensical site configured by the
repo-root `mkdocs.yml` (Zensical natively reads the mkdocs.yml config); the
Markdown content is the sibling `docs/` dir and the build output is `site/`.
Docs are a root-project concern (`moon run root:docs-build`), not a separate
moon project.

All members share one `uv.lock`, one `.venv`, and the root tool config
(ruff, ty, mypy, coverage, pytest). Versions are lockstep:
every member and the meta-package carry the same version, bumped
together in one commit and released with one `<version>` tag (no `v`
prefix — v2.17.0 was a one-off exception).

## Common Commands

[moon](https://moonrepo.dev) (`.moon/`) is the task runner and owns
lint/format/typecheck/test/build/docs plus the docker service + image
tasks. moon, node, and npm versions are pinned in `.prototools` (moon
downloads node/npm on first use); uv is provisioned outside moon and
itself downloads Python 3.14 per `.python-version`. Run `moon query tasks`
to see everything.

```bash
moon ci                    # full pipeline (lint/format/typecheck, ui, docs,
                           #   parallel coverage)
moon run <proj>:<task>     # one task, e.g. `moon run api:test`, `moon run ui:build`
moon run :lint             # a task across every project

moon run root:setup        # toolchains, deps, pre-commit
moon run root:services     # boot backing services (compose.ci.yaml + .env.test)
moon run root:teardown     # tear down backing services and volumes
moon run root:coverage     # full suite on xdist workers, aggregate coverage
moon run api:test          # one member's suite in isolation
moon run :lint :typecheck :format   # lint + type-check + format-check everything
uv run pre-commit run --all-files   # ruff + tombi (write mode) — reformat
moon run root:docs-build   # build docs; root:docs-serve to preview locally
moon run root:image        # production image, no push
moon run root:check-versions  # assert the lockstep version across all members
```

Run a single test file or test directly with pytest — the suite needs the
backing services up (`just services`) and the env file they write:

```bash
uv run --frozen --env-file .env.test pytest apps/api/tests/test_foo.py
uv run --frozen --env-file .env.test pytest apps/api/tests/test_foo.py::TestClass::test_case
```

UI tooling is npm scripts in `ui/` (oxlint, oxfmt, vitest): `npm run lint`,
`npm run test`, `npm run dev`. API client types
(`ui/src/types/api-generated.ts`) are generated — never edit them by hand.
After changing API endpoints/schemas, run `scripts/regen-api-types.sh` and
commit the result. It needs no running API or database (on macOS it runs the
dump in a Linux container), and the `root:api-types` CI task fails on a stale
file.

Run the prod image locally with `docker compose up --build` (compose.yaml).

Task granularity: per-member `test` tasks are for targeted local runs and are
`runInCI: false` (they share the one `imbi` database); CI runs `root:coverage`
instead, which uses pytest-xdist and gives each worker its own Postgres
database (see the root `conftest.py`). Coverage is scoped
per-member: each member's `[tool.coverage]` (in its own `pyproject.toml`) sets
its source + `fail_under`, and the shared test task reads it via
`--cov-config=$projectSource/pyproject.toml` — so `moon run <member>:test`
reports/gates on that member alone, while `root:coverage` uses the root
config's repo-wide `source_pkgs = ["imbi"]`. On a pull request,
`scripts/ci-test.sh` narrows `root:coverage` to the affected members and their
dependents (moon project graph) and gates each on its own floor; `main` runs the
full suite. Cross-member edges are explicit `dependsOn` in each member's
`moon.yml`; a test-only import is a `scope: 'development'` edge, or a miss on PRs. Test env vars are written to
`.env.test` by `root:services`.

Running specific tests: `moon run <member>:test` always runs that member's
whole suite — the task hardcodes its `tests/` dir, so passing a file path
(`moon run <member>:test -- apps/foo/tests/test_x.py`) does **not** narrow it
(pytest just re-collects the dir). To filter within a member, forward pytest
flags after `--`: `moon run <member>:test -- -k <expr>` (or `-m <marker>`,
`-x`, …). To run a single file or node in isolation, bypass moon and call
pytest directly after booting services once:

```bash
moon run root:services   # boots DBs, writes .env.test (once per session)
uv run --env-file .env.test pytest apps/slackbot/tests/test_agent.py::TestAgent::test_x
```

## Conventions

- Line length 79, single quotes, Python 3.14+, strict typing
  (ty + mypy). Rule set is unioned in the root pyproject with
  per-subtree ignores being burned down over time.
- Do not add lint or type-check ignore directives (`# noqa`,
  `# type: ignore`, `# ty: ignore`, `oxlint-disable`, `@ts-ignore`,
  `@ts-expect-error`) or new per-file or per-rule ignores in tool config.
  Fix the cause. If there is no fix, ask the user first.
- Run `uv run pre-commit run --files <paths>` (ruff + tombi, write mode) on
  modified files before returning control, running tests, or committing.
  Never `--no-verify`.
- Cross-member deps are exact lockstep pins (`imbi-common==<version>`)
  resolved from the workspace during development (`[tool.uv.sources]`).
- Console-script names (`imbi-api`, `imbi-gateway`, …) are load-bearing:
  `entrypoint.sh`, the Caddyfile, and the Helm chart dispatch on them.
- A route's function name (its operationId) is its MCP tool name, and agents store tool names (`imbi.<tool>`), so renaming a route function, a router prefix, or a `generate_unique_id_function` breaks those agents. The `mcp-tools` row of the Projections PR comment lists every tool name a PR changes.
- Plugins are discovered by scanning `imbi.plugins.*` (first-party) and
  top-level `imbi_plugin_*` modules (third-party) — no entry points.
  `IMBI_PLUGINS_DISABLED` turns individual plugins off by slug.
- Apache AGE does not implement Cypher `FOR EACH` — use `UNWIND` or
  iterate in app code. Cypher params use `{param}`, property maps
  double-escape braces, timestamps are ISO strings.

## Domain language

`docs/GLOSSARY.md` defines Imbi's domain terms. ADRs live per member
under `docs/<member>/adr/`.

- Use glossary terms in code, docs, and discussion. Don't use the
  synonyms a term lists under `_Avoid_`.
- In design or decision work, flag any term that conflicts with the
  glossary, and propose a precise term in place of a vague or overloaded one.
- When that work settles a term, update the glossary in the same change.
  Keep it to definitions, with no implementation details.
- Don't edit the glossary during routine fixes.

## Releasing

Use the `release` skill (`.claude/skills/release/SKILL.md`, or `/release`)
— it runs the whole thing: version bump, release notes, tag, push, and
confirming the published release.

`scripts/bump-version.sh <version>` does the lockstep bump — all 22
pyprojects (versions *and* the 38 `imbi-*==` cross-member pins),
`ui/package.json`, and `uv.lock`. Never hand-edit those; the count is why
lockstep used to drift. `scripts/bump-version.sh --check` asserts they all
agree — `uv lock` accepts a member that disagrees with the meta-package's
pin on it, so drift is otherwise silently committable and ships as a
meta-package that cannot be installed. It is enforced three ways:
`moon run root:check-versions` (so `moon ci` covers it locally), Pipeline's
`Versions` job, and `release.yml` before the build. The two CI callers
invoke the script directly rather than through moon, so neither has to
provision the moon toolchain for a 74ms check. `helm/imbi/Chart.yaml` is
deliberately outside lockstep.

Tags are unprefixed (`2.18.0`, not `v2.18.0`; v2.17.0 was a one-off) and
must match the pyproject version. **The tag annotation is the GitHub
release body**, so three things are non-negotiable, each having shipped
broken at least once:

```sh
git tag -a --cleanup=verbatim -F <notes-file> <version>
```

- **Annotated** (`-a`), or there are no notes at all — 2.26.1 went out
  lightweight.
- **`--cleanup=verbatim`**, or git strips every `#`-leading line as
  commentary and the `## Fixes` headings vanish — that ate 2.29.2, 2.29.3,
  and 2.29.4.
- **The notes file holds only the notes** (no version subject line) and
  **ends in exactly one newline** — `gh --notes-from-tag` uses the entire
  annotation, and tags are SSH-signed, so a missing final newline glues the
  signature onto the last line. 2.30.0's annotation was just `2.30.0`.

Pushing the tag runs `release.yml`: it fails fast if the tag mismatches the
version or the annotation breaks any rule above, then builds the multi-arch
Docker image (ghcr.io/aweber-imbi/imbi + aweber/imbi), publishes every
member wheel plus the `imbi` meta-package to PyPI via trusted publishing,
and finally **creates the GitHub release itself** with
`gh release create --notes-from-tag --title "<version>"`. Do not create the
release by hand; the job is idempotent, so re-running a failed release is
safe.

## CI

`test.yml` (python lint+test, ui lint+test, version lockstep, image
build), `docs.yml` (Pages deploy of the merged site), `release.yml`
(tag-driven image + PyPI publish + GitHub release). Reproduce CI failures
locally with `moon ci` before pushing.
