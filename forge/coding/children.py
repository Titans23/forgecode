"""Host model aliases, permission inheritance and borrowed execution backends."""
from contextvars import ContextVar
from dataclasses import replace

from forge_core.runtime.children import child_models
from forge.runtime.factory import role_model


_ancestor_backends = ContextVar("forge_ancestor_backends", default=())


def backend_is_borrowed(backend):
    return any(backend is item for item in _ancestor_backends.get())


class CodingChildren:
    def __init__(self, parent, opener):
        self.parent = parent
        self.opener = opener

    def validate_inheritance(self, definition):
        if definition.sandbox_provider != self.parent.agent_definition.sandbox_provider:
            raise ValueError("Child sandbox provider must be inherited from the parent")

    async def open(self, request):
        parent = self.parent
        config, plan = role_model(parent, request.role)

        def factory(profile, **kwargs):
            if parent.planned_models and profile == config and 'max_tokens' not in kwargs:
                kwargs['plan'] = plan
            return parent.model_factory(profile, **kwargs)

        manager = parent.permission_manager
        neutral = request.definition.base == "core"
        options = replace(parent.session_options, agent=request.definition,
                          config=config, model_strategy=None, approval=manager.mode, sandbox=manager.execution_mode,
                          data_root=request.data_root, caller_deadline=request.deadline,
                          **({"root": None, "read_roots": (), "write_roots": None,
                              "service_handoff_dir": None} if neutral else {}))
        backend = getattr(parent.tool_executor, "backend", None)
        token = _ancestor_backends.set((*_ancestor_backends.get(), backend) if backend is not None
                                       else _ancestor_backends.get())
        try:
            child = await self.opener(options, approval_handler=manager.approval_handler,
                                      model_client_factory=child_models(parent, factory))
        finally:
            _ancestor_backends.reset(token)
        try:
            permissions = child.conversation.permission_manager
            for scope in ("user_rules", "project_rules", "session_rules"):
                setattr(permissions, scope, list(getattr(manager, scope)))
        except BaseException:
            await child.close()
            raise
        return child

    async def refresh(self, request):
        tracker = self.parent.workspace_tracker
        if request.definition.base == "coding" and tracker is not None:
            tracker.mark_environment_change()
            await tracker.refresh()
