"""Validation of a workflow version (ADR 0021).

Save stores a version with its issues. Activation needs a version with
no issues. A missing required parameter is a warning, so a draft can
have steps that are not configured yet; every other issue is an error.
"""

import itertools
import re
import typing
from collections import abc

import jinja2
import jinja2.meta
import jinja2.nodes
import pydantic

from imbi.common.workflows import graph, registry, walk
from imbi.common.workflows.registry import agent as agent_step
from imbi.common.workflows.registry import condition, for_each

MAX_NODES = 100
MAX_EDGES = 200
#: The largest graph, in bytes of JSON.
MAX_GRAPH_BYTES = 256 * 1024

#: The scope name of the trigger payload in references.
TRIGGER_SCOPE = 'trigger'

#: Codes of the issues that make a graph too large to store.
LIMIT_CODES = frozenset(
    {'too_many_nodes', 'too_many_edges', 'graph_too_large'}
)
#: Warnings that do not stop activation.
ADVISORY_CODES = frozenset({'condition_type_mismatch'})

#: ``trigger.<name>``, or a nested field of the trigger payload such
#: as ``trigger.payload.repository.name``. A number names an item of a
#: list: ``trigger.payload.pull_requests.0.number``.
_TRIGGER_PATH = r'trigger\.([a-z_][a-z0-9_]*(?:\.[A-Za-z0-9_-]+)*)'
#: ``{{ <path> }}``, or ``{{ <path> or <path> }}`` for the first of
#: the paths that has a value. A key template (:func:`key_paths`) is
#: one or more of them.
_TRIGGER_REFERENCE = re.compile(
    r'\{\{\s*('
    + _TRIGGER_PATH
    + r'(?:\s+or\s+'
    + _TRIGGER_PATH
    + r')*)\s*\}\}'
)
#: Template syntax that a key template cannot have outside a reference.
_TEMPLATE_SYNTAX = ('{{', '}}', '{%', '%}', '{#', '#}')

#: Only parses templates, to find the names they refer to.
_JINJA = jinja2.Environment(autoescape=False)  # noqa: S701

#: A branch that a run takes: (branching node id, port). A node with
#: no input is a branch ``('', node id)`` of a virtual root, because a
#: run starts from one trigger only.
type _Branch = tuple[str, str]


class _Issues(list[graph.ValidationIssue]):
    def add(
        self,
        severity: typing.Literal['error', 'warning'],
        code: str,
        message: str,
        *,
        node_id: str | None = None,
        edge_index: int | None = None,
    ) -> None:
        self.append(
            graph.ValidationIssue(
                severity=severity,
                code=code,
                message=message,
                node_id=node_id,
                edge_index=edge_index,
            )
        )


def _references(value: typing.Any) -> set[str]:
    """Return the root names that the templates in ``value`` use.

    Raises:
        jinja2.TemplateSyntaxError: A string is not a valid template.

    """
    if isinstance(value, str):
        if '{{' not in value and '{%' not in value:
            return set()
        return jinja2.meta.find_undeclared_variables(_JINJA.parse(value))
    if isinstance(value, list):
        items: list[typing.Any] = value
        return set().union(*(_references(v) for v in items))
    if isinstance(value, dict):
        mapping = typing.cast(dict[str, typing.Any], value)
        return set().union(*(_references(v) for v in mapping.values()))
    return set()


def _name_of(node: jinja2.nodes.Node) -> str | None:
    """Return the name that ``.name`` or ``['name']`` looks up."""
    if isinstance(node, jinja2.nodes.Getattr):
        return node.attr
    if isinstance(node, jinja2.nodes.Getitem) and isinstance(
        node.arg, jinja2.nodes.Const
    ):
        key: typing.Any = node.arg.value
        return key if isinstance(key, str) else None
    return None


def _attribute_path(node: jinja2.nodes.Node) -> list[str] | None:
    """Return ``a.b['c']`` as ``['a', 'b', 'c']``."""
    path: list[str] = []
    current = node
    while (name := _name_of(current)) is not None:
        path.insert(0, name)
        current = typing.cast('jinja2.nodes.Getattr', current).node
    if not isinstance(current, jinja2.nodes.Name):
        return None
    return [current.name, *path]


