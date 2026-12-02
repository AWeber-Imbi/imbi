"""The engine process of a swarm task (ADR 0029).

The executor starts this as ``agent``, one process for each task:
``python -m imbi.harness.swarm_engine <broker socket>``. It holds no
credential. It reads its spec from the broker, runs the selection (the
planner) or one project run, and sends the events and the result back
through the broker. The engine's clients send their requests through
the same socket.

The model messages of the ``claude`` actions become conversation events
(``turn``, ``tool.called``) with the recorder of the runner. The runner
redacts them again before it sends them.
"""

import asyncio
import json
import logging
import os
import pathlib
import sys
import typing

import httpx

from imbi.harness import events, redact

type Body = dict[str, typing.Any]

LOGGER = logging.getLogger(__name__)
#: The largest dry-run patch in the structured output and in the
#: broker body, in bytes of JSON. imbi-api takes at most 256 KiB of
#: JSON output.
PATCH_LIMIT = 192 * 1024
_CUT_MARKER = '\n[The patch is cut at 192 KiB.]\n'
#: The largest diff stat or error text in the structured output, in
#: bytes of JSON. A dry run has two of them next to the patch.
TEXT_LIMIT = 16 * 1024
_TEXT_CUT_MARKER = '\n[The text is cut at 16 KiB.]\n'


def _json_size(text: str) -> int:
    """The size of ``text`` as a JSON string, as imbi-api counts it.

    JSON escapes make this larger than the UTF-8 size: a tab is two
    bytes and other control characters are six.
    """
    return len(json.dumps(text, ensure_ascii=False).encode())


def _cut(text: str, limit: int, marker: str) -> str:
    """``text``, cut with ``marker`` so that its JSON size is at most
    ``limit`` bytes."""
    if _json_size(text) <= limit:
        return text
    # Find the longest prefix that fits. A character is one byte or
    # more, so no prefix longer than ``limit`` fits.
    low, high = 0, min(len(text), limit)
    while low < high:
        middle = (low + high + 1) // 2
        if _json_size(text[:middle] + marker) <= limit:
            low = middle
        else:
            high = middle - 1
    return text[:low] + marker


def cut_patch(patch: str) -> str:
    """``patch``, cut with a marker so that its JSON size is at most
    ``PATCH_LIMIT`` bytes."""
    return _cut(patch, PATCH_LIMIT, _CUT_MARKER)


def cut_text(text: str | None) -> str | None:
    """``text``, cut with a marker so that its JSON size is at most
    ``TEXT_LIMIT`` bytes."""
    return None if text is None else _cut(text, TEXT_LIMIT, _TEXT_CUT_MARKER)


def write_files(directory: pathlib.Path, files: dict[str, str]) -> None:
    """Write the files of a stored version below ``directory``.

    Raises:
        ValueError: A path is not below ``directory``.

    """
    root = directory.resolve()
    for name, content in files.items():
        path = (root / name).resolve()
        if not path.is_relative_to(root) or path == root:
            raise ValueError(f'Invalid file path {name!r}')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')


def target(spec: Body) -> Body:
    """The target arguments of ``entrypoints.select``."""
    value: Body = spec.get('target') or {}
    if value.get('project_ids'):
        return {'project_ids': list(value['project_ids'])}
    if value.get('project_type'):
        return {'project_type': str(value['project_type'])}
    if value.get('repository_url'):
        return {'github_repository': str(value['repository_url'])}
    return {'all_projects': True}


def _path(value: str | None) -> pathlib.Path | None:
    return pathlib.Path(value) if value else None


async def run(socket_path: str) -> int:
    from imbi.swarm import broker, entrypoints, models  # noqa: PLC0415

    recorder = events.Recorder(redact.Redactor())
    unix_broker = broker.UnixSocketBroker(socket_path)
    async with httpx.AsyncClient(
        transport=unix_broker.transport(),
        base_url=broker.BASE_URL,
        timeout=600.0,
    ) as client:
        spec: Body = (
            (await client.get('/swarm/spec')).raise_for_status().json()
        )
        definition: Body = dict(spec['definition'])
        # The runner gives the plugins (pinned, from the marketplace
        # registry of the organization) as local plugins.
        definition['plugins'] = {}
        if spec.get('source_dir'):
            directory = pathlib.Path(spec['source_dir'])
        else:
            directory = pathlib.Path(spec['workflow_dir'])
            directory.mkdir(parents=True, exist_ok=True)
            write_files(directory, spec.get('files') or {})
        workflow = models.Workflow(
            path=directory,
            configuration=models.WorkflowConfiguration.model_validate(
                definition
            ),
            slug=spec['slug'],
        )
        configuration = models.Configuration.model_validate(
            spec['configuration']
        )
        configuration.broker = unix_broker

        async def report(event: models.ProjectEvent) -> None:
            response = await client.post(
                '/swarm/events',
                json={
                    'event': event.model_dump(mode='json'),
                    'events': recorder.take(),
                },
            )
            # A possible write that the runner could not record must not
            # run: a lost pod would then be taken for a clean one.
            response.raise_for_status()

        async def cancel_check() -> bool:
            response = await client.get('/swarm/cancel')
            return bool(response.raise_for_status().json()['cancel'])

        body: Body
        if spec['kind'] == 'planner':

            async def candidates(projects: list[models.ImbiProject]) -> None:
                response = await client.post(
                    '/swarm/candidates',
                    json={'project_ids': [str(p.id) for p in projects]},
                )
                response.raise_for_status()

            try:
                selection = await entrypoints.select(
                    workflow,
                    configuration,
                    **target(spec),
                    include_archived=bool(spec.get('include_archived')),
                    on_candidates=candidates,
                )
            except Exception as error:
                LOGGER.exception('The selection failed')
                body = {'error': f'{type(error).__name__}: {error}'}
            else:
                body = {'selection': selection.model_dump(mode='json')}
        else:
            result = await entrypoints.run_project(
                workflow,
                configuration,
                str(spec['project_id']),
                clone_url=spec.get('clone_url'),
                reporter=report,
                cancel_check=cancel_check,
                on_message=recorder.message,
                resume=models.ResumePoint.model_validate(spec['resume'])
                if spec.get('resume')
                else None,
                archive=_path(spec.get('archive')),
                keep_workspace=_path(spec.get('keep_workspace')),
            )
            # A large patch must not make the result too large for the
            # broker.
            if result.patch:
                result.patch = cut_patch(result.patch)
            body = {'result': result.model_dump(mode='json')}
        body['events'] = recorder.take()
        (await client.post('/swarm/result', json=body)).raise_for_status()
        return 1 if 'error' in body else 0


def main() -> None:
    logging.basicConfig(
        level=os.environ.get('SWARM_LOG_LEVEL', 'INFO').upper(),
        format='%(levelname)s %(name)s: %(message)s',
        stream=sys.stdout,
    )
    sys.exit(asyncio.run(run(sys.argv[1])))


if __name__ == '__main__':
    main()
