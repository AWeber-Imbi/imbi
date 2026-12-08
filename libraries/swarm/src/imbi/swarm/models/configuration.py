"""Engine configuration.

The configuration holds no credentials. No class here reads a ``.env``
file or the environment. The runner gives the values, and each client
sends its requests through the broker (see ``imbi.swarm.broker``),
which adds the credential (ADR 0029, D12).
"""

import pathlib
import typing

import pydantic

from . import claude as claude_models


class ModelConfiguration(pydantic.BaseModel):
    """The model proxy and the model that the runner pinned at claim.

    One model id is used for each model call of the engine: ``claude``
    actions, AI commit messages, and pull request bodies (D17).
    """

    base_url: str
    model: str


class ClaudeAgentConfiguration(pydantic.BaseModel):
    """Claude Agent SDK settings.

    ``effort`` controls the reasoning budget: ``low``, ``medium``,
    ``high`` (default), ``xhigh``, or ``max``.

    ``system_prompt`` is the system prompt of the Imbi agent that runs
    the swarm. The engine adds it after its own instructions and before
    the prompt of the workflow.

    With ``runner``, the runner runs each Claude Code session with the
    whole configuration of that agent (ADR 0029): the engine asks for it
    through the broker, and the other settings here do not apply.
    """

    enabled: bool = True
    effort: typing.Literal['low', 'medium', 'high', 'xhigh', 'max'] = 'high'
    system_prompt: str | None = None
    runner: bool = False
    plugins: claude_models.ClaudePluginConfig = pydantic.Field(
        default_factory=claude_models.ClaudePluginConfig
    )


class GitConfiguration(pydantic.BaseModel):
    """The git author of the commits that the engine makes."""

    user_name: str = 'Imbi Automations'
    user_email: str = 'automations@imbi.ai'


def github_api(host: str) -> str:
    """The REST API of a GitHub host: ``api.github.com``, ``api.<tenant>
    .ghe.com``, or ``/api/v3`` of a GitHub Enterprise Server.

    The same rule as ``host_to_api_base`` of the GitHub plugin
    (``plugins/github/src/imbi/plugins/github/_hosts.py``), which writes
    the canonical URL of a repository with it; the swarm library does
    not depend on the plugin. Change both together."""
    if host == 'github.com' or host.endswith('.ghe.com'):
        return f'https://api.{host}'
    return f'https://{host}/api/v3'


class GitHubConfiguration(pydantic.BaseModel):
    """GitHub settings. The broker holds the token."""

    host: str = 'github.com'


class ImbiConfiguration(pydantic.BaseModel):
    """Imbi settings. The broker holds the agent API token.

    ``link`` slugs are organization-defined.
    """

    organization: str
    github_link: str = 'github-repository'
    grafana_link: str = 'grafana-dashboard'
    pagerduty_link: str = 'pagerduty'
    sentry_link: str = 'sentry'
    sonarqube_link: str = 'sonarqube'


class JiraConfiguration(pydantic.BaseModel):
    """The Jira integration of the agent. The broker holds the credential.

    ``domain`` is the Jira site, for the browse URL of a new ticket.
    """

    domain: str


class Configuration(pydantic.BaseModel):
    """Root configuration of the engine.

    ``broker`` is the ``imbi.swarm.broker.Broker`` that the clients
    use. It is not part of the serialized configuration.
    """

    model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)

    broker: typing.Any = pydantic.Field(default=None, exclude=True, repr=False)
    model: ModelConfiguration
    imbi: ImbiConfiguration
    github: GitHubConfiguration = pydantic.Field(
        default_factory=GitHubConfiguration
    )
    git: GitConfiguration = pydantic.Field(default_factory=GitConfiguration)
    jira: JiraConfiguration | None = None
    claude: ClaudeAgentConfiguration = pydantic.Field(
        default_factory=ClaudeAgentConfiguration
    )
    ai_commits: bool = False
    cache_dir: pathlib.Path = pathlib.Path.home() / '.cache' / 'imbi-swarm'
    # The parent directory of the working directory of a project run. The
    # runner sets it to the workspace, so that the broker can find the
    # repository that it pushes from.
    workspace_dir: pathlib.Path | None = None
    dry_run: bool = False
