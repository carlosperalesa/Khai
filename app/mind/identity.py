import os
import re
import tempfile
import time
import uuid
from pathlib import Path
import yaml
from app.kernel.database import connect


EDITABLE_SECTIONS = {
    'PERSONALITY': 'PERSONALITY',
    'PIXY': 'pixy',
    'LEARNING': 'LEARNING',
}
LOCKED_SECTIONS = {'CORE_RULES'}


def _canonical_tag(section: str) -> str:
    key = (section or '').strip().upper()
    if key in LOCKED_SECTIONS:
        raise PermissionError(f"La sección <{key}> está bloqueada y no puede editarse vía Pixy.")
    if key not in EDITABLE_SECTIONS:
        raise ValueError(f"Sección de identidad no editable o desconocida: {section}")
    return EDITABLE_SECTIONS[key]


def _extract_section(content: str, tag: str) -> str:
    pattern = re.compile(rf'<{re.escape(tag)}>\s*(.*?)\s*</{re.escape(tag)}>', re.DOTALL | re.IGNORECASE)
    match = pattern.search(content or '')
    return match.group(1).strip() if match else ''


def _replace_section(full_text: str, tag: str, new_body: str) -> str:
    cleaned_body = (new_body or '').strip()
    block = f"<{tag}>\n{cleaned_body}\n</{tag}>"
    pattern = re.compile(rf'<{re.escape(tag)}>.*?</{re.escape(tag)}>', re.DOTALL | re.IGNORECASE)
    if pattern.search(full_text or ''):
        return pattern.sub(lambda _m: block, full_text, count=1)
    base = (full_text or '').rstrip()
    return f"{base}\n\n{block}\n"


def _atomic_write_text(path: Path, text: str) -> None:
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


class Identity:
    def __init__(self, path, legacy=None, db_path=None):
        self.path = Path(path)
        self.legacy = Path(legacy) if legacy else None
        self.db_path = str(db_path) if db_path else None
        if not self.path.exists():
            if not self.legacy or not self.legacy.is_file():
                raise RuntimeError('Identity is missing; supply identity.yaml or the existing agent.md')
            self.path.parent.mkdir(parents=True, exist_ok=True)
            content = self.legacy.read_text(encoding='utf-8')
            self._write_yaml('Khai', content)
        if self.db_path:
            self._init_revisions_table()

    def _init_revisions_table(self):
        conn = connect(self.db_path)
        try:
            with conn:
                conn.execute('''
                    CREATE TABLE IF NOT EXISTS identity_revisions (
                        revision_id TEXT PRIMARY KEY,
                        section TEXT NOT NULL,
                        old_content TEXT NOT NULL,
                        new_content TEXT NOT NULL,
                        authorized_by TEXT NOT NULL,
                        reason TEXT,
                        created_at REAL NOT NULL
                    )
                ''')
        finally:
            conn.close()

    def _load_data(self) -> dict:
        value = yaml.safe_load(self.path.read_text(encoding='utf-8'))
        if not isinstance(value, dict) or not isinstance(value.get('content'), str):
            raise ValueError('Invalid identity.yaml')
        return value

    def _write_yaml(self, name: str, content: str) -> None:
        dumped = yaml.safe_dump({'name': name or 'Khai', 'content': content},
                                allow_unicode=True, sort_keys=False)
        _atomic_write_text(self.path, dumped)

    def read(self) -> str:
        return self._load_data()['content']

    def get_section(self, section: str) -> str:
        key = (section or '').strip().upper()
        tag = EDITABLE_SECTIONS.get(key, section.strip())
        return _extract_section(self.read(), tag)

    def update_section(self, section: str, new_content: str, *, authorized_by: str, reason: str = '') -> dict:
        if not authorized_by or not str(authorized_by).startswith('pixy_root:'):
            raise PermissionError('Identity changes require explicit Pixy Root authorization')
        tag = _canonical_tag(section)
        data = self._load_data()
        full_text = data['content']
        old_body = _extract_section(full_text, tag)
        cleaned_new = (new_content or '').strip()
        if not cleaned_new:
            raise ValueError('El contenido de la sección no puede estar vacío.')

        updated_text = _replace_section(full_text, tag, cleaned_new)
        revision_id = 'idrev_' + uuid.uuid4().hex[:12]
        if self.db_path:
            self._init_revisions_table()
            conn = connect(self.db_path)
            try:
                with conn:
                    conn.execute(
                        'INSERT INTO identity_revisions(revision_id,section,old_content,new_content,authorized_by,reason,created_at) '
                        'VALUES (?,?,?,?,?,?,?)',
                        (revision_id, tag, old_body, cleaned_new, str(authorized_by), str(reason or '')[:500], time.time())
                    )
            finally:
                conn.close()

        self._write_yaml(data.get('name', 'Khai'), updated_text)
        if self.legacy and self.legacy.parent.exists():
            try:
                _atomic_write_text(self.legacy, updated_text)
            except OSError:
                pass
        return {
            'revision_id': revision_id,
            'section': tag,
            'old_content': old_body,
            'new_content': cleaned_new,
        }

    def list_revisions(self, section: str = None, limit: int = 10) -> list[dict]:
        if not self.db_path:
            return []
        self._init_revisions_table()
        conn = connect(self.db_path)
        try:
            if section:
                tag = _canonical_tag(section)
                rows = conn.execute(
                    'SELECT revision_id,section,old_content,new_content,authorized_by,reason,created_at '
                    'FROM identity_revisions WHERE section=? ORDER BY created_at DESC LIMIT ?',
                    (tag, int(limit))
                ).fetchall()
            else:
                rows = conn.execute(
                    'SELECT revision_id,section,old_content,new_content,authorized_by,reason,created_at '
                    'FROM identity_revisions ORDER BY created_at DESC LIMIT ?',
                    (int(limit),)
                ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def rollback_section(self, section: str = None, revision_id: str = None, *, authorized_by: str) -> dict:
        if not authorized_by or not str(authorized_by).startswith('pixy_root:'):
            raise PermissionError('Identity rollback requires explicit Pixy Root authorization')
        if not self.db_path:
            raise RuntimeError('No revision store configured for Identity rollback')
        self._init_revisions_table()
        conn = connect(self.db_path)
        try:
            if revision_id:
                row = conn.execute(
                    'SELECT revision_id,section,old_content,new_content FROM identity_revisions WHERE revision_id=?',
                    (revision_id,)
                ).fetchone()
            elif section:
                tag = _canonical_tag(section)
                row = conn.execute(
                    'SELECT revision_id,section,old_content,new_content FROM identity_revisions '
                    'WHERE section=? ORDER BY created_at DESC LIMIT 1',
                    (tag,)
                ).fetchone()
            else:
                row = conn.execute(
                    'SELECT revision_id,section,old_content,new_content FROM identity_revisions '
                    'ORDER BY created_at DESC LIMIT 1'
                ).fetchone()
        finally:
            conn.close()
        if not row:
            raise KeyError('No hay revisiones de identidad disponibles para revertir.')
        rev = dict(row)
        restored = self.update_section(
            rev['section'],
            rev['old_content'],
            authorized_by=authorized_by,
            reason=f"rollback:{rev['revision_id']}",
        )
        restored['reverted_revision_id'] = rev['revision_id']
        return restored
