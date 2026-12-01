"""Common Exceptions"""


class ConfigurationError(Exception):
    """Raised when there is a configuration error."""


class GitHubRateLimitError(Exception):
    """Raised when GitHub API rate limit is exceeded."""

    def __init__(self, message: str, reset_time: str | None = None) -> None:
        super().__init__(message)
        self.reset_time = reset_time


class GitHubNotFoundError(Exception):
    """Raised when GitHub repository is not found (404)."""


class BranchConflict(Exception):
    """The broker refused a push or a branch delete.

    The remote head is not the last head that the runner recorded, or
    the remote refused the push. The project run ends as ``conflict``.
    """


class Cancelled(Exception):
    """The cancel check asked the project run to stop."""


class SkippedInDryRun(Exception):
    """An action used the answer of a write that a dry run did not do."""
