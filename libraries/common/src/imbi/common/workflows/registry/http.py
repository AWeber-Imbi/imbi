"""HTTP request: send one request and return the response.

imbi-api sends the request, not the engine, so a request can carry a
secret that the engine never sees. ``secrets`` declares the secrets of
the step and ``auth`` names the one that goes in a header. Both are
literal in the saved version: they are never rendered, so a version
shows which secrets it uses. A Secret Grant that names the workflow
must allow each one.

The step takes ``Succeeded`` for a 2xx status, else ``Failed``.
"""

import re
import typing
from collections import abc

import pydantic

from imbi.common.plugins import secrets as plugin_secrets
from imbi.common.workflows import graph, step_type
from imbi.common.workflows.registry import agent

Method = typing.Literal['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE']
#: The methods that a repeat cannot change anything with. A step with
#: another method retries only when the node sets ``retries``.
SAFE_METHODS = frozenset({'GET', 'HEAD'})
#: The largest response body, in bytes.
MAX_RESPONSE_BYTES = 64 * 1024
#: The ports that a 2xx status and any other status take.
SUCCEEDED, FAILED = 'Succeeded', 'Failed'

_HEADER_NAME = r'^[!#$%&\'*+.^_`|~0-9A-Za-z-]{1,128}$'
_TEMPLATE_MARKERS = ('{{', '{%', '{#')
_CONTROL = re.compile(r'[\x00-\x1f\x7f]')

HeaderName = typing.Annotated[
    str, pydantic.StringConstraints(pattern=_HEADER_NAME)
]
SecretName = typing.Annotated[
    str, pydantic.StringConstraints(pattern=graph.KEY_PATTERN, max_length=64)
]


def _literal(value: str) -> str:
    if any(marker in value for marker in _TEMPLATE_MARKERS):
        raise ValueError('secrets and auth cannot be templates')
    return value


def _literal_or_none(value: str | None) -> str | None:
    return None if value is None else _literal(value)


def _reference(value: str) -> str:
    try:
        plugin_secrets.parse_reference(value)
    except plugin_secrets.BrokerError:
        raise ValueError(
            f'{value!r} is not a secret reference, such as '
            'secret://team/github_token'
        ) from None
    return value


def _header_value(value: str) -> str:
    if _CONTROL.search(value):
        raise ValueError('a header value cannot hold a control character')
    return value


class Secret(pydantic.BaseModel):
    """A secret of the step, and the header that it goes in."""

    model_config = pydantic.ConfigDict(extra='forbid')

    reference: typing.Annotated[
        str,
        pydantic.Field(min_length=1, max_length=512),
        pydantic.AfterValidator(_literal),
        pydantic.AfterValidator(_reference),
    ] = pydantic.Field(description='A secret reference: secret://...')
    purpose: typing.Annotated[
        str,
        pydantic.Field(pattern=r'^[a-z][a-z0-9_]{0,63}$'),
        pydantic.AfterValidator(_literal),
    ] = pydantic.Field(
        description='The purpose that a Secret Grant must allow, such '
        'as github_read.'
    )
    header: typing.Annotated[HeaderName, pydantic.AfterValidator(_literal)] = (
        'Authorization'
    )
    prefix: typing.Annotated[
        str,
        pydantic.Field(max_length=64),
        pydantic.AfterValidator(_literal),
        pydantic.AfterValidator(_header_value),
    ] = pydantic.Field(
        default='Bearer ',
        description='The text before the secret in the header value.',
    )


class Params(pydantic.BaseModel):
    method: Method = 'GET'
    url: str = pydantic.Field(
        min_length=1,
        max_length=2048,
        description='An http or https URL. Templates are allowed.',
    )
    headers: dict[HeaderName, str] = pydantic.Field(
        default={},
        description='Headers that are not secret. Templates are allowed.',
    )
    query: dict[str, str] = pydantic.Field(
        default={},
        description='Query parameters, added to those of the URL. '
        'Templates are allowed.',
    )
    body: pydantic.JsonValue = pydantic.Field(
        default=None,
        description='A JSON value, sent as JSON, or text. Templates are '
        'allowed.',
    )
    secrets: dict[SecretName, Secret] = pydantic.Field(
        default={},
        description='The secrets of the step, by name. Never templates.',
    )
    auth: typing.Annotated[
        str | None, pydantic.AfterValidator(_literal_or_none)
    ] = pydantic.Field(
        default=None,
        description='The secret that goes in its header. The request '
        'must then use https, to a host that the secret allows.',
    )
    project_id: str | None = pydantic.Field(
        default=None,
        description='The project that the request is for. A secret of a '
        'project, such as a GitHub App token, needs it.',
    )
    output_fields: list[agent.OutputField] = pydantic.Field(
        default=[],
        max_length=agent.MAX_FIELDS,
        description='The fields of a JSON response. Later steps use each '
        'field as {{ <key>.result.<field> }}.',
    )

    @pydantic.field_validator('output_fields')
    @classmethod
    def _check_output_fields(
        cls, fields: list[agent.OutputField]
    ) -> list[agent.OutputField]:
        return agent.check_output_fields(fields)

    @pydantic.model_validator(mode='after')
    def _check(self) -> typing.Self:
        if self.auth is not None and self.auth not in self.secrets:
            raise ValueError(f'auth names no secret {self.auth!r}')
        if self.body is not None and self.method in SAFE_METHODS:
            raise ValueError(f'a {self.method} request has no body')
        if self.auth is not None:
            header = self.secrets[self.auth].header.lower()
            if any(name.lower() == header for name in self.headers):
                raise ValueError(
                    f'the secret {self.auth!r} sets the {header} header'
                )
        return self


class Output(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(populate_by_name=True)

    status: int
    #: The response headers, by lower case name.
    headers: dict[str, str]
    #: The body of a JSON response.
    body_json: pydantic.JsonValue = pydantic.Field(default=None, alias='json')
    #: The body of any other response.
    text: str | None = None
    #: The JSON response, with the ``output_fields`` of the step.
    #: ``None`` when the step has none, or the status is not 2xx.
    result: dict[str, typing.Any] | None = None


def secret_references(nodes: abc.Iterable[graph.Node]) -> set[str]:
    """Return the references, without a field, that the HTTP request
    nodes of ``nodes`` declare. A node whose params are not valid
    declares none."""
    found: set[str] = set()
    for node in nodes:
        if node.type != STEP.type:
            continue
        try:
            params = Params.model_validate(node.params)
        except pydantic.ValidationError:
            continue
        found |= {
            plugin_secrets.parse_reference(s.reference).binding
            for s in params.secrets.values()
        }
    return found


STEP = step_type.StepType(
    type='http',
    category='action',
    label='HTTP request',
    description='Sends an HTTP request, with an optional secret, and '
    'returns the response.',
    params=Params,
    output=Output,
    sample_output={
        'status': 200,
        'headers': {'content-type': 'application/json'},
        'json': {},
        'text': None,
        'result': None,
    },
    ports=(SUCCEEDED, FAILED),
    side_effect=True,
    # imbi-api records each call by its key: a repeat of the key gets
    # the first response and sends nothing.
    idempotent=True,
    timeout_seconds=60,
    retries=2,
    raw_params=frozenset({'secrets', 'auth'}),
    structured_output=True,
)
