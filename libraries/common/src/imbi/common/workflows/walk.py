"""The order of the steps of a run (ADR 0021, Execution).

The engine and the test run share this walk. It reads the status and
the chosen port of each node, and returns the steps that can run and
the steps that cannot run any more.

- An edge is active when its source took the port of the edge, and
  inactive when its source is finished and took another port, or none.
- A step whose incoming edges are all inactive is ``skipped``.
- An ``any`` join is ready at its first active edge. An ``all`` join is
  ready when no edge waits and at least one edge is active.

A ``for_each`` step runs its body, the steps after its ``Each`` port,
once per item. Each item has its own step rows, ``<node id>.<index>``.
:func:`expand` gives :func:`advance` a graph with a copy of the body per
item, so the walk itself does not change.
"""

import typing
from collections import abc

from imbi.common.workflows import graph
from imbi.common.workflows.registry import for_each

Status = typing.Literal[
    'pending', 'running', 'succeeded', 'failed', 'skipped', 'cancelled'
]

TERMINAL: frozenset[str] = frozenset(
    {'succeeded', 'failed', 'skipped', 'cancelled'}
)


def order(wf_graph: graph.Graph) -> list[str]:
    """Return the node ids in topological order.

    Ties keep the order of ``wf_graph.nodes``. Nodes on a cycle are not
    in the result; activation refuses a graph with a cycle.
    """
    pending = {n.id: 0 for n in wf_graph.nodes}
    for edge in wf_graph.edges:
        if edge.target in pending:
            pending[edge.target] += 1
    result = [n for n, count in pending.items() if count == 0]
    for node_id in result:
        for edge in wf_graph.edges:
            if edge.source == node_id and edge.target in pending:
                pending[edge.target] -= 1
                if pending[edge.target] == 0:
                    result.append(edge.target)
    return result


def _edge_state(
    edge: graph.Edge, status: dict[str, str], ports: dict[str, int | None]
) -> typing.Literal['active', 'inactive', 'waiting']:
    if status.get(edge.source) not in TERMINAL:
        return 'waiting'
    return 'active' if ports.get(edge.source) == edge.port else 'inactive'


def advance(
    wf_graph: graph.Graph,
    status: dict[str, str],
    ports: dict[str, int | None],
) -> tuple[list[str], list[str]]:
    """Return the ready steps and the steps that become ``skipped``.

    ``status`` is changed in place for the skipped steps. A pending node
    with no incoming edge is a trigger that did not start the run; the
    caller marks those ``skipped`` when the run starts.
    """
    nodes = order(wf_graph)
    parents: dict[str, list[graph.Edge]] = {n: [] for n in nodes}
    for edge in wf_graph.edges:
        if edge.target in parents:
            parents[edge.target].append(edge)
    joins = {n.id: n.join for n in wf_graph.nodes}
    skipped: list[str] = []
    ready: list[str] = []
    # Topological order: a skip reaches every step after it in one pass.
    for node_id in nodes:
        if status.get(node_id) != 'pending' or not parents[node_id]:
            continue
        states = [_edge_state(e, status, ports) for e in parents[node_id]]
        if all(s == 'inactive' for s in states):
            status[node_id] = 'skipped'
            skipped.append(node_id)
        elif 'active' in states and (
            joins[node_id] == 'any' or 'waiting' not in states
        ):
            ready.append(node_id)
    return ready, skipped


def bodies(wf_graph: graph.Graph) -> dict[str, list[str]]:
    """Return the body of each ``for_each`` node, by its id.

    The body is every node reachable from the node's ``Each`` port, in
    the order of ``wf_graph.nodes``.
    """
    children: dict[str, list[str]] = {}
    for edge in wf_graph.edges:
        children.setdefault(edge.source, []).append(edge.target)
    found: dict[str, list[str]] = {}
    for node in wf_graph.nodes:
        if node.type != for_each.STEP.type:
            continue
        stack = [
            e.target
            for e in wf_graph.edges
            if e.source == node.id and e.port == for_each.EACH
        ]
        seen: set[str] = set()
        while stack:
            node_id = stack.pop()
            if node_id not in seen and node_id != node.id:
                seen.add(node_id)
                stack.extend(children.get(node_id, []))
        found[node.id] = [n.id for n in wf_graph.nodes if n.id in seen]
    return found


