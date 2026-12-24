"""Version-scoped verified observations, semantic distillation, and governed learning."""
import hashlib
import json
import logging
import re
import shutil
import sqlite3
import time
import unicodedata
import uuid
from pathlib import Path
from app.kernel.database import migrate, connection

logger = logging.getLogger(__name__)

_STOPWORDS = {
    'para', 'como', 'esto', 'esta', 'este', 'unos', 'unas', 'sobre', 'entre',
    'desde', 'hasta', 'cuando', 'donde', 'porque', 'pero', 'solo', 'todo',
    'toda', 'todos', 'todas', 'con', 'sin', 'por', 'que', 'del', 'las', 'los',
    'una', 'uno', 'the', 'and', 'for', 'with', 'from', 'that', 'this', 'into',
    'errores', 'error', 'fallo', 'tecnico', 'tarea', 'evidencia', 'heart',
}

_GENERIC_EPISODE_RE = re.compile(
    r'^(?:fallo\s+t[eé]cnico\s+en\s+\S+\s*;\s*evidencia\s+conservada\s+para\s+heart\.?'
    r'|ejecuci[oó]n\s+verificada\s+(?:correctamente|con\s+fallo)\.?)$',
    re.IGNORECASE,
)

_SECRET_REDACT_RE = re.compile(
    r'(?:(?:api[_-]?key|token|secret|password|authorization)\s*[:=]\s*["\']?[^\s"\',;}{]{8,})',
    re.IGNORECASE,
)


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize('NFKD', str(text or ''))
    return ''.join(ch for ch in decomposed if not unicodedata.combining(ch))


def _semantic_tokens(text: str) -> set[str]:
    clean = _strip_accents(text).lower()
    raw_tokens = re.findall(r'[a-z0-9_/-]{3,}', clean)
    return {t for t in raw_tokens if t not in _STOPWORDS}


def _lesson_fingerprint(kind: str, scope: str, lesson_text: str) -> str:
    tokens = sorted(_semantic_tokens(lesson_text))
    base = f"{(kind or 'technical').strip().lower()}|{(scope or 'general').strip().lower()}|{' '.join(tokens[:24])}"
    return hashlib.sha256(base.encode('utf-8')).hexdigest()[:32]


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union else 0.0


def _redact_secrets(text: str) -> str:
    return _SECRET_REDACT_RE.sub('[REDACTED]', str(text or ''))


def _clean_json_text(raw: str) -> str:
    cleaned = str(raw or '').strip()
    if cleaned.startswith('```json'):
        cleaned = cleaned[7:]
    elif cleaned.startswith('```'):
        cleaned = cleaned[3:]
    if cleaned.endswith('```'):
        cleaned = cleaned[:-3]
    return cleaned.strip()


def _extract_scopes_from_task(task: dict | None, case: dict | None = None) -> list[str]:
    scopes = []
    if isinstance(task, dict):
        for key in ('requested_provider', 'skill_name'):
            val = str(task.get(key) or '').strip().lower()
            if val and val not in scopes:
                scopes.append(val)
        for prov in (task.get('requested_providers') or []):
            val = str(prov or '').strip().lower()
            if val and val not in scopes:
                scopes.append(val)
        for svc in (task.get('services') or []):
            if isinstance(svc, dict):
                sid = str(svc.get('service_id') or '').strip().lower()
                if sid and sid not in scopes:
                    scopes.append(sid)
    if isinstance(case, dict):
        plan = case.get('plan') or {}
        if isinstance(plan, dict):
            tgt = str(plan.get('target') or '').strip().lower()
            if tgt and tgt not in ('task', 'general') and tgt not in scopes:
                scopes.append(tgt)
    return scopes


