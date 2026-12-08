"""Per-device services and the request-scoped ports used by their worker tasks."""
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic

from revit_bridge import view_commands
from revit_bridge.capabilities import ToolStore
from revit_harness.embed import (Approvals, Harness, ModelPort, ModelTarget, Ports, Service, TurnOptions,
                                 list_views)

from backend import chat_context, models_file
from backend.api import bridge
from backend.api.errors import ApiError
from backend.config import get_settings
from backend.log_store import get_log_store


@dataclass
class ModelRequest:
    headers: dict[str, str] = field(repr=False)
    label: str | None = None
    planner: ModelTarget | None = field(default=None, repr=False)


model_request: ContextVar[ModelRequest] = ContextVar("web_model_request")


class WebModels(ModelPort):
    async def resolve(self, role):
        request = model_request.get()
        if role == "planner" and request.planner is not None:
            return request.planner
        target = await models_file.resolve(role, request.headers)
        if role == "looker" and not target.vision:
            return None
        return target

    async def resolve_entry(self, name):
        return await models_file.resolve_entry(name)


class WebCalls:
    def record_call(self, **row):
        row["run_label"] = model_request.get().label
        get_log_store().record_call(**row)


class WebRevit:
    host = bridge.HOST
    channel = bridge.CONFIRM_CHANNEL
    snapshot_now = staticmethod(bridge.snapshot_now)
    list_packs = staticmethod(bridge.list_packs)
    require_tool_name = staticmethod(bridge.require_tool_name)

    def __init__(self, device: str | None):
        self.device = device
        self.scope = device or bridge.LOCAL_SCOPE
        self.store = ToolStore()
        self.gate = bridge.get_gate()
        self.ledger = bridge.get_ledger()

    async def client(self):
        return await bridge.client_for_device(self.device)

    async def capture_active_view(self):
        return await view_commands.capture_view_image(await self.client(), ledger=self.ledger,
                                                      host=self.host, scope=self.scope)

    async def open_view(self, name: str) -> dict:
        return await view_commands.open_view(await self.client(), name, ledger=self.ledger,
                                             host=self.host, scope=self.scope)

    async def list_views(self) -> dict:
        return await list_views(await self.client(), ledger=self.ledger, host=self.host, scope=self.scope)

    def pack_for(self, spec):
        return bridge.pack_for(spec, self.store)

    def pack_origin(self, name):
        return bridge.pack_origin(self.store, name)

    def execution_payload(self, result):
        return bridge.execution_payload(result, model_request.get().headers.get("accept-language", ""))

    async def run_pack(self, **kwargs):
        self.require_tool_name(kwargs["name"])
        return await bridge.run_pack_on_device(**kwargs, host=self.host, scope=self.scope,
                                              gate=self.gate, ledger=self.ledger)


@dataclass
class Scope:
    service: Service
    last_used: float
    users: int = 0

    def awaiting_designer(self) -> bool:
        return self.service.any_awaiting_designer()


class Scopes:
    """Leases cover the whole HTTP response, including producer cleanup on disconnect."""
    def __init__(self, cap=64, idle_seconds=7200):
        self.cap = cap
        self.idle_seconds = idle_seconds
        self.entries: dict[str | None, Scope] = {}

    def acquire(self, device, *, existing=False):
        now = monotonic()
        for key, entry in list(self.entries.items()):
            if not entry.users and now - entry.last_used >= self.idle_seconds and not entry.awaiting_designer():
                del self.entries[key]
        if device not in self.entries:
            if existing:
                raise ApiError(404, "unknown_session")
            if len(self.entries) >= self.cap:
                idle = [key for key, entry in self.entries.items() if not entry.users]
                if not idle:
                    raise ApiError(503, "chat_busy")
                victim = min(idle, key=lambda key: (self.entries[key].awaiting_designer(), self.entries[key].last_used))
                del self.entries[victim]
            ports = Ports(WebRevit(device), WebModels(), WebCalls())
            options = TurnOptions(direct_run_limit=get_settings().direct_run_limit,
                                  images=chat_context.images_may_leave_host())
            service = Service(Harness(ports, options=options), Approvals.app("person", "web"))
            self.entries[device] = Scope(service, now)
        scope = self.entries[device]
        scope.users += 1
        return scope

    def release(self, scope):
        scope.last_used = monotonic()
        scope.users -= 1
