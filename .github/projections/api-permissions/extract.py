"""Extractor for the "api-permissions" projection.

Maps each imbi-api route to the permissions it requires, and each
permission to its resource (the part before the colon). Reads the
FastAPI decorators and `permissions.require_permission(...)` /
`require_any_permission(...)` / `require_admin` dependencies with `ast`
(following module-level aliases such as `GrantRead = Annotated[...]`);
it does not import the app. A route's requirements include its router's
dependencies, the `dependencies=` of each `include_router` that mounts the
router, and those of the parent routers. A route path is the router's own
prefix plus the decorator path. A route keeps its requirements separately
for each mount, keyed by the prefixes of the mount chain, because one
router can be mounted with different dependencies. Each route also lists
the `Depends(...)` targets it uses (or the mount's dependency expression),
so a route that checks no permission shows how it is guarded instead.
"""

import ast
import pathlib
import typing

from projections import request, result

if typing.TYPE_CHECKING:
    import collections.abc

API = 'apps/api/src/imbi/api'
METHODS = {'get', 'post', 'put', 'patch', 'delete'}
PERM_CALLS = {'require_permission', 'require_any_permission'}


type Aliases = dict[str, ast.expr]


def call_name(node: ast.Call) -> str:
    func = node.func
    return (
        func.attr
        if isinstance(func, ast.Attribute)
        else getattr(func, 'id', '')
    )


def dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Attribute):
        return f'{dotted(node.value)}.{node.attr}'
    if isinstance(node, ast.Call):
        return dotted(node.func) + '()'
    return getattr(node, 'id', '?')


def expand(
    node: ast.AST, aliases: Aliases, seen: tuple[str, ...] = ()
) -> collections.abc.Iterator[ast.AST]:
    """Yield every node under node, following module-level aliases."""
    for sub in ast.walk(node):
        yield sub
        if (
            isinstance(sub, ast.Name)
            and sub.id in aliases
            and sub.id not in seen
        ):
            yield from expand(aliases[sub.id], aliases, (*seen, sub.id))


def required(
    nodes: list[ast.AST], aliases: Aliases
) -> tuple[set[str], bool, set[str]]:
    """Return (permissions, dynamic, guards) found under the nodes."""
    perms, dynamic, guards = set(), False, set()
    for sub in (s for node in nodes for s in expand(node, aliases)):
        name = call_name(sub) if isinstance(sub, ast.Call) else None
        if name in ('Depends', 'Security') and sub.args:
            guards.add(dotted(sub.args[0]).split('(')[0])
        if name in PERM_CALLS:
            literals = [
                a.value
                for a in sub.args
                if isinstance(a, ast.Constant) and isinstance(a.value, str)
            ]
            perms.update(literals)
            dynamic |= len(literals) < len(sub.args) or not sub.args
        elif getattr(sub, 'attr', getattr(sub, 'id', None)) == 'require_admin':
            perms.add('admin')
    return perms, dynamic, guards


def kwarg(call: ast.Call, name: str) -> ast.expr | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


# A scoped workspace is not a git checkout, and API holds no ignored .py.
ROOT = pathlib.Path(request.root)


def imported_module(module: str, node: ast.ImportFrom) -> str:
    """Return the module path (relative to API) that `node` imports from."""
    if node.level:
        package = module.split('/')[: -node.level]
        return '/'.join([*package, *(node.module or '').split('.')])
    return (node.module or '').removeprefix('imbi.api.').replace('.', '/')


# Pass 1: each module's aliases and the routers it defines.
modules = {}  # module -> (rel, tree, aliases)
routers = {}  # (module, variable) -> (prefix, router-level dependencies)
for source in sorted(ROOT.glob(f'{API}/**/*.py')):
    rel = source.relative_to(ROOT).as_posix()
    module = rel.removeprefix(API + '/').removesuffix('.py')
    tree = ast.parse(source.read_text(), rel)
    aliases = {}  # module-level name -> value
    for node in tree.body:
        match node:
            case ast.Assign(targets=[ast.Name(id=name)], value=value):
                aliases[name] = value
            case ast.AnnAssign(target=ast.Name(id=name), value=value) if value:
                aliases[name] = value
            case ast.TypeAlias(name=ast.Name(id=name), value=value):
                aliases[name] = value

    modules[module] = (rel, tree, aliases)
    for name, value in aliases.items():
        if isinstance(value, ast.Call) and call_name(value) == 'APIRouter':
            prefix = kwarg(value, 'prefix')
            deps = kwarg(value, 'dependencies')
            routers[module, name] = (
                prefix.value if isinstance(prefix, ast.Constant) else '',
                [deps] if deps else [],
            )

# Pass 2: the routers each module can name (its own and imported ones),
# and where each router is mounted with `parent.include_router(child)`.
visible = {}  # module -> {name: (module, variable)}
for module, (_rel, tree, _aliases) in modules.items():
    names = visible[module] = {
        var: (mod, var) for mod, var in routers if mod == module
    }
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            origin = imported_module(module, node)
            for name in node.names:
                if (origin, name.name) in routers:
                    names[name.asname or name.name] = (origin, name.name)