class Dreams:
    def __init__(self, path, rules=None, events=None, memory=None, llm=None):
        self.path, self.rules, self.events, self.memory, self.llm = path, rules, events, memory, llm
        migrate(path, [[
            '''CREATE TABLE IF NOT EXISTS observations(execution_id TEXT PRIMARY KEY, task_id TEXT,
               skill_name TEXT NOT NULL, version_id TEXT NOT NULL, artifact_hash TEXT NOT NULL,
               outcome INTEGER, duration REAL, resource_usage TEXT, evidence TEXT, created_at REAL)''',
            '''CREATE TABLE IF NOT EXISTS proposals(skill_name TEXT,version_id TEXT,rule_id TEXT,
               PRIMARY KEY(skill_name,version_id))''',
        ], [
            '''CREATE TABLE IF NOT EXISTS rule_uses(execution_id TEXT, rule_id TEXT, success INTEGER, created_at REAL,
               PRIMARY KEY(execution_id, rule_id))''',
            '''CREATE TABLE IF NOT EXISTS task_observations(execution_id TEXT PRIMARY KEY, task_id TEXT NOT NULL,
               outcome INTEGER, evidence TEXT, created_at REAL)''',
            '''CREATE TABLE IF NOT EXISTS rule_proposals(hypothesis_id TEXT PRIMARY KEY, rule_id TEXT UNIQUE)''',
        ], [
            '''CREATE TABLE IF NOT EXISTS distilled_lessons(
               lesson_id TEXT PRIMARY KEY,
               kind TEXT NOT NULL,
               scope TEXT NOT NULL,
               title TEXT NOT NULL,
               lesson TEXT NOT NULL,
               evidence_refs TEXT NOT NULL,
               fingerprint TEXT NOT NULL,
               status TEXT NOT NULL,
               target_store TEXT,
               rule_id TEXT,
               memory_revision_id TEXT,
               occurrences INTEGER NOT NULL DEFAULT 1,
               consolidated_at REAL,
               approved_by TEXT,
               created_at REAL NOT NULL,
               updated_at REAL NOT NULL)''',
            '''CREATE INDEX IF NOT EXISTS idx_distilled_lessons_status ON distilled_lessons(status, kind)''',
            '''CREATE TABLE IF NOT EXISTS dream_cycles(
               cycle_id TEXT PRIMARY KEY,
               episodes_scanned INTEGER NOT NULL DEFAULT 0,
               lessons_created INTEGER NOT NULL DEFAULT 0,
               duplicates_merged INTEGER NOT NULL DEFAULT 0,
               lessons_proposed INTEGER NOT NULL DEFAULT 0,
               summary TEXT,
               created_at REAL NOT NULL)''',
        ]], component='dreams')

    # ------------------------------------------------------------------ distillation
    def _build_evidence_ref(self, task=None, case=None, stage='', outcome=''):
        ref = {}
        if isinstance(task, dict):
            if task.get('id'):
                ref['task_id'] = task['id']
            if task.get('execution_id'):
                ref['execution_id'] = task['execution_id']
            if task.get('version_id'):
                ref['version_id'] = task['version_id']
            if task.get('skill_name'):
                ref['skill_name'] = task['skill_name']
        if isinstance(case, dict):
            if case.get('case_id'):
                ref['case_id'] = case['case_id']
            if case.get('task_id') and not ref.get('task_id'):
                ref['task_id'] = case['task_id']
        if stage:
            ref['stage'] = str(stage)
        if outcome:
            ref['outcome'] = str(outcome)
        return ref

    def _deterministic_distill(self, *, event_type, task=None, case=None, stage='', outcome='failure', evidence=None):
        """Fallback distillation when no LLM is attached or LLM fails; avoids generic boilerplate."""
        scopes = _extract_scopes_from_task(task, case)
        scope = scopes[0] if scopes else 'general'

        if event_type == 'recovery' and isinstance(case, dict):
            diag = case.get('diagnosis') or {}
            plan = case.get('plan') or {}
            root_cause = ''
            findings = diag.get('findings') or []
            if findings and isinstance(findings[0], dict):
                root_cause = str(findings[0].get('detail') or findings[0].get('code') or '').strip()
            corrective = str(plan.get('corrective_instruction') or plan.get('summary') or '').strip()
            if not root_cause and not corrective:
                return None
            lesson = (
                f"En {scope}, tras diagnosticar '{root_cause[:180]}', la solución verificada fue: {corrective[:240]}."
                if root_cause and corrective else
                f"En {scope}: {(corrective or root_cause)[:300]}."
            )
            return {
                'useful': True,
                'kind': 'technical',
                'scope': scope,
                'title': f"Reparación verificada en {scope}"[:100],
                'lesson': _redact_secrets(lesson),
                'recommend_memory_promotion': True,
            }

        ev_dict = evidence if isinstance(evidence, dict) else {}
        err_detail = ''
        for key in ('error', 'stderr', 'reason', 'detail', 'feedback'):
            val = ev_dict.get(key)
            if isinstance(val, str) and val.strip():
                err_detail = val.strip()
                break
            if isinstance(val, dict):
                inner = val.get('error') or val.get('reason') or val.get('detail')
                if isinstance(inner, str) and inner.strip():
                    err_detail = inner.strip()
                    break
        if not err_detail and isinstance(task, dict):
            for key in ('error', 'feedback'):
                val = task.get(key)
                if isinstance(val, str) and val.strip():
                    err_detail = val.strip()
                    break
        if not err_detail and isinstance(evidence, str) and evidence.strip():
            err_detail = evidence.strip()

        if outcome == 'failure' and err_detail and len(err_detail) >= 12:
            clean_err = _redact_secrets(' '.join(err_detail.split()))[:280]
            if _GENERIC_EPISODE_RE.match(clean_err):
                return None
            stage_label = str(stage or 'ejecucion').strip()
            lesson = f"En {scope} (etapa {stage_label}), evitar el fallo observado: {clean_err}."
            return {
                'useful': True,
                'kind': 'technical',
                'scope': scope,
                'title': f"Fallo en {scope} ({stage_label})"[:100],
                'lesson': lesson,
                'recommend_memory_promotion': False,
            }
        return None

    def _llm_distill(self, *, event_type, task=None, case=None, stage='', outcome='success', evidence=None):
        if self.llm is None or not callable(getattr(self.llm, 'generate_content', None)):
            return None
        scopes = _extract_scopes_from_task(task, case)
        task_payload = {}
        if isinstance(task, dict):
            res = task.get('result') if isinstance(task.get('result'), dict) else {}
            task_payload = {
                'task_id': task.get('id'),
                'request': str(task.get('request') or '')[:300],
                'skill_name': task.get('skill_name'),
                'version_id': task.get('version_id'),
                'requested_provider': task.get('requested_provider'),
                'services': task.get('services'),
                'error': _redact_secrets(str(task.get('error') or ''))[:400],
                'feedback': _redact_secrets(str(task.get('feedback') or ''))[:400],
                'stdout_excerpt': _redact_secrets(str(res.get('stdout') or ''))[:300],
                'stderr_excerpt': _redact_secrets(str(res.get('stderr') or ''))[:400],
            }
        case_payload = {}
        if isinstance(case, dict):
            case_payload = {
                'case_id': case.get('case_id'),
                'cause_code': case.get('cause_code'),
                'diagnosis': case.get('diagnosis'),
                'plan': case.get('plan'),
                'verification': case.get('verification'),
            }
        ev_str = _redact_secrets(
            json.dumps(evidence, ensure_ascii=False) if isinstance(evidence, (dict, list)) else str(evidence or '')
        )[:1200]
        template = {
            "useful": True,
            "kind": "technical",
            "scope": scopes[0] if scopes else "general",
            "title": "Resumen técnico concreto en menos de 90 caracteres",
            "lesson": "Lección concreta, accionable y reutilizable basada solo en la evidencia real",
            "recommend_memory_promotion": False,
        }
        prompt = (
            "Eres Dreams, el motor de destilación de experiencia de Khai.\n"
            "Analiza la evidencia REAL de un episodio y decide si contiene una lección concreta, reutilizable y agnóstica de dominio.\n"
            "REGLAS ESTRICTAS:\n"
            "1. PROHIBIDO redactar resúmenes genéricos o mecánicos (como 'Fallo técnico en...', 'Ejecución verificada correctamente', 'Revisar el error'). Si el episodio es trivial o no aporta una lección técnica ni una convención reutilizable, devuelve {\"useful\": false}.\n"
            "2. Separa claramente `kind`:\n"
            "   - `technical`: lección operativa/técnica verificable (peculiaridad de un servicio/endpoint, parámetro obligatorio, formato de respuesta, error de contrato o revisión a evitar en Hand/Heart).\n"
            "   - `preference`: preferencia o convención explícita del propietario (para USER.md o MEMORY.md; requerirá aprobación humana).\n"
            "3. `scope`: identificador corto en minúsculas del servicio, proveedor, skill o 'general'.\n"
            "4. `recommend_memory_promotion`: true solo si es una lección duradera de alto valor que merece proponerse al propietario para MEMORY.md o reglas.\n"
            "5. PROHIBIDO usar emojis. PROHIBIDO incluir secretos, claves o tokens. No inventes datos ausentes de la evidencia.\n"
            "Devuelve SOLO un objeto JSON siguiendo esta plantilla:\n"
            + json.dumps(template, ensure_ascii=False)
            + f"\nTipo de evento: {event_type}\nEtapa: {stage}\nResultado: {outcome}\n"
            + f"Scopes candidatos: {json.dumps(scopes, ensure_ascii=False)}\n"
            + f"Tarea: {json.dumps(task_payload, ensure_ascii=False)}\n"
            + (f"Caso Heart: {json.dumps(case_payload, ensure_ascii=False)}\n" if case_payload else "")
            + f"Evidencia: {ev_str}"
        )
        try:
            raw = self.llm.generate_content(prompt, response_format={'type': 'json_object'})
            if not isinstance(raw, str):
                return None
            parsed = json.loads(_clean_json_text(raw))
            if not isinstance(parsed, dict):
                return None
            if parsed.get('useful') is False:
                return {'useful': False}
            lesson = _redact_secrets(' '.join(str(parsed.get('lesson') or '').split()))
            title = _redact_secrets(' '.join(str(parsed.get('title') or '').split()))
            if not lesson or len(lesson) < 15 or _GENERIC_EPISODE_RE.match(lesson):
                return {'useful': False}
            kind = str(parsed.get('kind') or 'technical').strip().lower()
            if kind not in {'technical', 'preference'}:
                kind = 'technical'
            scope = re.sub(r'[^a-z0-9_.-]+', '_', str(parsed.get('scope') or (scopes[0] if scopes else 'general')).strip().lower()).strip('_') or 'general'
            return {
                'useful': True,
                'kind': kind,
                'scope': scope[:64],
                'title': (title or lesson)[:100],
                'lesson': lesson[:600],
                'recommend_memory_promotion': bool(parsed.get('recommend_memory_promotion')),
            }
        except Exception as exc:
            logger.debug("Dreams LLM distillation fallback (%s): %s", type(exc).__name__, exc)
            return None

    def _upsert_distilled_lesson(self, distilled: dict, evidence_ref: dict) -> dict | None:
        if not distilled or not distilled.get('useful'):
            return None
        kind = distilled['kind']
        scope = distilled['scope']
        title = distilled['title']
        lesson = distilled['lesson']
        recommend = bool(distilled.get('recommend_memory_promotion'))
        fp = _lesson_fingerprint(kind, scope, lesson)
        new_tokens = _semantic_tokens(lesson)
        now = time.time()

        with connection(self.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            candidates = conn.execute(
                "SELECT * FROM distilled_lessons WHERE kind=? AND status IN ('factual_active','proposed','approved')",
                (kind,)
            ).fetchall()
            matched = None
            for row in candidates:
                row_d = dict(row)
                if row_d['fingerprint'] == fp:
                    matched = row_d
                    break
                same_scope = (row_d['scope'] == scope or row_d['scope'] == 'general' or scope == 'general')
                if same_scope and _jaccard(new_tokens, _semantic_tokens(row_d['lesson'])) >= 0.62:
                    matched = row_d
                    break

            if matched:
                refs = json.loads(matched['evidence_refs'] or '[]')
                if evidence_ref and evidence_ref not in refs:
                    refs.append(evidence_ref)
                occ = int(matched['occurrences']) + 1
                new_status = matched['status']
                target_store = matched['target_store']
                if new_status == 'factual_active' and (occ >= 2 or recommend):
                    new_status = 'proposed'
                    target_store = target_store or ('USER' if kind == 'preference' else 'MEMORY')
                conn.execute(
                    "UPDATE distilled_lessons SET evidence_refs=?, occurrences=?, status=?, target_store=?, updated_at=? WHERE lesson_id=?",
                    (json.dumps(refs, ensure_ascii=False), occ, new_status, target_store, now, matched['lesson_id'])
                )
                return {
                    'lesson_id': matched['lesson_id'],
                    'deduplicated': True,
                    'occurrences': occ,
                    'status': new_status,
                    'kind': kind,
                    'scope': matched['scope'],
                    'title': matched['title'],
                    'lesson': matched['lesson'],
                    'evidence_refs': refs,
                }

            lesson_id = 'lesson_' + uuid.uuid4().hex[:12]
            if kind == 'preference':
                status = 'proposed'
                target_store = 'USER'
            elif recommend:
                status = 'proposed'
                target_store = 'MEMORY'
            else:
                status = 'factual_active'
                target_store = 'episode_only'
            refs = [evidence_ref] if evidence_ref else []
            conn.execute(
                '''INSERT INTO distilled_lessons(
                   lesson_id, kind, scope, title, lesson, evidence_refs, fingerprint,
                   status, target_store, rule_id, memory_revision_id, occurrences,
                   consolidated_at, approved_by, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (lesson_id, kind, scope, title, lesson, json.dumps(refs, ensure_ascii=False), fp,
                 status, target_store, None, None, 1, None, None, now, now)
            )
            return {
                'lesson_id': lesson_id,
                'deduplicated': False,
                'occurrences': 1,
                'status': status,
                'kind': kind,
                'scope': scope,
                'title': title,
                'lesson': lesson,
                'evidence_refs': refs,
            }

    def distill_experience(self, *, event_type, task=None, case=None, stage='', outcome='success', evidence=None,
                           use_llm: bool = False) -> dict | None:
        """Distill evidence deterministically unless an explicit on-demand cycle enables the LLM."""
        distilled = None
        if use_llm:
            distilled = self._llm_distill(
                event_type=event_type, task=task, case=case, stage=stage, outcome=outcome, evidence=evidence
            )
        if distilled is None:
            distilled = self._deterministic_distill(
                event_type=event_type, task=task, case=case, stage=stage, outcome=outcome, evidence=evidence
            )
        if not distilled or not distilled.get('useful'):
            return None
        ref = self._build_evidence_ref(task=task, case=case, stage=stage, outcome=outcome)
        stored = self._upsert_distilled_lesson(distilled, ref)
        if stored and self.events and hasattr(self.events, 'emit'):
            try:
                self.events.emit(
                    'dreams', 'lesson_distilled',
                    correlation_id=ref.get('task_id') or ref.get('case_id'),
                    task_id=ref.get('task_id'),
                    metadata={
                        'lesson_id': stored['lesson_id'],
                        'kind': stored['kind'],
                        'scope': stored['scope'],
                        'status': stored['status'],
                        'deduplicated': stored['deduplicated'],
                    },
                )
            except Exception:
                pass
        return stored

    def record_recovery(self, case, task=None):
        """Record and distill a verified Heart recovery (RECOVERED)."""
        if not isinstance(case, dict) or case.get('state') != 'RECOVERED':
            return None
        distilled = self.distill_experience(
            event_type='recovery',
            task=task,
            case=case,
            stage='heart_recovery',
            outcome='success',
            evidence={
                'case_id': case.get('case_id'),
                'diagnosis': case.get('diagnosis'),
                'plan': case.get('plan'),
                'verification': case.get('verification'),
            },
        )
        if self.memory and hasattr(self.memory, 'record_episode'):
            summary = (
                distilled['lesson'] if distilled
                else f"Reparación verificada en caso {case.get('case_id')}."
            )
            objective = (task.get('request') if isinstance(task, dict) else None) or case.get('question', '')
            self.memory.record_episode(
                case.get('task_id') or (task.get('id') if isinstance(task, dict) else None),
                case.get('run_id'),
                objective,
                'success',
                'heart_recovery',
                summary,
                {'case_id': case.get('case_id'), 'lesson_id': distilled['lesson_id'] if distilled else None},
            )
        return distilled

    def record_failure(self, task, stage, evidence):
        """A technical failure before execution is useful without inventing a run receipt."""
        distilled = self.distill_experience(
            event_type='failure',
            task=task,
            stage=stage,
            outcome='failure',
            evidence=evidence,
        )
        if self.memory and hasattr(self.memory, 'record_episode'):
            summary = (
                distilled['lesson'] if distilled
                else 'Fallo técnico en ' + str(stage) + '; evidencia conservada para Heart.'
            )
            self.memory.record_episode(
                task['id'], task.get('execution_id'), task.get('request', ''),
                'failure', stage, summary, evidence,
            )
        return distilled

    def record(self, task, success, evidence):
        run = task.get('execution_id')
        tid = task.get('id')
        if not run or not isinstance(success, bool):
            raise ValueError('La evidencia debe identificar una ejecución verificada y un resultado booleano')

        degraded_rules = []
        skill_name = task.get('skill_name')
        version_id = task.get('version_id')
        artifact_hash = task.get('artifact_hash')
        hypothesis = task.get('hypothesis_id')

        with connection(self.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            # 1. Deduplicar por ejecución y rechazar atribuciones contradictorias
            existing = conn.execute(
                'SELECT outcome FROM task_observations WHERE execution_id=?',
                (run,)
            ).fetchone()
            if existing:
                if existing[0] != int(success):
                    raise ValueError(f'Observación contradictoria para la misma ejecución: existente={existing[0]} nuevo={int(success)}')
                return False

            conn.execute(
                'INSERT INTO task_observations VALUES (?,?,?,?,?)',
                (run, tid or 'unknown', int(success),
                 json.dumps(evidence, ensure_ascii=False) if isinstance(evidence, (dict, list)) else str(evidence),
                 time.time())
            )
            try:
                conn.execute(
                    'INSERT OR IGNORE INTO control_feedback VALUES (?,?,?,?,?)',
                    (run, tid or 'unknown', int(success),
                     json.dumps(evidence, ensure_ascii=False) if isinstance(evidence, (dict, list)) else str(evidence),
                     time.time())
                )
            except sqlite3.Error:
                pass

            # 2. Tracking de hipótesis en SQLite
            if hypothesis:
                try:
                    conn.execute(
                        'UPDATE hypotheses SET activations=activations+1, successes=successes+?, failures=failures+? WHERE id=?',
                        (int(success), int(not success), hypothesis)
                    )
                    conn.execute(
                        'UPDATE hypotheses SET confidence=CAST(successes AS REAL)/MAX(1,successes+failures) WHERE id=?',
                        (hypothesis,)
                    )
                    context = task.get('context', 'general')
                    conn.execute(
                        'INSERT OR IGNORE INTO hypothesis_contexts(hypothesis_id,context,successes,failures) VALUES (?,?,0,0)',
                        (hypothesis, context)
                    )
                    conn.execute(
                        'UPDATE hypothesis_contexts SET successes=successes+?,failures=failures+? WHERE hypothesis_id=? AND context=?',
                        (int(success), int(not success), hypothesis, context)
                    )
                except Exception:
                    pass

            # 3. Tracking de uso de directrices y detección de retiro de degradadas
            for rule_id in set(task.get('guidelines', [])):
                str_rid = str(rule_id)
                conn.execute('INSERT OR IGNORE INTO rule_uses VALUES (?,?,?,?)',
                             (run, str_rid, int(success), time.time()))
                score_row = conn.execute('SELECT AVG(success),COUNT(*) FROM rule_uses WHERE rule_id=?',
                                         (str_rid,)).fetchone()
                if score_row and score_row[1] >= 3 and score_row[0] <= 0.3:
                    degraded_rules.append((str_rid, score_row[0], score_row[1]))
                try:
                    if score_row:
                        conn.execute(
                            "UPDATE dynamic_guidelines SET success_rate=?,confidence=?,last_used=?,status=CASE WHEN ? >= 3 AND ? <= 0.3 THEN 'deprecated' ELSE status END WHERE id=?",
                            (score_row[0], score_row[0], str(time.time()), score_row[1], score_row[0], rule_id)
                        )
                except Exception:
                    pass

            # 4. Consolidación de hipótesis basada en 3 objetivos distintos
            if hypothesis:
                try:
                    try:
                        tasks_rows = conn.execute('SELECT document FROM control_tasks').fetchall()
                        ids = {json.loads(r[0])['id'] for r in tasks_rows if str(json.loads(r[0]).get('hypothesis_id')) == str(hypothesis)}
                    except Exception:
                        ids = {r[0] for r in conn.execute('SELECT DISTINCT task_id FROM task_observations').fetchall()}

                    verified = {r[0] for r in conn.execute('SELECT task_id FROM task_observations WHERE outcome=1').fetchall()}
                    try:
                        verified.update(r[0] for r in conn.execute('SELECT task_id FROM control_feedback WHERE success=1').fetchall())
                    except Exception:
                        pass

                    hyp = conn.execute('SELECT * FROM hypotheses WHERE id=?', (hypothesis,)).fetchone()
                    if hyp and len(ids & verified) >= 3 and hyp['confidence'] >= 0.8:
                        if not conn.execute('SELECT 1 FROM rule_proposals WHERE hypothesis_id=?', (str(hypothesis),)).fetchone():
                            cur = conn.execute(
                                "INSERT INTO dynamic_guidelines(topic,scope,rule_text,status,confidence,success_rate,created_at) VALUES (?,?,?,'candidate',?,?,?)",
                                (hyp['topic'], task.get('context', 'general'), hyp['content'], hyp['confidence'], hyp['confidence'], str(time.time()))
                            )
                            conn.execute('INSERT INTO rule_proposals VALUES (?,?)', (str(hypothesis), str(cur.lastrowid)))
                            if self.rules and hasattr(self.rules, 'propose'):
                                try:
                                    self.rules.propose(hyp['content'], f'dreams:hypothesis:{hypothesis}')
                                except Exception:
                                    pass
                except Exception:
                    pass

            # 5. Registro de Skill reusable
            if skill_name and version_id and artifact_hash:
                conn.execute('INSERT OR IGNORE INTO observations VALUES (?,?,?,?,?,?,?,?,?,?)',
                    (run, tid, skill_name, version_id, artifact_hash, int(success),
                     (task.get('result') or {}).get('duration'),
                     json.dumps((task.get('result') or {}).get('resource_usage', {})),
                     json.dumps(evidence, ensure_ascii=False) if isinstance(evidence, (dict, list)) else str(evidence),
                     time.time()))
                m_row = conn.execute(
                    'SELECT COUNT(*) distinct_tasks, AVG(task_ok) success_rate '
                    'FROM (SELECT task_id, MIN(outcome) AS task_ok FROM observations '
                    'WHERE skill_name=? AND version_id=? GROUP BY task_id)',
                    (skill_name, version_id)
                ).fetchone()
                if m_row and m_row[0] >= 3 and m_row[1] >= 0.8:
                    already_prop = conn.execute(
                        'SELECT 1 FROM proposals WHERE skill_name=? AND version_id=?',
                        (skill_name, version_id)
                    ).fetchone()
                    if not already_prop:
                        guidance = (
                            'For the verified objective ' + task.get('context', 'recorded in the evidence') +
                            ', consider reusing skill ' + skill_name + ' version ' + version_id +
                            '. Recheck applicability and permissions before executing.'
                        )
                        rid = None
                        if self.rules and hasattr(self.rules, 'propose'):
                            try:
                                rid = self.rules.propose(guidance, 'dreams:' + skill_name + ':' + version_id, conn=conn)
                            except Exception:
                                rid = None
                        conn.execute('INSERT INTO proposals VALUES (?,?,?)', (skill_name, version_id, rid or 'rule_prop'))

        # --- Fin de la transacción principal: destilación y side-effects sin locks ---
        distilled = None
        try:
            distilled = self.distill_experience(
                event_type='execution',
                task=task,
                stage='execution',
                outcome='success' if success else 'failure',
                evidence=evidence,
            )
        except Exception as exc:
            logger.debug("Dreams distill en record omitido: %s", exc)

        if self.memory and hasattr(self.memory, 'record_episode'):
            summary = (
                distilled['lesson'] if distilled
                else ('Ejecucion verificada correctamente' if success else 'Ejecucion verificada con fallo')
            )
            self.memory.record_episode(
                tid, run, task.get('request', ''),
                'success' if success else 'failure', 'execution',
                summary, evidence,
            )

        # A. Retirar reglas degradadas
        for str_rid, s_rate, s_uses in degraded_rules:
            if self.rules and hasattr(self.rules, 'deprecate'):
                try:
                    self.rules.deprecate(str_rid, reason=f'Degraded success rate {s_rate:.2f} after {s_uses} uses')
                except Exception:
                    pass
            if self.memory and hasattr(self.memory, 'deprecate_guideline'):
                try:
                    self.memory.deprecate_guideline(int(str_rid) if str_rid.isdigit() else str_rid)
                except Exception:
                    pass
            if self.events and hasattr(self.events, 'emit'):
                self.events.emit('dreams', 'rule_deprecated', correlation_id=tid, task_id=tid,
                                 metadata={'rule_id': str_rid, 'success_rate': s_rate, 'uses': s_uses})

        # B. Emitir evento de resultado verificado
        if skill_name and version_id and artifact_hash:
            if self.events and hasattr(self.events, 'emit'):
                self.events.emit('dreams', 'verified_result', correlation_id=tid, task_id=tid,
                    execution_id=run, skill_name=skill_name, version_id=version_id,
                    metadata={'success': success, 'artifact_hash': artifact_hash})

        return True

    # ------------------------------------------------------------------ sleep consolidation
    def consolidate_sleep(self, max_episodes: int = 25, limit_proposals: int = 5) -> dict:
        """On-demand consolidation cycle ('sleep'): scans recent episodes,
        deduplicates lessons, and prepares a clean, non-spammy batch of proposals for Pixy."""
        now = time.time()
        episodes_scanned = 0
        lessons_created = 0
        duplicates_merged = 0

        # 1. Scan recent episodes not yet distilled
        episodes = []
        if self.memory and hasattr(self.memory, '_get_conn'):
            try:
                with self.memory._get_conn() as conn:
                    rows = conn.execute(
                        'SELECT id, task_id, run_id, objective, outcome, stage, summary, evidence_json, created_at '
                        'FROM episode_notes ORDER BY id DESC LIMIT ?',
                        (int(max_episodes),)
                    ).fetchall()
                    episodes = [dict(r) for r in rows]
            except Exception as exc:
                logger.debug("Dreams sleep: no se pudo leer episode_notes: %s", exc)

        episodes_scanned = len(episodes)
        for ep in reversed(episodes):
            summary = str(ep.get('summary') or '').strip()
            ev_raw = ep.get('evidence_json') or '{}'
            try:
                ev = json.loads(ev_raw)
            except Exception:
                ev = {'raw': ev_raw}
            if _GENERIC_EPISODE_RE.match(summary) and not ev:
                continue
            task_stub = {
                'id': ep.get('task_id'),
                'execution_id': ep.get('run_id'),
                'request': ep.get('objective') or '',
            }
            res = self.distill_experience(
                event_type='sleep_episode',
                task=task_stub,
                stage=ep.get('stage') or 'episode',
                outcome=ep.get('outcome') or 'failure',
                evidence=ev if ev else {'summary': summary},
                use_llm=True,
            )
            if res:
                if res.get('deduplicated'):
                    duplicates_merged += 1
                else:
                    lessons_created += 1

        # 2. Promote high-signal factual_active lessons (occurrences >= 2) to proposed batch
        proposed_batch = []
        with connection(self.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            rows = conn.execute(
                "SELECT * FROM distilled_lessons WHERE status IN ('proposed','factual_active') "
                "ORDER BY CASE status WHEN 'proposed' THEN 0 ELSE 1 END, occurrences DESC, updated_at DESC"
            ).fetchall()
            for row in rows:
                item = dict(row)
                if len(proposed_batch) >= int(limit_proposals):
                    break
                if item['status'] == 'proposed':
                    conn.execute(
                        "UPDATE distilled_lessons SET consolidated_at=? WHERE lesson_id=?",
                        (now, item['lesson_id'])
                    )
                    proposed_batch.append(self._hydrate_lesson(item))
                elif item['status'] == 'factual_active' and int(item['occurrences']) >= 2:
                    target = 'USER' if item['kind'] == 'preference' else 'MEMORY'
                    conn.execute(
                        "UPDATE distilled_lessons SET status='proposed', target_store=?, consolidated_at=?, updated_at=? WHERE lesson_id=?",
                        (target, now, now, item['lesson_id'])
                    )
                    item['status'] = 'proposed'
                    item['target_store'] = target
                    proposed_batch.append(self._hydrate_lesson(item))

            cycle_id = 'dream_' + uuid.uuid4().hex[:10]
            summary_txt = (
                f"Ciclo de consolidación {cycle_id}: {episodes_scanned} episodios revisados, "
                f"{lessons_created} lecciones nuevas, {duplicates_merged} duplicados fusionados, "
                f"{len(proposed_batch)} propuestas listas para revisión."
            )
            conn.execute(
                'INSERT INTO dream_cycles(cycle_id, episodes_scanned, lessons_created, duplicates_merged, lessons_proposed, summary, created_at) '
                'VALUES (?,?,?,?,?,?,?)',
                (cycle_id, episodes_scanned, lessons_created, duplicates_merged, len(proposed_batch), summary_txt, now)
            )

        return {
            'cycle_id': cycle_id,
            'episodes_scanned': episodes_scanned,
            'lessons_created': lessons_created,
            'duplicates_merged': duplicates_merged,
            'proposals': proposed_batch,
            'summary': summary_txt,
        }

    # ------------------------------------------------------------------ lesson governance
    @staticmethod
    def _hydrate_lesson(row: dict) -> dict:
        item = dict(row)
        try:
            item['evidence_refs'] = json.loads(item.get('evidence_refs') or '[]')
        except Exception:
            item['evidence_refs'] = []
        return item

    def get_lesson(self, lesson_id: str) -> dict | None:
        if not lesson_id:
            return None
        needle = str(lesson_id).strip().lower()
        with connection(self.path) as conn:
            row = conn.execute('SELECT * FROM distilled_lessons WHERE lower(lesson_id)=?', (needle,)).fetchone()
            if not row:
                row = conn.execute('SELECT * FROM distilled_lessons WHERE lower(lesson_id) LIKE ? ORDER BY updated_at DESC LIMIT 1', (f'%{needle}%',)).fetchone()
        return self._hydrate_lesson(dict(row)) if row else None

    def list_lessons(self, statuses=None, kind=None, limit: int = 20) -> list[dict]:
        clauses, params = [], []
        if statuses:
            st = list(statuses)
            clauses.append('status IN (' + ','.join('?' * len(st)) + ')')
            params.extend(st)
        if kind:
            clauses.append('kind=?')
            params.append(kind)
        where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
        params.append(int(limit))
        with connection(self.path) as conn:
            rows = conn.execute(
                f'SELECT * FROM distilled_lessons {where} ORDER BY updated_at DESC LIMIT ?',
                params,
            ).fetchall()
        return [self._hydrate_lesson(dict(r)) for r in rows]

    def approve_lesson(self, lesson_id: str, authorized_by: str, target_store: str | None = None) -> dict:
        if not authorized_by or not str(authorized_by).startswith('pixy_root:'):
            raise PermissionError('Aprobar una lección hacia memoria curada o reglas requiere autoridad Pixy Root')
        lesson = self.get_lesson(lesson_id)
        if not lesson:
            raise KeyError(f'Lección no encontrada: {lesson_id}')
        store = (target_store or lesson.get('target_store') or ('USER' if lesson['kind'] == 'preference' else 'MEMORY')).upper()
        if store == 'EPISODE_ONLY':
            store = 'MEMORY'

        mem_rev_id = lesson.get('memory_revision_id')
        rule_id = lesson.get('rule_id')
        curated = getattr(self.memory, 'curated', None)
        entry_line = f"[{lesson['scope']}] {lesson['lesson']} (evidencia: {lesson['lesson_id']})"

        if store in {'MEMORY', 'USER', 'BOTH'} and curated is not None:
            doc = 'USER' if store == 'USER' else 'MEMORY'
            res = curated.append_bullet(doc, entry_line, authorized_by=authorized_by, reason=f"dreams_approve:{lesson['lesson_id']}")
            mem_rev_id = res.get('revision_id') or mem_rev_id

        if store in {'RULES', 'BOTH'} or (store == 'MEMORY' and lesson['kind'] == 'technical'):
            if self.rules and hasattr(self.rules, 'propose') and hasattr(self.rules, 'approve'):
                try:
                    rid = self.rules.propose(lesson['lesson'], f"dreams:lesson:{lesson['lesson_id']}")
                    self.rules.approve(rid, f"{authorized_by}:{lesson['lesson_id']}")
                    rule_id = rid
                except Exception as exc:
                    logger.debug("No se pudo activar regla en Rules para %s: %s", lesson['lesson_id'], exc)

        now = time.time()
        with connection(self.path) as conn:
            conn.execute(
                "UPDATE distilled_lessons SET status='approved', target_store=?, rule_id=?, memory_revision_id=?, approved_by=?, updated_at=? WHERE lesson_id=?",
                (store, rule_id, mem_rev_id, authorized_by, now, lesson['lesson_id'])
            )
        return self.get_lesson(lesson['lesson_id'])

    def reject_lesson(self, lesson_id: str, authorized_by: str, reason: str = '') -> dict:
        if not authorized_by or not str(authorized_by).startswith('pixy_root:'):
            raise PermissionError('Rechazar una lección requiere autoridad Pixy Root')
        lesson = self.get_lesson(lesson_id)
        if not lesson:
            raise KeyError(f'Lección no encontrada: {lesson_id}')
        with connection(self.path) as conn:
            conn.execute(
                "UPDATE distilled_lessons SET status='rejected', approved_by=?, updated_at=? WHERE lesson_id=?",
                (authorized_by, time.time(), lesson['lesson_id'])
            )
        return self.get_lesson(lesson['lesson_id'])

    def edit_lesson(self, lesson_id: str, new_lesson_text: str, authorized_by: str) -> dict:
        if not authorized_by or not str(authorized_by).startswith('pixy_root:'):
            raise PermissionError('Editar una lección requiere autoridad Pixy Root')
        cleaned = _redact_secrets(' '.join(str(new_lesson_text or '').split()))
        if len(cleaned) < 8:
            raise ValueError('El texto corregido de la lección es demasiado corto.')
        lesson = self.get_lesson(lesson_id)
        if not lesson:
            raise KeyError(f'Lección no encontrada: {lesson_id}')
        fp = _lesson_fingerprint(lesson['kind'], lesson['scope'], cleaned)
        with connection(self.path) as conn:
            conn.execute(
                "UPDATE distilled_lessons SET lesson=?, fingerprint=?, updated_at=? WHERE lesson_id=?",
                (cleaned[:600], fp, time.time(), lesson['lesson_id'])
            )
        updated = self.get_lesson(lesson['lesson_id'])
        if updated['status'] == 'approved':
            curated = getattr(self.memory, 'curated', None)
            if curated is not None:
                doc = 'USER' if updated.get('target_store') == 'USER' else 'MEMORY'
                try:
                    curated.remove_matching(doc, updated['lesson_id'], authorized_by=authorized_by, reason=f"dreams_edit_rm:{updated['lesson_id']}")
                    res = curated.append_bullet(doc, f"[{updated['scope']}] {updated['lesson']} (evidencia: {updated['lesson_id']})",
                                                authorized_by=authorized_by, reason=f"dreams_edit_add:{updated['lesson_id']}")
                    if res.get('revision_id'):
                        with connection(self.path) as conn:
                            conn.execute("UPDATE distilled_lessons SET memory_revision_id=? WHERE lesson_id=?",
                                         (res['revision_id'], updated['lesson_id']))
                except Exception:
                    pass
        return self.get_lesson(lesson['lesson_id'])

    def forget_lesson(self, lesson_id: str, authorized_by: str) -> dict:
        if not authorized_by or not str(authorized_by).startswith('pixy_root:'):
            raise PermissionError('Olvidar una lección requiere autoridad Pixy Root')
        lesson = self.get_lesson(lesson_id)
        if not lesson:
            raise KeyError(f'Lección no encontrada: {lesson_id}')
        curated = getattr(self.memory, 'curated', None)
        if curated is not None:
            for doc in ('MEMORY', 'USER'):
                try:
                    curated.remove_matching(doc, lesson['lesson_id'], authorized_by=authorized_by, reason=f"dreams_forget:{lesson['lesson_id']}")
                except Exception:
                    pass
        if lesson.get('rule_id') and self.rules and hasattr(self.rules, 'rollback'):
            try:
                self.rules.rollback(lesson['rule_id'], f"{authorized_by}:forget:{lesson['lesson_id']}")
            except Exception:
                pass
        with connection(self.path) as conn:
            conn.execute(
                "UPDATE distilled_lessons SET status='forgotten', approved_by=?, updated_at=? WHERE lesson_id=?",
                (authorized_by, time.time(), lesson['lesson_id'])
            )
        return self.get_lesson(lesson['lesson_id'])

    def rollback_lesson(self, lesson_id: str | None = None, authorized_by: str = 'pixy_root:rollback') -> dict:
        if not authorized_by or not str(authorized_by).startswith('pixy_root:'):
            raise PermissionError('Revertir una lección requiere autoridad Pixy Root')
        if lesson_id:
            lesson = self.get_lesson(lesson_id)
        else:
            approved = self.list_lessons(statuses=['approved'], limit=1)
            lesson = approved[0] if approved else None
        if not lesson:
            raise KeyError('No hay lecciones aprobadas disponibles para revertir.')
        curated = getattr(self.memory, 'curated', None)
        if curated is not None and lesson.get('memory_revision_id'):
            try:
                curated.rollback(revision_id=lesson['memory_revision_id'], authorized_by=authorized_by)
            except Exception:
                try:
                    doc = 'USER' if lesson.get('target_store') == 'USER' else 'MEMORY'
                    curated.remove_matching(doc, lesson['lesson_id'], authorized_by=authorized_by, reason=f"dreams_rollback:{lesson['lesson_id']}")
                except Exception:
                    pass
        if lesson.get('rule_id') and self.rules and hasattr(self.rules, 'rollback'):
            try:
                self.rules.rollback(lesson['rule_id'], f"{authorized_by}:rb:{lesson['lesson_id']}")
            except Exception:
                pass
        with connection(self.path) as conn:
            conn.execute(
                "UPDATE distilled_lessons SET status='rolled_back', updated_at=? WHERE lesson_id=?",
                (time.time(), lesson['lesson_id'])
            )
        return self.get_lesson(lesson['lesson_id'])

    # ------------------------------------------------------------------ retrieval & observability
    def get_technical_lessons(self, query: str = '', scopes=None, limit: int = 6) -> list[dict]:
        """Retrieve relevant technical lessons (factual_active + approved) for Hand and Heart."""
        scope_set = {str(s).strip().lower() for s in (scopes or []) if str(s or '').strip()}
        q_tokens = _semantic_tokens(query)
        rows = self.list_lessons(statuses=['approved', 'factual_active'], kind='technical', limit=60)
        scored = []
        for item in rows:
            sc = str(item.get('scope') or 'general').lower()
            scope_hit = 3.0 if (sc in scope_set and sc != 'general') else (0.5 if sc == 'general' else 0.0)
            tok_overlap = len(q_tokens & _semantic_tokens(f"{item['scope']} {item['title']} {item['lesson']}")) if q_tokens else 0
            status_boost = 1.0 if item['status'] == 'approved' else 0.4
            occ_boost = min(2.0, 0.3 * int(item.get('occurrences') or 1))
            score = scope_hit + tok_overlap * 1.5 + status_boost + occ_boost
            if (q_tokens or scope_set) and scope_hit == 0.0 and tok_overlap == 0:
                continue
            scored.append((score, item['updated_at'], item))
        scored.sort(key=lambda pair: (-pair[0], -pair[1]))
        return [
            {
                'lesson_id': item['lesson_id'],
                'scope': item['scope'],
                'status': item['status'],
                'title': item['title'],
                'lesson': item['lesson'],
                'occurrences': item['occurrences'],
                'evidence_refs': item['evidence_refs'][:3],
            }
            for _s, _ts, item in scored[:int(limit)]
        ]

    def get_relevant_learnings(self, query: str = '', scopes=None, limit: int = 6) -> list[str]:
        """Selective learning retrieval for Mind: combines active rules + context-matched lessons."""
        results = []
        for txt in self.get_active_learnings(context_limit=max(2, limit // 2)):
            if txt not in results:
                results.append(txt)
        for item in self.get_technical_lessons(query=query, scopes=scopes, limit=limit):
            line = f"[{item['scope']}] {item['lesson']}"
            if line not in results and item['lesson'] not in results:
                results.append(line)
            if len(results) >= int(limit):
                break
        return results[:int(limit)]

    def learning_overview(self, limit: int = 12) -> dict:
        """Transparent snapshot for owner queries ('¿qué has aprendido últimamente?')."""
        active_lessons = self.list_lessons(statuses=['approved', 'factual_active'], limit=limit)
        pending_lessons = self.list_lessons(statuses=['proposed'], limit=limit)
        active_rules = []
        if self.rules and hasattr(self.rules, 'active'):
            try:
                active_rules = [
                    {'rule_id': r['rule_id'], 'content': r['content'], 'source': r.get('source')}
                    for r in self.rules.active()
                ]
            except Exception:
                active_rules = []
        proposed_rules = []
        if self.rules and hasattr(self.rules, 'all'):
            try:
                proposed_rules = [
                    {'rule_id': r['rule_id'], 'content': r['content'], 'source': r.get('source')}
                    for r in self.rules.all() if r.get('status') == 'proposed'
                ]
            except Exception:
                proposed_rules = []
        memory_md = ''
        if self.memory and getattr(self.memory, 'curated', None):
            try:
                memory_md = self.memory.curated.read('MEMORY')
            except Exception:
                memory_md = ''
        return {
            'active_lessons': [
                {
                    'lesson_id': l['lesson_id'],
                    'kind': l['kind'],
                    'scope': l['scope'],
                    'status': l['status'],
                    'title': l['title'],
                    'lesson': l['lesson'],
                    'occurrences': l['occurrences'],
                    'evidence_refs': l['evidence_refs'][:4],
                }
                for l in active_lessons
            ],
            'pending_lessons': [
                {
                    'lesson_id': l['lesson_id'],
                    'kind': l['kind'],
                    'scope': l['scope'],
                    'target_store': l.get('target_store'),
                    'title': l['title'],
                    'lesson': l['lesson'],
                    'occurrences': l['occurrences'],
                    'evidence_refs': l['evidence_refs'][:4],
                }
                for l in pending_lessons
            ],
            'active_rules': active_rules,
            'proposed_rules': proposed_rules,
            'curated_memory_md': memory_md,
        }

    # ------------------------------------------------------------------ legacy metrics & lifecycle
    def metrics(self, name, version):
        with connection(self.path) as conn:
            row = conn.execute(
                'SELECT (SELECT COUNT(*) FROM observations WHERE skill_name=? AND version_id=?) samples, '
                'COUNT(*) distinct_tasks, COALESCE(AVG(task_ok), 0.0) success_rate '
                'FROM (SELECT task_id, MIN(outcome) AS task_ok FROM observations '
                'WHERE skill_name=? AND version_id=? GROUP BY task_id)',
                (name, version, name, version)
            ).fetchone()
        return dict(row) if row else {'samples': 0, 'distinct_tasks': 0, 'success_rate': 0.0}

    def consolidate(self, name, version, guidance):
        metrics = self.metrics(name, version)
        if metrics.get('distinct_tasks', 0) < 3 or metrics.get('success_rate', 0) < 0.8:
            raise ValueError('Insufficient verified evidence')
        with connection(self.path) as conn:
            row = conn.execute('SELECT rule_id FROM proposals WHERE skill_name=? AND version_id=?', (name, version)).fetchone()
            if row:
                return row[0]
        rid = None
        if self.rules and hasattr(self.rules, 'propose'):
            rid = self.rules.propose(guidance, 'dreams:' + name + ':' + version)
        with connection(self.path) as conn:
            conn.execute('INSERT INTO proposals VALUES (?,?,?)', (name, version, rid or 'rule_prop'))
        return rid

    def activate(self, rule_id, supersedes=None, source=None):
        already_processed = False
        with connection(self.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            if source:
                try:
                    conn.execute('CREATE TABLE IF NOT EXISTS control_commands(source TEXT PRIMARY KEY)')
                    if conn.execute('SELECT 1 FROM control_commands WHERE source=?', (source,)).fetchone():
                        already_processed = True
                except Exception:
                    pass
            if not already_processed:
                try:
                    row = conn.execute('SELECT status FROM dynamic_guidelines WHERE id=?', (rule_id,)).fetchone()
                    if row:
                        if row[0] != 'candidate':
                            raise ValueError('La regla no es una candidata validada')
                        if supersedes:
                            if not conn.execute("SELECT 1 FROM dynamic_guidelines WHERE id=? AND status='active'", (supersedes,)).fetchone():
                                raise ValueError('La regla sustituida no está activa')
                            conn.execute("UPDATE dynamic_guidelines SET status='deprecated' WHERE id=?", (supersedes,))
                        conn.execute("UPDATE dynamic_guidelines SET status='active',supersedes=? WHERE id=?", (supersedes, rule_id))
                except Exception as exc:
                    if 'La regla' in str(exc):
                        raise
                if source:
                    try:
                        conn.execute('INSERT OR IGNORE INTO control_commands VALUES (?)', (source,))
                    except Exception:
                        pass
        if not already_processed and self.rules and hasattr(self.rules, 'approve'):
            try:
                self.rules.approve(str(rule_id), source or 'dreams', str(supersedes) if supersedes else None)
            except Exception:
                pass

    def rollback(self, rule_id, source=None):
        already_processed = False
        with connection(self.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            if source:
                try:
                    conn.execute('CREATE TABLE IF NOT EXISTS control_commands(source TEXT PRIMARY KEY)')
                    if conn.execute('SELECT 1 FROM control_commands WHERE source=?', (source,)).fetchone():
                        already_processed = True
                except Exception:
                    pass
            if not already_processed:
                try:
                    row = conn.execute('SELECT supersedes,status FROM dynamic_guidelines WHERE id=?', (rule_id,)).fetchone()
                    if row:
                        if row[1] != 'active':
                            raise ValueError('La regla no está activa')
                        conn.execute("UPDATE dynamic_guidelines SET status='deprecated' WHERE id=?", (rule_id,))
                        if row[0]:
                            conn.execute("UPDATE dynamic_guidelines SET status='active' WHERE id=?", (row[0],))
                except Exception as exc:
                    if 'La regla' in str(exc):
                        raise
                if source:
                    try:
                        conn.execute('INSERT OR IGNORE INTO control_commands VALUES (?)', (source,))
                    except Exception:
                        pass
        if not already_processed and self.rules and hasattr(self.rules, 'rollback'):
            try:
                self.rules.rollback(str(rule_id), source or 'dreams')
            except Exception:
                pass

    def housekeeping(self, hand_root=None, max_age_sec=3600):
        """Higiene periodica de Dreams: audita y purga borradores huerfanos y temporales."""
        cleaned = []
        if hand_root is None:
            hand_root = Path(self.path).parent.parent / 'data' / 'hand'
        hand_path = Path(hand_root) if not isinstance(hand_root, Path) else hand_root
        if hand_path.exists():
            now = time.time()
            for draft_dir in hand_path.glob('.*'):
                if draft_dir.is_dir():
                    try:
                        mtime = draft_dir.stat().st_mtime
                        if (now - mtime) > max_age_sec:
                            shutil.rmtree(draft_dir, ignore_errors=True)
                            cleaned.append(draft_dir.name)
                            logger.info("Dreams housekeeping: purgado borrador huerfano %s", draft_dir.name)
                    except OSError as exc:
                        logger.debug("Dreams housekeeping error en %s: %s", draft_dir, exc)
        return cleaned

    def get_active_learnings(self, context_limit: int = 5) -> list[str]:
        """Recupera directrices activas, reglas aprobadas por Pixy y lecciones aprobadas."""
        learnings = []
        if self.rules and hasattr(self.rules, 'active'):
            try:
                for rule in self.rules.active():
                    txt = rule.get('content') if isinstance(rule, dict) else str(rule)
                    if txt and txt not in learnings and len(learnings) < context_limit:
                        learnings.append(txt)
            except Exception as exc:
                logger.debug("Error leyendo rules activas en Dreams: %s", exc)
        try:
            with connection(self.path) as conn:
                try:
                    rows = conn.execute(
                        "SELECT rule_text FROM dynamic_guidelines WHERE status = 'active' ORDER BY confidence DESC LIMIT ?",
                        (context_limit,)
                    ).fetchall()
                    for r in rows:
                        txt = r[0] if isinstance(r, (tuple, list, sqlite3.Row)) else r['rule_text']
                        if txt and txt not in learnings and len(learnings) < context_limit:
                            learnings.append(txt)
                except sqlite3.OperationalError:
                    pass
                try:
                    l_rows = conn.execute(
                        "SELECT scope, lesson FROM distilled_lessons WHERE status = 'approved' ORDER BY updated_at DESC LIMIT ?",
                        (context_limit,)
                    ).fetchall()
                    for r in l_rows:
                        txt = f"[{r['scope']}] {r['lesson']}"
                        if txt not in learnings and len(learnings) < context_limit:
                            learnings.append(txt)
                except sqlite3.OperationalError:
                    pass
        except Exception as exc:
            logger.debug("Error leyendo directrices activas de Dreams: %s", exc)

        if self.memory and hasattr(self.memory, 'get_dynamic_guidelines'):
            try:
                for rule in self.memory.get_dynamic_guidelines():
                    if rule and rule not in learnings and len(learnings) < context_limit:
                        learnings.append(rule)
            except Exception as exc:
                logger.debug("Error leyendo dynamic_guidelines de memory: %s", exc)

        return learnings
