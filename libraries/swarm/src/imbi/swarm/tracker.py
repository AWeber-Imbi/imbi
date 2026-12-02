# Moved from imbi-automations (ADR 0029): typed for mypy, not yet for
# basedpyright.
# pyright: reportOperatorIssue=false, reportOptionalSubscript=false
# ruff: noqa: TC002
import collections
import logging
import typing

from claude_agent_sdk import types

LOGGER = logging.getLogger(__name__)


class Tracker:
    _instance: typing.Self

    def __init__(self) -> None:
        self.counter = collections.Counter()
        self.claude = collections.Counter()

    @classmethod
    def get_instance(cls) -> typing.Self:
        if not hasattr(cls, '_instance') or not cls._instance:
            cls._instance = cls()
        return cls._instance

    def add_claude_run(self, result: types.ResultMessage) -> None:
        # The SDK can leave the cost and usage unset (for example after
        # an error), so count what is present.
        if hasattr(result, 'subtype'):
            self.claude[f'subtype_{result.subtype}'] += 1
        self.claude['duration_ms'] += result.duration_ms
        self.claude['duration_api_ms'] += result.duration_api_ms
        self.claude['num_turns'] += result.num_turns
        self.claude['total_cost_usd'] += result.total_cost_usd or 0
        usage = result.usage or {}
        for key, value in (usage.get('cache_creation') or {}).items():
            self.claude[f'cache_creation_{key}'] += value
        for key in (
            'cache_creation_input_tokens',
            'cache_read_input_tokens',
            'input_tokens',
            'output_tokens',
        ):
            self.claude[key] += usage.get(key) or 0
        if usage.get('service_tier'):
            self.claude[f'service_tier_{usage["service_tier"]}'] += 1
        for key, value in (usage.get('server_tool_use') or {}).items():
            self.claude[f'cserver_tool_use_{key}'] += value

    def incr(self, key: str, value: int = 1) -> None:
        self.counter[key] += value
