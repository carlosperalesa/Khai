import os
import re
import logging
import json
from pathlib import Path
from app.voice.runtime.contract import proxy_url, proxy_headers

logger = logging.getLogger("CoreEyes")

_LOG_TS_RE = re.compile(r'^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\s+')


def _deduplicate_log_lines(content: str, max_chars: int = 4000) -> str:
    """Collapse consecutive identical log messages (ignoring timestamps) so error storms don't hide root causes."""
    lines = str(content or '').splitlines()
    if not lines:
        return ''
    collapsed = []
    prev_sig = None
    prev_line = None
    count = 0
    for line in lines:
        sig = _LOG_TS_RE.sub('', line).strip()
        if sig and sig == prev_sig:
            count += 1
            prev_line = line
        else:
            if prev_line is not None:
                collapsed.append(f"{prev_line} (x{count})" if count > 1 else prev_line)
            prev_sig = sig
            prev_line = line
            count = 1
    if prev_line is not None:
        collapsed.append(f"{prev_line} (x{count})" if count > 1 else prev_line)
    joined = '\n'.join(collapsed)
    return joined[-max_chars:]


class CoreEyes:
    """
    CoreEyes V3: Módulo de observabilidad segura estricta (solo lectura).
    Khai NO puede ejecutar comandos shell ni acceder a secretos/data arbitrarios.
    Solo puede solicitar IDs abstractos de recursos (resource_id), incluyendo
    lectura/búsqueda acotada del código fuente en app/**/*.py para diagnóstico de Heart.
    """

    def __init__(self, data_dir: str, app_root: str | Path | None = None):
        self.data_dir = data_dir
        self.app_root = (Path(app_root).resolve() if app_root is not None
                         else Path(__file__).resolve().parents[2])
        # Lista Blanca Estricta de recursos estáticos
        self.static_resources = {
            "core_logs": os.path.join(data_dir, "logs", "openclaw.log"),
            "publisher_logs": os.path.join(data_dir, "logs", "publisher.log"),
            "proxy_config": "config/proxy.json",
            "system_config": "config/config.yaml",
            "oauth_providers": "config/oauth_providers.json",
            "service_templates": "config/service_templates.json",
        }

    def observe(self, resource_id: str, reason: str = "Unspecified") -> str:
        """Khai solicita leer un recurso seguro usando su ID y proveyendo una razón."""
        logger.info(f"[CoreEyes] Solicitud de lectura: {resource_id} | Razón: {reason}")

        resource_id = resource_id.strip()

        # 0. Inspección de código fuente del Core en modo estrictamente solo lectura (app/**/*.py)
        if resource_id.startswith("source_read:"):
            return self._read_source_file(resource_id[len("source_read:"):])
        if resource_id.startswith("source_search:"):
            return self._search_source_code(resource_id[len("source_search:"):])

        # 1. Logs dinámicos (agentes u openclaw core proxy)
        if resource_id.startswith("agent_logs_") or resource_id == "proxy_logs":
            return self._read_docker_logs(resource_id)

        # 2. Listado de todos los contenedores activos (para diagnóstico)
        if resource_id == "running_containers":
            return self._list_containers()

        # 2b. Estado de solo lectura de los contenedores propios (core/proxy)
        if resource_id in ("container_state_core", "container_state_proxy"):
            return self._container_state(resource_id.rsplit("_", 1)[1])

        # 3. Recursos de la whitelist estática (rutas locales)
        if resource_id not in self.static_resources:
            logger.warning(f"[CoreEyes] Acceso denegado a recurso: {resource_id}")
            return (
                f"[CoreEyes] [Error] Acceso denegado o recurso inexistente: '{resource_id}'. "
                f"IDs válidos: {', '.join(list(self.static_resources.keys()) + ['agent_logs_<nombre>', 'running_containers', 'container_state_core', 'container_state_proxy', 'source_read:<ruta.py>', 'source_search:<texto>'])}"
            )

        path = self.static_resources[resource_id]

        if not os.path.exists(path):
            return f"[CoreEyes] [Error] El recurso '{resource_id}' no contiene datos actualmente (archivo no existe: {path})."

        try:
            with open(path, 'r', encoding='utf-8') as f:
                content = f.read()
                if not content.strip():
                    return f"[CoreEyes] Recurso '{resource_id}' está vacío."
                if resource_id in {"core_logs", "publisher_logs"}:
                    return _deduplicate_log_lines(content, max_chars=4000)
                return content[-4000:]

        except Exception as e:
            logger.error(f"[CoreEyes] Error leyendo {path}: {e}")
            return f"[CoreEyes] [Error] Error interno de lectura: {e}"

    def _read_source_file(self, spec: str) -> str:
        """Read-only bounded inspection of Python source files strictly inside app/."""
        raw = str(spec or '').strip()
        start_line, end_line = 1, 160
        m_range = re.match(r'^(.+?):(\d+)(?:-(\d+))?$', raw)
        if m_range:
            rel = m_range.group(1).strip()
            start_line = max(1, int(m_range.group(2)))
            end_line = int(m_range.group(3)) if m_range.group(3) else (start_line + 120)
        else:
            rel = raw
        if rel.startswith('app/'):
            rel = rel[4:]
        if (not rel or '..' in rel or '\\' in rel or rel.startswith('/') or '\x00' in rel
                or not rel.endswith('.py')):
            return "[CoreEyes] [Error] Acceso denegado: solo se permite lectura de archivos .py relativos dentro de app/."
        target = (self.app_root / rel).resolve()
        if self.app_root not in target.parents or not target.is_file() or target.suffix != '.py':
            return "[CoreEyes] [Error] Acceso denegado: ruta fuera de app/ o inexistente."
        try:
            lines = target.read_text(encoding='utf-8').splitlines()
        except Exception as exc:
            return f"[CoreEyes] [Error] No se pudo leer {rel}: {type(exc).__name__}"
        s_idx = max(0, start_line - 1)
        e_idx = min(len(lines), max(s_idx + 1, min(end_line, start_line + 180)))
        numbered = [f"{i}: {lines[i - 1]}" for i in range(s_idx + 1, e_idx + 1)]
        header = f"# app/{rel} (L{s_idx + 1}-L{e_idx} de {len(lines)})\n"
        return (header + '\n'.join(numbered))[:6000]

    def _search_source_code(self, query: str) -> str:
        """Read-only case-insensitive search strictly inside app/**/*.py (never data/ or secrets)."""
        needle = str(query or '').strip()
        if len(needle) < 2 or len(needle) > 120:
            return "[CoreEyes] [Error] Consulta source_search inválida (2..120 caracteres)."
        low_needle = needle.casefold()
        matches = []
        if not self.app_root.exists():
            return "[CoreEyes] [Error] Directorio app/ no disponible."
        for path in sorted(self.app_root.rglob('*.py')):
            if '__pycache__' in path.parts:
                continue
            try:
                rel = path.relative_to(self.app_root).as_posix()
                for idx, line in enumerate(path.read_text(encoding='utf-8').splitlines(), start=1):
                    if low_needle in line.casefold():
                        matches.append(f"app/{rel}:{idx}: {line.strip()[:180]}")
                        if len(matches) >= 25:
                            break
            except Exception:
                continue
            if len(matches) >= 25:
                break
        if not matches:
            return f"[CoreEyes] Sin coincidencias en app/**/*.py para '{needle}'."
        return '\n'.join(matches)[:4500]

    def observe_multiple(self, resource_ids: list, reason: str = "Unspecified") -> dict:
        """Lee múltiples recursos y retorna un dict con los resultados."""
        return {rid: self.observe(rid, reason) for rid in resource_ids}

    def _read_docker_logs(self, resource_id: str) -> str:
        """Obtiene logs de un contenedor usando Docker Proxy mediante resource_id abstracto."""
        import requests
        if not re.match(r"^[a-zA-Z0-9_.-]+$", resource_id):
            return "[CoreEyes] [Error] Resource ID inválido."

        endpoint = proxy_url("docker-logs")
        try:
            resp = requests.post(endpoint, headers=proxy_headers(), json={"resource_id": resource_id, "tail": 100}, timeout=15)
            if resp.status_code == 200:
                output = resp.json().get("logs", "").strip()
                if not output:
                    return f"[CoreEyes] Logs de '{resource_id}' están vacíos."
                return _deduplicate_log_lines(output, max_chars=4000)
            return f"[CoreEyes] [Error] No se pudo leer '{resource_id}'. Puede que no exista o el proxy falló."
        except requests.exceptions.Timeout:
            return "[CoreEyes] [Error] Timeout leyendo logs vía proxy."
        except Exception as e:
            return f"[CoreEyes] [Error] Error leyendo docker logs: {e}"

    def _container_state(self, target: str) -> str:
        """docker inspect resumido vía proxy; nunca modifica el contenedor."""
        import requests
        try:
            resp = requests.get(proxy_url("containers/" + target + "/state"), headers=proxy_headers(), timeout=15)
            if resp.status_code == 200:
                return json.dumps(resp.json(), ensure_ascii=False)
            return f"[CoreEyes] [Error] Estado de '{target}' no disponible: Status {resp.status_code}"
        except Exception as e:
            return f"[CoreEyes] [Error] Error conectando con el proxy: {type(e).__name__}"

    def _list_containers(self) -> str:
        """Lista contenedores activos y muertos recientes vía proxy."""
        import requests
        endpoint = proxy_url("docker-ps")
        try:
            resp = requests.get(endpoint, headers=proxy_headers(), timeout=15)
            if resp.status_code == 200:
                return json.dumps(resp.json().get("ps", []), ensure_ascii=False)
            return f"[CoreEyes] [Error] Error listando contenedores: Status {resp.status_code}"
        except Exception as e:
            return f"[CoreEyes] [Error] Error conectando con el proxy: {e}"
