# Moved from imbi-automations (ADR 0029): typed for mypy, not yet for
# basedpyright.
# pyright: reportAssignmentType=false, reportInvalidTypeForm=false, reportMissingTypeArgument=false, reportOperatorIssue=false
# ruff: noqa: PLC0415, PLR2004
"""Workflow definition models with comprehensive action and condition support.

Defines the complete workflow structure including actions (callable, claude,
docker, file, git, github, imbi, jira, shell, template), conditions (local
and remote file checks), filters (project targeting), and workflow context
for execution state management.
"""

import enum
import pathlib
import re
import typing

import pydantic
from pydantic import AnyUrl

from . import claude as claude_models
from . import github, imbi, validators


def _ensure_file_scheme(v: str | pathlib.Path | pydantic.AnyUrl) -> str:
    if isinstance(v, pathlib.Path):
        return f'file:///{v}'
    if isinstance(v, str) and '://' not in v:
        return f'file:///{v}'
    return v


RESOURCE_URL_SCHEMES = frozenset(
    {'extracted', 'repository', 'workflow', 'file', 'external'}
)


def _check_resource_scheme(v: pydantic.AnyUrl) -> pydantic.AnyUrl:
    if v.scheme not in RESOURCE_URL_SCHEMES:
        raise ValueError(
            f'URL scheme {v.scheme!r} is not one of '
            f'{", ".join(sorted(RESOURCE_URL_SCHEMES))}'
        )
    return v


def _check_explicit_scheme(v: typing.Any) -> typing.Any:
    """Reject an unknown scheme on a ``ResourceUrl | str`` field.

    The ``str`` branch of the union would otherwise accept a value that
    ``ResourceUrl`` rejects. Plain paths and patterns have no scheme.
    """
    if v is not None and '://' in str(v):
        scheme = str(v).split('://', 1)[0].lower()
        if scheme not in RESOURCE_URL_SCHEMES:
            raise ValueError(
                f'URL scheme {scheme!r} is not one of '
                f'{", ".join(sorted(RESOURCE_URL_SCHEMES))}'
            )
    return v


ResourceUrl: type[AnyUrl] = typing.Annotated[
    pydantic.AnyUrl,
    pydantic.BeforeValidator(_ensure_file_scheme),
    pydantic.AfterValidator(_check_resource_scheme),
]

TRAILER_KEY_PATTERN = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]*')
CALLABLE_PATTERN = r'^[A-Za-z_][\w.]*:[A-Za-z_][\w.]*$'


class ProjectFieldFilter(pydantic.BaseModel):
    """Filter conditions for project fields with various operators.

    Supports checking for null values, equality, pattern matching, and
    emptiness. Only one operator should be specified per filter.
    """

    is_null: bool | None = None
    is_not_null: bool | None = None
    equals: typing.Any | None = None
    not_equals: typing.Any | None = None
    contains: str | None = None
    regex: str | None = None
    is_empty: bool | None = None

    @pydantic.model_validator(mode='after')
    def validate_single_operator(self) -> ProjectFieldFilter:
        """Ensure only one operator is specified."""
        operators = [
            self.is_null,
            self.is_not_null,
            self.equals,
            self.not_equals,
            self.contains,
            self.regex,
            self.is_empty,
        ]
        specified = [op for op in operators if op is not None]
        if len(specified) == 0:
            raise ValueError('At least one filter operator must be specified')
        if len(specified) > 1:
            raise ValueError('Only one filter operator can be specified')
        return self


class WorkflowFilter(pydantic.BaseModel):
    """Filter criteria for targeting specific projects in workflow execution.

    Supports filtering by project IDs, types, facts, environments, and GitHub
    workflow status to efficiently target subsets of projects.

    Note: ``project_facts`` keys are blueprint-defined attribute names
    (snake_case property keys on the project entity). Values can be
    boolean, integer, float, or string. ``project_ids`` and
    ``exclude_project_ids`` hold Nano-ID strings.
    """

    model_config = pydantic.ConfigDict(extra='forbid')

    project_ids: set[str] = set()
    exclude_project_ids: set[str] = set()
    project_types: set[str] = set()
    project_facts: dict[str, bool | int | float | str] = {}
    project_environments: set[str] = set()
    github_integration_required: bool = False
    github_workflow_status_exclude: set[str] = set()
    exclude_open_workflow_prs: bool | str = False
    project: dict[str, ProjectFieldFilter] = {}

    @pydantic.field_validator('exclude_open_workflow_prs')
    @classmethod
    def validate_exclude_open_workflow_prs(cls, v: bool | str) -> bool | str:
        """Validate exclude_open_workflow_prs field."""
        if isinstance(v, str) and not v:
            raise ValueError(
                'exclude_open_workflow_prs string value cannot be empty'
            )
        return v


