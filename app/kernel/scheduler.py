"""Durable SQLite scheduler for reminders and scheduled tasks (Zero-Trust, no OS cron)."""
from datetime import datetime, timedelta, timezone
import json
import logging
import re
import time
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.kernel.database import connection, migrate

logger = logging.getLogger(__name__)

DEFAULT_TIMEZONE = 'America/Santiago'


def resolve_tz(tz_name: str | None):
    """Resolve an IANA timezone safely (falls back to local/UTC if tzdata is absent)."""
    name = str(tz_name or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(name), name
    except ZoneInfoNotFoundError:
        if name.upper() == 'UTC':
            return timezone.utc, 'UTC'
        local_tz = datetime.now().astimezone().tzinfo or timezone.utc
        return local_tz, name


def format_delay(seconds: float) -> str:
    total = max(1, int(round(seconds)))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = max(1, rem // 60) if (days == 0 and hours == 0) else (rem // 60)
    parts = []
    if days:
        parts.append(f'{days} d')
    if hours:
        parts.append(f'{hours} h')
    if minutes:
        parts.append(f'{minutes} min')
    return ' '.join(parts) or '1 min'


def format_local_dt(epoch_ts: float, tz_name: str | None = None) -> str:
    tz, label = resolve_tz(tz_name)
    dt = datetime.fromtimestamp(epoch_ts, tz=tz)
    return f"{dt.strftime('%Y-%m-%d %H:%M')} ({label})"


def _parse_cron_field(field: str, min_val: int, max_val: int, *, is_dow: bool = False) -> set[int]:
    field = field.strip()
    if not field:
        raise ValueError('Campo cron vacío')
    values = set()
    for part in field.split(','):
        part = part.strip()
        if not part:
            raise ValueError(f'Expresión cron inválida: {field}')
        step = 1
        if '/' in part:
            base, step_str = part.split('/', 1)
            if not step_str.isdigit() or int(step_str) <= 0:
                raise ValueError(f'Paso cron inválido: {part}')
            step = int(step_str)
        else:
            base = part
        if base == '*':
            start, end = min_val, max_val
        elif '-' in base:
            s_str, e_str = base.split('-', 1)
            if not (s_str.isdigit() and e_str.isdigit()):
                raise ValueError(f'Rango cron inválido: {part}')
            start, end = int(s_str), int(e_str)
        else:
            if not base.isdigit():
                raise ValueError(f'Valor cron inválido: {part}')
            start = end = int(base)
        if is_dow:
            if start == 7:
                start = 0
            if end == 7:
                end = 7
        if start < min_val or end > (7 if is_dow else max_val) or start > end:
            raise ValueError(f'Valor fuera de rango en cron: {part}')
        for v in range(start, end + 1, step):
            values.add(0 if (is_dow and v == 7) else v)
    if not values:
        raise ValueError(f'Campo cron sin valores válidos: {field}')
    return values


def parse_cron(expr: str) -> dict:
    parts = str(expr or '').strip().split()
    if len(parts) != 5:
        raise ValueError('La expresión cron debe tener exactamente 5 campos: min hora dia mes dia_semana')
    return {
        'minute': _parse_cron_field(parts[0], 0, 59),
        'hour': _parse_cron_field(parts[1], 0, 23),
        'dom': _parse_cron_field(parts[2], 1, 31),
        'month': _parse_cron_field(parts[3], 1, 12),
        'dow': _parse_cron_field(parts[4], 0, 6, is_dow=True),
        'dom_wild': parts[2].strip() == '*',
        'dow_wild': parts[4].strip() == '*',
    }


def _cron_day_matches(dt: datetime, parsed: dict) -> bool:
    dom_ok = dt.day in parsed['dom']
    # Python weekday(): Mon=0..Sun=6; cron: Sun=0, Mon=1..Sat=6
    cron_dow = (dt.weekday() + 1) % 7
    dow_ok = cron_dow in parsed['dow']
    if parsed['dom_wild'] and parsed['dow_wild']:
        return True
    if parsed['dom_wild']:
        return dow_ok
    if parsed['dow_wild']:
        return dom_ok
    return dom_ok or dow_ok


def next_cron_run(expr: str, after_ts: float, tz_name: str | None = None) -> float:
    """Compute the next UTC epoch strictly after after_ts matching the 5-field cron expression."""
    parsed = parse_cron(expr)
    tz, _ = resolve_tz(tz_name)
    start = datetime.fromtimestamp(after_ts, tz=tz).replace(second=0, microsecond=0) + timedelta(minutes=1)
    candidate = start
    limit = start + timedelta(days=366 * 4)
    while candidate <= limit:
        if candidate.month not in parsed['month']:
            next_month = candidate.month + 1
            next_year = candidate.year
            if next_month > 12:
                next_month = 1
                next_year += 1
            candidate = candidate.replace(year=next_year, month=next_month, day=1, hour=0, minute=0)
            continue
        if not _cron_day_matches(candidate, parsed):
            candidate = (candidate + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if candidate.hour not in parsed['hour']:
            candidate = (candidate + timedelta(hours=1)).replace(minute=0)
            continue
        if candidate.minute not in parsed['minute']:
            candidate = candidate + timedelta(minutes=1)
            continue
        return candidate.timestamp()
    raise ValueError(f'No se encontró una fecha futura válida para cron: {expr}')


def cron_min_interval_seconds(expr: str, tz_name: str | None = None) -> int:
    """Estimate minimum interval between consecutive firings across several samples."""
    now = time.time()
    t1 = next_cron_run(expr, now, tz_name)
    t2 = next_cron_run(expr, t1, tz_name)
    t3 = next_cron_run(expr, t2, tz_name)
    return int(min(t2 - t1, t3 - t2))


def parse_user_time_expression(text: str, tz_name: str | None = None, now_ts: float | None = None) -> float:
    """Parse free-text snooze/time replies (e.g. '25 min', '2 horas', '14:30', 'mañana a las 10', ISO)."""
    raw = str(text or '').strip()
    if not raw:
        raise ValueError('Indica en cuánto tiempo o a qué hora quieres reprogramarlo.')
    now = now_ts if now_ts is not None else time.time()
    tz, _ = resolve_tz(tz_name)
    now_dt = datetime.fromtimestamp(now, tz=tz)
    low = raw.casefold()

    # 1. ISO 8601 datetime
    try:
        iso_clean = raw.replace('Z', '+00:00')
        if re.match(r'^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}', iso_clean):
            dt = datetime.fromisoformat(iso_clean)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=tz)
            return dt.timestamp()
    except ValueError:
        pass

    # 2. Relative duration (e.g. "1h 30m", "en 45 minutos", "2 horas", "15 min", "3 días")
    total_sec = 0
    for val_str, unit in re.findall(r'(\d+)\s*(d[ií]as?|d|horas?|hrs?|hr|h|minutos?|mins?|min|m)\b', low):
        val = int(val_str)
        if unit.startswith('d'):
            total_sec += val * 86400
        elif unit.startswith('h'):
            total_sec += val * 3600
        else:
            total_sec += val * 60
    if total_sec > 0:
        return now + total_sec

    # 3. Bare integer -> minutes
    if re.fullmatch(r'\d{1,4}', low):
        return now + int(low) * 60

    # 4. Clock time ("mañana a las 10:30", "hoy 18:00", "a las 9")
    m_time = re.search(r'(?:a\s+las\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b', low)
    if m_time:
        hour = int(m_time.group(1))
        minute = int(m_time.group(2) or 0)
        ampm = m_time.group(3)
        if ampm == 'pm' and hour < 12:
            hour += 12
        elif ampm == 'am' and hour == 12:
            hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            target = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if 'mañana' in low or 'manana' in low:
                target = target + timedelta(days=1)
            elif target.timestamp() <= now:
                target = target + timedelta(days=1)
            return target.timestamp()

    raise ValueError(f"No pude interpretar el horario '{raw}'. Usa por ejemplo '25 min', '2 horas' o 'mañana a las 10:00'.")


def reminder_buttons(job_id: str) -> list[list[dict]]:
    return [
        [
            {'label': '10 min', 'value': f'rem_snooze:{job_id}:10'},
            {'label': '30 min', 'value': f'rem_snooze:{job_id}:30'},
            {'label': '1 hr', 'value': f'rem_snooze:{job_id}:60'},
        ],
        [
            {'label': 'Otro', 'value': f'rem_other:{job_id}'},
            {'label': 'Listo', 'value': f'rem_done:{job_id}'},
        ],
    ]


def write_confirmation_buttons(job_id: str, fire_id: str) -> list[list[dict]]:
    return [
        [
            {'label': 'Sí, ejecutar', 'value': f'rem_exec_yes:{fire_id}'},
            {'label': 'No, omitir', 'value': f'rem_exec_no:{fire_id}'},
        ],
        [
            {'label': 'Posponer 30 min', 'value': f'rem_snooze:{job_id}:30'},
        ],
    ]


class Scheduler:
    """Durable SQLite scheduler integrated with Coordinator, VoiceMailbox, and Pixy."""

    def __init__(self, db_path, journal=None, events=None):
        self.db_path = db_path
        self.journal = journal
        self.events = events
        migrate(db_path, [[
            '''CREATE TABLE IF NOT EXISTS scheduled_jobs(
                 job_id TEXT PRIMARY KEY,
                 kind TEXT NOT NULL,
                 effect TEXT NOT NULL DEFAULT 'none',
                 status TEXT NOT NULL,
                 message TEXT NOT NULL,
                 timezone TEXT NOT NULL,
                 schedule_type TEXT NOT NULL,
                 cron_expr TEXT,
                 interval_seconds INTEGER,
                 next_run_at REAL,
                 last_run_at REAL,
                 fire_count INTEGER NOT NULL DEFAULT 0,
                 max_fires INTEGER,
                 conversation_id TEXT,
                 authorized_by TEXT,
                 created_at REAL NOT NULL,
                 updated_at REAL NOT NULL
               )''',
            'CREATE INDEX IF NOT EXISTS idx_scheduled_jobs_due ON scheduled_jobs(status, next_run_at)',
            '''CREATE TABLE IF NOT EXISTS scheduled_fires(
                 fire_id TEXT PRIMARY KEY,
                 fire_key TEXT NOT NULL UNIQUE,
                 job_id TEXT NOT NULL,
                 scheduled_for REAL NOT NULL,
                 fired_at REAL NOT NULL,
                 delivery_id TEXT,
                 status TEXT NOT NULL,
                 decided_at REAL,
                 decided_by TEXT
               )''',
            'CREATE INDEX IF NOT EXISTS idx_scheduled_fires_job ON scheduled_fires(job_id, status)',
        ]], component='scheduler')

    @staticmethod
    def requires_creation_approval(kind: str, effect: str, schedule_type: str,
                                   cron_expr: str | None = None,
                                   interval_seconds: int | None = None,
                                   tz_name: str | None = None) -> tuple[bool, str]:
        """Only high-frequency (< 1h) recurring tasks require Pixy y/n at creation time.
        Write tasks ask explicit confirmation at EVERY fire instead of permanent approval."""
        if kind != 'task':
            return False, ''
        if schedule_type == 'interval' and (interval_seconds or 0) < 3600:
            return True, 'Rutina recurrente de alta frecuencia (intervalo menor a 1 hora).'
        if schedule_type == 'cron' and cron_expr:
            if cron_min_interval_seconds(cron_expr, tz_name) < 3600:
                return True, 'Rutina cron de alta frecuencia (intervalo menor a 1 hora).'
        return False, ''

    def create_job(
        self,
        *,
        message: str,
        kind: str = 'reminder',
        effect: str = 'none',
        run_at: float | None = None,
        run_at_iso: str | None = None,
        delay_minutes: int | float | None = None,
        cron_expr: str | None = None,
        interval_minutes: int | float | None = None,
        timezone_name: str | None = None,
        conversation_id: str | None = None,
        max_fires: int | None = None,
        authorized_by: str | None = None,
        now_ts: float | None = None,
    ) -> dict:
        clean_msg = ' '.join(str(message or '').strip().split())
        if not clean_msg:
            raise ValueError('El mensaje del recordatorio o tarea no puede estar vacío.')
        kind = str(kind or 'reminder').strip().lower()
        if kind not in {'reminder', 'task'}:
            raise ValueError('kind debe ser reminder o task')
        effect = str(effect or ('none' if kind == 'reminder' else 'read')).strip().lower()
        if effect not in {'none', 'read', 'write'}:
            effect = 'none' if kind == 'reminder' else 'read'
        if kind == 'reminder':
            effect = 'none'

        now = now_ts if now_ts is not None else time.time()
        tz, tz_label = resolve_tz(timezone_name)
        interval_seconds = None
        if cron_expr:
            schedule_type = 'cron'
            cron_expr = ' '.join(str(cron_expr).strip().split())
            next_run = next_cron_run(cron_expr, now, tz_label)
        elif interval_minutes is not None:
            schedule_type = 'interval'
            interval_seconds = int(round(float(interval_minutes) * 60))
            if interval_seconds < 60:
                raise ValueError('El intervalo mínimo es de 1 minuto.')
            next_run = now + interval_seconds
        else:
            schedule_type = 'once'
            if run_at is not None:
                next_run = float(run_at)
            elif run_at_iso:
                next_run = parse_user_time_expression(run_at_iso, tz_label, now_ts=now)
            elif delay_minutes is not None:
                mins = float(delay_minutes)
                if mins <= 0:
                    raise ValueError('delay_minutes debe ser mayor a 0.')
                next_run = now + mins * 60.0
            else:
                raise ValueError('Debes indicar delay_minutes, run_at_iso, cron_expr o interval_minutes.')

        needs_approval, approval_reason = self.requires_creation_approval(
            kind, effect, schedule_type, cron_expr, interval_seconds, tz_label
        )
        status = 'pending_approval' if (needs_approval and not (authorized_by and str(authorized_by).startswith('pixy_root:'))) else 'active'

        job_id = 'rem_' + uuid.uuid4().hex[:12]
        with connection(self.db_path) as conn:
            conn.execute(
                '''INSERT INTO scheduled_jobs(
                     job_id, kind, effect, status, message, timezone, schedule_type,
                     cron_expr, interval_seconds, next_run_at, last_run_at, fire_count,
                     max_fires, conversation_id, authorized_by, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (job_id, kind, effect, status, clean_msg[:2000], tz_label, schedule_type,
                 cron_expr, interval_seconds, next_run, None, 0,
                 max_fires, conversation_id, authorized_by, now, now)
            )
        job = self.get_job(job_id)
        job['requires_approval'] = (status == 'pending_approval')
        job['approval_reason'] = approval_reason
        if self.events and hasattr(self.events, 'emit'):
            try:
                self.events.emit('scheduler', 'job_created', metadata={
                    'job_id': job_id, 'kind': kind, 'effect': effect,
                    'schedule_type': schedule_type, 'status': status,
                })
            except Exception:
                pass
        return job

    def get_job(self, job_id: str) -> dict | None:
        if not job_id:
            return None
        needle = str(job_id).strip().lower()
        with connection(self.db_path) as conn:
            row = conn.execute('SELECT * FROM scheduled_jobs WHERE lower(job_id)=?', (needle,)).fetchone()
            if not row:
                row = conn.execute(
                    'SELECT * FROM scheduled_jobs WHERE lower(job_id) LIKE ? ORDER BY created_at DESC LIMIT 1',
                    (f'%{needle}%',)
                ).fetchone()
        return dict(row) if row else None

    def get_fire(self, fire_id: str) -> dict | None:
        if not fire_id:
            return None
        with connection(self.db_path) as conn:
            row = conn.execute('SELECT * FROM scheduled_fires WHERE fire_id=?', (str(fire_id).strip(),)).fetchone()
        return dict(row) if row else None

    def list_jobs(self, statuses=None, limit: int = 30) -> list[dict]:
        clauses, params = [], []
        if statuses:
            st = list(statuses)
            clauses.append('status IN (' + ','.join('?' * len(st)) + ')')
            params.extend(st)
        where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
        params.append(int(limit))
        with connection(self.db_path) as conn:
            rows = conn.execute(
                f'SELECT * FROM scheduled_jobs {where} ORDER BY COALESCE(next_run_at, 9e18) ASC, created_at DESC LIMIT ?',
                params
            ).fetchall()
        return [dict(r) for r in rows]

    def approve_job(self, job_id: str, authorized_by: str) -> dict:
        if not authorized_by or not str(authorized_by).startswith('pixy_root:'):
            raise PermissionError('Aprobar una rutina de alta frecuencia requiere autoridad Pixy Root.')
        job = self.get_job(job_id)
        if not job:
            raise KeyError(f'Programación no encontrada: {job_id}')
        now = time.time()
        next_run = job['next_run_at']
        if next_run is None or next_run < now:
            if job['schedule_type'] == 'cron' and job['cron_expr']:
                next_run = next_cron_run(job['cron_expr'], now, job['timezone'])
            elif job['schedule_type'] == 'interval' and job['interval_seconds']:
                next_run = now + int(job['interval_seconds'])
            else:
                next_run = now + 60
        with connection(self.db_path) as conn:
            conn.execute(
                "UPDATE scheduled_jobs SET status='active', authorized_by=?, next_run_at=?, updated_at=? WHERE job_id=?",
                (authorized_by, next_run, now, job['job_id'])
            )
        return self.get_job(job['job_id'])

    def cancel_job(self, job_id: str) -> dict:
        job = self.get_job(job_id)
        if not job:
            raise KeyError(f'Recordatorio o tarea no encontrado: {job_id}')
        with connection(self.db_path) as conn:
            conn.execute(
                "UPDATE scheduled_jobs SET status='cancelled', updated_at=? WHERE job_id=?",
                (time.time(), job['job_id'])
            )
        return self.get_job(job['job_id'])

    def mark_done(self, job_id: str) -> dict:
        job = self.get_job(job_id)
        if not job:
            raise KeyError(f'Recordatorio no encontrado: {job_id}')
        if job['schedule_type'] == 'once':
            with connection(self.db_path) as conn:
                conn.execute(
                    "UPDATE scheduled_jobs SET status='completed', updated_at=? WHERE job_id=?",
                    (time.time(), job['job_id'])
                )
        return self.get_job(job['job_id'])

    def snooze_job(self, job_id: str, *, minutes: int | float | None = None,
                   run_at: float | None = None, time_text: str | None = None,
                   now_ts: float | None = None) -> dict:
        job = self.get_job(job_id)
        if not job:
            raise KeyError(f'Recordatorio no encontrado: {job_id}')
        now = now_ts if now_ts is not None else time.time()
        if run_at is not None:
            target = float(run_at)
        elif time_text:
            target = parse_user_time_expression(time_text, job['timezone'], now_ts=now)
        elif minutes is not None:
            target = now + float(minutes) * 60.0
        else:
            raise ValueError('Indica minutos o un horario para posponer.')
        if job['schedule_type'] == 'once':
            with connection(self.db_path) as conn:
                conn.execute(
                    "UPDATE scheduled_jobs SET status='active', next_run_at=?, updated_at=? WHERE job_id=?",
                    (target, now, job['job_id'])
                )
            return self.get_job(job['job_id'])
        # For recurring jobs, create a one-shot snooze copy so the recurring series stays untouched!
        return self.create_job(
            message=job['message'],
            kind=job['kind'],
            effect=job['effect'],
            run_at=target,
            timezone_name=job['timezone'],
            conversation_id=job.get('conversation_id'),
            now_ts=now,
        )

    def confirm_fire(self, fire_id: str, approve: bool, *, decided_by: str = 'owner',
                     mailbox=None, now_ts: float | None = None) -> dict:
        """Confirm or skip a single pending write-task fire (never grants permanent write authority)."""
        now = now_ts if now_ts is not None else time.time()
        with connection(self.db_path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM scheduled_fires WHERE fire_id=?', (str(fire_id).strip(),)).fetchone()
            if not row:
                raise KeyError(f'Disparo programado no encontrado: {fire_id}')
            fire = dict(row)
            if fire['status'] != 'pending_confirmation':
                return {'already_decided': True, 'status': fire['status'], 'fire_id': fire['fire_id']}
            new_status = 'confirmed' if approve else 'skipped'
            conn.execute(
                'UPDATE scheduled_fires SET status=?, decided_at=?, decided_by=? WHERE fire_id=?',
                (new_status, now, str(decided_by), fire['fire_id'])
            )
            job_row = conn.execute('SELECT * FROM scheduled_jobs WHERE job_id=?', (fire['job_id'],)).fetchone()
            job = dict(job_row) if job_row else None

        if approve and job and mailbox is not None and hasattr(mailbox, 'accept'):
            source = f"sched_exec:{fire['fire_id']}"
            trace_id = 'tr-' + uuid.uuid4().hex[:12]
            mailbox.accept(source, trace_id, job['message'], urgent=False)

        return {
            'already_decided': False,
            'status': new_status,
            'fire_id': fire['fire_id'],
            'job_id': fire['job_id'],
            'message': job['message'] if job else '',
        }

    def tick(self, *, now_ts: float | None = None, mailbox=None) -> list[dict]:
        """Evaluate due jobs atomically, guaranteeing misfire delivery with delay notice and idempotency."""
        now = now_ts if now_ts is not None else time.time()
        dispatched = []

        with connection(self.db_path) as conn:
            due_rows = conn.execute(
                "SELECT job_id FROM scheduled_jobs WHERE status='active' AND next_run_at IS NOT NULL AND next_run_at <= ? "
                "ORDER BY next_run_at ASC LIMIT 25",
                (now,)
            ).fetchall()

        for r in due_rows:
            job_id = r['job_id']
            action = None
            with connection(self.db_path) as conn:
                conn.execute('BEGIN IMMEDIATE')
                row = conn.execute('SELECT * FROM scheduled_jobs WHERE job_id=?', (job_id,)).fetchone()
                if not row:
                    continue
                job = dict(row)
                if job['status'] != 'active' or job['next_run_at'] is None or job['next_run_at'] > now:
                    continue
                scheduled_for = float(job['next_run_at'])
                fire_key = f"sched:{job_id}:{int(scheduled_for)}"
                if conn.execute('SELECT 1 FROM scheduled_fires WHERE fire_key=?', (fire_key,)).fetchone():
                    continue
                fire_id = 'fire_' + uuid.uuid4().hex[:12]
                delivery_id = fire_key
                fire_status = 'pending_confirmation' if (job['kind'] == 'task' and job['effect'] == 'write') else 'fired'
                conn.execute(
                    '''INSERT INTO scheduled_fires(fire_id, fire_key, job_id, scheduled_for, fired_at, delivery_id, status)
                       VALUES (?,?,?,?,?,?,?)''',
                    (fire_id, fire_key, job_id, scheduled_for, now, delivery_id, fire_status)
                )
                new_count = int(job['fire_count']) + 1
                next_run = None
                new_status = job['status']
                if job['schedule_type'] == 'once':
                    new_status = 'completed'
                elif job['max_fires'] and new_count >= int(job['max_fires']):
                    new_status = 'completed'
                elif job['schedule_type'] == 'cron' and job['cron_expr']:
                    next_run = next_cron_run(job['cron_expr'], now, job['timezone'])
                elif job['schedule_type'] == 'interval' and job['interval_seconds']:
                    next_run = now + int(job['interval_seconds'])
                else:
                    new_status = 'completed'

                conn.execute(
                    '''UPDATE scheduled_jobs
                       SET status=?, next_run_at=?, last_run_at=?, fire_count=?, updated_at=?
                       WHERE job_id=?''',
                    (new_status, next_run, now, new_count, now, job_id)
                )
                action = {
                    'fire_id': fire_id,
                    'fire_key': fire_key,
                    'delivery_id': delivery_id,
                    'job': job,
                    'scheduled_for': scheduled_for,
                    'delay_seconds': max(0.0, now - scheduled_for),
                    'fire_status': fire_status,
                }

            if not action:
                continue
            job = action['job']
            delay = action['delay_seconds']
            delay_note = f" (atrasado {format_delay(delay)})" if delay >= 60 else ''

            if mailbox is not None:
                try:
                    if job['kind'] == 'reminder':
                        text = f"Recordatorio{delay_note}: {job['message']}"
                        mailbox.enqueue(
                            text,
                            metadata={
                                'kind': 'reminder',
                                'job_id': job['job_id'],
                                'fire_id': action['fire_id'],
                                'conversation_id': job.get('conversation_id'),
                                'buttons': reminder_buttons(job['job_id']),
                            },
                            delivery_id=action['delivery_id'],
                        )
                    elif job['kind'] == 'task' and job['effect'] == 'write':
                        text = (
                            f"Tienes programado{delay_note}: «{job['message']}».\n"
                            "¿Quieres que lo ejecute ahora?"
                        )
                        mailbox.enqueue(
                            text,
                            metadata={
                                'kind': 'scheduled_write_confirm',
                                'job_id': job['job_id'],
                                'fire_id': action['fire_id'],
                                'conversation_id': job.get('conversation_id'),
                                'buttons': write_confirmation_buttons(job['job_id'], action['fire_id']),
                            },
                            delivery_id=action['delivery_id'],
                        )
                    else:
                        # Scheduled read-only task: inject into VoiceMailbox inbox for standard Mind/Coordinator flow
                        prompt_text = job['message']
                        if delay_note:
                            prompt_text = f"[Tarea programada{delay_note}] {job['message']}"
                        mailbox.accept(
                            action['fire_key'],
                            'tr-' + uuid.uuid4().hex[:12],
                            prompt_text,
                            urgent=False,
                        )
                except Exception as exc:
                    logger.exception('Scheduler no pudo despachar %s: %s', action['fire_key'], exc)

            dispatched.append(action)

        return dispatched

    def snapshot(self) -> dict:
        active = self.list_jobs(statuses=['active'], limit=20)
        pending = self.list_jobs(statuses=['pending_approval'], limit=10)
        return {
            'active_count': len(active),
            'pending_approval_count': len(pending),
            'active_jobs': [
                {
                    'job_id': j['job_id'],
                    'kind': j['kind'],
                    'effect': j['effect'],
                    'schedule_type': j['schedule_type'],
                    'cron_expr': j['cron_expr'],
                    'message': j['message'],
                    'next_run_local': format_local_dt(j['next_run_at'], j['timezone']) if j['next_run_at'] else None,
                    'timezone': j['timezone'],
                }
                for j in active
            ],
            'pending_approval_jobs': [
                {
                    'job_id': j['job_id'],
                    'kind': j['kind'],
                    'effect': j['effect'],
                    'schedule_type': j['schedule_type'],
                    'cron_expr': j['cron_expr'],
                    'interval_seconds': j['interval_seconds'],
                    'message': j['message'],
                }
                for j in pending
            ],
        }
