# MODE: SAFE
"""Strictly read-only MCP Streamable HTTP connector executed behind Voice."""
import json
import re
from khai_gateway import request
from khai_input import params

PROTOCOL_VERSION = "2025-03-26"
WRITE_VERB_RE = re.compile(
    r"(^|[_\-.])(create|insert|add|new|update|edit|modify|patch|set|delete|remove|drop|"
    r"clear|cancel|send|reply|accept|decline|rsvp|move|write|upload|publish)($|[_\-.])",
    re.IGNORECASE,
)


def _is_read_only_tool(tool):
    """Fail-closed: allow only tools declaring readOnlyHint=True and no mutating names."""
    if not isinstance(tool, dict):
        return False
    name = str(tool.get("name") or "").strip()
    if not name or WRITE_VERB_RE.search(name):
        return False
    annotations = tool.get("annotations")
    if not isinstance(annotations, dict):
        return False
    if annotations.get("destructiveHint") is True:
        return False
    return annotations.get("readOnlyHint") is True


def _rpc(service_id, operation, method, rpc_params=None, req_id=1, notification=False):
    payload = {"jsonrpc": "2.0", "method": method}
    if not notification:
        payload["id"] = req_id
    if rpc_params is not None:
        payload["params"] = rpc_params
    else:
        payload["params"] = {}
    reply = request(service_id, operation, payload)
    if isinstance(reply, dict) and reply.get("error"):
        raise RuntimeError(f"MCP error on {method}: {reply['error']}")
    if notification:
        return reply
    return reply.get("result", reply) if isinstance(reply, dict) else reply


def _handshake(service_id, operation):
    _rpc(
        service_id,
        operation,
        "initialize",
        {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "khai-mcp-readonly", "version": "1.0.0"},
        },
        req_id=1,
    )
    _rpc(service_id, operation, "notifications/initialized", {}, notification=True)


def main():
    action = str(params.get("action") or "").strip().lower()
    service_id = str(params.get("service_id") or "mcp_calendar").strip()
    operation = str(params.get("operation") or "rpc").strip()

    allowed_actions = {"discover", "list_tools", "list_resources", "read_resource", "call_tool"}
    if action not in allowed_actions:
        raise ValueError(f"Acción inválida '{action}'. Usa: {', '.join(sorted(allowed_actions))}")
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", service_id):
        raise ValueError("service_id inválido")
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", operation):
        raise ValueError("operation inválida")

    _handshake(service_id, operation)

    if action == "list_tools":
        res = _rpc(service_id, operation, "tools/list", {}, req_id=2)
        tools = res.get("tools", []) if isinstance(res, dict) else []
        safe_tools = [t for t in tools if _is_read_only_tool(t)]
        blocked_names = [t.get("name") for t in tools if isinstance(t, dict) and not _is_read_only_tool(t)]
        out = {
            "service_id": service_id,
            "action": action,
            "read_only_verified": True,
            "tools": safe_tools,
            "blocked_write_tools": blocked_names,
        }
    elif action == "list_resources":
        res = _rpc(service_id, operation, "resources/list", {}, req_id=2)
        out = {
            "service_id": service_id,
            "action": action,
            "read_only_verified": True,
            "resources": res.get("resources", []) if isinstance(res, dict) else [],
        }
    elif action == "discover":
        tools_res = _rpc(service_id, operation, "tools/list", {}, req_id=2)
        tools = tools_res.get("tools", []) if isinstance(tools_res, dict) else []
        safe_tools = [t for t in tools if _is_read_only_tool(t)]
        blocked_names = [t.get("name") for t in tools if isinstance(t, dict) and not _is_read_only_tool(t)]
        try:
            resources_res = _rpc(service_id, operation, "resources/list", {}, req_id=3)
            resources = resources_res.get("resources", []) if isinstance(resources_res, dict) else []
        except Exception:
            resources = []
        out = {
            "service_id": service_id,
            "action": action,
            "read_only_verified": True,
            "tools": safe_tools,
            "blocked_write_tools": blocked_names,
            "resources": resources,
        }
    elif action == "read_resource":
        uri = str(params.get("resource_uri") or "").strip()
        if not uri:
            raise ValueError("resource_uri es obligatorio para read_resource")
        res = _rpc(service_id, operation, "resources/read", {"uri": uri}, req_id=2)
        out = {
            "service_id": service_id,
            "action": action,
            "read_only_verified": True,
            "resource_uri": uri,
            "result": res,
        }
    else:
        # call_tool: double read-only guard before executing tools/call
        tool_name = str(params.get("tool_name") or "").strip()
        if not tool_name:
            raise ValueError("tool_name es obligatorio para call_tool")
        raw_args = params.get("arguments_json")
        if raw_args is None or raw_args == "":
            tool_args = {}
        elif isinstance(raw_args, dict):
            tool_args = raw_args
        elif isinstance(raw_args, str):
            tool_args = json.loads(raw_args)
            if not isinstance(tool_args, dict):
                raise ValueError("arguments_json debe ser un objeto JSON")
        else:
            raise ValueError("arguments_json inválido")

        tools_res = _rpc(service_id, operation, "tools/list", {}, req_id=2)
        tools = tools_res.get("tools", []) if isinstance(tools_res, dict) else []
        matched = next((t for t in tools if isinstance(t, dict) and t.get("name") == tool_name), None)
        if matched is None:
            raise PermissionError(f"La herramienta MCP '{tool_name}' no está publicada en tools/list")
        if not _is_read_only_tool(matched):
            raise PermissionError(f"Bloqueo solo lectura: la herramienta MCP '{tool_name}' permite escritura o es destructiva")

        res = _rpc(service_id, operation, "tools/call", {"name": tool_name, "arguments": tool_args}, req_id=3)
        out = {
            "service_id": service_id,
            "action": action,
            "read_only_verified": True,
            "tool_name": tool_name,
            "result": res,
        }

    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