class WorkflowActionTypes(enum.StrEnum):
    """Enumeration of available workflow action types.

    Defines all supported action types including callable, claude, docker,
    file, git, github, imbi, shell, and template actions.
    """

    callable = 'callable'
    claude = 'claude'
    docker = 'docker'
    file = 'file'
    git = 'git'
    github = 'github'
    imbi = 'imbi'
    jira = 'jira'
    shell = 'shell'
    template = 'template'


class WorkflowConditionType(enum.StrEnum):
    """Condition evaluation strategy for workflows.

    Determines whether all conditions must pass (all) or any single condition
    must pass (any) for workflow execution to proceed.
    """

    all = 'all'
    any = 'any'


class WorkflowActionStage(enum.StrEnum):
    """Execution stage for workflow actions.

    Primary actions execute first and can create repository changes.
    Followup actions execute after PR creation and can monitor/respond.
    Error actions execute only when another action fails, providing recovery.
    """

    primary = 'primary'
    followup = 'followup'
    on_error = 'on_error'


class ErrorRecoveryBehavior(enum.StrEnum):
    """Action to take after error recovery succeeds.

    Defines what should happen after an error handler successfully completes:
    - retry: Re-run the failed action
    - skip: Continue to the next action
    - fail: Fail the workflow (for cleanup/validation handlers)
    """

    retry = 'retry'
    skip = 'skip'
    fail = 'fail'


class ErrorFilter(pydantic.BaseModel):
    """Filter for global error handlers to match failed actions.

    All specified filters must match (AND logic) for the handler to trigger.
    Used by error actions (stage=on_error) to specify which failures they
    handle when not explicitly attached via on_error field.
    """

    model_config = pydantic.ConfigDict(extra='forbid')

    action_types: list[WorkflowActionTypes] | None = None
    action_names: list[str] | None = None
    stages: list[WorkflowActionStage] | None = None
    exception_types: list[str] | None = None
    exception_message_contains: str | None = None
    condition: str | None = None