mounts = {}  # child router -> [(parent router or None, deps, module, prefix)]
for module, (_rel, tree, _aliases) in modules.items():
    names = visible[module]
    for node in tree.body:
        match node:
            case ast.Expr(
                value=ast.Call(
                    func=ast.Attribute(attr='include_router', value=parent),
                    args=[ast.Name(id=child), *_],
                ) as call
            ) if child in names:
                parent_key = names.get(getattr(parent, 'id', None))
                prefix = kwarg(call, 'prefix')
                mounts.setdefault(names[child], []).append(
                    (
                        parent_key,
                        kwarg(call, 'dependencies'),
                        module,
                        prefix.value
                        if isinstance(prefix, ast.Constant)
                        else '',
                    )
                )

type Requirements = tuple[set[str], bool, set[str]]


def merge(a: Requirements, b: Requirements) -> Requirements:
    return a[0] | b[0], a[1] or b[1], a[2] | b[2]


def router_requirements(
    key: tuple[str, str], seen: tuple[tuple[str, str], ...] = ()
) -> dict[str, Requirements]:
    """Requirements of a router for each mount, keyed by mount prefixes.

    Each value holds the router's own requirements, the mount's and the
    parent mount's, so two mounts of one router stay separate.
    """
    own = required(routers[key][1], modules[key[0]][2])
    by_prefix = {}
    for parent, deps, where, prefix in mounts.get(key, []):
        found = (set(), False, set())
        if deps is not None:
            found = required([deps], modules[where][2])
            if not (found[0] or found[2]):  # e.g. `org_auth.PROJECT_MEMBER`
                found = (found[0], found[1], {dotted(deps)})
        parents = {'': (set(), False, set())}
        if parent is not None and parent not in seen:
            parents = router_requirements(parent, (*seen, key))
        for p_prefix, p_found in parents.items():
            label = p_prefix + prefix
            reqs = merge(own, merge(found, p_found))
            by_prefix[label] = merge(by_prefix.get(label, reqs), reqs)
    return by_prefix or {'': own}


inherited = {key: router_requirements(key) for key in routers}

# Pass 3: the routes.
entities, relationships = {}, {}
for module, (_rel, tree, aliases) in modules.items():
    names = visible[module]
    for node in tree.body:  # every route handler is module-level
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for deco in node.decorator_list:
            if not (
                isinstance(deco, ast.Call)
                and isinstance(deco.func, ast.Attribute)
                and deco.func.attr in METHODS
                and isinstance(deco.func.value, ast.Name)
                and deco.func.value.id in names
                and deco.args
                and isinstance(deco.args[0], ast.Constant)
            ):
                continue
            home, router = names[deco.func.value.id]
            prefix = routers[home, router][0]
            method = deco.func.attr.upper()
            path = prefix + deco.args[0].value
            route_reqs = required([node.args, deco], aliases)
            by_mount = {
                label: merge(route_reqs, reqs)
                for label, reqs in inherited[home, router].items()
            }
            perms = set().union(*(reqs[0] for reqs in by_mount.values()))
            # ponytail: one entity per router, not per route; the graph
            # renderer shows at most 500 entities and there are ~600 routes.
            router_id = f'router:{home}.{router}'
            entity = entities.setdefault(
                router_id,
                {
                    'kind': 'router',
                    'label': f'{router} ({prefix or "/"})',
                    'data': {'module': home, 'prefix': prefix, 'routes': {}},
                    'evidence': [{'kind': 'file', 'source': modules[home][0]}],
                },
            )
            entity['data']['routes'][f'{method} {path}'] = {
                'handler': f'{module}.{node.name}',
                'mounts': {
                    label: {
                        'permissions': sorted(m_perms),
                        'dynamicPermission': m_dyn,
                        'guards': sorted(m_guards),
                    }
                    for label, (m_perms, m_dyn, m_guards) in sorted(
                        by_mount.items()
                    )
                },
            }
            for perm in perms:
                resource = perm.split(':', 1)[0]
                entities.setdefault(
                    f'resource:{resource}',
                    {'kind': 'resource', 'label': resource, 'data': {}},
                )
                entities.setdefault(
                    f'permission:{perm}',
                    {'kind': 'permission', 'label': perm, 'data': {}},
                )
                relationships[f'of:{perm}'] = {
                    'kind': 'belongs-to',
                    'from': f'permission:{perm}',
                    'to': f'resource:{resource}',
                }
                relationships[f'requires:{router_id}->{perm}'] = {
                    'kind': 'requires',
                    'from': router_id,
                    'to': f'permission:{perm}',
                }

# Application-level dependencies (`FastAPI(dependencies=[...])`) apply to
# every route. They are one entity, not a copy on each route.
for module, (rel, tree, aliases) in modules.items():
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and call_name(node) == 'FastAPI'
            and (deps := kwarg(node, 'dependencies')) is not None
        ):
            continue
        perms, dyn, guards = required([deps], aliases)
        app_id = f'application:{module}'
        entities[app_id] = {
            'kind': 'application',
            'label': f'FastAPI app ({module})',
            'data': {
                'permissions': sorted(perms),
                'dynamicPermission': dyn,
                'guards': sorted(guards),
            },
            'evidence': [
                {
                    'kind': 'file',
                    'source': rel,
                    'location': {'line': node.lineno},
                }
            ],
        }

result(entities=entities, relationships=relationships)
