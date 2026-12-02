"""Extractor for the "workspace-packages" projection.

Shows the uv workspace: each member package (apps, libraries, plugins),
the workspace packages it depends on, its third-party dependencies, and
the entry points it registers. Package versions and the `==X.Y.Z` pins
between workspace packages are left out, because every release changes
all of them. Third-party version specifiers are kept.
"""

import pathlib
import re
import tomllib

from projections import request, result

ROOT = pathlib.Path(request.root)
NAME_RE = re.compile(
    r'^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[([^\]]*)\])?\s*(.*)$'
)


def normalize(name: str) -> str:
    return re.sub(r'[-_.]+', '-', name).lower()


def parse_requirement(spec: str) -> tuple[str, dict[str, str]]:
    spec, _, marker = spec.partition(';')
    match = NAME_RE.match(spec)
    name, extras, version = (
        match.group(1),
        match.group(2) or '',
        match.group(3),
    )
    return normalize(name), {
        'extras': extras,
        'specifier': version.strip(),
        'marker': marker.strip(),
    }


workspace = tomllib.loads((ROOT / 'pyproject.toml').read_text())['tool']['uv'][
    'workspace'
]

members = {}
for pattern in workspace['members']:
    for path in sorted(ROOT.glob(f'{pattern}/pyproject.toml')):
        project = tomllib.loads(path.read_text())['project']
        rel = path.relative_to(ROOT).as_posix()
        members[normalize(project['name'])] = (rel, project)

entities, relationships = {}, {}
for name, (rel, project) in members.items():
    group = rel.split('/')[0]
    entry_points = {
        f'{group_name}:{key}': value
        for group_name, points in project.get('entry-points', {}).items()
        for key, value in points.items()
    }
    entities[f'package:{name}'] = {
        'kind': 'package',
        'label': name,
        'data': {
            'group': group,
            'description': project.get('description', ''),
            'requiresPython': project.get('requires-python', ''),
            'scripts': project.get('scripts', {}),
            'entryPoints': entry_points,
        },
        'evidence': [{'kind': 'file', 'source': rel}],
    }

    requirements = [(spec, '') for spec in project.get('dependencies', [])]
    for extra, specs in project.get('optional-dependencies', {}).items():
        requirements.extend((spec, extra) for spec in specs)

    for spec, extra in requirements:
        dep, data = parse_requirement(spec)
        if extra:
            data['optionalExtra'] = extra
        if dep in members:
            target, kind = f'package:{dep}', 'depends-on'
            # ponytail: drop the pin; every release bumps all `==X.Y.Z` pins
            data['specifier'] = ''
        else:
            target, kind = f'external:{dep}', 'requires'
            entities.setdefault(
                target, {'kind': 'external', 'label': dep, 'data': {}}
            )
        # The marker is part of the ID: one dependency can be declared
        # once per platform or Python version.
        rel_id = (
            f'{kind}:{name}->{dep}'
            + (f'[{extra}]' if extra else '')
            + (f'; {data["marker"]}' if data['marker'] else '')
        )
        relationships[rel_id] = {
            'kind': kind,
            'from': f'package:{name}',
            'to': target,
            'data': data,
            'evidence': [{'kind': 'file', 'source': rel}],
        }

result(entities=entities, relationships=relationships)
