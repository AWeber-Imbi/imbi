"""Settings for the Imbi Slack bot."""

import logging

import pydantic

from imbi.common import llm
from imbi.common import settings as common_settings

LOGGER = logging.getLogger(__name__)


class Slackbot(common_settings.InternalApi):
    """Slack bot configuration."""

    model_config = common_settings.base_settings_config(
        env_prefix='IMBI_SLACKBOT_',
    )

    enabled: bool = False
    model: str = llm.DEFAULT_CHAT_MODEL
    max_tokens: int = 16384
    max_tool_rounds: int = 10
    # Tool results larger than this (characters) are replaced with an
    # error so a single chatty tool cannot blow up the context window.
    max_tool_result_chars: int = 200_000
    # How many of a Slack thread's most recent messages to replay to
    # Claude when reconstructing conversation context.
    max_thread_messages: int = 30
    # Post a status message + status-emoji reaction while a request is
    # being processed, updating it as tools run.
    progress_updates: bool = True
    status_emoji: str = 'hourglass_flowing_sand'
    # How long (seconds) to cache a Slack -> Imbi user resolution before
    # re-checking the directory and graph.
    identity_cache_ttl: int = 900
    #: Replaces the CMS prompt and the packaged one. Jinja syntax, for
    #: example ``{{ display_name }}``.
    system_prompt: str | None = None
    #: The prompt CMS reference the bot reads its prompt from.
    prompt_ref: str = 'imbi-slackbot/system@stable'
    #: Slug or id of the TypeSafe decision model that decides if a
    #: reply in a thread the bot answered in is for the bot. Empty: the
    #: bot answers only a mention.
    followup_model: str = ''
    #: Lowest probability of a "for the bot" decision that starts a turn.
    followup_min_confidence: float = pydantic.Field(default=0.9, ge=0, le=1)
    #: The API key of the ``imbi-slackbot`` service account. The bot
    #: calls each model through imbi-api with it (#1046).
    api_token: str = ''

    # Slack credentials. These use the conventional ``SLACK_`` env names
    # rather than the ``IMBI_SLACKBOT_`` prefix.
    slack_bot_token: str = pydantic.Field(
        default='', validation_alias='SLACK_BOT_TOKEN'
    )
    slack_app_token: str = pydantic.Field(
        default='', validation_alias='SLACK_APP_TOKEN'
    )

    # Public base URL of the Imbi UI (no path component), used to build
    # absolute deep links to resources in replies. Shares the
    # ``IMBI_UI_URL`` env var with imbi-api.
    ui_url: str = pydantic.Field(default='', validation_alias='IMBI_UI_URL')

    # In-cluster address of the Imbi UI used to fetch its ``llms.txt`` for
    # URL-pattern guidance. Distinct from ``IMBI_UI_URL`` (the UI's
    # *public* URL, used for deep links): fetching ``llms.txt`` is a
    # service-to-service call that should stay in-cluster rather than
    # round-trip through the public ingress. Mirrors
    # ``IMBI_INTERNAL_API_URL``; falls back to ``ui_url`` when unset.
    internal_ui_url: str = pydantic.Field(
        default='', validation_alias='IMBI_INTERNAL_UI_URL'
    )

    @pydantic.field_validator('ui_url', 'internal_ui_url')
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.rstrip('/')

    @property
    def llms_base_url(self) -> str:
        """Base URL for fetching the UI's ``llms.txt``.

        Prefers the in-cluster ``IMBI_INTERNAL_UI_URL`` and falls back to
        the public ``IMBI_UI_URL`` so existing single-URL deployments keep
        working.
        """
        return self.internal_ui_url or self.ui_url

    @pydantic.model_validator(mode='after')
    def auto_enable(self) -> 'Slackbot':
        """Auto-enable when the API token and Slack tokens are set."""
        if (
            self.api_token
            and self.slack_bot_token
            and self.slack_app_token
            and not self.enabled
        ):
            self.enabled = True
        return self


_slackbot_settings: Slackbot | None = None


def get_slackbot_settings() -> Slackbot:
    """Get the singleton Slackbot settings instance.

    Returns:
        The singleton Slackbot settings instance.

    """
    global _slackbot_settings
    if _slackbot_settings is None:
        _slackbot_settings = Slackbot()
    return _slackbot_settings
