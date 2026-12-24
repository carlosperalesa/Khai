"""Curated, inspectable Markdown memory (USER.md + MEMORY.md) with SQLite revisions and rollback."""
import logging
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from app.kernel.database import connect

logger = logging.getLogger(__name__)


ALLOWED_DOCS = {
    'USER': 'USER.md',
    'MEMORY': 'MEMORY.md',
}
MAX_DOC_CHARS = 4800  # ~1200 tokens shared budget target (clipped safely in prompt)

DEFAULT_USER_MD = (
    "# Perfil del Propietario\n\n"
    "Preferencias explícitas, contexto y trato acordado con el propietario.\n"
)

DEFAULT_MEMORY_MD = (
    "# Memoria Curada de Largo Plazo\n\n"
    "Decisiones vigentes, convenciones y hechos confirmados por el propietario.\n"
)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _normalize_doc(doc_name: str) -> tuple[str, str]:
    key = (doc_name or '').strip().upper().replace('.MD', '')
    if key not in ALLOWED_DOCS:
        raise ValueError(f"Documento de memoria inválido: {doc_name}. Usa USER o MEMORY.")
    return key, ALLOWED_DOCS[key]


class CuratedMemory:
    """Manages USER.md and MEMORY.md backed by memory_revisions in control.sqlite3."""

    def __init__(self, data_dir, db_path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = str(db_path)
        self.user_path = self.data_dir / 'USER.md'
        self.memory_path = self.data_dir / 'MEMORY.md'
        self._init_db()
        if not self.user_path.exists():
            _atomic_write(self.user_path, DEFAULT_USER_MD)
        if not self.memory_path.exists():
            _atomic_write(self.memory_path, DEFAULT_MEMORY_MD)

    def _init_db(self) -> None:
        conn = connect(self.db_path)
        try:
            with conn:
                conn.execute('''
                    CREATE TABLE IF NOT EXISTS memory_revisions (
                        revision_id TEXT PRIMARY KEY,
                        doc_name TEXT NOT NULL,
                        old_content TEXT NOT NULL,
                        new_content TEXT NOT NULL,
                        authorized_by TEXT NOT NULL,
                        reason TEXT,
                        created_at REAL NOT NULL
                    )
                ''')
        finally:
            conn.close()

    def _path_for(self, doc_name: str) -> tuple[str, Path]:
        key, filename = _normalize_doc(doc_name)
        return key, self.data_dir / filename

    def read(self, doc_name: str) -> str:
        _key, path = self._path_for(doc_name)
        if not path.exists():
            return ''
        return path.read_text(encoding='utf-8').strip()

    def update(self, doc_name: str, new_content: str, *, authorized_by: str, reason: str = '') -> dict:
        key, path = self._path_for(doc_name)
        old_content = self.read(key)
        cleaned = (new_content or '').strip()
        if not cleaned:
            raise ValueError(f"El contenido de {ALLOWED_DOCS[key]} no puede estar vacío.")
        if len(cleaned) > MAX_DOC_CHARS:
            logger.warning('%s excede MAX_DOC_CHARS (%d > %d); truncando al límite.', ALLOWED_DOCS[key], len(cleaned), MAX_DOC_CHARS)
            cleaned = cleaned[:MAX_DOC_CHARS].rstrip()
        revision_id = 'memrev_' + uuid.uuid4().hex[:12]
        conn = connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    'INSERT INTO memory_revisions(revision_id,doc_name,old_content,new_content,authorized_by,reason,created_at) '
                    'VALUES (?,?,?,?,?,?,?)',
                    (revision_id, key, old_content, cleaned, str(authorized_by), str(reason or '')[:500], time.time())
                )
        finally:
            conn.close()
        _atomic_write(path, cleaned + '\n')
        return {
            'revision_id': revision_id,
            'doc_name': key,
            'filename': ALLOWED_DOCS[key],
            'old_content': old_content,
            'new_content': cleaned,
        }

    def append_bullet(self, doc_name: str, entry: str, *, authorized_by: str, reason: str = '') -> dict:
        key, _path = self._path_for(doc_name)
        cleaned_entry = ' '.join(str(entry or '').strip().split())
        if not cleaned_entry:
            raise ValueError('La nota de memoria está vacía.')
        current = self.read(key)
        if cleaned_entry.lower() in current.lower():
            return {'doc_name': key, 'filename': ALLOWED_DOCS[key], 'unchanged': True, 'new_content': current}
        bullet = cleaned_entry if cleaned_entry.startswith('- ') else f'- {cleaned_entry}'
        updated = (current.rstrip() + '\n' + bullet).strip() if current else bullet
        return self.update(key, updated, authorized_by=authorized_by, reason=reason or 'append_bullet')

    def upsert_key(self, doc_name: str, field_key: str, value: str, *, authorized_by: str, reason: str = '') -> dict:
        """Replace an existing '- key: ...' line or append it without duplicating keys."""
        doc_key, _path = self._path_for(doc_name)
        clean_key = str(field_key or '').strip()
        clean_val = ' '.join(str(value or '').strip().split())
        if not clean_key or not clean_val:
            raise ValueError('Clave o valor de memoria vacío.')
        bullet = f'- {clean_key}: {clean_val}'
        current = self.read(doc_key)
        pattern = re.compile(r'^\s*-\s*' + re.escape(clean_key) + r'\s*:', re.IGNORECASE)
        lines = current.splitlines() if current else []
        replaced = False
        new_lines = []
        for line in lines:
            if pattern.match(line):
                if not replaced:
                    new_lines.append(bullet)
                    replaced = True
                continue
            new_lines.append(line)
        if not replaced:
            new_lines.append(bullet)
        updated = '\n'.join(new_lines).strip()
        if updated == current.strip():
            return {'doc_name': doc_key, 'filename': ALLOWED_DOCS[doc_key], 'unchanged': True, 'new_content': current}
        return self.update(doc_key, updated, authorized_by=authorized_by, reason=reason or f'upsert:{clean_key}')

    def remove_matching(self, doc_name: str, text_to_forget: str, *, authorized_by: str, reason: str = '') -> dict:
        key, _path = self._path_for(doc_name)
        needle = str(text_to_forget or '').strip().lower()
        if not needle:
            raise ValueError('Indica qué texto o dato quieres olvidar.')
        current = self.read(key)
        kept = []
        removed = []
        for line in current.splitlines():
            if needle in line.lower() and not line.lstrip().startswith('#'):
                removed.append(line)
            else:
                kept.append(line)
        if not removed:
            return {'doc_name': key, 'filename': ALLOWED_DOCS[key], 'removed': [], 'new_content': current}
        updated = '\n'.join(kept).strip()
        if not updated:
            updated = DEFAULT_USER_MD.strip() if key == 'USER' else DEFAULT_MEMORY_MD.strip()
        res = self.update(key, updated, authorized_by=authorized_by, reason=reason or f'forget:{needle[:80]}')
        res['removed'] = removed
        return res

    def rollback(self, doc_name: str = None, revision_id: str = None, *, authorized_by: str) -> dict:
        conn = connect(self.db_path)
        try:
            if revision_id:
                row = conn.execute(
                    'SELECT revision_id,doc_name,old_content,new_content FROM memory_revisions WHERE revision_id=?',
                    (revision_id,)
                ).fetchone()
            elif doc_name:
                key, _ = _normalize_doc(doc_name)
                row = conn.execute(
                    'SELECT revision_id,doc_name,old_content,new_content FROM memory_revisions '
                    'WHERE doc_name=? ORDER BY created_at DESC LIMIT 1',
                    (key,)
                ).fetchone()
            else:
                row = conn.execute(
                    'SELECT revision_id,doc_name,old_content,new_content FROM memory_revisions '
                    'ORDER BY created_at DESC LIMIT 1'
                ).fetchone()
        finally:
            conn.close()
        if not row:
            raise KeyError('No hay revisiones de memoria disponibles para revertir.')
        rev = dict(row)
        restored = self.update(
            rev['doc_name'],
            rev['old_content'],
            authorized_by=authorized_by,
            reason=f"rollback:{rev['revision_id']}",
        )
        restored['reverted_revision_id'] = rev['revision_id']
        return restored

    def search(self, query: str, limit: int = 5) -> list[dict]:
        tokens = [t.lower() for t in ''.join(c if c.isalnum() else ' ' for c in str(query or '')).split() if len(t) > 2]
        if not tokens:
            return []
        hits = []
        for key in ('USER', 'MEMORY'):
            content = self.read(key)
            for idx, line in enumerate(content.splitlines(), start=1):
                stripped = line.strip()
                if not stripped or stripped.startswith('#'):
                    continue
                low = stripped.lower()
                score = sum(1 for tok in tokens if tok in low)
                if score > 0:
                    hits.append({
                        'source': ALLOWED_DOCS[key],
                        'line': idx,
                        'text': stripped,
                        'score': score,
                    })
        hits.sort(key=lambda item: (-item['score'], item['source'], item['line']))
        return hits[:int(limit)]

    def prompt_block(self, max_chars: int = 2400) -> str:
        user_txt = self.read('USER')
        mem_txt = self.read('MEMORY')
        half = max_chars // 2
        if len(user_txt) > half:
            user_txt = user_txt[:half].rstrip() + '\n...(truncado)'
        if len(mem_txt) > half:
            mem_txt = mem_txt[:half].rstrip() + '\n...(truncado)'
        parts = []
        if user_txt:
            parts.append(f"<USER_MEMORY>\n{user_txt}\n</USER_MEMORY>")
        if mem_txt:
            parts.append(f"<CURATED_MEMORY>\n{mem_txt}\n</CURATED_MEMORY>")
        return '\n\n'.join(parts)
