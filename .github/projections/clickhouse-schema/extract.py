"""Extractor for the "clickhouse-schema" projection.

Replays the ClickHouse DDL in imbi-common's schemata.toml, in file order
(the order setup runs it), and emits the resulting tables, views and
columns. A view reads from the tables named in its FROM clause.
"""

import pathlib
import re
import tomllib

from projections import request, result

SOURCE = 'libraries/common/src/imbi/common/clickhouse/schemata.toml'
NAME = r'(?:\w+\.)?(\w+)'
CREATE_RE = re.compile(
    r'CREATE\s+(?:OR\s+REPLACE\s+)?(MATERIALIZED\s+VIEW|VIEW|TABLE)\s+'
    r'(?:IF\s+NOT\s+EXISTS\s+)?' + NAME,
    re.IGNORECASE,
)
ALTER_RE = re.compile(r'ALTER\s+TABLE\s+' + NAME, re.IGNORECASE)
DROP_RE = re.compile(
    r'DROP\s+(?:TABLE|VIEW)\s+(?:IF\s+EXISTS\s+)?' + NAME, re.IGNORECASE
)
ADD_RE = re.compile(
    r'ADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?(.+)', re.IGNORECASE | re.DOTALL
)
DROP_COL_RE = re.compile(
    r'DROP\s+COLUMN\s+(?:IF\s+EXISTS\s+)?(\w+)', re.IGNORECASE
)
FROM_RE = re.compile(r'\b(?:FROM|JOIN)\s+' + NAME, re.IGNORECASE)
ENGINE_RE = re.compile(r'ENGINE\s*=\s*(?:\{replicated\})?(\w+)', re.IGNORECASE)
ORDER_RE = re.compile(r'ORDER\s+BY\s+(\([^)]*\)|\w+)', re.IGNORECASE)
TYPE_END = re.compile(
    r'\s+(DEFAULT|MATERIALIZED|ALIAS|EPHEMERAL|CODEC|TTL|COMMENT)\b',
    re.IGNORECASE,
)
SKIP = ('INDEX', 'PROJECTION', 'CONSTRAINT')


def split_top(text: str) -> list[str]:
    """Split on commas outside parentheses and quotes."""
    parts, depth, quote, start = [], 0, None, 0
    for i, ch in enumerate(text):
        if quote:
            quote = None if ch == quote else quote
        elif ch in '\'"`':
            quote = ch
        elif ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
        elif ch == ',' and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return [p.strip() for p in parts if p.strip()]


def column_body(sql: str, after: int) -> str:
    """Return the text inside the first parentheses after `after`."""
    start = sql.index('(', after)
    depth = 0
    for i in range(start, len(sql)):
        depth += {'(': 1, ')': -1}.get(sql[i], 0)
        if depth == 0:
            return sql[start + 1 : i]
    raise ValueError('unbalanced column list')


def parse_column(text: str) -> tuple[str, dict[str, object]]:
    name, _, rest = text.partition(' ')
    match = TYPE_END.search(rest)
    col_type = (rest[: match.start()] if match else rest).strip()
    return name.strip('`'), {
        'type': col_type,
        'nullable': re.sub(
            r'^LowCardinality\((.*)\)$', r'\1', col_type
        ).startswith('Nullable('),
        'default': rest[match.start() :].strip() if match else '',
    }


steps = tomllib.loads((pathlib.Path(request.root) / SOURCE).read_text())

objects = {}  # name -> {'kind', 'data', 'columns': {name: data}, 'reads': set}
for step in steps.values():
    if not isinstance(step, dict) or not step.get('enabled', True):
        continue
    sql = re.sub(r'--[^\n]*', '', step['query'])
    if match := CREATE_RE.search(sql):
        kind = re.sub(r'\s+', '-', match.group(1).lower())
        name = match.group(2)
        obj = {'kind': kind, 'data': {}, 'columns': {}, 'reads': set()}
        if engine := ENGINE_RE.search(sql):
            obj['data']['engine'] = engine.group(1)
        if order := ORDER_RE.search(sql):
            obj['data']['orderBy'] = order.group(1)
        if kind == 'table':
            for item in split_top(column_body(sql, match.end())):
                if item.split()[0].upper() not in SKIP:
                    col, data = parse_column(item)
                    obj['columns'][col] = data
        else:
            obj['reads'] = {m.group(1) for m in FROM_RE.finditer(sql)}
            select = re.search(
                r'\bSELECT\b(.*?)\bFROM\b', sql, re.IGNORECASE | re.DOTALL
            )
            for item in split_top(select.group(1)):
                aliased = re.match(
                    r'(.*)\s+AS\s+(\w+)$', item, re.IGNORECASE | re.DOTALL
                )
                expr, alias = aliased.groups() if aliased else (item, item)
                obj['columns'][alias] = {
                    'type': 'expression',
                    'expression': ' '.join(expr.split()),
                    'nullable': False,
                    'default': '',
                }
        objects[name] = obj
    elif match := ALTER_RE.search(sql):
        obj = objects[match.group(1)]
        body = sql[match.end() :].split('}', 1)[-1].rstrip().rstrip(';')
        for clause in split_top(body):
            if add := ADD_RE.match(clause):
                col, data = parse_column(add.group(1).strip())
                obj['columns'][col] = data
            elif drop := DROP_COL_RE.match(clause):
                obj['columns'].pop(drop.group(1), None)
    elif match := DROP_RE.search(sql):
        objects.pop(match.group(1), None)

entities, relationships = {}, {}
evidence = [{'kind': 'file', 'source': SOURCE}]
for name, obj in objects.items():
    entities[f'table:{name}'] = {
        'kind': 'table',
        'label': name,
        'data': {'objectType': obj['kind'], **obj['data']},
        'evidence': evidence,
    }
    for col, data in obj['columns'].items():
        entities[f'column:{name}.{col}'] = {
            'kind': 'column',
            'label': col,
            'data': data,
            'evidence': evidence,
        }
        relationships[f'contains:{name}.{col}'] = {
            'kind': 'contains',
            'from': f'table:{name}',
            'to': f'column:{name}.{col}',
        }
    for source in sorted(obj['reads'] & objects.keys()):
        relationships[f'relation:{name}->{source}'] = {
            'kind': 'relation',
            'from': f'table:{name}',
            'to': f'table:{source}',
            'data': {'readsFrom': True},
        }

result(schema='database/v0', entities=entities, relationships=relationships)