def _names(nodes: abc.Iterable[jinja2.nodes.Node]) -> set[str]:
    """Return the names that ``nodes`` bind, such as loop targets."""
    found: set[str] = set()
    for node in nodes:
        if isinstance(node, jinja2.nodes.Name):
            found.add(node.name)
        found |= {n.name for n in node.find_all(jinja2.nodes.Name)}
    return found


#: The names that Jinja binds in the body of a macro or call block.
_CALL_NAMES = frozenset({'caller', 'varargs', 'kwargs'})


def _scoped_children(
    node: jinja2.nodes.Node, bound: set[str]
) -> list[tuple[jinja2.nodes.Node, set[str]]]:
    """Return the children of ``node``, each with the names bound in it.

    A ``for``, ``with``, macro, or call block binds its names in its
    own body only, so the same name outside it is still a reference.
    """
    if isinstance(node, jinja2.nodes.For):
        inner = bound | _names([node.target]) | {'loop'}
        found = [(node.iter, bound), *((n, bound) for n in node.else_)]
        if node.test is not None:
            found.append((node.test, inner))
        return found + [(n, inner) for n in node.body]
    if isinstance(node, jinja2.nodes.With):
        inner = bound | _names(node.targets)
        return [(n, bound) for n in node.values] + [
            (n, inner) for n in node.body
        ]
    if isinstance(node, (jinja2.nodes.Macro, jinja2.nodes.CallBlock)):
        # Jinja evaluates argument defaults in the frame of the macro.
        inner = bound | _names(node.args) | _CALL_NAMES
        found = [(n, inner) for n in [*node.defaults, *node.body]]
        if isinstance(node, jinja2.nodes.CallBlock):
            found.append((node.call, bound))
        return found
    return [(n, bound) for n in node.iter_child_nodes()]


def _scoped_paths(
    node: jinja2.nodes.Node, bound: set[str], found: list[list[str]]
) -> None:
    """Add each dotted name under ``node`` whose root is not ``bound``."""
    if isinstance(node, (jinja2.nodes.Getattr, jinja2.nodes.Getitem)):
        path = _attribute_path(node)
        if path and path[0] not in bound:
            found.append(path)
    for child, names in _scoped_children(node, bound):
        _scoped_paths(child, names, found)


def _attribute_paths(value: typing.Any) -> list[list[str]]:
    """Return each dotted name in the templates of ``value``.

    A subscript with a string literal counts as a dot. A name that the
    template binds is left out where it is bound: a loop variable in
    its loop, and a ``set`` or macro name everywhere.
    Call it after :func:`_references`, which reports a template that
    does not parse.
    """
    if isinstance(value, str):
        if '{{' not in value and '{%' not in value:
            return []
        parsed = _JINJA.parse(value)
        assigned = _names(
            typing.cast('jinja2.nodes.Assign', n).target
            for n in parsed.find_all(
                (jinja2.nodes.Assign, jinja2.nodes.AssignBlock)
            )
        )
        macros = {m.name for m in parsed.find_all(jinja2.nodes.Macro)}
        found: list[list[str]] = []
        _scoped_paths(parsed, assigned | macros, found)
        return found
    if isinstance(value, list):
        items: list[typing.Any] = value
        return [p for v in items for p in _attribute_paths(v)]
    if isinstance(value, dict):
        mapping = typing.cast(dict[str, typing.Any], value)
        return [p for v in mapping.values() for p in _attribute_paths(v)]
    return []


def _output_fields(node: graph.Node) -> list[agent_step.OutputField] | None:
    """Return the output fields of a node with structured output."""
    step = registry.get(node.type)
    return agent_step.structured_fields(step, node.params) if step else None


def _top_fields(node: graph.Node) -> list[str] | None:
    """Return the top-level output fields of ``node``.

    ``None`` when they are open-ended: an unknown type, or an output
    model that allows extra fields.
    """
    step = registry.get(node.type)
    if step is None or step.output.model_config.get('extra') == 'allow':
        return None
    found: list[str] = []
    for name, info in step.output.model_fields.items():
        found.append(name)
        if isinstance(info.alias, str):
            found.append(info.alias)
    return found


def _renderable(node: graph.Node) -> dict[str, typing.Any]:
    """Return the params of ``node`` that can hold references."""
    step = registry.get(node.type)
    return step.renderable(node.params) if step else node.params


def _schema_types(schema: dict[str, typing.Any]) -> set[str]:
    """Return the JSON types of ``schema``, without ``null``."""
    branches: list[dict[str, typing.Any]] = schema.get('anyOf', [schema])
    found = {b.get('type', 'object' if '$ref' in b else '') for b in branches}
    return found - {'', 'null'}