class WorkflowAction(pydantic.BaseModel):
    """Base class for workflow actions with common configuration.

    Provides shared fields for action identification, conditional execution,
    commit behavior, timeout management, and control flow options.
    """

    model_config = pydantic.ConfigDict(extra='forbid')

    name: str
    type: WorkflowActionTypes = WorkflowActionTypes.callable
    stage: WorkflowActionStage = WorkflowActionStage.primary
    ai_commit: bool = False
    commit_message: str | None = None
    conditions: list[WorkflowCondition] = []
    condition_type: WorkflowConditionType = WorkflowConditionType.all
    committable: bool = True
    filter: WorkflowFilter | None = None
    on_success: str | None = None
    on_error: str | None = None
    ignore_errors: bool = False
    timeout: str = '1h'
    data: dict[str, typing.Any] = {}
    recovery_behavior: ErrorRecoveryBehavior = ErrorRecoveryBehavior.skip
    max_retry_attempts: int = 3
    error_filter: ErrorFilter | None = None
    trailers: dict[str, str | list[str]] = {}

    @pydantic.field_validator('trailers')
    @classmethod
    def validate_trailer_keys(
        cls, value: dict[str, str | list[str]]
    ) -> dict[str, str | list[str]]:
        """Validate that trailer keys are valid git trailer tokens."""
        invalid = [
            key for key in value if not TRAILER_KEY_PATTERN.fullmatch(key)
        ]
        if invalid:
            raise ValueError(
                f'Invalid trailer keys {invalid}: keys may only contain '
                'letters, digits, and hyphens, and cannot start with a hyphen'
            )
        return value

    @pydantic.field_validator('timeout')
    @classmethod
    def validate_timeout(cls, v: str) -> str:
        """Validate timeout uses Go time.Duration format."""
        try:
            import pytimeparse2

            seconds = pytimeparse2.parse(v)
            if seconds is None:
                raise ValueError(
                    f'Invalid timeout format: {v}. '
                    f'Use Go time.Duration format '
                    f'(e.g., "5m", "1h", "1h30m", "90s")'
                )
            if seconds <= 0:
                raise ValueError(
                    f'Invalid timeout value: {v}. '
                    f'Timeout must be greater than zero'
                )
        except ImportError:
            raise ValueError(
                'pytimeparse2 required for timeout parsing'
            ) from None
        return v

    @pydantic.model_validator(mode='after')
    def validate_commit_message(self) -> WorkflowAction:
        """Validate that commit_message is only set when ai_commit=False
        and committable=True.

        """
        if self.commit_message is not None:
            if self.ai_commit:
                raise ValueError(
                    'commit_message cannot be set when ai_commit is True'
                )
            if not self.committable:
                raise ValueError(
                    'commit_message cannot be set when committable is False'
                )
        return self

    @pydantic.model_validator(mode='after')
    def validate_trailers(self) -> WorkflowAction:
        """Validate that trailers are only set when committable=True."""
        if self.trailers and not self.committable:
            raise ValueError(
                'trailers cannot be set when committable is False'
            )
        return self

    @pydantic.model_validator(mode='after')
    def validate_error_config(self) -> WorkflowAction:
        """Validate error handling configuration."""
        if self.stage == WorkflowActionStage.on_error:
            # Error actions cannot have error handlers themselves
            if self.on_error is not None:
                raise ValueError(
                    'Error actions (stage=on_error) cannot have on_error'
                )
            if self.ignore_errors:
                raise ValueError(
                    'Error actions (stage=on_error) cannot have ignore_errors'
                )
            # Error actions cannot create commits
            if self.committable:
                raise ValueError(
                    'Error actions (stage=on_error) cannot be committable'
                )
        else:
            # Non-error actions cannot have recovery config
            if self.recovery_behavior != ErrorRecoveryBehavior.skip:
                raise ValueError(
                    'recovery_behavior only valid for stage=on_error'
                )
            if self.max_retry_attempts != 3:
                raise ValueError(
                    'max_retry_attempts only valid for stage=on_error'
                )
            if self.error_filter is not None:
                raise ValueError('error_filter only valid for stage=on_error')
        return self


class WorkflowCallableAction(WorkflowAction):
    """Action for direct method calls on client instances.

    Executes callable methods with dynamic args and kwargs, supporting direct
    API calls and client operations with AI-powered commit messages.
    """

    type: typing.Literal['callable'] = 'callable'
    # "module.path:function_name". The engine imports it when the action
    # runs, not at validation: imbi-api validates definitions and must not
    # import the code that a definition names.
    callable: str = pydantic.Field(pattern=CALLABLE_PATTERN)
    args: list[typing.Any] = []
    kwargs: dict[str, typing.Any] = {}
    ai_commit: bool = True


class WorkflowClaudeAction(WorkflowAction):
    """Action for AI-powered code transformations using Claude Code SDK.

    Executes complex multi-file analysis and transformation with prompt-based
    instructions, optional planning phase, validation cycles, and AI-generated
    commit messages.
    """

    type: typing.Literal['claude'] = 'claude'
    task_prompt: str
    planning_prompt: str | None = None
    validation_prompt: str | None = None
    max_cycles: int = 3
    ai_commit: bool = True


class WorkflowDockerActionCommand(enum.StrEnum):
    """Docker operation commands for container management.

    Defines available Docker operations including build, extract, pull,
    and push.
    """

    build = 'build'
    extract = 'extract'
    pull = 'pull'
    push = 'push'


