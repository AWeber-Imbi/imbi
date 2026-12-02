"""Extractor for the "api-permissions" projection.

Maps each imbi-api route to the permissions it requires, and each
permission to its resource (the part before the colon). Reads the
FastAPI decorators and `permissions.require_permission(...)` /
`require_any_permission(...)` / `require_admin` dependencies with `ast`
(following module-level aliases such as `GrantRead = Annotated[...]`);
it does not import the app. A route path is the router's own prefix plus
the decorator path: mount prefixes added by `include_router` are not
resolved. Each route also lists the `Depends(...)` targets it uses, so a
route that checks no permission shows how it is guarded instead.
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

# Pass 2: the routes, on the module's own routers and on imported ones.
entities, relationships = {}, {}
for module, (_rel, tree, aliases) in modules.items():
    visible = {var: (mod, var) for mod, var in routers if mod == module}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            origin = imported_module(module, node)
            for name in node.names:
                if (origin, name.name) in routers:
                    visible[name.asname or name.name] = (origin, name.name)

    for node in tree.body:  # every route handler is module-level
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for deco in node.decorator_list:
            if not (
                isinstance(deco, ast.Call)
                and isinstance(deco.func, ast.Attribute)
                and deco.func.attr in METHODS
                and isinstance(deco.func.value, ast.Name)
                and deco.func.value.id in visible
                and deco.args
                and isinstance(deco.args[0], ast.Constant)
            ):
                continue
            home, router = visible[deco.func.value.id]
            prefix, router_deps = routers[home, router]
            method = deco.func.attr.upper()
            path = prefix + deco.args[0].value
            # Router-level dependencies resolve in the router's own module.
            perms, dyn, guards = required([node.args, deco], aliases)
            r_perms, r_dyn, r_guards = required(router_deps, modules[home][2])
            perms, dyn, guards = (
                perms | r_perms,
                dyn or r_dyn,
                guards | r_guards,
            )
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
                'permissions': sorted(perms),
                'dynamicPermission': dyn,
                'guards': sorted(guards),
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

result(entities=entities, relationships=relationships)
