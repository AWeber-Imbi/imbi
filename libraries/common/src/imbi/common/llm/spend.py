"""The cost of a model call, and the record of decision spend (ADR 0018).

The monthly spend cap of an AI model counts the cost of its calls
(:data:`imbi.common.llm.resolve.MONTH_SPEND_QUERY`). A TypeSafe decision
call has no row in ``ai_runtime.ai_model_calls``, so
:func:`record_decision` writes its cost to
``ai_runtime.decision_spend``. imbi-api creates that table.
"""

import decimal
import logging
import typing
import uuid

import psycopg

from imbi.common import graph, models, relational
from imbi.common.llm import prices

__all__ = ['TOKEN_PRICES', 'call_cost', 'record_decision', 'usage_cost']

LOGGER = logging.getLogger(__name__)

#: Each token count of a usage report, and the price column for it.
TOKEN_PRICES: tuple[tuple[str, str], ...] = (
    ('tokens_in', 'input_cost_per_million'),
    ('tokens_out', 'output_cost_per_million'),
    ('cache_read_tokens', 'cache_read_cost_per_million'),
    ('cache_write_tokens', 'cache_write_cost_per_million'),
    ('cache_write_1h_tokens', 'cache_write_1h_cost_per_million'),
)

#: The scale of the NUMERIC(14, 6) cost columns.
_COST_SCALE = decimal.Decimal('0.000001')


def usage_cost(
    counts: dict[str, int | None],
    prices: dict[str, decimal.Decimal | None] | None,
) -> decimal.Decimal | None:
    """Return the USD cost of a usage report, or ``None`` when unknown.

    The cost is unknown when no count was measured, when the model is not
    in the catalog (``prices`` is ``None``), or when a count above zero
    has no price. Unknown is never recorded as zero (N2). The
    ``cache_write_1h_tokens`` part of ``cache_write_tokens`` uses the
    1-hour write price; the remainder uses the 5-minute write price.
    When the model has no 1-hour price, all writes use the 5-minute
    price, so the cost still counts against the budget.
    """
    if prices is None or all(count is None for count in counts.values()):
        return None
    long_writes = counts['cache_write_1h_tokens'] or 0
    if prices['cache_write_1h_cost_per_million'] is None:
        long_writes = 0
    counts = {
        **counts,
        'cache_write_tokens': (counts['cache_write_tokens'] or 0)
        - long_writes,
        'cache_write_1h_tokens': long_writes,
    }
    total = decimal.Decimal(0)
    for count_column, price_column in TOKEN_PRICES:
        count = counts[count_column]
        if not count:
            continue
        price = prices[price_column]
        if price is None:
            return None
        total += count * price / 1_000_000
    return total.quantize(_COST_SCALE)


def call_cost(
    model: models.AIModel, usage: dict[str, typing.Any]
) -> decimal.Decimal | None:
    """Return the USD cost of one model call from the prices of
    ``model``, or ``None`` when the input or output count is unknown or
    a count is not an integer."""
    tokens_in = usage.get('input_tokens')
    tokens_out = usage.get('output_tokens')
    cache_read = usage.get('cache_read_tokens')
    # The cost is unknown when a count is unknown, not a subtotal.
    if not isinstance(tokens_in, int) or not isinstance(tokens_out, int):
        return None
    if cache_read is not None and not isinstance(cache_read, int):
        return None
    return usage_cost(
        {
            'tokens_in': tokens_in,
            'tokens_out': tokens_out,
            'cache_read_tokens': cache_read,
            'cache_write_tokens': None,
            'cache_write_1h_tokens': None,
        },
        {field: getattr(model, field) for field in prices.FIELDS},
    )


async def record_decision(
    db: graph.Graph,
    organization_id: str,
    model: models.AIModel,
    usage: dict[str, typing.Any],
) -> None:
    """Write the cost of a successful decision call of ``model``.

    A failed write is logged and not raised: the decision is already
    made and paid for, and a retry of the caller would pay again. The
    write takes the shared organization lock, so an organization delete
    cannot miss the row.
    """
    try:
        async with db.pool.connection() as conn, conn.transaction():
            await relational.lock_organization_shared(conn, organization_id)
            await conn.execute(
                'INSERT INTO ai_runtime.decision_spend'
                ' (id, organization_id, ai_model_id, cost)'
                ' VALUES (%s, %s, %s, %s)',
                (
                    uuid.uuid4(),
                    organization_id,
                    model.id,
                    call_cost(model, usage),
                ),
            )
    except relational.OrganizationDeleted:
        LOGGER.info(
            'Did not record the spend of a decision by %s: organization %s'
            ' was deleted',
            model.model_id,
            organization_id,
        )
    except psycopg.Error:
        LOGGER.exception(
            'Could not record the spend of a decision by %s', model.model_id
        )