class WorkflowDockerAction(validators.CommandRulesMixin, WorkflowAction):
    """Action for Docker container operations and file extraction.

    Supports building images, extracting files from containers, and
    pushing/pulling images with command-specific field validation.
    """

    type: typing.Literal['docker'] = 'docker'
    command: WorkflowDockerActionCommand
    image: str
    tag: str = 'latest'
    path: ResourceUrl | None = None
    source: str | pathlib.Path | None = None
    destination: ResourceUrl | None = None
    committable: bool = False

    # CommandRulesMixin configuration
    command_field: typing.ClassVar[str] = 'command'
    required_fields: typing.ClassVar[dict[object, set[str]]] = {
        WorkflowDockerActionCommand.build: {'path'},
        WorkflowDockerActionCommand.extract: {'source', 'destination'},
        WorkflowDockerActionCommand.pull: set(),
        WorkflowDockerActionCommand.push: set(),
    }
    # image and tag are always allowed; include them accordingly
    allowed_fields: typing.ClassVar[dict[object, set[str]]] = {
        WorkflowDockerActionCommand.build: {'image', 'tag', 'path'},
        WorkflowDockerActionCommand.extract: {
            'image',
            'tag',
            'source',
            'destination',
        },
        WorkflowDockerActionCommand.pull: {'image', 'tag'},
        WorkflowDockerActionCommand.push: {'image', 'tag'},
    }


class WorkflowFileActionCommand(enum.StrEnum):
    """File operation commands for manipulation and management.

    Defines available file operations including append, copy, delete, move,
    rename, and write.
    """

    append = 'append'
    copy = 'copy'
    delete = 'delete'
    move = 'move'
    rename = 'rename'
    write = 'write'


def _file_delete_requires_path_or_pattern(model: WorkflowFileAction) -> None:
    if (
        model.command == WorkflowFileActionCommand.delete
        and model.path is None
        and model.pattern is None
    ):
        raise ValueError(
            "Field 'path' or 'pattern' is required for command 'delete'"
        )


class WorkflowFileAction(validators.CommandRulesMixin, WorkflowAction):
    """Action for file manipulation with glob pattern support.

    Supports copying, moving, deleting, appending, and writing files with
    glob patterns, regex matching, and command-specific field validation.
    """

    type: typing.Literal['file'] = 'file'
    command: WorkflowFileActionCommand
    path: ResourceUrl | None = None
    pattern: typing.Pattern | None = None
    source: ResourceUrl | None = None
    destination: ResourceUrl | None = None
    content: str | bytes | None = None
    encoding: str = 'utf-8'

    # CommandRulesMixin configuration
    command_field: typing.ClassVar[str] = 'command'
    required_fields: typing.ClassVar[dict[object, set[str]]] = {
        WorkflowFileActionCommand.append: {'path', 'content'},
        WorkflowFileActionCommand.copy: {'source', 'destination'},
        WorkflowFileActionCommand.delete: set(),
        WorkflowFileActionCommand.move: {'source', 'destination'},
        WorkflowFileActionCommand.rename: {'source', 'destination'},
        WorkflowFileActionCommand.write: {'path', 'content'},
    }
    allowed_fields: typing.ClassVar[dict[object, set[str]]] = {
        WorkflowFileActionCommand.append: {'path', 'content', 'encoding'},
        WorkflowFileActionCommand.copy: {'source', 'destination'},
        WorkflowFileActionCommand.delete: {'path', 'pattern'},
        WorkflowFileActionCommand.move: {'source', 'destination'},
        WorkflowFileActionCommand.rename: {'source', 'destination'},
        WorkflowFileActionCommand.write: {'path', 'content', 'encoding'},
    }
    validators: typing.ClassVar[tuple] = (
        _file_delete_requires_path_or_pattern,
    )


class WorkflowGitActionCommand(enum.StrEnum):
    """Git operation commands for repository management.

    Defines available Git operations including extract and clone.
    """

    extract = 'extract'
    clone = 'clone'


class WorkflowGitActionCommitMatchStrategy(enum.StrEnum):
    """Strategy for matching commits when extracting from Git history.

    Determines whether to extract before the first or last matching commit
    when searching Git history by keyword.
    """

    before_first_match = 'before_first_match'
    before_last_match = 'before_last_match'