def item_id(node_id: str, index: int) -> str:
    """Return the id of the step row of a body node for one item."""
    return f'{node_id}.{index}'


def item_of(row_id: str, body: abc.Container[str]) -> tuple[str, int]:
    """Return the body node and the item index of an item row.

    Raises:
        ValueError: ``row_id`` is not the row of a node in ``body``.

    """
    node_id, dot, index = row_id.rpartition('.')
    if not dot or not index.isdigit() or node_id not in body:
        raise ValueError(row_id)
    return node_id, int(index)


def node_of(row_id: str, wf_graph: graph.Graph) -> str:
    """Return the graph node of a step row: itself, or the body node of
    an item row."""
    ids = {n.id for n in wf_graph.nodes}
    if row_id in ids:
        return row_id
    try:
        return item_of(row_id, ids)[0]
    except ValueError:
        return row_id


def item_done(
    body: list[str], index: int, status: abc.Mapping[str, str]
) -> bool:
    """Return whether every body step of an item is finished."""
    return all(status.get(item_id(n, index)) in TERMINAL for n in body)


def indexes(body: list[str], status: abc.Mapping[str, str]) -> list[int]:
    """Return the items that have step rows, in order."""
    found: set[int] = set()
    members = set(body)
    for row_id in status:
        try:
            found.add(item_of(row_id, members)[1])
        except ValueError:
            continue
    return sorted(found)


def expand(
    wf_graph: graph.Graph,
    status: dict[str, str],
    ports: dict[str, int | None],
) -> tuple[graph.Graph, dict[str, str], dict[str, int | None]]:
    """Return the graph, status, and ports to pass to :func:`advance`.

    ``status`` and ``ports`` are by step row. The body nodes are left
    out, and each item with rows gets a copy of the body. A gate node
    ``<for_each id>.<index>`` takes the place of the ``Each`` port for
    the item: it is open, and its edges active, while the ``for_each``
    step runs and fewer than ``concurrency`` items before it are open.
    The ``for_each`` step itself stays ``running`` until the engine
    finishes it, so its ``Done`` and ``Failed`` edges wait.
    """
    found = bodies(wf_graph)
    if not found:
        return wf_graph, status, ports
    in_body = {n for body in found.values() for n in body}
    nodes = [n for n in wf_graph.nodes if n.id not in in_body]
    edges = [e for e in wf_graph.edges if e.target not in in_body]
    status, ports = dict(status), dict(ports)
    by_id = {n.id: n for n in wf_graph.nodes}
    for loop_id, body in found.items():
        members = set(body)
        limit: typing.Any = by_id[loop_id].params.get('concurrency', 1)
        limit = limit if isinstance(limit, int) and limit > 0 else 1
        open_items = 0
        for index in indexes(body, status):
            gate = item_id(loop_id, index)
            nodes.append(by_id[loop_id].model_copy(update={'id': gate}))
            gate_open = status.get(loop_id) == 'running' and open_items < limit
            status[gate] = 'succeeded' if gate_open else 'pending'
            ports[gate] = 0
            if not item_done(body, index, status):
                open_items += 1
            nodes += [
                by_id[n].model_copy(update={'id': item_id(n, index)})
                for n in body
            ]
            for edge in wf_graph.edges:
                if edge.target not in members:
                    continue
                if edge.source == loop_id and edge.port == for_each.EACH:
                    source = gate
                elif edge.source in members:
                    source = item_id(edge.source, index)
                else:
                    continue
                edges.append(
                    graph.Edge(
                        source=source,
                        port=0 if source == gate else edge.port,
                        target=item_id(edge.target, index),
                    )
                )
    return graph.Graph(nodes=nodes, edges=edges), status, ports
