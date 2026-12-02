# Moved from imbi-automations (ADR 0029): not yet clean under the
# repository lint rules.
# ruff: noqa: TRY401
"""Callable operations for workflow execution."""

import asyncio
import inspect
import pkgutil
import typing

from imbi.swarm import mixins, models, prompts, utils


class CallableAction(mixins.WorkflowLoggerMixin):
    """Executes direct method calls on client instances.

    Enables dynamic invocation of client methods with flexible arguments for
    workflow integration.
    """

    def __init__(
        self,
        configuration: models.Configuration,
        context: models.WorkflowContext,
        verbose: bool,
    ) -> None:
        super().__init__(verbose)
        self._set_workflow_logger(context.workflow)
        self.configuration = configuration
        self.context = context

    async def execute(self, action: models.WorkflowCallableAction) -> None:
        """Execute a callable action based on provided configuration."""
        args = [self._process_arg(arg) for arg in action.args]
        kwargs = {
            key: self._process_arg(value)
            for key, value in action.kwargs.items()
        }
        # The model keeps the name as a string, so that validation does
        # not import the code that a definition names.
        function = pkgutil.resolve_name(action.callable)
        callable_name = action.callable
        self.logger.debug(
            '%s [%s/%s] %s executing callable %s(%r, %r)',
            self.context.imbi_project.slug,
            self.context.current_action_index,
            self.context.total_actions,
            action.name,
            callable_name,
            args,
            kwargs,
        )
        try:
            if inspect.iscoroutinefunction(function):
                await function(*args, **kwargs)
            else:
                result = await asyncio.to_thread(function, *args, **kwargs)
                # A sync wrapper (a partial, a decorator) can return a
                # coroutine; run it.
                if inspect.isawaitable(result):
                    await result
        except Exception as exc:
            self.logger.exception('Error invoking callable: %s', exc)
            raise RuntimeError(str(exc)) from exc
        self.logger.info(
            '%s [%s/%s] %s completed callable %s',
            self.context.imbi_project.slug,
            self.context.current_action_index,
            self.context.total_actions,
            action.name,
            callable_name,
        )

    def _process_arg(self, arg: typing.Any) -> typing.Any:
        """Process an argument for use in a callable.

        Note: Templates only have access to workflow context variables,
        not other args/kwargs, preventing circular dependencies.
        """
        # Render template strings first (produces string output)
        if isinstance(arg, str) and prompts.has_template_syntax(arg):
            arg = prompts.render(self.context, template=arg)

        # Resolve ResourceUrl paths to filesystem paths
        if utils.has_path_scheme(arg):
            return utils.resolve_path(self.context, arg)

        # Return rendered/processed value (not original input)
        return arg