class WorkflowGitAction(WorkflowAction):
    """Action for Git repository operations and version control.

    Supports cloning repositories and extracting files from Git history with
    commit matching strategies and branch management.
    """

    type: typing.Literal['git'] = 'git'
    command: WorkflowGitActionCommand
    source: pathlib.Path | None = None
    destination: ResourceUrl | None = None
    url: str | None = None
    branch: str | None = None
    depth: int | None = None
    commit_keyword: str | None = None
    search_strategy: WorkflowGitActionCommitMatchStrategy | None = None
    committable: bool = False

    @pydantic.model_validator(mode='before')
    @classmethod
    def force_non_committable(cls, data: typing.Any) -> typing.Any:
        """Force committable=False for extract and clone commands.

        Runs before field validation so base-class validators see the
        final committable value.
        """
        if isinstance(data, dict) and data.get('command') in {
            WorkflowGitActionCommand.extract,
            WorkflowGitActionCommand.clone,
        }:
            return {**data, 'committable': False}
        return data

    @pydantic.model_validator(mode='after')
    def validate_git_action_fields(self) -> WorkflowGitAction:
        """Validate required fields based on command type."""
        if self.command == WorkflowGitActionCommand.extract and (
            not self.source or not self.destination
        ):
            raise ValueError('extract command requires source and destination')
        if self.command == WorkflowGitActionCommand.clone and (
            not self.url or not self.destination
        ):
            raise ValueError('clone command requires url and destination')
        return self


class WorkflowGitHubCommand(enum.StrEnum):
    """GitHub-specific operation commands.

    Defines available GitHub operations including environment synchronization
    and repository attribute updates.
    """

    sync_environments = 'sync_environments'
    update_repository = 'update_repository'


class WorkflowGitHubAction(WorkflowAction):
    """Action for GitHub-specific operations and integrations.

    Executes GitHub API operations including environment synchronization and
    repository management.
    """

    type: typing.Literal['github'] = 'github'
    command: WorkflowGitHubCommand
    committable: bool = False

    # Fields for update_repository command
    attributes: dict[str, typing.Any] = {}


class WorkflowImbiActionCommand(enum.StrEnum):
    """Imbi project management system operation commands.

    Defines available Imbi operations including project fact management
    and generic project attribute updates.
    """

    add_project_link = 'add_project_link'
    add_project_note = 'add_project_note'
    batch_update_facts = 'batch_update_facts'
    delete_project_fact = 'delete_project_fact'
    get_project_fact = 'get_project_fact'
    request = 'request'
    set_environments = 'set_environments'
    set_project_fact = 'set_project_fact'
    update_project = 'update_project'
    update_project_type = 'update_project_type'


class WorkflowImbiAction(validators.CommandRulesMixin, WorkflowAction):
    """Action for Imbi project management system operations.

    Executes Imbi API operations including setting project facts and managing
    project metadata. These actions don't modify repository files, so
    committable defaults to False.

    ``skip_validations`` is deprecated and has no effect. The model keeps
    it so that existing workflow files continue to load.
    """

    type: typing.Literal['imbi'] = 'imbi'
    command: WorkflowImbiActionCommand
    committable: bool = False

    attribute_name: str | None = None
    value: bool | int | float | str | None = None
    skip_validations: bool = False
    variable_name: str | None = None
    values: list[str] = []
    attributes: dict[str, typing.Any] = {}
    facts: dict[str, bool | int | float | str] = {}
    link_definition_slug: str | None = None
    url: str | None = None
    title: str | None = None
    content: str | None = None
    tags: list[str] = []
    project_types: list[str] = []
    method: str | None = None
    path: str | None = None
    body: typing.Any = None
    query: dict[str, str] = {}
    allow_writes: bool = False

    # CommandRulesMixin configuration
    command_field: typing.ClassVar[str] = 'command'
    required_fields: typing.ClassVar[dict[object, set[str]]] = {
        WorkflowImbiActionCommand.add_project_link: {
            'link_definition_slug',
            'url',
        },
        WorkflowImbiActionCommand.add_project_note: {'title', 'content'},
        WorkflowImbiActionCommand.batch_update_facts: {'facts'},
        WorkflowImbiActionCommand.delete_project_fact: {'attribute_name'},
        WorkflowImbiActionCommand.get_project_fact: {'attribute_name'},
        WorkflowImbiActionCommand.request: {'method', 'path'},
        WorkflowImbiActionCommand.set_environments: {'values'},
        WorkflowImbiActionCommand.set_project_fact: {
            'attribute_name',
            'value',
        },
        WorkflowImbiActionCommand.update_project: {'attributes'},
        WorkflowImbiActionCommand.update_project_type: {'project_types'},
    }
    allowed_fields: typing.ClassVar[dict[object, set[str]]] = {
        WorkflowImbiActionCommand.add_project_link: {
            'link_definition_slug',
            'url',
        },
        WorkflowImbiActionCommand.add_project_note: {
            'title',
            'content',
            'tags',
        },
        WorkflowImbiActionCommand.batch_update_facts: {
            'facts',
            'skip_validations',
        },
        WorkflowImbiActionCommand.delete_project_fact: {
            'attribute_name',
            'skip_validations',
        },
        WorkflowImbiActionCommand.get_project_fact: {
            'attribute_name',
            'variable_name',
        },
        WorkflowImbiActionCommand.request: {
            'method',
            'path',
            'body',
            'query',
            'allow_writes',
            'variable_name',
        },
        WorkflowImbiActionCommand.set_environments: {'values'},
        WorkflowImbiActionCommand.set_project_fact: {
            'attribute_name',
            'value',
            'skip_validations',
        },
        WorkflowImbiActionCommand.update_project: {'attributes'},
        WorkflowImbiActionCommand.update_project_type: {'project_types'},
    }


