"""For each: run the steps after the ``Each`` port once per item of a list.

The steps reachable from the ``Each`` port are the body. The engine
runs the body once per item, one item after another, and then takes
``Done``, or ``Failed`` when an item failed. Each item has its own step
rows, ``<node id>.<index>`` (:mod:`imbi.common.workflows.walk`).
"""

import typing

import pydantic

from imbi.common.workflows import step_type

#: The index of the port whose edges lead into the body.
EACH = 0
DONE = 1
FAILED = 2

#: The names that the steps of a body can reference for their item.
ITEM_SCOPE = frozenset({'item', 'index'})

#: The most items a step can take. The engine reads every step row of
#: a run on each pass, so the rows of one run must stay few.
MAX_ITEMS = 100


class Params(pydantic.BaseModel):
    items: str = pydantic.Field(
        pattern=(
            r'^\{\{\s*[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)*\s*\}\}$'
        ),
        description=(
            'One reference to a list, such as {{ find.result.items }}. '
            'The steps after Each get {{ item }} and {{ index }}.'
        ),
    )
    max_items: int = pydantic.Field(
        default=50,
        ge=1,
        le=MAX_ITEMS,
        description='The step fails with too_many_items past this.',
    )
    concurrency: int = pydantic.Field(
        default=1,
        ge=1,
        le=1,
        description=(
            'Items that run at once. Only 1: the engine runs one step '
            'of a run at a time.'
        ),
    )


class ItemResult(pydantic.BaseModel):
    index: int
    item: typing.Any
    status: typing.Literal['succeeded', 'failed']
    #: The output of each body step that ran for the item, by key.
    outputs: dict[str, typing.Any]


class Output(pydantic.BaseModel):
    results: list[ItemResult]


STEP = step_type.StepType(
    type='for_each',
    category='logic',
    label='For each',
    description=(
        'Runs the steps after Each once per item of a list, then takes '
        'Done, or Failed when an item failed.'
    ),
    params=Params,
    output=Output,
    sample_output={
        'results': [
            {'index': 0, 'item': 'T-1', 'status': 'succeeded', 'outputs': {}}
        ]
    },
    ports=('Each', 'Done', 'Failed'),
    # The body steps have their own timeouts; the run has its max run
    # time.
    timeout_seconds=None,
)
