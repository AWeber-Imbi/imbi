"""PostHog AI observability for the services that call LLMs.

``POSTHOG_AI_OBSERVABILITY`` turns it on (see :mod:`imbi.common.posthog`).
"""

import json
import typing

import anthropic

from imbi.common import posthog


def client_class() -> type[anthropic.AsyncAnthropic]:
    """Return the PostHog wrapper when AI observability is on."""
    if not (posthog.ai_observability() and posthog.init()):
        return anthropic.AsyncAnthropic
    # Optional dependency: import only when the switch is on.
    from posthog.ai import anthropic as ph_anthropic

    return ph_anthropic.AsyncAnthropic


def observed(client_class: type[anthropic.AsyncAnthropic]) -> bool:
    """Whether ``client_class`` is the PostHog wrapper, which takes the
    ``posthog_*`` arguments of :func:`tracking`."""
    return client_class is not anthropic.AsyncAnthropic


def tracking_if(
    is_observed: bool, subject: str, trace_id: str, session_id: str | None
) -> dict[str, typing.Any]:
    """:func:`tracking` for the PostHog wrapper. Empty for the plain
    client, which does not take the arguments."""
    return tracking(subject, trace_id, session_id) if is_observed else {}


def tracking(
    subject: str, trace_id: str, session_id: str | None
) -> dict[str, typing.Any]:
    """Keyword arguments that link an LLM call to a user, a trace, and
    a session.

    A trace is one turn. A session (``$ai_session_id``) is the
    conversation that holds the turns; ``None`` for a call that is
    complete in one trace. Only the PostHog wrapper takes
    them. Privacy mode is set on the PostHog client
    (``POSTHOG_AI_PRIVACY_MODE``).
    """
    return {
        'posthog_distinct_id': posthog.distinct_id(subject),
        'posthog_trace_id': trace_id,
        'posthog_properties': {'$ai_session_id': session_id},
    }


def capture_generation(
    subject: str,
    trace_id: str,
    session_id: str | None,
    *,
    span_name: str,
    provider: str,
    model: str,
    latency: float,
    system: str,
    messages: list[dict[str, str]],
    text: str | None = None,
    result: dict[str, typing.Any] | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cache_read_tokens: int | None = None,
    cost_usd: float | None = None,
    error: str | None = None,
) -> None:
    """Send a ``$ai_generation`` event for a call made without the
    PostHog wrapper, when AI observability is on.

    ``session_id`` is ``None`` for a call that is complete in one
    trace. With privacy mode on, the event has no prompt or output
    text. The output is ``text``, or ``result`` as JSON when ``text``
    is empty.
    """
    if not (posthog.ai_observability() and posthog.init()):
        return
    import posthog as client

    properties: dict[str, typing.Any] = {
        '$ai_trace_id': trace_id,
        '$ai_session_id': session_id,
        '$ai_span_name': span_name,
        '$ai_provider': provider,
        '$ai_model': model,
        '$ai_latency': latency,
        '$ai_is_error': error is not None,
    }
    for name, value in (
        ('$ai_input_tokens', input_tokens),
        ('$ai_output_tokens', output_tokens),
        ('$ai_cache_read_input_tokens', cache_read_tokens),
        ('$ai_total_cost_usd', cost_usd),
        ('$ai_error', error),
    ):
        # Absent means unknown; 0 is a report of nothing.
        if value is not None:
            properties[name] = value
    if cache_read_tokens:
        # generate._usage takes cache reads out of the input count.
        properties['$ai_cache_reporting_exclusive'] = True
    if not client.privacy_mode:
        properties['$ai_input'] = (
            [{'role': 'system', 'content': system}, *messages]
            if system
            else messages
        )
        output = text or (None if result is None else json.dumps(result))
        if output:
            properties['$ai_output_choices'] = [
                {'role': 'assistant', 'content': output}
            ]
    # The AI queue accepts events above the 900 KiB capture() limit.
    client.capture_ai(
        '$ai_generation',
        distinct_id=posthog.distinct_id(subject),
        properties=properties,
    )
