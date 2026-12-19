"""Typed, frontend-independent management contract (``CONTRACT_VERSION`` 1).

A frontend (``tb-manage``; later a Discord service or a dashboard) builds a
``ControlRequest``, passes it to ``ManagementInterface.handle`` and renders the
``ControlResponse``. Both are plain data that serialize to JSON
(``ControlRequest.from_dict`` / ``ControlResponse.to_dict``), so a later local
transport, such as a Unix domain socket, can carry them unchanged.

Phase 1 commands are read-only and answered from the private local store: no
credentials, no broker requests, no access to the trading process. Commands that
would change a running bot are reserved names (``RESERVED_COMMANDS``) and are refused
with ``command_not_implemented``; remote control is a separate issue.

Errors are fixed codes: ``invalid_request``, ``unknown_command``,
``command_not_implemented``, ``instance_not_found``, ``instance_ambiguous`` and the
``store.StoreUnavailable`` reasons.
"""

from dataclasses import dataclass, field
from enum import StrEnum

from trading_bot.management import schema
from trading_bot.management.store import ManagementReader, StoreUnavailable

CONTRACT_VERSION = 1
MAX_EVENT_LIMIT = 500


class Command(StrEnum):
    PING = "ping"
    LIST_INSTANCES = "list_instances"
    GET_STATUS = "get_status"
    GET_EVENTS = "get_events"


# Reserved for the remote-control issue; refused until implemented there.
RESERVED_COMMANDS = frozenset(("request_stop", "pause_trading", "resume_trading",
                               "close_position"))


class ContractError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class ControlRequest:
    command: Command
    environment: str | None = None
    instance_id: str | None = None
    limit: int = 50
    after_id: int | None = None
    version: int = CONTRACT_VERSION

    def __post_init__(self):
        if type(self.version) is not int:
            raise ContractError("invalid_request")
        if self.version != CONTRACT_VERSION:
            raise ContractError("unsupported_contract_version")
        if not isinstance(self.command, Command):
            raise ContractError("unknown_command")
        if self.environment is not None and (not isinstance(self.environment, str)
                                             or self.environment not in schema.ENVIRONMENTS):
            raise ContractError("invalid_request")
        if self.instance_id is not None and not schema.valid_instance_id(self.instance_id):
            raise ContractError("invalid_request")
        if type(self.limit) is not int or not 1 <= self.limit <= MAX_EVENT_LIMIT:
            raise ContractError("invalid_request")
        if self.after_id is not None and (type(self.after_id) is not int or self.after_id < 0):
            raise ContractError("invalid_request")

    @classmethod
    def from_dict(cls, data) -> "ControlRequest":
        """Validate a decoded JSON object. Field types are checked before any lookup, so
        malformed input yields a fixed error code, never an exception."""
        if not isinstance(data, dict) or not all(isinstance(key, str) for key in data):
            raise ContractError("invalid_request")
        name = data.get("command")
        if not isinstance(name, str):
            raise ContractError("invalid_request")
        if name in RESERVED_COMMANDS:
            raise ContractError("command_not_implemented")
        try:
            command = Command(name)
        except ValueError:
            raise ContractError("unknown_command") from None
        allowed = {"command", "environment", "instance_id", "limit", "after_id", "version"}
        if set(data) - allowed:
            raise ContractError("invalid_request")
        return cls(command=command, **{key: data[key] for key in allowed - {"command"}
                                       if key in data})


@dataclass(frozen=True)
class ControlResponse:
    ok: bool
    command: str | None
    data: dict = field(default_factory=dict)
    error: str | None = None
    version: int = CONTRACT_VERSION

    def to_dict(self) -> dict:
        return {"version": self.version, "ok": self.ok, "command": self.command,
                "data": self.data, "error": self.error}


class ManagementInterface:
    """Answer ``ControlRequest``s from the local store; never contacts a broker."""

    def __init__(self, reader: ManagementReader, *, clock=schema.utc_now):
        self.reader = reader
        self._clock = clock

    def handle(self, request) -> ControlResponse:
        command = None
        try:
            if isinstance(request, dict):
                command = request.get("command") if isinstance(request.get("command"), str) else None
                request = ControlRequest.from_dict(request)
            if not isinstance(request, ControlRequest):
                raise ContractError("invalid_request")
            command = request.command.value
            if request.command is Command.PING:
                data = {"contract_version": CONTRACT_VERSION,
                        "schema_version": schema.SCHEMA_VERSION}
            elif request.command is Command.LIST_INSTANCES:
                data = {"instances": [entry for entry in self.reader.instances()
                                      if request.environment in (None, entry["environment"])]}
            elif request.command is Command.GET_STATUS:
                environment, instance_id = self._select(request)
                status = self.reader.status(environment, instance_id)
                process = self.reader.process(environment, instance_id)
                data = {"environment": environment, "instance_id": instance_id,
                        "process": process, "status": status,
                        "assessment": schema.assess(status, now=self._clock(), process=process)}
            else:
                environment, instance_id = self._select(request)
                data = {"environment": environment, "instance_id": instance_id,
                        "events": self.reader.events(environment, instance_id, limit=request.limit,
                                                     after_id=request.after_id)}
        except ContractError as error:
            return ControlResponse(False, command, error=error.code)
        except StoreUnavailable as error:
            return ControlResponse(False, command, error=error.reason)
        return ControlResponse(True, command, data)

    def _select(self, request):
        """The one recorded instance matching the request's environment and ID."""
        matches = [(entry["environment"], entry["instance_id"]) for entry in self.reader.instances()
                   if request.environment in (None, entry["environment"])
                   and request.instance_id in (None, entry["instance_id"])]
        if not matches:
            raise ContractError("instance_not_found")
        if len(matches) > 1:
            raise ContractError("instance_ambiguous")
        return matches[0]
