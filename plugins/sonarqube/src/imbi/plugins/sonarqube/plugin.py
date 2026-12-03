"""SonarQube plugin (Plugin Architecture v3).

The package ships one :class:`SonarQubePlugin` whose manifest declares the
SonarQube server URL as an integration-level option, the API token as the
integration's only credential, a ``webhook-actions`` capability that
catalogs the ``update_project_from_webhook`` action, and an ``analysis``
capability (the project doctor) that validates and repairs the project's
SonarQube component binding, and a ``lifecycle`` capability that deletes
the SonarQube project when the Imbi project is archived or deleted.
"""

import json
import logging
import typing

from imbi.common import plugins
from imbi.plugins.sonarqube.doctor import (
    DEFAULT_MAIN_BRANCH,
    MAIN_BRANCH_OPTION,
    SonarQubeDoctor,
)
from imbi.plugins.sonarqube.lifecycle import SonarQubeLifecycle

if typing.TYPE_CHECKING:
    from collections import abc

LOGGER = logging.getLogger(__name__)


class SonarQubeWebhookActions(plugins.WebhookActionsCapability):
    """SonarQube ``webhook-actions`` capability.

    Declares a single webhook action -- ``update_project_from_webhook``
    -- via :meth:`actions`. The host (``imbi-gateway``) looks the plugin
    up by slug, picks the descriptor by action name, validates the rule's
    ``handler_config`` against
    :attr:`imbi.plugins.sonarqube.actions.MetricMappings`, and invokes the
    callable. The capability itself carries no dispatch logic.
    """

    @classmethod
    def actions(cls) -> list[plugins.ActionDescriptor]:
        return [
            plugins.ActionDescriptor.model_validate(
                {
                    'name': 'update_project_from_webhook',
                    'label': 'Update Project from SonarQube Measures',
                    'description': (
                        'Fetches the configured SonarQube measurements for '
                        "the webhook's component and patches the matching "
                        "Imbi project's facts with the returned values."
                    ),
                    'callable': (
                        'imbi.plugins.sonarqube.actions:update_project_from_webhook'
                    ),
                    'config_model': (
                        'imbi.plugins.sonarqube.actions:MetricMappings'
                    ),
                }
            ),
        ]

    @classmethod
    def delivery_id(
        cls, headers: abc.Mapping[str, str], body: bytes
    ) -> str | None:
        """Return the ``taskId`` of the body.

        SonarQube sends no delivery id header. The ``taskId`` identifies
        the analysis background task and is the same in each delivery
        for that task. An issue-update delivery has no ``taskId``, thus
        it has no delivery id. The ``create_ticket`` and
        ``start_workflow`` rules that use the default delivery id
        selector run only for analysis deliveries.
        """
        try:
            payload: object = json.loads(body)
        except ValueError:
            return None
        if not isinstance(payload, dict):
            return None
        value = typing.cast('dict[str, object]', payload).get('taskId')
        return value if isinstance(value, str) else None


class SonarQubePlugin(plugins.Plugin):
    """SonarQube integration plugin."""

    manifest = plugins.PluginManifest.model_validate(
        {
            'slug': 'sonarqube',
            'name': 'SonarQube',
            'icon': 'si-sonarqubeserver',
            'description': (
                'Fetches SonarQube measurements on demand from the gateway '
                "webhook pipeline and patches the matching Imbi project's "
                'facts.'
            ),
            'auth_type': 'api_token',
            # The lifecycle deletes the project an edge names, so one
            # project must not link a key that another project holds.
            'shareable_service_identifier': False,
            'options': [
                {
                    'name': 'service_url',
                    'label': 'SonarQube URL',
                    'description': (
                        'Base URL of the SonarQube server, e.g. '
                        'https://sonarqube.example.com.'
                    ),
                    'type': 'string',
                    'required': True,
                }
            ],
            'credentials': [
                {
                    'name': 'api_token',
                    'label': 'SonarQube user token',
                    'description': (
                        'A SonarQube **user** token (My Account > Security '
                        'in SonarQube), which is prefixed `squ_`. Analysis '
                        'tokens -- `sqa_` (global) and `sqp_` (project) -- '
                        'are scoped to scanner endpoints and return 403 on '
                        'every call this plugin makes, no matter what '
                        'permissions the issuing account holds. The token '
                        'needs Browse on the projects being read, plus '
                        'Create Projects if the Project Doctor should create '
                        'missing SonarQube projects and Administer on a '
                        'project whose main branch it should switch or '
                        'that the lifecycle capability should delete.'
                    ),
                }
            ],
            'capabilities': [
                {
                    'kind': 'lifecycle',
                    'label': 'Project lifecycle',
                    'description': (
                        'Delete the SonarQube project when the Imbi '
                        'project is archived or deleted.'
                    ),
                    'hints': {'lifecycle_events': ['archived', 'deleted']},
                    'handler': SonarQubeLifecycle,
                },
                {
                    'kind': 'webhook-actions',
                    'label': 'Webhook actions',
                    'description': (
                        'SonarQube webhook actions dispatched by imbi-gateway.'
                    ),
                    'handler': SonarQubeWebhookActions,
                },
                {
                    'kind': 'analysis',
                    'label': 'Project doctor',
                    'description': (
                        'Validate the SonarQube project component '
                        '(EXISTS_IN edge) and the branch SonarQube tracks as '
                        'its main branch against the live API, and offer '
                        'one-click repairs for both.'
                    ),
                    'options': [
                        {
                            'name': MAIN_BRANCH_OPTION,
                            'label': 'Expected main branch',
                            'description': (
                                'Branch SonarQube should track as a '
                                "project's main branch -- the one whose "
                                'analysis it reports as the project state. '
                                'The doctor fails, and offers to switch, '
                                'when this branch exists in SonarQube but '
                                'is not the main one; a project without it '
                                'is left alone. Override it on a project '
                                'type or project whose trunk is named '
                                'something else.'
                            ),
                            'type': 'string',
                            'required': False,
                            'default': DEFAULT_MAIN_BRANCH,
                        }
                    ],
                    'handler': SonarQubeDoctor,
                },
            ],
        }
    )
