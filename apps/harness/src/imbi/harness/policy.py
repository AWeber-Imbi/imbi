"""The tool policy of a task (plan section 6.5).

The runner applies it in a ``PreToolUse`` hook, for every tool call,
before the CLI's own permission check (``dontAsk`` with the allowed
tools). :func:`check` is the part that needs no I/O:

1. A built-in tool must be in the allowed tools of the merged
   configuration; its ``builtin.<tool>`` tool map entry, if any,
   applies to it. An MCP tool ``mcp__<server>__<tool>`` must be in the
   agent's tool map as ``<server>.<tool>``; the harness's own tools of
   the ``imbi`` server are always configured.
2. A tool that declares an ``environment`` argument is refused for an
   environment that its ``environments`` limit does not list. This
   comes before the approval: a person is never asked about a call
   that is refused anyway.
3. A tool needs approval when its ``approval`` is set, or when the
   task origin is not a person and the tool is in ``approval_tools``.
4. A tool with a ``rate_limit`` is counted by imbi-api after the
   approval.
"""

import dataclasses
import typing

#: The tools of the in-process ``imbi`` MCP server.
HARNESS_TOOLS = frozenset(
    {
        'add_link',
        'attach_project',
        'create_child_task',
        'create_child_tasks',
        'detach_project',
        'hand_off',
        'memory',
        'report_outcome',
        'request_input',
        'run_with_secret',
    }
)

#: The model must always be able to report the outcome of its task: no
#: deny rule, approval, or rate limit applies to it.
REPORT_OUTCOME = 'mcp__imbi__report_outcome'
#: The CLI's own tool that returns the structured output of a task
#: with an output schema. The task fails without it, so the same holds.
STRUCTURED_OUTPUT = 'StructuredOutput'


@dataclasses.dataclass(frozen=True)
class Check:
    #: The reason slug when the call is refused.
    deny: str | None = None
    approval: bool = False
    #: The tool key that imbi-api counts against its rate limit.
    rate_key: str | None = None
    #: How many times imbi-api counts the call: one for each child task
    #: of ``create_child_tasks``.
    rate_units: int = 1


#: CLI server names whose tool map key uses another server name: the
#: Imbi relay is ``imbi_api`` for the CLI (the harness's own server is
#: ``imbi``) and ``imbi`` in the agent tool catalog (plan P7).
_KEY_SERVER = {'imbi_api': 'imbi'}


def tool_key(name: str) -> str | None:
    """``mcp__<server>__<tool>`` to ``<server>.<tool>``; ``None`` for a
    built-in tool."""
    if not name.startswith('mcp__'):
        return None
    server, _, tool = name.removeprefix('mcp__').partition('__')
    return f'{_KEY_SERVER.get(server, server)}.{tool}'


#: Earlier CLI names of built-in tools: an organization rule with one
#: of them applies to the tool. Keep in step with ``aliases`` in
#: ``OPT_IN_BUILTIN_TOOLS`` of imbi-common, which the harness does not
#: depend on.
_BUILTIN_ALIASES: dict[str, frozenset[str]] = {'Agent': frozenset({'Task'})}

#: The batch tool is ``create_child_task`` for each item: the tool map
#: entry and the ``approval_tools`` rules of that tool apply to it.
CHILD_TASKS = 'mcp__imbi__create_child_tasks'
_CHILD_TASK = 'mcp__imbi__create_child_task'


def builtin_key(name: str) -> str:
    """The tool map key of the built-in tool ``name``."""
    return f'builtin.{name}'


def _rule_names(name: str, key: str | None, plugin: str | None) -> set[str]:
    """The names that an ``approval_tools`` rule can give the tool."""
    names = {name, *_BUILTIN_ALIASES.get(name, ())}
    return names | {value for value in (key, plugin) if value is not None}


def _plugin_server(name: str, plugin_servers: list[str]) -> str | None:
    """The plugin MCP server rule that ``name`` is a tool of, if any."""
    return next(
        (rule for rule in plugin_servers if name.startswith(f'{rule}__')),
        None,
    )


def check(  # noqa: PLR0913 - keyword-only inputs
    name: str,
    arguments: dict[str, typing.Any],
    *,
    allowed: list[str],
    tool_map: dict[str, typing.Any],
    approval_tools: list[str],
    automation: bool,
    plugin_servers: list[str] | None = None,
) -> Check:
    if name in (REPORT_OUTCOME, STRUCTURED_OUTPUT):
        return Check()
    batch = name == CHILD_TASKS
    if batch:
        name = _CHILD_TASK
    key = tool_key(name)
    # A plugin that is on allows its MCP servers' tools (#445); a tool
    # map entry, if one matches, still applies.
    plugin = _plugin_server(name, plugin_servers or [])
    config: dict[str, typing.Any] = {}
    if name.removeprefix('mcp__imbi_api__') in HARNESS_TOOLS:
        # A relayed tool never takes a harness tool's name or config.
        return Check(deny='tool_not_configured')
    if key is None:
        if name not in allowed:
            return Check(deny='tool_not_allowed')
        # An opt-in built-in tool (Skill, Agent) has a tool map entry:
        # its approval and rate limit apply as for an MCP tool.
        key = builtin_key(name)
        config = tool_map.get(key) or {}
    elif key in tool_map:
        config = tool_map[key] or {}
    elif plugin is None and key.removeprefix('imbi.') not in HARNESS_TOOLS:
        return Check(deny='tool_not_configured')
    environments = config.get('environments')
    if (
        environments is not None
        and 'environment' in arguments
        and arguments['environment'] not in environments
    ):
        return Check(deny='environment_not_allowed')
    rules = _rule_names(name, key, plugin)
    tasks = arguments.get('tasks')
    if batch:
        rules |= {CHILD_TASKS, 'imbi.create_child_tasks'}
    return Check(
        approval=bool(config.get('approval'))
        or (automation and bool(rules & set(approval_tools))),
        rate_key=key if config.get('rate_limit') else None,
        rate_units=(
            (
                len(typing.cast('list[object]', tasks))
                if isinstance(tasks, list)
                else 0
            )
            if batch
            else 1
        ),
    )