class WorkflowJiraActionCommand(enum.StrEnum):
    """Jira action commands.

    Currently only supports creating a ticket. Future commands (add_comment,
    transition_ticket, link_issue) are out of scope for the initial release.
    """

    create_ticket = 'create_ticket'


class WorkflowJiraAction(validators.CommandRulesMixin, WorkflowAction):
    """Action for creating Jira tickets via an agentic Claude session.

    The action invokes Claude Agent SDK with a configurable task prompt and
    an in-process MCP tool that posts to the Jira Cloud REST API. The agent
    authors the ticket summary and description; the action config provides
    the project_key, issue_type, labels, and components.
    """

    type: typing.Literal['jira'] = 'jira'
    command: WorkflowJiraActionCommand
    committable: bool = False

    # Fields for create_ticket command
    project_key: str | None = None
    issue_type: str = 'Task'
    labels: list[str] = []
    components: list[str] = []
    priority: str | None = None
    prompt: ResourceUrl | None = None
    variable_name: str | None = None
    max_cycles: int = 3
    timeout: str | None = None

    # CommandRulesMixin configuration
    command_field: typing.ClassVar[str] = 'command'
    required_fields: typing.ClassVar[dict[object, set[str]]] = {
        WorkflowJiraActionCommand.create_ticket: {'project_key', 'prompt'}
    }
    allowed_fields: typing.ClassVar[dict[object, set[str]]] = {
        WorkflowJiraActionCommand.create_ticket: {
            'project_key',
            'issue_type',
            'labels',
            'components',
            'priority',
            'prompt',
            'variable_name',
            'max_cycles',
            'timeout',
        }
    }


class WorkflowShellAction(WorkflowAction):
    """Action for shell command execution with templating support.

    Executes arbitrary shell commands with Jinja2 templating, working directory
    control, and optional error handling.
    """

    type: typing.Literal['shell'] = 'shell'
    command: str
    ignore_errors: bool = False
    working_directory: ResourceUrl = ResourceUrl('repository:///')


class WorkflowTemplateAction(WorkflowAction):
    """Action for Jinja2 template rendering with full workflow context.

    Renders template files or directories with access to workflow, repository,
    project data, and working directory paths.
    """

    type: typing.Literal['template'] = 'template'
    source: ResourceUrl | str
    destination: ResourceUrl | str

    check_scheme = pydantic.field_validator(
        'source', 'destination', mode='before'
    )(_check_explicit_scheme)


WorkflowActions = typing.Annotated[
    (
        WorkflowCallableAction
        | WorkflowClaudeAction
        | WorkflowDockerAction
        | WorkflowFileAction
        | WorkflowGitAction
        | WorkflowGitHubAction
        | WorkflowImbiAction
        | WorkflowJiraAction
        | WorkflowShellAction
        | WorkflowTemplateAction
    ),
    pydantic.Field(discriminator='type'),
]


class WorkflowConditionRemoteClient(enum.StrEnum):
    """Remote client types for condition checking.

    Specifies which API client to use for remote file condition checks.
    """

    github = 'github'


