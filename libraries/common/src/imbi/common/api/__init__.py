"""HTTP client for talking to the Imbi API.

Exposes ``Imbi``, an ``httpx.AsyncClient`` subclass with bookkeeping
methods used by code that integrates with the Imbi API (e.g. the
Sentry plugin).
"""

from imbi.common.api.client import Imbi
from imbi.common.api.settings import Settings

__all__ = ['Imbi', 'Settings']