def _case_title(number: int, case: condition.Case) -> str:
    label = condition.trimmed_label(case.label)
    return f'case {number} ({label})' if label else f'case {number}'


def _conditions(node: graph.Node) -> list[tuple[str, condition.Condition]]:
    """Return the conditions of a condition node with valid params.

    Each comes with its name, such as ``case 2 (red), condition 1``.
    """
    if node.type != condition.STEP.type:
        return []
    try:
        params = condition.Params.model_validate(node.params)
    except pydantic.ValidationError:
        return []
    if params.mode == 'boolean':
        return [
            (f'condition {number}', row)
            for number, row in enumerate(params.conditions, 1)
        ]
    return [
        (f'{_case_title(number, case)}, condition {row_number}', row)
        for number, case in enumerate(params.cases, 1)
        for row_number, row in enumerate(case.conditions, 1)
    ]


def _check_params(node: graph.Node, issues: _Issues) -> None:
    step = registry.require(node.type)
    try:
        step.params.model_validate(node.params)
    except pydantic.ValidationError as e:
        for error in e.errors():
            where = '.'.join(str(p) for p in error['loc']) or 'params'
            if error['type'] == 'missing':
                issues.add(
                    'warning',
                    'missing_param',
                    f'{node.title}: {where} is required',
                    node_id=node.id,
                )
            else:
                issues.add(
                    'error',
                    'invalid_param',
                    f'{node.title}: {where}: {error["msg"]}',
                    node_id=node.id,
                )


def _check_key(
    wf_graph: graph.Graph,
    key: str,
    setting: typing.Literal['concurrency', 'dedupe'],
    issues: _Issues,
) -> None:
    """Report a key template that is not valid, or that a trigger of
    the graph cannot fill.

    Only a concurrency key needs each manual trigger to declare its
    inputs: a manual run is never deduped, and one that lacks a value
    of the dedupe key stores no key.
    """
    paths = key_paths(key)
    if paths is None:
        issues.add(
            'error',
            f'invalid_{setting}_key',
            f'The {setting} key must be references to trigger values, '
            'such as {{ trigger.service }} or {{ trigger.a or trigger.b '
            '}}, with optional text between them',
        )
        return
    for node in wf_graph.nodes:
        if node.type == 'schedule':
            issues.add(
                'error',
                f'{setting}_key_with_schedule',
                f'A {setting} key cannot be used with a schedule trigger',
                node_id=node.id,
            )
        elif node.type == 'manual' and setting == 'concurrency':
            raw: typing.Any = node.params.get('inputs')
            inputs: list[typing.Any] = raw if isinstance(raw, list) else []
            names = {
                typing.cast(dict[str, typing.Any], i).get('name')
                for i in inputs
                if isinstance(i, dict)
            }
            references = dict.fromkeys(
                tuple('.'.join(p) for p in alternatives)
                for alternatives in paths
            )
            for options in references:
                if not names.intersection(options):
                    issues.add(
                        'error',
                        f'{setting}_key_input_missing',
                        f'{node.title} must declare the input '
                        f'{" or ".join(repr(o) for o in options)} '
                        f'that the {setting} key uses',
                        node_id=node.id,
                    )


def _check_concurrency(
    wf_graph: graph.Graph, settings: graph.Settings, issues: _Issues
) -> None:
    if settings.concurrency_mode != 'one_per_key':
        return
    if not settings.concurrency_key:
        issues.add(
            'warning',
            'missing_concurrency_key',
            'one_per_key needs a concurrency key',
        )
        return
    _check_key(wf_graph, settings.concurrency_key, 'concurrency', issues)


def _check_dedupe(
    wf_graph: graph.Graph, settings: graph.Settings, issues: _Issues
) -> None:
    if settings.dedupe_key:
        _check_key(wf_graph, settings.dedupe_key, 'dedupe', issues)
    elif settings.dedupe_window_seconds is not None:
        issues.add(
            'error',
            'dedupe_window_without_key',
            'A dedupe window needs a dedupe key',
        )