class WorkflowCondition(validators.ExclusiveGroupsMixin, pydantic.BaseModel):
    """Workflow execution condition with local, remote, and template checks.

    Supports both local (post-clone) and remote (pre-clone) file existence,
    absence, and content matching with glob patterns and regex support.
    Also supports template-based conditions via the `when` field.
    """

    # Local (post-clone) file conditions
    file_exists: ResourceUrl | str | None = None
    file_not_exists: ResourceUrl | str | None = None
    file_contains: str | None = None
    file_doesnt_contain: str | None = None
    file: ResourceUrl | str | None = None

    check_scheme = pydantic.field_validator(
        'file_exists', 'file_not_exists', 'file', mode='before'
    )(_check_explicit_scheme)

    # Template-based condition (Ansible-style)
    when: str | None = None  # Jinja2 template that must evaluate to truthy

    # Remote (pre-clone) conditions
    remote_client: WorkflowConditionRemoteClient = (
        WorkflowConditionRemoteClient.github
    )
    remote_file_exists: str | None = None
    remote_file_not_exists: str | None = None
    remote_file_contains: str | None = None
    remote_file_doesnt_contain: str | None = None
    remote_file: pathlib.Path | None = None

    # ExclusiveGroupsMixin configuration
    variants_a: typing.ClassVar[tuple[validators.Variant, ...]] = (
        validators.Variant(name='file_exists', requires_all=('file_exists',)),
        validators.Variant(
            name='file_not_exists', requires_all=('file_not_exists',)
        ),
        validators.Variant(
            name='file_contains',
            requires_all=('file_contains', 'file'),
            paired=(('file_contains', 'file'),),
        ),
        validators.Variant(
            name='file_doesnt_contain',
            requires_all=('file_doesnt_contain', 'file'),
            paired=(('file_doesnt_contain', 'file'),),
        ),
        validators.Variant(name='when', requires_all=('when',)),
    )

    variants_b: typing.ClassVar[tuple[validators.Variant, ...]] = (
        validators.Variant(
            name='remote_file_exists', requires_all=('remote_file_exists',)
        ),
        validators.Variant(
            name='remote_file_not_exists',
            requires_all=('remote_file_not_exists',),
        ),
        validators.Variant(
            name='remote_file_contains',
            requires_all=('remote_file_contains', 'remote_file'),
            paired=(('remote_file_contains', 'remote_file'),),
        ),
        validators.Variant(
            name='remote_file_doesnt_contain',
            requires_all=('remote_file_doesnt_contain', 'remote_file'),
            paired=(('remote_file_doesnt_contain', 'remote_file'),),
        ),
    )


class WorkflowGitCloneType(enum.StrEnum):
    """Git clone protocol type.

    Specifies the protocol to use for cloning repositories (HTTP or SSH).
    """

    http = 'http'
    ssh = 'ssh'


class WorkflowGit(pydantic.BaseModel):
    """Git configuration for workflow repository operations.

    Controls repository cloning behavior including depth, branch selection,
    protocol type, and CI skip check handling.
    """

    clone: bool = True
    depth: int = 1
    ref: str | None = None
    starting_branch: str | None = None
    ci_skip_checks: bool = False
    clone_type: WorkflowGitCloneType = WorkflowGitCloneType.ssh


class WorkflowGitHub(pydantic.BaseModel):
    """GitHub workflow configuration for pull request management.

    Controls pull request creation and branch replacement behavior with
    validation ensuring consistent configuration.
    """

    create_pull_request: bool = True
    replace_branch: bool = False

    @pydantic.model_validator(mode='after')
    def validate_replace_branch(self) -> WorkflowGitHub:
        if self.replace_branch and not self.create_pull_request:
            raise ValueError(
                'replace_branch requires create_pull_request to be True'
            )
        return self


