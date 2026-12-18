"""imbi-pm settings, prefixed ``IMBI_PM_``."""

import pydantic

from imbi.common import settings as common_settings


class PM(common_settings.InternalApi):
    model_config = common_settings.base_settings_config(env_prefix='IMBI_PM_')

    sa_client_id: str | None = None
    sa_client_secret: pydantic.SecretStr | None = None
    poll_interval: float = pydantic.Field(
        default=60.0,
        gt=0,
        description='Seconds between two rounds over the organizations',
    )
