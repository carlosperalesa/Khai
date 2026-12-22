---
name: "mcp-readonly"
capability: "mcp_read"
provider: "mcp"
aliases: ["mcp", "mcp-calendar", "calendario-mcp"]
---

# mcp-readonly

Conector MCP Streamable HTTP estrictamente de solo lectura a través de `Voice` (`khai_gateway.request`).

- Soporta: `discover`, `list_tools`, `list_resources`, `read_resource` y `call_tool`.
- Doble barrera solo lectura: `Voice` bloquea métodos JSON-RPC fuera de la lista blanca de lectura, y `mcp-readonly` verifica `tools/list` (`annotations.readOnlyHint`, `annotations.destructiveHint` y verbos mutadores) antes de permitir `tools/call`.
- Sin red directa ni acceso a secretos dentro del worker (`# MODE: SAFE`).
- Para conectar tu calendario más adelante: reemplaza `url` en `service.template.json`, apruébalo en Pixy y entrega el token con `/api <token>`. Para operaciones de escritura (p. ej. crear eventos), se creará una skill separada.
