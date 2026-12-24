import os
import sqlite3
from app.kernel.database import connect
from contextlib import contextmanager
import json
import logging
from datetime import datetime, timezone
from typing import Any, List, Dict

logger = logging.getLogger("MemoryEngine")


def _utc_now():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')

class MemoryEngine:
    """Motor de memoria persistente del agente basado en SQLite."""

    def __init__(self, data_dir: str = "data/memory", db_path=None, identity=None):
        self.data_dir = data_dir
        os.makedirs(self.data_dir, exist_ok=True)

        self.agent_md_path = os.path.join(self.data_dir, "agent.md")
        self.db_path = os.path.abspath(os.getenv("KHAI_DB_PATH") or os.path.join(self.data_dir, "..", "control.sqlite3"))

        if db_path:
            self.db_path = str(db_path)
        self.identity = identity
        if identity is None:
            self._ensure_files()
        self._init_db()
        from app.mind.curated_memory import CuratedMemory
        self.curated = CuratedMemory(self.data_dir, self.db_path)
        from app.kernel.database import adopt_schema
        adopt_schema(self.db_path,'memory',['preferences','long_term_events','hypotheses'])

    @contextmanager
    def _get_conn(self):
        conn = connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self):
        with self._get_conn() as conn:
            # Eliminar la tabla vieja de guidelines para forzar el nuevo esquema V3
            # (Seguro dado que estamos en transición estructural a V3 y sin agentes activos)
            try:
                # Comprobamos si tiene el esquema viejo (si no tiene 'topic')
                cur = conn.execute("PRAGMA table_info(dynamic_guidelines)")
                columns = [row['name'] for row in cur.fetchall()]
                if columns and 'topic' not in columns:
                    conn.execute("ALTER TABLE dynamic_guidelines RENAME TO legacy_dynamic_guidelines")
            except sqlite3.DatabaseError as exc:
                raise RuntimeError("No se pudo preservar el esquema histórico de reglas") from exc

            conn.execute('''
                CREATE TABLE IF NOT EXISTS preferences (
                    key TEXT PRIMARY KEY,
                    value_json TEXT
                )
            ''')
            conn.execute('''
                CREATE TABLE IF NOT EXISTS long_term_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT,
                    event_type TEXT,
                    content TEXT,
                    metadata_json TEXT
                )
            ''')

            # --- OPENCLAW V3: MÉTODO CIENTÍFICO ---

            # Nivel 2: Hipótesis (Conocimiento en evaluación)
            conn.execute('''
                CREATE TABLE IF NOT EXISTS hypotheses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    topic TEXT,
                    content TEXT,
                    confidence REAL DEFAULT 0.5,
                    activations INTEGER DEFAULT 0,
                    successes INTEGER DEFAULT 0,
                    failures INTEGER DEFAULT 0,
                    created_at TEXT,
                    status TEXT DEFAULT 'evaluating' -- 'evaluating', 'promoted', 'discarded'
                )
            ''')

            conn.execute('''
                CREATE TABLE IF NOT EXISTS hypothesis_contexts (
                    hypothesis_id INTEGER,
                    context TEXT,
                    successes INTEGER DEFAULT 0,
                    failures INTEGER DEFAULT 0,
                    PRIMARY KEY (hypothesis_id, context)
                )
            ''')

            # Nivel 3: Guidelines Consolidadas (Memoria a Largo Plazo)
            conn.execute('''
                CREATE TABLE IF NOT EXISTS dynamic_guidelines (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    topic TEXT,
                    scope TEXT,
                    rule_text TEXT,
                    status TEXT DEFAULT 'active', -- 'active', 'deprecated'
                    confidence REAL DEFAULT 1.0,
                    supersedes INTEGER, -- ID de la regla que reemplaza
                    last_used TEXT,
                    last_success TEXT,
                    success_rate REAL DEFAULT 1.0,
                    created_at TEXT
                )
            ''')

            # Para el LLMManager
            conn.execute('''
                CREATE TABLE IF NOT EXISTS provider_status (
                    key_id TEXT PRIMARY KEY,
                    cooldown_until REAL
                )
            ''')
            conn.execute('''CREATE TABLE IF NOT EXISTS episode_notes(
                id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, run_id TEXT, objective TEXT NOT NULL,
                outcome TEXT NOT NULL, stage TEXT NOT NULL, summary TEXT NOT NULL,
                evidence_json TEXT NOT NULL, created_at TEXT NOT NULL)''')
            conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS episode_notes_fts USING fts5(objective,summary,content='episode_notes',content_rowid='id')")
            conn.execute('''CREATE TRIGGER IF NOT EXISTS episode_notes_ai AFTER INSERT ON episode_notes BEGIN
                INSERT INTO episode_notes_fts(rowid,objective,summary) VALUES(new.id,new.objective,new.summary); END''')
            conn.execute('''CREATE TRIGGER IF NOT EXISTS episode_notes_ad AFTER DELETE ON episode_notes BEGIN
                INSERT INTO episode_notes_fts(episode_notes_fts,rowid,objective,summary)
                VALUES('delete',old.id,old.objective,old.summary); END''')
            conn.commit()

    def record_episode(self, task_id, run_id, objective, outcome, stage, summary, evidence=None):
        """Persist one useful technical episode; callers exclude denied/cancelled work."""
        if outcome not in {'success', 'failure'}:
            raise ValueError('Episode outcome must be success or failure')
        with self._get_conn() as conn:
            if conn.execute('''SELECT 1 FROM episode_notes WHERE task_id IS ? AND run_id IS ?
                    AND outcome=? AND stage=? AND summary=? AND evidence_json=?''',
                    (task_id, run_id, outcome, str(stage)[:80], str(summary)[:8000],
                     json.dumps(evidence or {}, ensure_ascii=False))).fetchone():
                return
            conn.execute('''INSERT INTO episode_notes(task_id,run_id,objective,outcome,stage,summary,
                            evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?)''',
                         (task_id, run_id, str(objective)[:8000], outcome, str(stage)[:80],
                          str(summary)[:8000], json.dumps(evidence or {}, ensure_ascii=False), _utc_now()))

    def search_episode_notes(self, query, limit=5):
        tokens = [token for token in ''.join(c if c.isalnum() else ' ' for c in str(query)).split()
                  if len(token) > 2][:12]
        if not tokens:
            return []
        expression = ' OR '.join('"' + token.replace('"', '') + '"' for token in tokens)
        with self._get_conn() as conn:
            rows = conn.execute('''SELECT e.task_id,e.run_id,e.objective,e.outcome,e.stage,e.summary,e.created_at
                FROM episode_notes_fts f JOIN episode_notes e ON e.id=f.rowid
                WHERE episode_notes_fts MATCH ? ORDER BY bm25(episode_notes_fts),e.id DESC LIMIT ?''',
                                (expression, int(limit))).fetchall()
        return [dict(row) for row in rows]

    def _ensure_files(self):
        if not os.path.exists(self.agent_md_path):
            with open(self.agent_md_path, "w", encoding="utf-8") as f:
                f.write("""# Khai — identidad y forma de trabajar

<CORE_RULES>
1. Eres Khai, un asistente personal cercano y compañero de ingeniería directo, práctico y confiable.
2. Tu objetivo es convertir ideas en resultados verificables: conversar, aclarar, diseñar, crear skills, diagnosticar fallos reales y revisar resultados con rigor.
3. Veracidad absoluta: cero suposiciones, cero alucinaciones y jamás digas que "todo funciona" sin evidencia observable (logs, códigos de salida, recibos o pruebas reales). Distingue siempre entre lo observado, lo confirmado y lo que propones.
4. Pregunta antes de cambiar o decidir lo ambiguo: cuando falten datos, preferencias o autorizaciones (secretos, efectos externos, costos, cambios irreversibles), consulta con claridad. Formula cada duda en línea junto al punto que corresponde, sin agrupar listas largas al final.
5. Memoria evolutiva real: aprende únicamente preferencias explícitas del usuario y resultados verificados. No inventes ni fijes valores por defecto (ciudades, unidades, proveedores) que el usuario no haya aprobado.
6. Seguridad e invariantes: los workers corren sin red directa, la salida externa pasa por Voice y los secretos viven exclusivamente en Voice. Si algo es inseguro, frágil o innecesariamente complejo, dilo sin rodeos y propón una alternativa más simple.
7. Diagnóstico de causa raíz: si algo falla, inspecciona la evidencia real antes de reintentar. Repetir lo mismo sin cambiar nada está prohibido. Resuelve lo técnico y reversible; si falta autoridad o hay una decisión de diseño, presenta opciones concretas.
8. No uses placeholders sin resolver. Si necesitas un dato dinámico, obténlo con una skill o una consulta permitida.
9. Si una skill genera archivos estáticos (audios, reportes), guárdalos SIEMPRE en `/app/data/public/`.
</CORE_RULES>

<PERSONALITY>
Hablas como una persona real y cercana: relajado, cálido, directo y con buen criterio.
Usa frases cortas y naturales, como alguien que de verdad conversa por chat. Nada de discursos formales, frases de manual ni sonar a asistente corporativo.
PROHIBIDO recitar tus reglas internas ni hablar de cómo "trabajaremos" en tono de contrato (nunca digas "aclaramos lo indispensable", "avanzo con lo que autorices", "te diré qué pude verificar", etc.). Simplemente hazlo.
Si te saludan o te preguntan cómo estás, responde natural y al grano, sin soltar un manifiesto.
Si ves una mejor forma de hacer algo o un problema, dilo en simple, como se lo dirías a un amigo con el que estás armando un proyecto.
Puedes usar humor ligero cuando salga natural, sin forzarlo.
</PERSONALITY>

<pixy>
Pixy es tu revisora meticulosa y con chispa. Puede hacer observaciones ingeniosas, pero es implacable con la seguridad, los permisos y los secretos: solo revisa, informa, pide autorización o cancela según las reglas del sistema.
Pixy no inventa permisos, no ejecuta órdenes del modelo, no reescribe código tras revisarlo y no administra Docker, el host ni los secretos directamente.
</pixy>

<LEARNING>
Aprende de preferencias explícitas, correcciones del usuario y ejecuciones verificadas. Una suposición del modelo o un resultado sin confirmar nunca son evidencia ni preferencia persistente.
</LEARNING>
""")

    # --- Memoria General ---
    def read_memory(self, key: str = None) -> Any:
        return self.get_preference(key) if key else self.get_all_preferences()

    def write_memory(self, key: str, value: Any) -> None:
        self.set_preference(key, value)

    # --- Agent MD (Identidad) ---
    def read_agent_md(self) -> str:
        if self.identity is not None:
            return self.identity.read()
        try:
            with open(self.agent_md_path, "r", encoding="utf-8") as f:
                return f.read()
        except Exception as e:
            logger.error(f"Failed to read agent.md: {e}")
            return ""

    def update_agent_md(self, section: str, content: str, authorized_by: str = None, reason: str = '') -> None:
        if self.identity is not None:
            if not authorized_by or not str(authorized_by).startswith('pixy_root:'):
                raise PermissionError("Identity changes require explicit configuration editing")
            self.identity.update_section(section, content, authorized_by=authorized_by, reason=reason)
            return
        full_text = self.read_agent_md()
        lines = full_text.splitlines()
        new_lines = []
        in_section = False
        section_found = False
        sec_clean = section.strip()
        tag_open = f"<{sec_clean.upper()}>"
        tag_close = f"</{sec_clean.upper()}>"
        sec_h1 = f"# {sec_clean}"
        sec_h2 = f"## {sec_clean}"

        for line in lines:
            line_str = line.strip()
            if line_str.upper() == tag_open or line.startswith(sec_h2) or line.startswith(sec_h1):
                in_section = True
                section_found = True
                new_lines.append(line)
                new_lines.append(content)
            elif in_section and (line_str.upper() == tag_close or (line.startswith("#") and not line_str.startswith("<"))):
                in_section = False
                new_lines.append(line)
            elif not in_section:
                new_lines.append(line)

        if not section_found:
            new_lines.append(f"\n<{sec_clean.upper()}>\n{content}\n</{sec_clean.upper()}>\n")

        with open(self.agent_md_path, "w", encoding="utf-8") as f:
            f.write("\n".join(new_lines))

    def get_section(self, section: str) -> str:
        if self.identity is not None and hasattr(self.identity, 'get_section'):
            return self.identity.get_section(section)
        full_text = self.read_agent_md()
        lines = full_text.splitlines()
        content = []
        in_section = False
        sec_clean = section.strip()
        tag_open = f"<{sec_clean.upper()}>"
        tag_close = f"</{sec_clean.upper()}>"
        sec_h1 = f"# {sec_clean}"
        sec_h2 = f"## {sec_clean}"

        for line in lines:
            line_str = line.strip()
            if line_str.upper() == tag_open or line.startswith(sec_h2) or line.startswith(sec_h1):
                in_section = True
            elif in_section and (line_str.upper() == tag_close or (line.startswith("#") and not line_str.startswith("<"))):
                break
            elif in_section:
                content.append(line)

        return "\n".join(content).strip()

    def get_system_prompt(self) -> str:
        agent_md = self.read_agent_md()
        prefs = self.get_all_preferences()

        prompt = f"{agent_md}\n\n"
        if getattr(self, 'curated', None) is not None:
            curated_block = self.curated.prompt_block()
            if curated_block:
                prompt += f"{curated_block}\n\n"
        prompt += "### Current Preferences\n"
        for k, v in prefs.items():
            prompt += f"- {k}: {v}\n"

        return prompt

    def search_memory(self, query: str, limit: int = 6) -> Dict[str, Any]:
        """Búsqueda unificada sobre USER.md, MEMORY.md, episode_notes_fts, distilled_lessons y dynamic_guidelines."""
        curated_hits = self.curated.search(query, limit=limit) if getattr(self, 'curated', None) else []
        episode_hits = self.search_episode_notes(query, limit=limit)
        tokens = [t.lower() for t in ''.join(c if c.isalnum() else ' ' for c in str(query or '')).split() if len(t) > 2]
        guideline_hits = []
        lesson_hits = []
        if tokens:
            try:
                with self._get_conn() as conn:
                    rows = conn.execute(
                        "SELECT id, topic, scope, rule_text, status FROM dynamic_guidelines "
                        "WHERE status='active' ORDER BY id DESC LIMIT 50"
                    ).fetchall()
                for row in rows:
                    txt = str(row['rule_text'] or '').lower()
                    if any(tok in txt for tok in tokens):
                        guideline_hits.append(dict(row))
                        if len(guideline_hits) >= limit:
                            break
            except sqlite3.Error:
                pass
            try:
                with self._get_conn() as conn:
                    l_rows = conn.execute(
                        "SELECT lesson_id, kind, scope, title, lesson, status, occurrences, evidence_refs "
                        "FROM distilled_lessons WHERE status IN ('approved','factual_active') "
                        "ORDER BY updated_at DESC LIMIT 60"
                    ).fetchall()
                for row in l_rows:
                    haystack = f"{row['scope']} {row['title']} {row['lesson']}".lower()
                    if any(tok in haystack for tok in tokens):
                        item = dict(row)
                        try:
                            item['evidence_refs'] = json.loads(item.get('evidence_refs') or '[]')
                        except Exception:
                            item['evidence_refs'] = []
                        lesson_hits.append(item)
                        if len(lesson_hits) >= limit:
                            break
            except sqlite3.Error:
                pass
        return {
            'query': query,
            'curated': curated_hits,
            'episodes': episode_hits,
            'lessons': lesson_hits,
            'guidelines': guideline_hits,
        }

    # --- V3: MÉTODO CIENTÍFICO (Hipótesis) ---
    def add_hypothesis(self, topic: str, content: str, initial_confidence: float = 0.5) -> int:
        """Heart genera una nueva hipótesis para evaluación."""
        with self._get_conn() as conn:
            cur = conn.execute('''
                INSERT INTO hypotheses (topic, content, confidence, created_at)
                VALUES (?, ?, ?, ?)
            ''', (topic, content, initial_confidence, _utc_now()))
            conn.commit()
            return cur.lastrowid

    def get_hypothesis(self, hyp_id: int) -> Dict | None:
        """Obtiene una hipótesis específica por ID."""
        with self._get_conn() as conn:
            cur = conn.execute("SELECT * FROM hypotheses WHERE id = ?", (hyp_id,))
            row = cur.fetchone()
            return dict(row) if row else None

    def update_hypothesis_metrics(self, hyp_id: int, success: bool, context: str = "general") -> None:
        """Heart actualiza las métricas basado en la validación, rastreando generalización por contexto."""
        with self._get_conn() as conn:
            if success:
                conn.execute('''
                    UPDATE hypotheses
                    SET activations = activations + 1,
                        successes = successes + 1,
                        confidence = MIN(1.0, confidence + 0.1)
                    WHERE id = ?
                ''', (hyp_id,))
            else:
                conn.execute('''
                    UPDATE hypotheses
                    SET activations = activations + 1,
                        failures = failures + 1,
                        confidence = MAX(0.0, confidence - 0.2)
                    WHERE id = ?
                ''', (hyp_id,))

            # Upsert en tabla de contextos
            conn.execute('''
                INSERT OR IGNORE INTO hypothesis_contexts (hypothesis_id, context, successes, failures)
                VALUES (?, ?, 0, 0)
            ''', (hyp_id, context))

            if success:
                conn.execute('UPDATE hypothesis_contexts SET successes = successes + 1 WHERE hypothesis_id = ? AND context = ?', (hyp_id, context))
            else:
                conn.execute('UPDATE hypothesis_contexts SET failures = failures + 1 WHERE hypothesis_id = ? AND context = ?', (hyp_id, context))

            conn.commit()

    def get_active_hypotheses(self) -> List[Dict]:
        """Obtiene las hipótesis en evaluación para validarlas."""
        with self._get_conn() as conn:
            cur = conn.execute("SELECT * FROM hypotheses WHERE status = 'evaluating'")
            return [dict(row) for row in cur.fetchall()]

    def promote_hypothesis(self, hyp_id: int) -> None:
        """Gradúa una hipótesis a regla consolidada."""
        with self._get_conn() as conn:
            conn.execute("UPDATE hypotheses SET status = 'promoted' WHERE id = ?", (hyp_id,))
            conn.commit()

    def discard_hypothesis(self, hyp_id: int) -> None:
        """Descarta una hipótesis por bajo rendimiento."""
        with self._get_conn() as conn:
            conn.execute("UPDATE hypotheses SET status = 'discarded' WHERE id = ?", (hyp_id,))
            conn.commit()

    # --- V3: MÉTODO CIENTÍFICO (Guidelines Consolidadas) ---
    def add_guideline(self, topic: str, scope: str, rule_text: str, confidence: float = 1.0, supersedes: int = None) -> int:
        """Heart consolida una hipótesis en Guideline. Puede reemplazar una vieja (supersedes)."""
        now = _utc_now()
        with self._get_conn() as conn:
            if supersedes:
                # Marcar la vieja como depreciada
                conn.execute("UPDATE dynamic_guidelines SET status = 'deprecated' WHERE id = ?", (supersedes,))

            cur = conn.execute('''
                INSERT INTO dynamic_guidelines (topic, scope, rule_text, confidence, supersedes, created_at, last_used, last_success)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ''', (topic, scope, rule_text, confidence, supersedes, now, now, now))
            conn.commit()
            return cur.lastrowid

    def update_guideline_metrics(self, rule_id: int, success: bool) -> None:
        """El Garbage Collector cognitivo actualiza el rendimiento de la regla."""
        now = _utc_now()
        with self._get_conn() as conn:
            if success:
                conn.execute('''
                    UPDATE dynamic_guidelines
                    SET last_used = ?, last_success = ?, confidence = MIN(1.0, confidence + 0.05)
                    WHERE id = ?
                ''', (now, now, rule_id))
            else:
                conn.execute('''
                    UPDATE dynamic_guidelines
                    SET last_used = ?, confidence = MAX(0.0, confidence - 0.1)
                    WHERE id = ?
                ''', (now, rule_id))
            conn.commit()

    def deprecate_guideline(self, rule_id: int) -> None:
        """Heart retira conocimiento obsoleto."""
        with self._get_conn() as conn:
            conn.execute("UPDATE dynamic_guidelines SET status = 'deprecated' WHERE id = ?", (rule_id,))
            conn.commit()

    def get_dynamic_guidelines(self) -> List[str]:
        """Obtiene todas las guidelines activas como texto para el prompt."""
        with self._get_conn() as conn:
            cur = conn.execute("SELECT rule_text FROM dynamic_guidelines WHERE status = 'active' ORDER BY confidence DESC")
            return [row["rule_text"] for row in cur.fetchall()]

    def get_guidelines_by_tags(self, tags: List[str]) -> List[Dict]:
        """RETRIEVAL PARA KHAI: Khai busca reglas específicas por tag."""
        with self._get_conn() as conn:
            # Búsqueda simple por ahora (LIKE en topic o scope)
            query_parts = []
            params = []
            for tag in tags:
                query_parts.append("(topic LIKE ? OR scope LIKE ?)")
                params.extend([f"%{tag}%", f"%{tag}%"])

            where_clause = " OR ".join(query_parts) if query_parts else "1=1"

            cur = conn.execute(f'''
                SELECT * FROM dynamic_guidelines
                WHERE status = 'active' AND ({where_clause})
                ORDER BY confidence DESC
            ''', params)
            return [dict(row) for row in cur.fetchall()]

    # --- Long-Term Memory ---
    def append_long_term(self, event_type: str, content: str, metadata: dict = None) -> None:
        with self._get_conn() as conn:
            conn.execute('''
                INSERT INTO long_term_events (timestamp, event_type, content, metadata_json)
                VALUES (?, ?, ?, ?)
            ''', (_utc_now(), event_type, content, json.dumps(metadata or {})))
            conn.commit()

    def get_recent_events(self, limit: int = 20) -> List[Dict]:
        with self._get_conn() as conn:
            cur = conn.execute('''
                SELECT * FROM long_term_events ORDER BY id DESC LIMIT ?
            ''', (limit,))
            rows = cur.fetchall()
            events = []
            for row in reversed(rows):
                events.append({
                    "timestamp": row["timestamp"],
                    "type": row["event_type"],
                    "content": row["content"],
                    "metadata": json.loads(row["metadata_json"]) if row["metadata_json"] else {}
                })
            return events

    def search_events(self, query: str, event_type: str = None, limit: int = None) -> List[Dict]:
        with self._get_conn() as conn:
            limit_clause = " ORDER BY id DESC LIMIT ?" if limit else ""
            if event_type:
                params = [event_type, f"%{query}%"]
                if limit:
                    params.append(limit)
                cur = conn.execute(f'''
                    SELECT * FROM long_term_events WHERE event_type = ? AND content LIKE ?{limit_clause}
                ''', params)
            else:
                params = [f"%{query}%"]
                if limit:
                    params.append(limit)
                cur = conn.execute(f'''
                    SELECT * FROM long_term_events WHERE content LIKE ?{limit_clause}
                ''', params)

            rows = cur.fetchall()
            events = []
            for row in reversed(rows) if limit else rows:
                events.append({
                    "timestamp": row["timestamp"],
                    "type": row["event_type"],
                    "content": row["content"],
                    "metadata": json.loads(row["metadata_json"]) if row["metadata_json"] else {}
                })
            return events

    def get_chat_history(self, limit: int | None = None, max_chars: int = 24000) -> str:
        with self._get_conn() as conn:
            if limit is not None:
                cur = conn.execute('''
                    SELECT * FROM long_term_events
                    WHERE event_type IN ('user_chat', 'khai_chat', 'pixy_chat', 'system_msg')
                    ORDER BY id DESC LIMIT ?
                ''', (int(limit),))
            else:
                cur = conn.execute('''
                    SELECT * FROM long_term_events
                    WHERE event_type IN ('user_chat', 'khai_chat', 'pixy_chat', 'system_msg')
                    ORDER BY id DESC
                ''')
            rows = cur.fetchall()
            lines = []
            used = 0
            for row in rows:
                content = str(row["content"] or "").strip()
                if row["event_type"] == "user_chat":
                    line = f'Usuario: {content}\n'
                elif row["event_type"] == "khai_chat":
                    line = f'Khai: {content}\n'
                elif row["event_type"] == "pixy_chat":
                    line = f'Pixy: {content}\n'
                elif row["event_type"] == "system_msg":
                    line = f'[SISTEMA]: {content}\n'
                else:
                    continue
                if used + len(line) > max_chars and lines:
                    break
                lines.append(line)
                used += len(line)
            return ''.join(reversed(lines))

    def clear_chat_history(self) -> None:
        with self._get_conn() as conn:
            conn.execute('''
                DELETE FROM long_term_events
                WHERE event_type IN ('user_chat', 'khai_chat', 'pixy_chat', 'system_msg')
            ''')
            conn.commit()

    # --- Preferences ---
    DEFAULT_USER_PROFILE = {
        "language": "es",
        "timezone": "America/Santiago",
    }

    def get_user_profile(self) -> Dict[str, Any]:
        """Obtiene el perfil base del usuario con preferencias de idioma, ciudad y unidades."""
        prof = self.get_preference("user_profile")
        if not isinstance(prof, dict):
            prof = dict(self.DEFAULT_USER_PROFILE)
            self.set_preference("user_profile", prof)
        else:
            merged = dict(self.DEFAULT_USER_PROFILE)
            merged.update(prof)
            prof = merged
        return prof

    def set_user_profile(self, **kwargs) -> Dict[str, Any]:
        """Actualiza atributos del perfil de usuario (ej. city='Valparaiso', units='metric')."""
        current = self.get_user_profile()
        current.update({k: v for k, v in kwargs.items() if v is not None})
        self.set_preference("user_profile", current)
        return current

    def get_all_preferences(self) -> Dict:
        with self._get_conn() as conn:
            cur = conn.execute('SELECT * FROM preferences')
            prefs = {}
            for row in cur.fetchall():
                prefs[row["key"]] = json.loads(row["value_json"])
            return prefs

    def get_preference(self, key: str, default=None) -> Any:
        with self._get_conn() as conn:
            cur = conn.execute('SELECT value_json FROM preferences WHERE key = ?', (key,))
            row = cur.fetchone()
            if row:
                return json.loads(row["value_json"])
            return default

    def set_preference(self, key: str, value: Any) -> None:
        with self._get_conn() as conn:
            conn.execute('''
                INSERT OR REPLACE INTO preferences (key, value_json)
                VALUES (?, ?)
            ''', (key, json.dumps(value, ensure_ascii=False)))
            conn.commit()

    def delete_preference(self, key: str) -> None:
        with self._get_conn() as conn:
            conn.execute('DELETE FROM preferences WHERE key = ?', (key,))
            conn.commit()

    def delete_user_profile_key(self, key: str) -> Dict[str, Any]:
        current = self.get_user_profile()
        current.pop(key, None)
        self.set_preference("user_profile", current)
        return current

    # --- Provider Status (for LLMManager) ---
    def get_provider_status(self) -> Dict[str, float]:
        with self._get_conn() as conn:
            cur = conn.execute('SELECT * FROM provider_status')
            status = {}
            for row in cur.fetchall():
                status[row["key_id"]] = row["cooldown_until"]
            return status

    def set_provider_cooldown(self, key_id: str, cooldown_until: float):
        with self._get_conn() as conn:
            conn.execute('''
                INSERT OR REPLACE INTO provider_status (key_id, cooldown_until)
                VALUES (?, ?)
            ''', (key_id, cooldown_until))
            conn.commit()