def key_paths(key: str | None) -> list[list[list[str]]] | None:
    """Return the trigger fields that a key template names, in order.

    A key template is one or more references to trigger values, with
    literal text between them and no other template syntax:
    ``{{ trigger.service }}``, or
    ``{{ trigger.payload.repo }}:{{ trigger.payload.sha }}``. A
    reference can name alternatives, ``{{ trigger.a or trigger.b }}``,
    and takes the value of the first one that has one. Each item is
    the alternatives of one reference, each a list of field names.
    ``None`` when ``key`` is not one. Validation and :func:`render_key`
    both read keys with it.
    """
    references = [
        _alternatives(m) for m in _TRIGGER_REFERENCE.finditer(key or '')
    ]
    rest = _TRIGGER_REFERENCE.sub('', key or '')
    if not references or any(s in rest for s in _TEMPLATE_SYNTAX):
        return None
    return references


def _alternatives(match: re.Match[str]) -> list[list[str]]:
    """Return the paths that one key template reference names."""
    return [
        path.split('.') for path in re.findall(_TRIGGER_PATH, match.group(1))
    ]


def _key_value(payload: typing.Any, path: list[str]) -> str | None:
    """Return the value at ``path`` in ``payload`` as key text.

    A number in ``path`` names an item of a list. ``None`` when the
    value is missing, empty or blank, a mapping, or a list.
    """
    value: typing.Any = payload
    for name in path:
        if isinstance(value, dict):
            value = typing.cast(dict[str, typing.Any], value).get(name)
        elif isinstance(value, list) and name.isdigit():
            # Compare digit counts first: int() refuses a very long
            # number, and no list is that long.
            digits = name.lstrip('0') or '0'
            size = len(value)
            in_range = len(digits) <= len(str(size)) and int(digits) < size
            value = value[int(digits)] if in_range else None
        else:
            return None
    if (
        value is None
        or (isinstance(value, str) and not value.strip())
        or isinstance(value, dict | list)
    ):
        return None
    return str(value)


def render_key(key: str | None, payload: dict[str, typing.Any]) -> str | None:
    """Return a key template filled with the values of ``payload``.

    Each reference takes the value of its first alternative that has
    one. ``None`` when the template is not valid, or a reference has
    no alternative with a value: a value that is missing, empty or
    blank, a mapping, or a list is no value.
    """
    if key is None or key_paths(key) is None:
        return None
    missing = False

    def value_of(match: re.Match[str]) -> str:
        nonlocal missing
        for path in _alternatives(match):
            value = _key_value(payload, path)
            if value is not None:
                return value
        missing = True
        return ''

    rendered = _TRIGGER_REFERENCE.sub(value_of, key)
    return None if missing else rendered


def concurrency_key(
    settings: graph.Settings, workflow_id: str, payload: dict[str, typing.Any]
) -> str | None:
    """Return the concurrency key of a run (ADR 0021, Concurrency).

    Raises:
        ValueError: ``one_per_key`` names a trigger value that the
            payload does not have (``concurrency_key_missing``).

    """
    if settings.concurrency_mode == 'unlimited':
        return None
    if settings.concurrency_mode == 'one_at_a_time':
        return workflow_id
    key = render_key(settings.concurrency_key, payload)
    if key is None:
        raise ValueError('concurrency_key_missing')
    return key


#: The longest dedupe key, in bytes. A longer key can exceed the size
#: of a B-tree entry in the dedupe index, and the run would fail to
#: insert.
MAX_DEDUPE_KEY_BYTES = 2048


def dedupe_key(
    settings: graph.Settings, payload: dict[str, typing.Any]
) -> str | None:
    """Return the dedupe key of a run (ADR 0021, Dedupe).

    ``None`` when the workflow has no dedupe key, the payload lacks a
    value that the key names, or the key is longer than
    :data:`MAX_DEDUPE_KEY_BYTES`: such a run is never skipped.
    """
    key = render_key(settings.dedupe_key, payload)
    if key is None or len(key.encode()) > MAX_DEDUPE_KEY_BYTES:
        return None
    return key


def _by_node(branches: frozenset[_Branch]) -> dict[str, set[str]]:
    """Return the ports in ``branches``, by branching node."""
    index: dict[str, set[str]] = {}
    for node_id, port in branches:
        index.setdefault(node_id, set()).add(port)
    return index


def _exclusive(a: dict[str, set[str]], b: frozenset[_Branch]) -> bool:
    """Return whether two sets of required branches cannot both hold.

    ``a`` is one set indexed with :func:`_by_node`. Linear in ``b``.
    """
    return any(a.get(node_id, {port}) - {port} for node_id, port in b)


