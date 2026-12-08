# Moved from imbi-automations (ADR 0029): typed for mypy, not yet for
# basedpyright.
# pyright: reportOperatorIssue=false, reportOptionalSubscript=false
import collections
import logging
import typing

LOGGER = logging.getLogger(__name__)


class Tracker:
    _instance: typing.Self

    def __init__(self) -> None:
        self.counter = collections.Counter()

    @classmethod
    def get_instance(cls) -> typing.Self:
        if not hasattr(cls, '_instance') or not cls._instance:
            cls._instance = cls()
        return cls._instance

    def incr(self, key: str, value: int = 1) -> None:
        self.counter[key] += value
