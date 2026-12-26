#!/usr/bin/env python3
"""MCP Server - ssh-ops

MCP stdio protocol wrapper around ssh_client.py.
"""
import contextlib
import io
import json
import re
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace as _dataclass_replace
from hashlib import sha1
from typing import Callable, Dict, Tuple

# MCP stdio is UTF-8. Force all three streams on Windows; stdout must contain
# only MCP JSON messages.
if sys.stdin.encoding != "utf-8":
    sys.stdin = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="strict")
if sys.stdout.encoding != "utf-8":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

from ssh_client import ConnectionPool, pool


SERVER_INFO = {
    "name": "ssh-ops",
    "title": "SSH Alias MCP",
    "version": "1.0.0",
    "description": "Run configured SSH commands, scripts, aliases, uploads, and downloads.",
}
SUPPORTED_PROTOCOL_VERSIONS = [
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
]
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]
MCP_INSTRUCTIONS = (
    "Use ssh_list_servers first to discover configured servers. "
    "Use ssh_list_aliases before ssh_run_alias unless you already know the alias name. "
    "Server config create, update, copy, and delete tools modify local YAML files. "
    "Commands, uploads, downloads, and aliases can modify remote systems. "
    "Remote-operation tools accept a one-off 'target' object (host, user, "
    "credentials) instead of 'server': nothing is written to the config and "
    "the connection closes when the call ends. "
    "Use ssh_read_file/ssh_write_file for small text files (no download); "
    "use ssh_job_start/ssh_job_status/ssh_job_kill/ssh_job_list for commands "
    "that outlive one request timeout (bash servers). "
    "After a verified host key rotation (a rebuilt or reimaged machine), "
    "clear the stale entry with ssh_forget_host_key instead of editing "
    "known_hosts by hand."
)
TOOL_NAME_MAX_LENGTH = 128
SECRET_FIELDS = {
    "key_password",
    "password",
    "passphrase",
    "private_key",
    "private_key_path",
    "proxy_password",
    "sudo_password",
    "token",
    "secret",
}


@dataclass(frozen=True)
class ArgSpec:
    name: str
    json_type: str
    description: str
    required: bool = False
    default: object = None

    def schema(self) -> dict:
        data = {"type": self.json_type, "description": self.description}
        if not self.required and self.default is not None:
            data["default"] = self.default
        return data


@dataclass(frozen=True)
class ToolSpec:
    name: str
    title: str
    description: str
    args: Tuple[ArgSpec, ...]
    annotations: dict
    handler: Callable[[dict], dict]
    # "none": no target argument. "supported": target replaces server for
    # one connection. "config-only": explain why a supplied target is rejected.
    target: str = "none"

    def tool(self) -> dict:
        input_schema = {
            "type": "object",
            "additionalProperties": False,
        }
        properties = {arg.name: arg.schema() for arg in self.args}
        required = [arg.name for arg in self.args if arg.required]
        if self.target == "supported":
            properties["target"] = _target_property()
            required.remove("server")
            properties["server"]["description"] = (
                "Configured server name; provide either server or target"
            )
            properties["server"]["minLength"] = 1
            input_schema["oneOf"] = [{"required": ["server"]},
                                     {"required": ["target"]}]
        if properties:
            input_schema["properties"] = properties
            if required:
                input_schema["required"] = required
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": input_schema,
            "annotations": self.annotations,
        }


