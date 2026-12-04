"""Target rendering.

Paths, bodies, query values, header values, and the idempotency key are Jinja2
templates over ``{now, task, run, last_run}``. That matches the templating
model `imbi-automations` exposes, so an operator learns one syntax for the
platform.

The environment is sandboxed: templates come from task definitions, which are
API-writable by anyone holding `scheduled_task:create`, so they are treated as
untrusted input rather than as code. Rendering runs on the event loop, so the
templates use the prompt CMS sandbox (:func:`rendering.render_text`), whose
work and size budgets stop a template that would otherwise stall the process.
"""

import datetime
import re
import typing
from collections import abc

from imbi.common.prompts import rendering
from imbi.scheduler import models


class RenderError(Exception):
    """A template could not be rendered.

    Distinct from an identity failure: a broken template is the task
    definition's fault, so the run is `failed` and no request is made.
    """


#: Markers that make a string worth compiling at all.
_MARKERS = ('{{', '{%')


def _strings(value: typing.Any) -> abc.Iterator[str]:
    """Yield every string value in a nested JSON document (not keys)."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in typing.cast('dict[str, typing.Any]', value).values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:  # pyright: ignore[reportUnknownVariableType]
            yield from _strings(item)


def template_error(task: models.Task) -> str | None:
    """Return why a template of `task` cannot compile, or ``None``.

    Checked when a task is saved, so a template that the sandbox refuses
    (an unknown filter, a macro, loops nested too deep) is a 422, not a
    `failed` run at each firing.
    """
    sources = [
        task.target.model_dump(mode='json'),
        task.execution.idempotency_key,
    ]
    for source in _strings(sources):
        if any(marker in source for marker in _MARKERS):
            try:
                rendering.check_text(source)
            except rendering.RenderError as err:
                return f'{source!r}: {err}'
    return None


def context(
    task: models.Task,
    now: datetime.datetime,
    run_id: str,
) -> dict[str, typing.Any]:
    """Return the template context for a firing."""
    return {
        'now': now,
        'task': task.model_dump(mode='json'),
        'run': {'id': run_id, 'fired_at': now.isoformat()},
        'last_run': (
            task.last_run_at.isoformat() if task.last_run_at else None
        ),
    }


class Renderer:
    """Renders one task's target for one run."""

    def __init__(self, values: dict[str, typing.Any]) -> None:
        self._values = values
        # One budget for all templates of the firing, so a task with many
        # templated strings cannot multiply the CPU time on the loop.
        self._work = [rendering.MAX_WORK]

    def text(self, template: str) -> str:
        """Render a single template string.

        A string with no template markers is returned as-is: most paths,
        headers, and payload values are literals, and compiling them would
        dominate the cost of the firing.
        """
        if not any(marker in template for marker in _MARKERS):
            return template
        try:
            return rendering.render_text(template, self._values, self._work)
        except Exception as err:
            # `Exception`, not `jinja2.TemplateError`. That class covers a
            # syntax error and a StrictUndefined, but *not* what the rendered
            # expression itself raises: `{{ 1 // 0 }}` gives
            # `ZeroDivisionError` and `{{ 'x' + 1 }}` a `TypeError`, both
            # straight out of the generated code. Uncaught they left the
            # render-failure path
            # entirely -- recorded as `unhandled scheduler error` through
            # `execute`, and a 500 through `dry_run`, which has no wrapper and
            # is the endpoint an operator uses to catch exactly this before
            # scheduling it. Every template failure is the task definition's
            # fault, so every one of them is a `RenderError`.
            raise RenderError(f'{template!r}: {err}') from err

    def mapping(self, values: dict[str, str]) -> dict[str, str]:
        """Render every value in a string mapping."""
        return {key: self.text(value) for key, value in values.items()}

    def document(self, value: typing.Any) -> typing.Any:
        """Render every string inside a nested JSON document.

        Keys are left alone: a templated key would let a render error change
        the shape of a payload rather than just a value.
        """
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            mapping = typing.cast('dict[str, typing.Any]', value)
            return {key: self.document(item) for key, item in mapping.items()}
        if isinstance(value, list):
            items = typing.cast('abc.Sequence[typing.Any]', value)
            return [self.document(item) for item in items]
        return value


class RenderedRequest(typing.NamedTuple):
    """A target resolved into the pieces of an HTTP request."""

    method: str
    url: str
    query: dict[str, str]
    body: dict[str, typing.Any] | None
    headers: dict[str, str]


def api_request(
    task: models.Task,
    target: models.ApiTarget,
    renderer: Renderer,
    base_url: str,
) -> RenderedRequest:
    """Render an `imbi-api` target.

    The path of a task of an organization is relative to
    ``/organizations/<slug>``, always. Only a task of no organization (a
    system task) calls the path from the root of the API.
    """
    path = renderer.text(target.path)
    # Checked here as well as on the model, because `target.path` is a Jinja
    # template: a field validator only ever sees the source, while this sees
    # what the render actually produced. A traversal could otherwise leave
    # the organization prefix that is added below.
    try:
        models.ensure_not_auth_route(models.ensure_no_traversal(path))
    except ValueError as err:
        raise RenderError(f'{target.path!r}: {err}') from err
    if task.organization:
        prefix = f'/organizations/{task.organization}'
        # A path from before the upgrade can make the prefix with a
        # template (``/organizations/{{ 'acme' }}/projects``), which the
        # startup migration cannot see. Do not add the prefix two times.
        route = re.split(r'[?#]', path, maxsplit=1)[0]
        if route != prefix and not route.startswith(prefix + '/'):
            path = prefix + path
    return RenderedRequest(
        method=target.method,
        url=base_url.rstrip('/') + path,
        query=renderer.mapping(target.query),
        body=renderer.document(target.body) if target.body else None,
        headers={},
    )


def gateway_request(
    target: models.GatewayTarget,
    renderer: Renderer,
    base_url: str,
) -> RenderedRequest:
    """Render an `imbi-gateway` webhook delivery."""
    # Same reasoning as `api_request`: the id is a template interpolated into
    # a path, so the rendered value is what has to be safe, not the source
    # the model validated.
    #
    # The whole slug rule, not just `ensure_no_traversal`. The model requires a
    # bare kebab-case slug, while traversal alone permits a separator, so
    # `{{ x }}` rendering to `foo/bar` addressed `/notifications/foo/bar` -- a
    # path the id does not name, with no `..` anywhere for the traversal check
    # to catch. Re-applying the model's own rule stops the two ends drifting.
    webhook_id = renderer.text(target.webhook_id)
    try:
        models.ensure_no_traversal(webhook_id)
        models.ensure_slug(webhook_id)
    except ValueError as err:
        raise RenderError(f'{target.webhook_id!r}: {err}') from err
    return RenderedRequest(
        method='POST',
        url=base_url.rstrip('/') + f'/notifications/{webhook_id}',
        query={},
        body=renderer.document(target.payload),
        headers=renderer.mapping(target.headers),
    )