def validate(
    wf_graph: graph.Graph, settings: graph.Settings
) -> graph.ValidationResult:
    """Return the issues of a workflow version."""
    issues = _Issues()
    if len(wf_graph.nodes) > MAX_NODES:
        issues.add('error', 'too_many_nodes', f'More than {MAX_NODES} steps')
    if len(wf_graph.edges) > MAX_EDGES:
        issues.add(
            'error', 'too_many_edges', f'More than {MAX_EDGES} connections'
        )
    if len(wf_graph.model_dump_json().encode()) > MAX_GRAPH_BYTES:
        issues.add(
            'error',
            'graph_too_large',
            f'The graph is larger than {MAX_GRAPH_BYTES} bytes',
        )
    if not issues:
        _Validator(wf_graph, issues).run()
        _check_concurrency(wf_graph, settings, issues)
        _check_dedupe(wf_graph, settings, issues)
    return graph.ValidationResult(issues=issues)


class _Validator:
    """The structural checks of one graph."""

    def __init__(self, wf_graph: graph.Graph, issues: _Issues) -> None:
        self.graph = wf_graph
        self.issues = issues
        self.nodes: dict[str, graph.Node] = {}
        self.by_key: dict[str, str] = {}
        #: The number of output ports, by node id.
        self.ports: dict[str, int] = {}
        self.triggers: set[str] = set()
        #: Edge indexes into and out of each node.
        self.parents: dict[str, list[int]] = {}
        self.children: dict[str, list[int]] = {}
        #: The nodes in the body of a ``for_each`` node.
        self.in_body: set[str] = set()

    def run(self) -> None:
        self._check_nodes()
        self._check_edges()
        order = self._check_cycles()
        if len(order) == len(self.nodes):
            self._check_for_each()
        self._check_reachability_and_references()
        if len(order) == len(self.nodes):
            self._check_any_joins(order)

    def _check_nodes(self) -> None:
        for node in self.graph.nodes:
            if node.id in self.nodes:
                self.issues.add(
                    'error',
                    'duplicate_node_id',
                    f'Two steps have the id {node.id!r}',
                    node_id=node.id,
                )
                continue
            self.nodes[node.id] = node
            self.parents[node.id] = []
            self.children[node.id] = []
            if node.key in self.by_key:
                self.issues.add(
                    'error',
                    'duplicate_key',
                    f'Two steps have the key {node.key!r}',
                    node_id=node.id,
                )
            self.by_key.setdefault(node.key, node.id)
            step = registry.get(node.type)
            if step is None:
                self.issues.add(
                    'error',
                    'unknown_type',
                    f'{node.title}: unknown step type {node.type!r}',
                    node_id=node.id,
                )
                self.ports[node.id] = 1
                continue
            _check_params(node, self.issues)
            self.ports[node.id] = len(step.ports_for(node.params))
            if step.trigger:
                self.triggers.add(node.id)
        if not self.triggers:
            self.issues.add(
                'error', 'no_trigger', 'The workflow has no trigger'
            )

    def _check_edges(self) -> None:
        seen: set[tuple[str, int, str]] = set()
        for index, edge in enumerate(self.graph.edges):
            identity = (edge.source, edge.port, edge.target)
            if identity in seen:
                self.issues.add(
                    'error',
                    'duplicate_edge',
                    'The same connection is in the graph more than once',
                    edge_index=index,
                )
                continue
            seen.add(identity)
            if edge.source not in self.nodes or edge.target not in self.nodes:
                self.issues.add(
                    'error',
                    'unknown_node',
                    'The connection names a step that does not exist',
                    edge_index=index,
                )
                continue
            if edge.target in self.triggers:
                self.issues.add(
                    'error',
                    'edge_into_trigger',
                    f'{self.nodes[edge.target].title} is a trigger and '
                    'cannot have an input',
                    node_id=edge.target,
                    edge_index=index,
                )
            if edge.port >= self.ports[edge.source]:
                self.issues.add(
                    'error',
                    'port_out_of_range',
                    f'{self.nodes[edge.source].title} has no output '
                    f'{edge.port}',
                    node_id=edge.source,
                    edge_index=index,
                )
            self.parents[edge.target].append(index)
            self.children[edge.source].append(index)

    def _check_cycles(self) -> list[str]:
        """Return the nodes in topological order.

        Kahn's algorithm: the nodes that it cannot order are on a cycle,
        or after one.
        """
        pending = {n: len(self.parents[n]) for n in self.nodes}
        order = [n for n, count in pending.items() if count == 0]
        for node_id in order:
            for index in self.children[node_id]:
                target = self.graph.edges[index].target
                pending[target] -= 1
                if pending[target] == 0:
                    order.append(target)
        for node_id in self.nodes.keys() - set(order):
            self.issues.add(
                'error',
                'cycle',
                f'{self.nodes[node_id].title} is on or after a cycle',
                node_id=node_id,
            )
        return order

    def _check_for_each(self) -> None:
        """Check the bodies of the ``for_each`` nodes.

        A body is entered only through its ``Each`` port, holds no other
        ``for_each`` node, and its item rows (``<node id>.<index>``)
        cannot have the id of another node.
        """
        found = walk.bodies(self.graph)
        if not found:
            return
        for node in self.nodes.values():
            if node.key in for_each.ITEM_SCOPE:
                self.issues.add(
                    'error',
                    'reserved_key',
                    f'{node.title}: the key {node.key!r} is the name of '
                    'the item of a For each step',
                    node_id=node.id,
                )
        for loop_id, body in found.items():
            members = set(body)
            self.in_body |= members
            for node_id in body:
                node = self.nodes[node_id]
                if node.type == for_each.STEP.type:
                    self.issues.add(
                        'error',
                        'nested_for_each',
                        f'{node.title}: a For each step cannot be inside '
                        'another one',
                        node_id=node_id,
                    )
                for index in self.parents[node_id]:
                    edge = self.graph.edges[index]
                    if edge.source in members or (
                        edge.source == loop_id and edge.port == for_each.EACH
                    ):
                        continue
                    self.issues.add(
                        'error',
                        'for_each_body_entry',
                        f'{node.title} runs once per item of '
                        f'{self.nodes[loop_id].title}, so only its Each '
                        'port and the steps after it can lead to it',
                        node_id=node_id,
                        edge_index=index,
                    )
            self._check_item_ids([loop_id, *body])

    def _check_item_ids(self, node_ids: list[str]) -> None:
        """Report a node whose id is that of an item row of ``node_ids``."""
        members = set(node_ids)
        for other in self.nodes:
            try:
                node_id, _ = walk.item_of(other, members)
            except ValueError:
                continue
            self.issues.add(
                'error',
                'item_id_conflict',
                f'The id {other!r} is taken by the item steps of '
                f'{self.nodes[node_id].title}',
                node_id=other,
            )

    def _ancestors(self, node_id: str) -> set[str]:
        seen: set[str] = set()
        stack = [node_id]
        while stack:
            for index in self.parents[stack.pop()]:
                source = self.graph.edges[index].source
                if source not in seen:
                    seen.add(source)
                    stack.append(source)
        return seen

    def _check_reachability_and_references(self) -> None:
        for node_id, node in self.nodes.items():
            ancestors = self._ancestors(node_id)
            if node_id not in self.triggers and not ancestors & self.triggers:
                self.issues.add(
                    'error',
                    'unreachable',
                    f'{node.title} cannot be reached from a trigger',
                    node_id=node_id,
                )
            try:
                names = _references(_renderable(node))
            except jinja2.TemplateSyntaxError as e:
                self.issues.add(
                    'error',
                    'invalid_template',
                    f'{node.title}: {e.message}',
                    node_id=node_id,
                )
                continue
            scope = {TRIGGER_SCOPE}
            if node_id in self.in_body:
                scope |= for_each.ITEM_SCOPE
            for name in sorted(names - scope):
                if self.by_key.get(name) not in ancestors:
                    self.issues.add(
                        'error',
                        'unknown_reference',
                        f'{node.title}: {name!r} is not a step before '
                        'this one',
                        node_id=node_id,
                    )
            self._check_step_fields(node, ancestors, scope)
            self._check_result_fields(node)
            self._check_condition_types(node)

    def _check_step_fields(
        self, node: graph.Node, ancestors: set[str], scope: set[str]
    ) -> None:
        """Report a reference to a field that a step's output lacks.

        Only the first name after the step key is checked: what is
        under it can be open-ended, such as the ``result`` of an agent.
        """
        reported: set[str] = set()
        for path in _attribute_paths(_renderable(node)):
            source_id = self.by_key.get(path[0])
            if (
                path[0] in scope
                or source_id not in ancestors
                or path[1] in agent_step.RESERVED_NAMES
            ):
                continue
            source = self.nodes[source_id]
            fields = _top_fields(source)
            reference = '.'.join(path[:2])
            if fields is None or path[1] in fields or reference in reported:
                continue
            reported.add(reference)
            self.issues.add(
                'error',
                'unknown_output_field',
                f'{node.title}: {{{{ {reference} }}}} names no output of '
                f'{source.title} ({source.type}). Its outputs are '
                f'{", ".join(sorted(set(fields)))}',
                node_id=node.id,
            )

    def _check_result_fields(self, node: graph.Node) -> None:
        """Report a reference to a result field that a step lacks."""
        reported: set[str] = set()
        for path in _attribute_paths(_renderable(node)):
            source_id = self.by_key.get(path[0])
            if len(path) < 3 or path[1] != 'result' or source_id is None:
                continue
            fields = _output_fields(self.nodes[source_id])
            missing = (
                None
                if fields is None
                else agent_step.unknown_field(fields, path[2:])
            )
            reference = '.'.join(path)
            if missing is None or reference in reported:
                continue
            reported.add(reference)
            self.issues.add(
                'error',
                'unknown_output_field',
                f'{node.title}: {path[0]}.result has no field {missing!r}',
                node_id=node.id,
            )

    def _reference_types(self, value: typing.Any) -> set[str]:
        """Return the JSON types of a value that is one reference.

        Empty when the value is not one reference to a step output
        with a known type.
        """
        text = value if isinstance(value, str) else ''
        whole = graph.WHOLE_REFERENCE.match(text)
        path = whole.group(1).split('.') if whole else []
        source_id = self.by_key.get(path[0]) if len(path) > 1 else None
        if source_id is None:
            return set()
        source = self.nodes[source_id]
        fields = _output_fields(source)
        if fields is not None and len(path) > 2 and path[1] == 'result':
            found = agent_step.field_type(fields, path[2:])
            return {found} if found else set()
        step = registry.get(source.type)
        schema = step.output.model_json_schema() if step else {}
        properties: dict[str, typing.Any] = schema.get('properties', {})
        if len(path) != 2 or path[1] not in properties:
            return set()
        return _schema_types(properties[path[1]])

    def _check_condition_types(self, node: graph.Node) -> None:
        """Warn about a reference whose type an operator cannot use."""
        for name, row in _conditions(node):
            sides: list[tuple[condition.Side, typing.Any]] = [('a', row.a)]
            if row.operator not in condition.UNARY:
                sides.append(('b', row.b))
            for side, value in sides:
                types = self._reference_types(value)
                needs = condition.mismatch(row.operator, side, types)
                if needs is None:
                    continue
                self.issues.add(
                    'warning',
                    'condition_type_mismatch',
                    f'{node.title}: {name}: {value} is '
                    f'{" or ".join(sorted(types))}, and {row.operator} '
                    f'needs {needs} as {side}',
                    node_id=node.id,
                )

    def _check_any_joins(self, order: list[str]) -> None:
        """Warn about ``any`` joins whose inputs can both arrive in a run.

        For each edge, this finds the branches that every path from a
        trigger to the edge takes. Two edges are exclusive when they
        need different ports of one branching node, or different
        triggers.

        ponytail: conservative. It does not see exclusion that holds
        only because of conditions inside a model prompt or the data,
        so it can warn about a join that never gets two inputs.
        """
        edge_branches: dict[int, frozenset[_Branch]] = {}
        for node_id in order:
            incoming = [edge_branches[i] for i in self.parents[node_id]]
            required: frozenset[_Branch] = (
                frozenset.intersection(*incoming)
                if incoming
                else frozenset({('', node_id)})
            )
            for index in self.children[node_id]:
                port = str(self.graph.edges[index].port)
                edge_branches[index] = (
                    required | {(node_id, port)}
                    if self.ports[node_id] > 1
                    else required
                )
            node = self.nodes[node_id]
            if node.join == 'any' and any(
                not _exclusive(a, b)
                for (a, _), (_, b) in itertools.combinations(
                    [(_by_node(i), i) for i in incoming], 2
                )
            ):
                self.issues.add(
                    'warning',
                    'any_join_overlap',
                    f'{node.title} can get more than one input in a run; '
                    'it runs on the first and ignores the rest',
                    node_id=node_id,
                )