class McpProtocolError(Exception):
    def __init__(self, code: int, message: str, data=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def mcp_result(content: list, is_error: bool = False) -> dict:
    return {"content": content, "isError": is_error}


def mcp_text(text: str, is_error: bool = False) -> dict:
    return mcp_result([{"type": "text", "text": text}], is_error)


def jsonrpc_error(req_id, code: int, message: str, data=None) -> dict:
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": error}


def jsonrpc_result(req_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _require_object(value, name: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise McpProtocolError(-32602, f"{name} must be an object")
    return value


_TARGET_DESCRIPTION = (
    "One-off target instead of a configured server: {host, user, port?, "
    "password?, key?, key_password?, sudo_password?, shell?, timeout?, "
    "scripts_dir?, host_key_checking?}. Used instead of server when the "
    "machine has no YAML entry: nothing is read from or written to the "
    "servers dir, the connection closes when the call ends, and "
    "host_key_checking (tofu|strict|insecure) overrides the global policy "
    "for this call only."
)
_CONFIG_ONLY_TARGET_NOTE = (
    "Not supported here: aliases and scripts_dir come from the server's "
    "YAML config, so this tool needs a configured server."
)


def _target_property() -> dict:
    return {
        "type": "object",
        "description": _TARGET_DESCRIPTION,
        "additionalProperties": False,
        "required": ["host", "user"],
        "properties": {
            "host": {"type": "string", "pattern": r"\S", "description": "Hostname or IP address"},
            "user": {"type": "string", "pattern": r"\S", "description": "SSH user"},
            "port": {"type": "integer", "minimum": 1, "maximum": 65535,
                     "description": "SSH port (default 22)"},
            "password": {"type": "string", "description": "Password (secret)"},
            "key": {"type": "string", "description": "Private key file path"},
            "key_password": {"type": "string", "description": "Private key passphrase (secret)"},
            "sudo_password": {"type": "string", "description": "Sudo password (secret; defaults to password)"},
            "shell": {"type": "string", "enum": ["bash", "cmd", "powershell"],
                      "description": "Remote shell (default bash)"},
            "timeout": {"type": "integer", "minimum": 1,
                        "description": "SSH and default operation timeout in seconds (default from config.yaml)"},
            "scripts_dir": {"type": "string", "description": "Remote scripts/jobs base directory"},
            "host_key_checking": {"type": "string", "enum": ["tofu", "strict", "insecure"],
                                  "description": "Host key policy (default from config.yaml)"},
        },
    }


def _validate_tool_args(args: dict, specs: Tuple[ArgSpec, ...],
                        target_mode: str = "none") -> dict:
    allowed = {spec.name for spec in specs}
    if target_mode != "none":
        allowed.add("target")
    unknown = sorted(set(args) - allowed)
    if unknown:
        raise McpProtocolError(-32602, f"Unknown argument(s): {', '.join(unknown)}")
    target = None
    if target_mode == "config-only" and "target" in args:
        raise McpProtocolError(-32602, _CONFIG_ONLY_TARGET_NOTE)
    if target_mode == "supported":
        if ("server" in args) == ("target" in args):
            raise McpProtocolError(-32602, "Provide exactly one of server or target")
        if "target" in args:
            try:
                target = ConnectionPool.validate_target(args["target"])
            except ValueError as exc:
                raise McpProtocolError(-32602, str(exc)) from exc
    values = {}
    for spec in specs:
        value = args.get(spec.name, spec.default)
        required = spec.required
        if target_mode == "supported" and spec.name == "server":
            required = target is None
        if required and (value is None or value == ""):
            raise McpProtocolError(
                -32602,
                f"Missing or invalid required {spec.json_type} argument: {spec.name}",
            )
        if value is None:
            values[spec.name] = None
            continue
        if spec.json_type == "string" and not isinstance(value, str):
            raise McpProtocolError(-32602, f"Invalid string argument: {spec.name}")
        if spec.json_type == "string" and required and not value:
            raise McpProtocolError(
                -32602,
                f"Missing or invalid required string argument: {spec.name}",
            )
        if spec.json_type == "boolean" and not isinstance(value, bool):
            raise McpProtocolError(-32602, f"Invalid boolean argument: {spec.name}")
        if spec.json_type == "object" and not isinstance(value, dict):
            raise McpProtocolError(-32602, f"Invalid object argument: {spec.name}")
        if spec.json_type == "number":
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise McpProtocolError(-32602, f"Invalid number argument: {spec.name}")
            if value < 0:
                raise McpProtocolError(-32602, f"{spec.name} must be >= 0")
        values[spec.name] = value
    if target_mode == "supported":
        values["target"] = target
    return values


def _sanitize_tool_part(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("._-")
    return value or "unnamed"


def _alias_tool_base(server: str, alias_name: str) -> str:
    return f"ssh_alias.{_sanitize_tool_part(server)}.{_sanitize_tool_part(alias_name)}"


def _unique_alias_tool_name(server: str, alias_name: str, used: set) -> str:
    base = _alias_tool_base(server, alias_name)
    tool_name = base[:TOOL_NAME_MAX_LENGTH]
    if tool_name not in used:
        used.add(tool_name)
        return tool_name

    digest = sha1(f"{server}\0{alias_name}".encode("utf-8")).hexdigest()[:8]
    suffix = f".{digest}"
    tool_name = base[:TOOL_NAME_MAX_LENGTH - len(suffix)] + suffix
    if tool_name not in used:
        used.add(tool_name)
        return tool_name

    counter = 2
    while True:
        suffix = f".{digest}.{counter}"
        tool_name = base[:TOOL_NAME_MAX_LENGTH - len(suffix)] + suffix
        if tool_name not in used:
            used.add(tool_name)
            return tool_name
        counter += 1


_ALIAS_SPECS_TTL_SECONDS = 10.0
_alias_specs_state = {"monotonic": 0.0, "specs": None}
_alias_specs_lock = threading.Lock()


def _build_alias_tool_specs() -> Dict[str, ToolSpec]:
    specs = {}
    used = set()
    for sv in pool.list_servers():
        server = sv["name"]
        try:
            conn = pool.get(server)
            alias_list = conn.list_aliases()
        except Exception:
            continue
        for alias in alias_list:
            alias_name = alias["name"]
            tool_name = _unique_alias_tool_name(server, alias_name, used)
            desc = alias.get("desc", "")
            if "inline" in alias:
                script_hint = f"(runs inline: {alias['inline']})"
            else:
                script_hint = f"(runs script: {alias.get('script', '')})"
            specs[tool_name] = ToolSpec(
                name=tool_name,
                title=f"{server}: {alias_name}",
                description=f"[{server}] {desc} {script_hint}".strip(),
                args=(),
                annotations={"readOnlyHint": False, "destructiveHint": True},
                handler=_run_alias_handler(server, alias_name),
            )
    return specs


def _alias_tool_specs() -> Dict[str, ToolSpec]:
    """Cached alias-derived tool specs (TTL) so every tools/call does not
    rebuild them by re-reading every server config."""
    with _alias_specs_lock:
        now = time.monotonic()
        cached = _alias_specs_state["specs"]
        if cached is not None and now - _alias_specs_state["monotonic"] < _ALIAS_SPECS_TTL_SECONDS:
            return cached
        specs = _build_alias_tool_specs()
        _alias_specs_state["specs"] = specs
        _alias_specs_state["monotonic"] = now
        return specs


def invalidate_alias_tool_specs() -> None:
    """Drop the cached alias tool specs (call after server config changes)."""
    with _alias_specs_lock:
        _alias_specs_state["specs"] = None
        _alias_specs_state["monotonic"] = 0.0


def _run_alias_handler(server: str, alias_name: str) -> Callable[[dict], dict]:
    def handler(args: dict) -> dict:
        conn = pool.get(server)
        return _with_execution_summary(
            conn.run_alias(alias_name),
            _alias_execution_summary(conn, server, alias_name),
        )

    return handler


def _alias_execution_summary(conn, server: str, alias_name: str) -> list:
    lines = [
        f"Tool: ssh_alias.{server}.{alias_name}",
        f"Server: {server}",
        f"Alias: {alias_name}",
    ]
    for alias in getattr(conn, "aliases", []):
        if alias.get("name") != alias_name:
            continue
        if "inline" in alias:
            lines.append(f"Inline command: {alias['inline']}")
        if "script" in alias:
            lines.append(f"Script: {alias['script']}")
        lines.append(f"Timeout: {alias.get('timeout', 300)}")
        lines.append(f"Sudo: {alias.get('sudo', False)}")
        break
    return lines


def _raw_output(result: dict) -> dict:
    lines = []
    if result.get("stdout"):
        lines.append(result["stdout"].rstrip())
    if result.get("stderr"):
        lines.append("STDERR:\n" + result["stderr"].rstrip())
    if result.get("code", 0) != 0:
        lines.append(f"\nExited with code {result['code']}")
    text = "\n".join(lines) if lines else "(empty output)"
    return mcp_text(text, result.get("code", 0) != 0)


def _with_execution_summary(result: dict, lines: list) -> dict:
    output = _raw_output(result)
    header = "\n".join(lines)
    text = output["content"][0]["text"]
    output["content"][0]["text"] = f"{header}\n\n{text}"
    return output


def _json_text(payload: dict) -> dict:
    return mcp_text(json.dumps(payload, indent=2, ensure_ascii=False))


def _server_conn(args: dict):
    return pool.get(args["server"])


def _server_label(args: dict) -> str:
    """Display name for the summary header: server name, or user@host[:port]."""
    server = args.get("server")
    if server:
        return server
    target = args.get("target") or {}
    label = f"{target.get('user')}@{target.get('host')}"
    port = target.get("port")
    if port and int(port) != 22:
        label += f":{port}"
    return label


@contextlib.contextmanager
def _connection(args: dict):
    """Yield the connection for a call; a target-built connection is closed
    right after, so ad-hoc credentials and transports never linger."""
    if args.get("server"):
        yield _server_conn(args)
        return
    conn = pool.make_ephemeral(args["target"])
    try:
        yield conn
    finally:
        conn.close()


def _execution_summary(tool_name: str, server: str, fields: list) -> list:
    """Build the standard execution-summary header lines."""
    return [
        f"Tool: {tool_name}",
        f"Server: {server}",
        *[f"{label}: {value}" for label, value in fields],
    ]


def _timeout_field(requested, effective) -> tuple:
    """Summary field showing the effective timeout, flagging MCP clamping."""
    return ("Timeout", f"{effective}" + (
        f" (requested {requested}; limited by MCP transport)"
        if effective != requested else ""
    ))


def _passthrough(tool_name: str, method: str, *call_args: str,
                 summary=(), json_output: bool = False):
    """Handler factory for the "one connection method + standard summary" shape.

    ``call_args`` are argument names passed positionally to the connection
    method, in the method's signature order; a ``(name, default)`` entry
    replaces an explicit ``null`` argument with ``default`` (validation
    passes nulls through, matching the pre-factory handlers' coercion).
    A ``timeout`` entry is clamped to the MCP request lifetime and
    auto-annotated in the summary.
    ``summary`` items are ``(label, key)`` or ``(label, key, placeholder)``
    where key reads the call args, a computed result field via
    ``result:<key>``, or the clamping annotation via ``@timeout``.
    """
    def handler(args: dict) -> dict:
        with _connection(args) as conn:
            positional = []
            requested_timeout = None
            effective_timeout = None
            for name in call_args:
                default = None
                if isinstance(name, tuple):
                    name, default = name
                value = args[name]
                if value is None:
                    value = default
                if name == "timeout":
                    requested_timeout = value
                    value = effective_timeout = _mcp_safe_timeout(value)
                positional.append(value)
            result = getattr(conn, method)(*positional)
            if json_output:
                return _json_text({"tool": tool_name, "server": _server_label(args),
                                   **result})
            lines = [f"Tool: {tool_name}", f"Server: {_server_label(args)}"]
            for item in summary:
                label, key = item[0], item[1]
                if key == "@timeout":
                    lines.append("Timeout: " + _timeout_field(
                        requested_timeout, effective_timeout)[1])
                elif key.startswith("result:"):
                    # key[7:] strips the literal "result:" prefix (7 chars);
                    # a slice inside the f-string would confuse the ':' parser.
                    field = key[7:]
                    lines.append(f"{label}: {result[field]}")
                else:
                    value = args[key]
                    if (value is None or value == "") and len(item) > 2:
                        value = item[2]
                    lines.append(f"{label}: {value}")
            return _with_execution_summary(result, lines)
    return handler


def _handle_ssh_list_servers(args: dict) -> dict:
    servers = pool.list_servers()
    return _json_text({"count": len(servers), "servers": servers})


def _handle_ssh_create_server(args: dict) -> dict:
    result = pool.create_server(args["server"], args["config"])
    invalidate_alias_tool_specs()
    return _json_text(result)


def _handle_ssh_update_server(args: dict) -> dict:
    result = pool.update_server(args["server"], args["config"], replace=args["replace"])
    invalidate_alias_tool_specs()
    return _json_text(result)


def _handle_ssh_copy_server(args: dict) -> dict:
    result = pool.copy_server(args["source_server"], args["target_server"])
    invalidate_alias_tool_specs()
    return _json_text(result)


def _handle_ssh_delete_server(args: dict) -> dict:
    result = pool.delete_server(args["server"])
    invalidate_alias_tool_specs()
    return _json_text(result)


def _handle_ssh_forget_host_key(args: dict) -> dict:
    result = pool.forget_host_key(server_name=args["server"],
                                  host=args["host"], port=args["port"] or 22)
    return _json_text(result)


def _handle_ssh_job_start(args: dict) -> dict:
    with _connection(args) as conn:
        result = conn.job_start(
            args["command"],
            name=args["name"],
            timeout=int(args["timeout"] or 0),
            workdir=args["workdir"],
            sudo=args["sudo"],
        )
    return _with_execution_summary(
        result,
        _execution_summary("ssh_job_start", _server_label(args), [
            ("Command", args["command"]),
            ("Job id", result["job_id"]),
            ("Name", args["name"] or '(none)'),
            ("Job timeout", args["timeout"] or '(none)'),
            ("Workdir", args["workdir"] or '(home)'),
            ("Sudo", args["sudo"]),
        ]),
    )


def _handle_ssh_job_status(args: dict) -> dict:
    with _connection(args) as conn:
        status = conn.job_status(
            args["job_id"], tail_lines=int(args["tail_lines"] or 100))
    return _json_text({"tool": "ssh_job_status", "server": _server_label(args),
                       **status})


def _handle_ssh_job_kill(args: dict) -> dict:
    with _connection(args) as conn:
        result = conn.job_kill(args["job_id"])
    return _json_text({"tool": "ssh_job_kill", "server": _server_label(args),
                       **result})


def _handle_ssh_job_list(args: dict) -> dict:
    with _connection(args) as conn:
        result = conn.job_list(
            clean_days=int(args["clean_days"] or 0), sudo=args["sudo"])
    return _json_text({"tool": "ssh_job_list", "server": _server_label(args),
                       "count": result["count"], "jobs": result["jobs"]})


def _handle_ssh_run_alias(args: dict) -> dict:
    conn = _server_conn(args)
    return _with_execution_summary(
        conn.run_alias(args["alias_name"]),
        _alias_execution_summary(conn, args["server"], args["alias_name"]),
    )


def _handle_ssh_list_aliases(args: dict) -> dict:
    aliases = _server_conn(args).list_aliases()
    return _json_text({
        "tool": "ssh_list_aliases",
        "server": args["server"],
        "count": len(aliases),
        "aliases": aliases,
    })


def _tool_args_summary(name: str, args: dict) -> str:
    return "\n".join([
        f"Tool: {name}",
        "Arguments:",
        json.dumps(_redact_secrets(args), indent=2, ensure_ascii=False),
    ])


def _format_tool_exception(name: str, args: dict, exc: Exception) -> str:
    """Include the failed operation and timeout category in every MCP error."""
    timeout = args.get("timeout")
    is_timeout = (
        isinstance(exc, (TimeoutError, socket.timeout))
        or "timed out" in str(exc).lower()
    )
    category = "Timeout" if is_timeout else "Operation failed"
    details = str(exc).strip() or type(exc).__name__
    timeout_hint = f" Requested timeout: {timeout} seconds." if timeout else ""
    return (
        f"{_tool_args_summary(name, args)}\n\n"
        f"{category}: {details}.{timeout_hint}"
    )


def _redact_secrets(value):
    if isinstance(value, dict):
        return {
            key: "***REDACTED***" if key.lower() in SECRET_FIELDS else _redact_secrets(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_secrets(item) for item in value]
    return value


def _arg(name: str, json_type: str, description: str, required: bool = False, default=None) -> ArgSpec:
    return ArgSpec(name, json_type, description, required, default)


SERVER_ARG = _arg("server", "string", "Server name", required=True)
SUDO_ARG = _arg("sudo", "boolean", "Run as root via sudo", default=False)
TIMEOUT_300_ARG = _arg("timeout", "number", "Timeout in seconds (0 = server default)", default=300)
# Return before the caller's requested deadline, leaving a small margin for
# draining the SSH channel and serializing the JSON-RPC response.
MCP_RESPONSE_GRACE_SECONDS = 5


def _mcp_safe_timeout(timeout: float) -> float:
    """Bound one SSH command to the MCP transport request lifetime.

    0/None passes through unchanged so run() applies the server default.
    """
    if timeout is None or timeout <= 0:
        return timeout
    return max(1, timeout - min(MCP_RESPONSE_GRACE_SECONDS, timeout * 0.1))


STATIC_TOOLS = {
    "ssh_create_server": ToolSpec(
        name="ssh_create_server",
        title="Create SSH Server",
        description="Create a local YAML server configuration. Existing files are never overwritten.",
        args=(
            SERVER_ARG,
            _arg(
                "config",
                "object",
                "Server config: {server: {host, user, port?, key?, key_password?, "
                "password?, sudo_password?, shell?}, extends?: [base.yml], "
                "aliases?: [{name, inline|script, desc?, sudo?, timeout?}]}. "
                "Without 'extends', server.host and server.user are required; "
                "see docs/reference.md#configuration for all fields.",
                required=True,
            ),
        ),
        annotations={"readOnlyHint": False, "destructiveHint": False},
        handler=_handle_ssh_create_server,
    ),
    "ssh_update_server": ToolSpec(
        name="ssh_update_server",
        title="Update SSH Server",
        description="Recursively merge a local server configuration patch, or replace the full config.",
        args=(
            SERVER_ARG,
            _arg(
                "config",
                "object",
                "Config object with the same shape as ssh_create_server's "
                "config; merged recursively, or used whole when replace=true",
                required=True,
            ),
            _arg("replace", "boolean", "Replace the full config instead of merging", default=False),
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True},
        handler=_handle_ssh_update_server,
    ),
    "ssh_copy_server": ToolSpec(
        name="ssh_copy_server",
        title="Copy SSH Server",
        description="Copy a local server configuration to a new name. Existing files are never overwritten.",
        args=(
            _arg("source_server", "string", "Existing server name", required=True),
            _arg("target_server", "string", "New server name", required=True),
        ),
        annotations={"readOnlyHint": False, "destructiveHint": False},
        handler=_handle_ssh_copy_server,
    ),
    "ssh_delete_server": ToolSpec(
        name="ssh_delete_server",
        title="Delete SSH Server",
        description="Permanently delete one local YAML server configuration.",
        args=(SERVER_ARG,),
        annotations={"readOnlyHint": False, "destructiveHint": True},
        handler=_handle_ssh_delete_server,
    ),
    "ssh_forget_host_key": ToolSpec(
        name="ssh_forget_host_key",
        title="Forget Stored Host Key",
        description=(
            "Remove stored host keys for one endpoint so the next "
            "connection re-records the current key (tofu) or accepts it "
            "after manual verification (strict). Use after a verified key "
            "rotation, e.g. a rebuilt or reimaged machine. Exactly one of "
            "server (resolves host and port from its YAML) or host "
            "(+ optional port) is required."
        ),
        args=(
            _arg("server", "string",
                 "Configured server name; provide either server or host"),
            _arg("host", "string",
                 "Raw endpoint host; provide either server or host"),
            _arg("port", "number", "Endpoint port (with host; default 22)"),
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True},
        handler=_handle_ssh_forget_host_key,
    ),
    "ssh_run": ToolSpec(
        name="ssh_run",
        title="Run SSH Command",
        description="Execute a command on a remote server. Set sudo=true to run as root.",
        args=(
            SERVER_ARG,
            _arg("command", "string", "Command to execute", required=True),
            _arg("timeout", "number", "Timeout in seconds (0 = server default)", default=300),
            SUDO_ARG,
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True},
        handler=_passthrough("ssh_run", "run", "command", "timeout", "sudo",
                             summary=(("Command", "command"),
                                      ("Timeout", "@timeout"),
                                      ("Sudo", "sudo"))),
    ),
    "ssh_upload_script": ToolSpec(
        name="ssh_upload_script",
        title="Upload SSH Script",
        description="Upload a local script to the server scripts_dir.",
        args=(
            SERVER_ARG,
            _arg("local_path", "string", "Local script path", required=True),
            _arg("script_name", "string", "Optional rename"),
            _arg("run_immediately", "boolean", "Run after upload", default=False),
            TIMEOUT_300_ARG,
            _arg("overwrite", "boolean", "Overwrite existing script", default=True),
            SUDO_ARG,
        ),
        annotations={"readOnlyHint": False, "destructiveHint": False},
        handler=_passthrough("ssh_upload_script", "upload_script",
                             "local_path", "script_name", "run_immediately",
                             "timeout", "overwrite", "sudo",
                             summary=(("Local path", "local_path"),
                                      ("Script name", "script_name", "(same as local filename)"),
                                      ("Run immediately", "run_immediately"),
                                      ("Timeout", "@timeout"),
                                      ("Overwrite", "overwrite"),
                                      ("Sudo", "sudo"))),
    ),
    "ssh_upload_file": ToolSpec(
        name="ssh_upload_file",
        title="Upload SSH File",
        description="Upload one local file to an explicit remote path.",
        args=(
            SERVER_ARG,
            _arg("local_path", "string", "Local file path", required=True),
            _arg("remote_path", "string", "Remote destination path", required=True),
            TIMEOUT_300_ARG,
            _arg("overwrite", "boolean", "Overwrite existing remote file", default=True),
            SUDO_ARG,
            _arg("executable", "boolean", "Set execute permission on Unix", default=False),
        ),
        annotations={"readOnlyHint": False, "destructiveHint": False},
        handler=_passthrough("ssh_upload_file", "upload_file",
                             "local_path", "remote_path", "timeout",
                             "overwrite", "sudo", "executable",
                             summary=(("Local path", "local_path"),
                                      ("Remote path", "remote_path"),
                                      ("Timeout", "@timeout"),
                                      ("Overwrite", "overwrite"),
                                      ("Sudo", "sudo"),
                                      ("Executable", "executable"))),
    ),
    "ssh_run_script": ToolSpec(
        name="ssh_run_script",
        title="Run SSH Script",
        description="Execute an uploaded script from scripts_dir.",
        args=(
            SERVER_ARG,
            _arg("script_name", "string", "Script filename", required=True),
            TIMEOUT_300_ARG,
            _arg("sudo", "boolean", "Run as root", default=False),
        ),
        annotations={"readOnlyHint": False, "destructiveHint": False},
        handler=_passthrough("ssh_run_script", "run_script",
                             "script_name", "timeout", "sudo",
                             summary=(("Script", "script_name"),
                                      ("Timeout", "@timeout"),
                                      ("Sudo", "sudo"))),
    ),
    "ssh_list_scripts": ToolSpec(
        name="ssh_list_scripts",
        title="List SSH Scripts",
        description="List uploaded scripts on the remote server.",
        args=(SERVER_ARG, _arg("sudo", "boolean", "List as root", default=False)),
        annotations={"readOnlyHint": True},
        handler=_passthrough("ssh_list_scripts", "list_scripts", "sudo",
                             summary=(("Sudo", "sudo"),)),
    ),
    "ssh_read_file": ToolSpec(
        name="ssh_read_file",
        title="Read Remote Text File",
        description=(
            "Read a byte slice of a remote text file over SFTP; page through "
            "large logs with the returned next offset. Refuses binary or "
            "non-UTF-8 content (use ssh_download_file for those)."
        ),
        args=(
            SERVER_ARG,
            _arg("remote_path", "string", "Remote file path", required=True),
            _arg("offset", "number", "Byte offset to start from (default 0)", default=0),
            _arg("max_bytes", "number", "Max bytes to return (default 65536, cap 1 MiB)", default=65536),
            _arg("sudo", "boolean", "Read root-owned files via sudo stage", default=False),
        ),
        annotations={"readOnlyHint": True},
        handler=_passthrough("ssh_read_file", "read_file",
                             "remote_path", ("offset", 0),
                             ("max_bytes", 65536), "sudo",
                             summary=(("Remote path", "remote_path"),
                                      ("Offset", "result:offset"),
                                      ("Size", "result:size"),
                                      ("Next offset", "result:next_offset"),
                                      ("EOF", "result:eof"),
                                      ("Sudo", "sudo"))),
    ),
    "ssh_write_file": ToolSpec(
        name="ssh_write_file",
        title="Write Remote Text File",
        description=(
            "Write or append UTF-8 text to a remote file over SFTP, with no "
            "shell quoting involved. Overwriting keeps the current mode/owner."
        ),
        args=(
            SERVER_ARG,
            _arg("remote_path", "string", "Remote file path", required=True),
            _arg("content", "string", "Text content (UTF-8)", required=True),
            _arg("append", "boolean", "Append instead of overwrite", default=False),
            _arg("sudo", "boolean", "Write as root via sudo stage", default=False),
        ),
        annotations={"readOnlyHint": False, "destructiveHint": False},
        handler=_passthrough("ssh_write_file", "write_file",
                             "remote_path", "content", "append", "sudo",
                             summary=(("Remote path", "remote_path"),
                                      ("Bytes", "result:bytes"),
                                      ("Append", "append"),
                                      ("Sudo", "sudo"))),
    ),
    "ssh_job_start": ToolSpec(
        name="ssh_job_start",
        title="Start SSH Background Job",
        description=(
            "Start a long-running command in the background and return a job "
            "id immediately (bash servers). State lives on the remote, so it "
            "survives MCP restarts; poll with ssh_job_status."
        ),
        args=(
            SERVER_ARG,
            _arg("command", "string", "Command to run in the background", required=True),
            _arg("name", "string", "Optional label for listings"),
            _arg("timeout", "number", "Kill the job after this many seconds (0 = no limit)", default=0),
            _arg("workdir", "string", "Directory to run in (default: home)"),
            _arg("sudo", "boolean", "Run as root", default=False),
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True},
        handler=_handle_ssh_job_start,
    ),
    "ssh_job_status": ToolSpec(
        name="ssh_job_status",
        title="Check SSH Job Status",
        description=(
            "Report a job's state (running|exited|killed|lost), exit code, "
            "and the tail of its stdout/stderr logs."
        ),
        args=(
            SERVER_ARG,
            _arg("job_id", "string", "Job id returned by ssh_job_start", required=True),
            _arg("tail_lines", "number", "Log lines to return per stream (default 100)", default=100),
        ),
        annotations={"readOnlyHint": True},
        handler=_handle_ssh_job_status,
    ),
    "ssh_job_kill": ToolSpec(
        name="ssh_job_kill",
        title="Kill SSH Job",
        description="Terminate a running job and its whole process group (TERM, then KILL).",
        args=(
            SERVER_ARG,
            _arg("job_id", "string", "Job id returned by ssh_job_start", required=True),
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True},
        handler=_handle_ssh_job_kill,
    ),
    "ssh_job_list": ToolSpec(
        name="ssh_job_list",
        title="List SSH Jobs",
        description=(
            "List background jobs on a server with their states; optionally "
            "delete finished jobs whose exit marker is older than N days."
        ),
        args=(
            SERVER_ARG,
            _arg("clean_days", "number", "Drop finished jobs older than this many days (0 = keep)", default=0),
            _arg("sudo", "boolean", "Also see root-owned job dirs", default=False),
        ),
        annotations={"readOnlyHint": True},
        handler=_handle_ssh_job_list,
    ),
    "ssh_list_servers": ToolSpec(
        name="ssh_list_servers",
        title="List SSH Servers",
        description="List all available server configurations.",
        args=(),
        annotations={"readOnlyHint": True},
        handler=_handle_ssh_list_servers,
    ),
    "ssh_download": ToolSpec(
        name="ssh_download",
        title="Download SSH File",
        description="Download a file or directory from the remote server to a local path.",
        args=(
            SERVER_ARG,
            _arg("remote_path", "string", "Remote file or directory path", required=True),
            _arg("local_path", "string", "Local file or directory path", required=True),
            _arg("pattern", "string", "Optional regex filename filter"),
            TIMEOUT_300_ARG,
            _arg("overwrite", "boolean", "Overwrite existing local files", default=True),
            _arg("sudo", "boolean", "Read root-owned files via sudo stage", default=False),
        ),
        annotations={"readOnlyHint": False, "destructiveHint": False},
        handler=_passthrough("ssh_download", "download",
                             "remote_path", "local_path", "timeout",
                             "pattern", "overwrite", "sudo",
                             summary=(("Remote path", "remote_path"),
                                      ("Local path", "local_path"),
                                      ("Pattern", "pattern", "(none)"),
                                      ("Timeout", "@timeout"),
                                      ("Overwrite", "overwrite"),
                                      ("Sudo", "sudo"))),
    ),
    "ssh_download_file": ToolSpec(
        name="ssh_download_file",
        title="Download SSH Single File",
        description="Download one remote file to an explicit local path.",
        args=(
            SERVER_ARG,
            _arg("remote_path", "string", "Remote file path", required=True),
            _arg("local_path", "string", "Local destination path", required=True),
            TIMEOUT_300_ARG,
            _arg("overwrite", "boolean", "Overwrite existing local file", default=True),
            SUDO_ARG,
        ),
        annotations={"readOnlyHint": False, "destructiveHint": False},
        handler=_passthrough("ssh_download_file", "download_file",
                             "remote_path", "local_path", "timeout",
                             "overwrite", "sudo",
                             summary=(("Remote path", "remote_path"),
                                      ("Local path", "local_path"),
                                      ("Timeout", "@timeout"),
                                      ("Overwrite", "overwrite"),
                                      ("Sudo", "sudo"))),
    ),
    "ssh_download_script": ToolSpec(
        name="ssh_download_script",
        title="Download SSH Script",
        description="Download one script from the server scripts_dir.",
        args=(
            SERVER_ARG,
            _arg("script_name", "string", "Script filename", required=True),
            _arg("local_path", "string", "Local destination path", required=True),
            TIMEOUT_300_ARG,
            _arg("overwrite", "boolean", "Overwrite existing local file", default=True),
            _arg("sudo", "boolean", "Read as root via sudo stage", default=False),
        ),
        annotations={"readOnlyHint": False, "destructiveHint": False},
        handler=_passthrough("ssh_download_script", "download_script",
                             "script_name", "local_path", "timeout",
                             "overwrite", "sudo",
                             summary=(("Script", "script_name"),
                                      ("Local path", "local_path"),
                                      ("Timeout", "@timeout"),
                                      ("Overwrite", "overwrite"),
                                      ("Sudo", "sudo"))),
    ),
    "ssh_upload_all_scripts": ToolSpec(
        name="ssh_upload_all_scripts",
        title="Upload All SSH Scripts",
        description="Upload all scripts referenced by alias definitions.",
        args=(SERVER_ARG, _arg("sudo", "boolean", "Install as root", default=False)),
        annotations={"readOnlyHint": False, "destructiveHint": False},
        handler=_passthrough("ssh_upload_all_scripts", "upload_all_scripts",
                             "sudo",
                             summary=(("Sudo", "sudo"),)),
    ),
    "ssh_run_alias": ToolSpec(
        name="ssh_run_alias",
        title="Run SSH Alias",
        description="Run an alias-defined quick command.",
        args=(
            SERVER_ARG,
            _arg("alias_name", "string", "Alias name", required=True),
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True},
        handler=_handle_ssh_run_alias,
    ),
    "ssh_list_aliases": ToolSpec(
        name="ssh_list_aliases",
        title="List SSH Aliases",
        description="List quick commands configured for a server.",
        args=(SERVER_ARG,),
        annotations={"readOnlyHint": True},
        handler=_handle_ssh_list_aliases,
    ),
}

# Target modes (see ToolSpec.target) are set here in one place so the schema
# injection in ToolSpec.tool() and the validation stay a single mechanism.
for _name in ("ssh_run", "ssh_upload_file", "ssh_read_file", "ssh_write_file",
              "ssh_job_start", "ssh_job_status", "ssh_job_kill",
              "ssh_job_list", "ssh_download", "ssh_download_file"):
    STATIC_TOOLS[_name] = _dataclass_replace(STATIC_TOOLS[_name],
                                             target="supported")
for _name in ("ssh_upload_script", "ssh_run_script", "ssh_list_scripts",
              "ssh_download_script", "ssh_upload_all_scripts",
              "ssh_run_alias", "ssh_list_aliases"):
    STATIC_TOOLS[_name] = _dataclass_replace(STATIC_TOOLS[_name],
                                             target="config-only")


def _tool_specs() -> Dict[str, ToolSpec]:
    specs = dict(STATIC_TOOLS)
    specs.update(_alias_tool_specs())
    return specs


def handle_tools_call(params: dict) -> dict:
    params = _require_object(params, "params")
    name = params.get("name")
    if not isinstance(name, str) or not name:
        raise McpProtocolError(-32602, "Missing or invalid tool name")
    args = _require_object(params.get("arguments", {}), "arguments")

    spec = STATIC_TOOLS.get(name)
    if spec is None:
        spec = _alias_tool_specs().get(name)
    if spec is None:
        raise McpProtocolError(-32602, f"Unknown tool: {name}")
    return spec.handler(_validate_tool_args(args, spec.args, spec.target))


def _build_tools_list() -> list:
    return [spec.tool() for spec in _tool_specs().values()]


def _negotiate_protocol_version(params: dict) -> str:
    requested = params.get("protocolVersion")
    if requested in SUPPORTED_PROTOCOL_VERSIONS:
        return requested
    return LATEST_PROTOCOL_VERSION


def handle_request(req: dict):
    if not isinstance(req, dict):
        raise McpProtocolError(-32600, "Invalid Request")
    if req.get("jsonrpc") != "2.0":
        raise McpProtocolError(-32600, "Invalid Request")
    if "method" not in req or not isinstance(req.get("method"), str):
        raise McpProtocolError(-32600, "Invalid Request")

    method = req["method"]
    is_notification = "id" not in req
    req_id = req.get("id")

    if is_notification:
        return None

    params = _require_object(req.get("params", {}), "params")

    if method == "initialize":
        return jsonrpc_result(req_id, {
            "protocolVersion": _negotiate_protocol_version(params),
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
            "instructions": MCP_INSTRUCTIONS,
        })

    if method == "ping":
        return jsonrpc_result(req_id, {})

    if method == "tools/list":
        cursor = params.get("cursor")
        if cursor not in (None, ""):
            raise McpProtocolError(-32602, "Invalid or expired pagination cursor")
        return jsonrpc_result(req_id, {"tools": _build_tools_list()})

    if method == "tools/call":
        try:
            return jsonrpc_result(req_id, handle_tools_call(params))
        except McpProtocolError:
            raise
        except Exception as e:
            name = params.get("name", "")
            args = _require_object(params.get("arguments", {}), "arguments")
            text = _format_tool_exception(name, args, e)
            return jsonrpc_result(req_id, mcp_text(text, True))

    raise McpProtocolError(-32601, f"Method not found: {method}")


def handle_message(msg):
    if isinstance(msg, list):
        if not msg:
            return jsonrpc_error(None, -32600, "Invalid Request")
        responses = []
        for item in msg:
            resp = _handle_message_item(item)
            if resp is not None:
                responses.append(resp)
        return responses or None
    return _handle_message_item(msg)


def _handle_message_item(item):
    try:
        return handle_request(item)
    except McpProtocolError as e:
        req_id = item.get("id") if isinstance(item, dict) and "id" in item else None
        return jsonrpc_error(req_id, e.code, e.message, e.data)
    except Exception as e:
        req_id = item.get("id") if isinstance(item, dict) and "id" in item else None
        return jsonrpc_error(req_id, -32603, str(e))


def _dumps_utf8_safe(msg) -> str:
    """Serialize a response, never emitting unencodable lone surrogates.

    Legacy server configs may contain literal ``\\udcxx`` YAML escapes that
    load as real surrogates; they are legal str characters but unencodable
    as UTF-8, so a plain ``sys.stdout.write`` would raise inside the request
    worker thread and silently drop the whole response. Fall back to the
    ASCII-escaped (still valid JSON) form instead.
    """
    line = json.dumps(msg, ensure_ascii=False)
    try:
        line.encode("utf-8")
    except UnicodeEncodeError:
        line = json.dumps(msg, ensure_ascii=True)
    return line


def write_response(msg):
    line = _dumps_utf8_safe(msg) + "\n"
    with _WRITE_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


_WRITE_LOCK = threading.Lock()


# ── Streamable HTTP transport (spec-lite: single-JSON POST responses) ──

HTTP_HELP = """Transport options:
    (default)             MCP over stdio
    --http                MCP over Streamable HTTP (POST <path> with JSON-RPC)
    --host HOST           HTTP bind address (default 127.0.0.1)
    --port PORT           HTTP port (default 8802)
    --path PATH           HTTP endpoint path (default /mcp)
    --token SECRET        Require 'Authorization: Bearer <token>' (required
                          when binding beyond loopback)
"""


class _HttpSessions:
    def __init__(self):
        self._lock = threading.Lock()
        self._sessions: Dict[str, str] = {}

    def create(self, protocol_version: str) -> str:
        sid = sha1(f"{time.time_ns()}".encode()).hexdigest()
        with self._lock:
            self._sessions[sid] = protocol_version
        return sid

    def known(self, sid) -> bool:
        return bool(sid) and sid in self._sessions

    def drop(self, sid) -> bool:
        with self._lock:
            return self._sessions.pop(sid, None) is not None


def _make_http_handler(sessions: _HttpSessions, endpoint: str, token):
    from http.server import BaseHTTPRequestHandler

    class McpHttpHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "ssh-ops/1.0"

        def log_message(self, fmt, *args):
            print(f"[http] {self.address_string()} {fmt % args}",
                  file=sys.stderr)

        def _respond(self, code: int, body: bytes = b"", headers=()):
            self.send_response(code)
            for key, value in headers:
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _json(self, code: int, payload, headers=()):
            line = _dumps_utf8_safe(payload).encode("utf-8")
            self._respond(code, line,
                          (("Content-Type", "application/json"),) + tuple(headers))

        def _authorized(self) -> bool:
            return token is None or \
                self.headers.get("Authorization") == f"Bearer {token}"

        def _is_initialize(self, msg) -> bool:
            if isinstance(msg, dict):
                return msg.get("method") == "initialize" and "id" in msg
            return any(self._is_initialize(item) for item in msg
                       if isinstance(item, dict))

        def do_POST(self):
            if self.path.split("?", 1)[0] != endpoint:
                self._json(404, jsonrpc_error(None, -32601, "Unknown path"))
                return
            if not self._authorized():
                self._respond(401, b"Unauthorized")
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                length = 0
            try:
                msg = json.loads(self.rfile.read(length).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._json(400, jsonrpc_error(None, -32700, "Parse error"))
                return

            version = self.headers.get("Mcp-Protocol-Version")
            if version is not None and version not in SUPPORTED_PROTOCOL_VERSIONS:
                self._respond(400, b"Unsupported protocol version")
                return

            sid = self.headers.get("Mcp-Session-Id")
            initializing = self._is_initialize(msg)
            if not initializing and not sessions.known(sid):
                self._json(404, jsonrpc_error(
                    None, -32000, "No such session; send initialize first"))
                return

            resp = handle_message(msg)
            if resp is None:  # notifications get an empty 202
                self._respond(202)
                return
            headers = ()
            if initializing and isinstance(resp, dict) and "result" in resp:
                sid = sessions.create(
                    resp["result"].get("protocolVersion",
                                       LATEST_PROTOCOL_VERSION))
                headers = (("Mcp-Session-Id", sid),)
            self._json(200, resp, headers)

        def do_GET(self):
            # Server-initiated SSE streaming is not implemented; the spec
            # makes it optional.
            self._respond(405)

        def do_DELETE(self):
            if self.path.split("?", 1)[0] != endpoint:
                self._respond(404)
                return
            if not self._authorized():
                self._respond(401, b"Unauthorized")
                return
            if sessions.drop(self.headers.get("Mcp-Session-Id")):
                self._respond(200)
            else:
                self._respond(404)

    return McpHttpHandler


def _serve_http(host: str, port: int, path: str, token: str = None):
    from http.server import ThreadingHTTPServer
    if host not in ("127.0.0.1", "localhost", "::1") and not token:
        raise SystemExit("--token is required when --http binds beyond loopback")
    sessions = _HttpSessions()
    httpd = ThreadingHTTPServer((host, port),
                                _make_http_handler(sessions, path, token))
    print(f"ssh-ops listening on http://{host}:{port}{path}",
          file=sys.stderr)
    httpd.serve_forever()


def _process_line(line: str):
    try:
        req = json.loads(line)
    except json.JSONDecodeError:
        write_response(jsonrpc_error(None, -32700, "Parse error"))
        return

    resp = handle_message(req)
    if resp is not None:
        write_response(resp)


def _parse_launch_args(argv):
    """Parse launch args into an http_config dict, or None for stdio."""
    import argparse
    parser = argparse.ArgumentParser(
        prog="mcp_server.py",
        description="ssh-ops MCP server (stdio by default).",
        epilog=HTTP_HELP)
    parser.add_argument("--http", action="store_true",
                        help="serve Streamable HTTP instead of stdio")
    parser.add_argument("--host", default="127.0.0.1",
                        help="HTTP bind address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8802,
                        help="HTTP port (default 8802)")
    parser.add_argument("--path", default="/mcp",
                        help="HTTP endpoint path (default /mcp)")
    parser.add_argument("--token", default=None,
                        help="require 'Authorization: Bearer <token>'; "
                             "mandatory when binding beyond loopback")
    ns = parser.parse_args(argv)
    config = {"host": ns.host, "port": ns.port, "path": ns.path,
              "token": ns.token}
    return config if ns.http else None


def main():
    """MCP entry point — stdio by default, Streamable HTTP with --http."""
    http_config = _parse_launch_args(sys.argv[1:])
    if http_config:
        _serve_http(**http_config)
        return
    # SSH calls are blocking. Process requests concurrently so one slow host
    # cannot head-of-line block health checks or calls to other servers.
    with ThreadPoolExecutor(max_workers=8, thread_name_prefix="mcp-request") as executor:
        for line in sys.stdin:
            line = line.strip()
            if line:
                executor.submit(_process_line, line)


if __name__ == "__main__":
    main()