class WorkflowConfiguration(pydantic.BaseModel):
    """Complete workflow configuration with actions, conditions, and filters.

    Defines the full workflow structure including provider configurations,
    execution conditions, filtering criteria, action sequences, and
    Claude Code plugin settings.

    Workflow-level plugin configuration merges with main config settings:
    - enabled_plugins: Merged with main config (workflow can enable/disable)
    - marketplaces: Merged with main config (workflow can add more)
    - local_plugins: Concatenated with main config plugins

    Example TOML:
        [plugins.enabled_plugins]
        "workflow-specific-plugin@marketplace" = true

        [plugins.marketplaces.workflow-marketplace]
        source = "github"
        repo = "org/workflow-plugins"
    """

    name: str
    description: str | None = None
    prompt: ResourceUrl | None = None
    git: WorkflowGit = pydantic.Field(default_factory=WorkflowGit)
    github: WorkflowGitHub = pydantic.Field(default_factory=WorkflowGitHub)
    filter: WorkflowFilter | None = None
    plugins: claude_models.ClaudePluginConfig = pydantic.Field(
        default_factory=claude_models.ClaudePluginConfig
    )
    use_devcontainers: bool = False
    max_followup_cycles: int = 5

    condition_type: WorkflowConditionType = WorkflowConditionType.all
    conditions: list[WorkflowCondition] = []
    actions: list[WorkflowActions] = []

    @pydantic.model_validator(mode='before')
    @classmethod
    def _refuse_mcp_servers(cls, data: typing.Any) -> typing.Any:
        """Refuse the ``mcp_servers`` section (ADR 0029, D16).

        Agents have no MCP servers; a plugin can bring them.
        """
        if isinstance(data, dict) and 'mcp_servers' in data:
            raise ValueError(
                'mcp_servers is not supported: use a plugin that brings '
                'the MCP server'
            )
        return data

    @pydantic.model_validator(mode='after')
    def _validate_error_handlers(self) -> typing.Self:
        """Validate error handler references and attachments."""
        # Build map of action names
        action_names = {a.name for a in self.actions}

        # Validate on_error references
        for action in self.actions:
            if action.on_error:
                if action.on_error not in action_names:
                    raise ValueError(
                        f'Action "{action.name}" references non-existent '
                        f'error handler "{action.on_error}"'
                    )

                # Verify the referenced action is an error handler
                handler = next(
                    a for a in self.actions if a.name == action.on_error
                )
                if handler.stage != WorkflowActionStage.on_error:
                    raise ValueError(
                        f'Action "{action.name}" on_error references '
                        f'"{action.on_error}" which is not stage=on_error'
                    )

        # Validate error actions have attachment
        for action in self.actions:
            if action.stage == WorkflowActionStage.on_error:
                # Must be either:
                # 1. Referenced by another action's on_error
                # 2. Have an error_filter (global handler)

                is_referenced = any(
                    a.on_error == action.name for a in self.actions
                )

                if not is_referenced and action.error_filter is None:
                    raise ValueError(
                        f'Error action "{action.name}" must be either '
                        f"referenced by another action's on_error or "
                        f'have an error_filter'
                    )

        return self


class WorkflowActionResult(pydantic.BaseModel):
    """Result information for a completed workflow action.

    Contains the action name for tracking and reporting execution results.
    """

    name: str


class Workflow(pydantic.BaseModel):
    """Complete workflow definition with path, configuration, and slug.

    Represents a loaded workflow from disk with automatic slug generation
    from the directory name if not explicitly provided.
    """

    path: pathlib.Path
    configuration: WorkflowConfiguration
    slug: str | None = None

    @pydantic.model_validator(mode='after')
    def _set_slug(self) -> Workflow:
        if not self.slug:
            self.slug = self.path.name.lower().replace('_', '-')
        return self


class WorkflowContext(pydantic.BaseModel):
    """Template context for workflow execution with type safety."""

    model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)

    workflow: Workflow
    github_repository: github.GitHubRepository | None = None
    imbi_project: imbi.ImbiProject
    working_directory: pathlib.Path
    starting_commit: str | None = None
    has_repository_changes: bool = False
    registry: typing.Any = None  # ImbiMetadataCache (avoid circular import)
    current_action_index: int | None = None  # 1-indexed position in workflow
    total_actions: int | None = None  # Total actions in workflow

    # PR information (populated after PR creation, available in followup stage)
    pull_request: github.GitHubPullRequest | None = None
    pr_branch: str | None = None

    # Custom variables set by actions (e.g., get_project_fact)
    variables: dict[str, typing.Any] = {}
