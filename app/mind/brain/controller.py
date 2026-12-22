"""Controlador HTTPS de Google Compute Engine para modos de Khai (/mode low, mid, high, ?)."""
import base64
import json
import logging
import os
import subprocess
import tempfile
import time
import uuid
from contextvars import ContextVar
from functools import wraps
from app.kernel.journal import Journal
from app.kernel.tracing import get_trace_id
from urllib.parse import quote

import requests

from app.kernel.database import adopt_schema, connection

logger = logging.getLogger(__name__)
_attempt = ContextVar('model_activation_attempt', default='')
transition_token = ContextVar('model_transition_token', default=None)


def _check_transition():
    token = transition_token.get()
    if token is not None:
        token.check()

PROFILES = {
    'low': {
        'machine_type': 'e2-standard-8',
        'fallback_machine_types': ['e2-standard-4', 'n2-standard-8'],
        'label': 'low (Dolphin CPU Spot e2-standard-8, 8 vCPU / 32 GB RAM)',
        'rate_clp_per_hour': 152.0,
        'model': 'dolphin3:8b',
    },
    'mid': {
        'machine_type': 'g2-standard-4',
        'fallback_machine_types': ['g2-standard-8'],
        'label': 'mid (Dolphin 8B GPU Spot g2-standard-4, NVIDIA L4 24 GB VRAM)',
        'rate_clp_per_hour': 418.0,
        'model': 'dolphin3:8b',
    },
    'high': {
        'machine_type': 'g2-standard-8',
        'fallback_machine_types': ['g2-standard-4', 'g2-standard-12'],
        'label': 'high (Qwen 32B Abliterated GPU Spot g2-standard-8, NVIDIA L4 24 GB VRAM)',
        'rate_clp_per_hour': 550.0,
        'model': 'qwen2.5-32b-abliterated',
    },
}

MACHINE_TO_MODE = {
    'e2-standard-8': 'low',
    'g2-standard-4': 'mid',
    'g2-standard-8': 'high',
}

INACTIVITY_TIMEOUT_SEC = 600
PROFILE_LABELS = {'nano': 'nano', 'low': 'low', 'mid': 'mid', 'high': 'high'}


def _format_error_reason(exc: Exception | None) -> str:
    if exc is None:
        return 'no disponible'
    text = str(exc).lower()
    if 'resource' in text or 'stockout' in text or 'exhausted' in text or 'not enough' in text:
        return 'spot no disponible'
    if 'timeout' in text or 'timed out' in text or 'excedió' in text or 'readtimeout' in text:
        return 'tiempo de espera agotado'
    if 'quota' in text or 'cuota' in text:
        return 'cuota agotada'
    return 'error interno de activación'


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _sign_rs256(private_key_pem: str, signing_input: bytes) -> bytes:
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
        key = serialization.load_pem_private_key(private_key_pem.encode('utf-8'), password=None)
        return key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    except ImportError:
        with tempfile.NamedTemporaryFile('w', suffix='.pem', delete=False, encoding='utf-8') as f:
            f.write(private_key_pem)
            key_path = f.name
        try:
            os.chmod(key_path, 0o600)
        except OSError:
            pass
        try:
            proc = subprocess.run(
                ['openssl', 'dgst', '-sha256', '-sign', key_path],
                input=signing_input,
                capture_output=True,
                check=True,
                timeout=10,
            )
            return proc.stdout
        finally:
            try:
                os.remove(key_path)
            except OSError:
                pass


def _model_audit(kind):
    """Give every command, fallback and remote wait its own durable branch."""
    def decorate(fn):
        @wraps(fn)
        def wrapped(self, *args, **kwargs):
            refs = {'operation': fn.__name__}
            if fn.__name__ in {'set_mode', 'start'}:
                value = str(args[0] if args else kwargs.get('mode', kwargs.get('profile', 'mid'))).lower()
                if value in PROFILES or value == 'nano':
                    refs['profile'] = value
            object_id = str(args[0]) if fn.__name__ == '_wait_operation' else uuid.uuid4().hex
            with self.journal.scope(kind, object_id, refs=refs) as cycle:
                try:
                    result = fn(self, *args, **kwargs)
                except Exception as exc:
                    if type(exc).__name__ == 'TransitionCancelled':
                        self.journal.finish(cycle, 'cancelled', data={'error_type': type(exc).__name__})
                    raise
                if kind in {'model_change', 'model_stop', 'model_fallback', 'model_rollback'}:
                    self.journal.event(cycle, 'effective_mode_observed',
                                       data={'effective_mode': self.get_active_mode()})
                return result
        return wrapped
    return decorate


class ModelController:
    """Administra el modo conversacional (low=Gemini, mid=Dolphin CPU Spot, high=Dolphin GPU Spot)."""

    def __init__(self, data_dir: str, secrets=None, journal=None):
        self.data_dir = str(data_dir)
        self.secrets = secrets
        self.journal = journal or Journal(os.path.join(self.data_dir, 'control.sqlite3'))
        self.project = self._cfg('KHAI_DOLPHIN_GCP_PROJECT', 'gen-lang-client-0149640270')
        self.zone = self._cfg('KHAI_DOLPHIN_GCP_ZONE', 'us-west1-a')
        self.instance = self._cfg('KHAI_DOLPHIN_GCP_INSTANCE', 'dolphin-node')
        self.disk = self._cfg('KHAI_DOLPHIN_GCP_DISK', 'dolphin-boot-disk')
        self.endpoint = self._cfg('KHAI_DOLPHIN_URL', 'http://10.200.0.2:11434').rstrip('/')
        self.credit_pool_clp = float(self._cfg('KHAI_DOLPHIN_CREDIT_CLP', '285000'))
        self.gcp_profiles_enabled = self._cfg('KHAI_GCP_PROFILES_ENABLED', 'true').lower() not in {'0', 'false', 'no', 'off'}
        self.db_path = os.path.join(self.data_dir, 'voice', 'dolphin_usage.sqlite3')
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        with connection(self.db_path) as conn:
            conn.execute(
                'CREATE TABLE IF NOT EXISTS dolphin_sessions('
                'id INTEGER PRIMARY KEY AUTOINCREMENT,'
                'profile TEXT NOT NULL,'
                'machine_type TEXT NOT NULL,'
                'started_at REAL NOT NULL,'
                'ended_at REAL,'
                'rate_clp_per_hour REAL NOT NULL)'
            )
            conn.execute(
                'CREATE TABLE IF NOT EXISTS dolphin_mode_state('
                'id INTEGER PRIMARY KEY CHECK (id = 1),'
                'active_mode TEXT NOT NULL,'
                'notified_mode TEXT NOT NULL)'
            )
            conn.execute(
                "INSERT OR IGNORE INTO dolphin_mode_state(id, active_mode, notified_mode) "
                "VALUES (1, 'nano', 'nano')"
            )
        adopt_schema(self.db_path, 'dolphin-sessions', ['dolphin_sessions', 'dolphin_mode_state'])
        with connection(self.db_path) as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS model_transition_events('
                         'id INTEGER PRIMARY KEY, created_at REAL NOT NULL, document TEXT NOT NULL)')
        adopt_schema(self.db_path, 'model-transition-events', ['model_transition_events'])
        self._token = None
        self._token_exp = 0.0

    def _cfg(self, key: str, default: str = '') -> str:
        if self.secrets is not None and hasattr(self.secrets, 'get'):
            val = self.secrets.get(key)
            if val is not None and str(val).strip():
                return str(val).strip()
        return os.getenv(key, default).strip()

    def _require_transition_owner(self):
        if getattr(self, '_transition_manager', None) is not None and transition_token.get() is None:
            raise RuntimeError('Model mutations require the transition manager')
        _check_transition()

    def _transition_event(self, profile, phase, **detail):
        event = dict(attempt_id=_attempt.get(), trace_id=get_trace_id(), profile=profile,
                     phase=phase, created_at=time.time(), disk=self.disk,
                     model=self.get_model_for_mode(profile), **detail)
        with connection(self.db_path) as conn:
            conn.execute('INSERT INTO model_transition_events(created_at,document) VALUES (?,?)',
                         (event['created_at'], json.dumps(event)))
        if _attempt.get():
            self.journal.event(Journal.cycle_id('model_attempt', _attempt.get()), phase,
                               data={'profile': profile, 'model': event['model'],
                                     **{key: detail[key] for key in ('error_type', 'elapsed_seconds') if key in detail}})

    def transition_snapshot(self):
        with connection(self.db_path) as conn:
            rows = conn.execute('SELECT document FROM model_transition_events ORDER BY id DESC LIMIT 40').fetchall()
        return {'active_mode': self.get_active_mode(), 'configured_disk': self.disk,
                'recent_transitions': [json.loads(r['document']) for r in rows]}

    def get_active_mode(self) -> str:
        if not getattr(self, 'gcp_profiles_enabled', True):
            return 'nano'
        manager = getattr(self, '_transition_manager', None)
        if manager is not None:
            return manager.effective_mode()
        with connection(self.db_path) as conn:
            row = conn.execute('SELECT active_mode FROM dolphin_mode_state WHERE id = 1').fetchone()
            return row['active_mode'] if row else 'nano'

    def _set_mode_state(self, active_mode: str, *, mark_notified: bool = False) -> None:
        _check_transition()
        token = transition_token.get()
        if token is not None:
            token.publish(active_mode)
        elif getattr(self, '_transition_manager', None) is not None:
            raise RuntimeError('Effective mode requires the current transition owner')
        self._mirror_mode_state(active_mode, mark_notified=mark_notified)

    def _mirror_mode_state(self, active_mode: str, *, mark_notified=False):
        """Compatibility mirror; the transition database is authoritative when attached."""
        with connection(self.db_path) as conn:
            if mark_notified:
                conn.execute(
                    'UPDATE dolphin_mode_state SET active_mode = ?, notified_mode = ? WHERE id = 1',
                    (active_mode, active_mode),
                )
            else:
                conn.execute(
                    'UPDATE dolphin_mode_state SET active_mode = ? WHERE id = 1',
                    (active_mode,),
                )

    @_model_audit('model_fallback')
    def mark_fallback_to_nano(self) -> None:
        """Registra que Dolphin se apagó/no está disponible y vuelve a modo nano (Gemini)."""
        self._require_transition_owner()
        self._record_stop()
        self._set_mode_state('nano', mark_notified=False)
        if self.gcp_profiles_enabled:
            try:
                self._delete_instance(wait=False)
            except Exception as exc:
                logger.warning('No se pudo apagar Dolphin tras el fallback (%s)', type(exc).__name__)

    def consume_transition_banner(self, effective_mode: str) -> str:
        """Devuelve '[Modo X]\\n' solo cuando el modo efectivo cambió respecto al último notificado."""
        with connection(self.db_path) as conn:
            row = conn.execute(
                'SELECT active_mode, notified_mode FROM dolphin_mode_state WHERE id = 1'
            ).fetchone()
            last_notified = row['notified_mode'] if row else 'nano'
            if last_notified != effective_mode:
                conn.execute(
                    'UPDATE dolphin_mode_state SET notified_mode = ? WHERE id = 1',
                    (effective_mode,),
                )
                label = PROFILE_LABELS.get(effective_mode, effective_mode.lower())
                return f'[Modo {label} conectado]\n'
        return ''

    def _load_service_account(self) -> dict:
        raw_json = self._cfg('KHAI_DOLPHIN_GCP_SA_JSON', '')
        if raw_json:
            if raw_json.startswith('{'):
                return json.loads(raw_json)
            return json.loads(base64.b64decode(raw_json).decode('utf-8'))
        sa_path = self._cfg('KHAI_DOLPHIN_GCP_SA_PATH', 'data/certs/khai-dolphin-sa.json')
        if os.path.isfile(sa_path):
            with open(sa_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        raise RuntimeError('Credencial de Service Account GCP para Dolphin no configurada')

    def _access_token(self) -> str:
        now = time.time()
        if self._token and now < self._token_exp - 60:
            return self._token
        sa = self._load_service_account()
        iat = int(now)
        exp = iat + 3600
        header = _b64url(json.dumps({'alg': 'RS256', 'typ': 'JWT'}).encode('utf-8'))
        payload = _b64url(json.dumps({
            'iss': sa['client_email'],
            'scope': 'https://www.googleapis.com/auth/compute',
            'aud': sa.get('token_uri', 'https://oauth2.googleapis.com/token'),
            'iat': iat,
            'exp': exp,
        }).encode('utf-8'))
        signing_input = f'{header}.{payload}'.encode('ascii')
        signature = _b64url(_sign_rs256(sa['private_key'], signing_input))
        assertion = f'{header}.{payload}.{signature}'
        resp = requests.post(
            sa.get('token_uri', 'https://oauth2.googleapis.com/token'),
            data={
                'grant_type': 'urn:ietf:params:oauth:grant-type:jwt-bearer',
                'assertion': assertion,
            },
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        self._token = data['access_token']
        self._token_exp = now + int(data.get('expires_in', 3600))
        return self._token

    def _gce_url(self, suffix: str = '') -> str:
        base = (
            f'https://compute.googleapis.com/compute/v1/projects/'
            f'{quote(self.project)}/zones/{quote(self.zone)}'
        )
        return f'{base}/{suffix.lstrip("/")}' if suffix else base

    def _headers(self) -> dict:
        return {
            'Authorization': f'Bearer {self._access_token()}',
            'Content-Type': 'application/json',
        }

    def get_instance(self) -> dict | None:
        resp = requests.get(
            self._gce_url(f'instances/{quote(self.instance)}'),
            headers=self._headers(),
            timeout=15,
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()

    @_model_audit('model_remote_operation')
    def _wait_operation(self, op_name: str, timeout_sec: int = 90) -> None:
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            _check_transition()
            resp = requests.get(
                self._gce_url(f'operations/{quote(op_name)}'),
                headers=self._headers(),
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get('status') == 'DONE':
                token = transition_token.get()
                if token is not None:
                    token.operation_done(op_name, bool(data.get('error')))
                _check_transition()
                if 'error' in data:
                    errors = data['error'].get('errors', [])
                    msg = '; '.join(e.get('message', e.get('code', 'GCE error')) for e in errors)
                    raise RuntimeError(msg or 'Operación GCE falló')
                return
            time.sleep(2)
        raise TimeoutError(f'Operación GCE {op_name} excedió {timeout_sec}s')

    def _record_start(self, profile: str, machine_type: str, rate: float) -> None:
        now = time.time()
        with connection(self.db_path) as conn:
            conn.execute(
                f'UPDATE dolphin_sessions SET ended_at = MIN(?, started_at + {INACTIVITY_TIMEOUT_SEC}) '
                'WHERE ended_at IS NULL',
                (now,),
            )
            conn.execute(
                'INSERT INTO dolphin_sessions(profile, machine_type, started_at, ended_at, rate_clp_per_hour) '
                'VALUES (?, ?, ?, NULL, ?)',
                (profile, machine_type, now, rate),
            )

    def _record_stop(self) -> None:
        now = time.time()
        with connection(self.db_path) as conn:
            conn.execute(
                f'UPDATE dolphin_sessions SET ended_at = MIN(?, started_at + {INACTIVITY_TIMEOUT_SEC}) '
                f'WHERE ended_at IS NULL AND ? - started_at > {INACTIVITY_TIMEOUT_SEC + 120}',
                (now, now),
            )
            conn.execute(
                'UPDATE dolphin_sessions SET ended_at = ? WHERE ended_at IS NULL',
                (now,),
            )

    def billing_summary(self) -> str:
        now = time.time()
        total_clp = 0.0
        with connection(self.db_path) as conn:
            rows = conn.execute(
                'SELECT started_at, ended_at, rate_clp_per_hour FROM dolphin_sessions'
            ).fetchall()
        for row in rows:
            end = row['ended_at'] if row['ended_at'] is not None else min(now, row['started_at'] + INACTIVITY_TIMEOUT_SEC)
            dur_sec = max(60.0, end - row['started_at'])
            total_clp += (dur_sec / 3600.0) * float(row['rate_clp_per_hour'])
        remaining_clp = max(0.0, self.credit_pool_clp - total_clp)
        next_step_clp = (int(total_clp // 1000) + 1) * 1000
        mode = 'CUBIERTO POR CREDITOS' if remaining_clp > 0 else 'COBRO REAL EN TARJETA'
        return (
            f'Modalidad de cobro: {mode}. '
            f'Consumo acumulado Dolphin: ${total_clp:,.0f} CLP '
            f'(próxima alarma de presupuesto en ${next_step_clp:,.0f} CLP). '
            f'Crédito estimado disponible: ${remaining_clp:,.0f} CLP.'
        )

    def _wait_ollama_ready(self, timeout_sec: int = 45) -> bool:
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            _check_transition()
            try:
                r = requests.get(f'{self.endpoint}/api/tags', timeout=3, allow_redirects=False)
                if r.status_code == 200:
                    return True
            except requests.RequestException:
                pass
            time.sleep(2)
        return False

    def get_model_for_mode(self, mode: str | None = None) -> str:
        override = self._cfg('KHAI_DOLPHIN_MODEL', '')
        if override:
            return override
        target_mode = (mode or self.get_active_mode() or 'mid').lower()
        aliases = {'h': 'high', 'm': 'mid', 'l': 'low', 'medium': 'mid'}
        target_mode = aliases.get(target_mode, target_mode)
        spec = PROFILES.get(target_mode, PROFILES.get('mid', {}))
        return spec.get('model', 'dolphin3:8b')

    def _warmup_model(self, profile: str = 'mid') -> dict:
        """Carga el modelo y exige una inferencia mínima antes de declarar el modo activo."""
        timeout = max(30, min(240, int(self._cfg('KHAI_DOLPHIN_WARMUP_TIMEOUT', '180'))))
        model = self.get_model_for_mode(profile)
        response = requests.post(
            f'{self.endpoint}/api/generate',
            json={
                'model': model,
                'prompt': 'Devuelve exactamente {"reply":"","tool_calls":[{"name":"get_system_status","arguments":{}}]}. No ejecutes nada.',
                'format': {'type': 'object', 'properties': {
                    'reply': {'type': 'string'}, 'tool_calls': {'type': 'array', 'items': {
                        'type': 'object', 'properties': {'name': {'type': 'string', 'enum': ['get_system_status']},
                        'arguments': {'type': 'object', 'properties': {}, 'additionalProperties': False}},
                        'required': ['name', 'arguments'], 'additionalProperties': False}}},
                    'required': ['reply', 'tool_calls'], 'additionalProperties': False},
                'stream': False,
                'keep_alive': '30m',
                'options': {'num_predict': 128, 'temperature': 0},
            },
            timeout=timeout,
            allow_redirects=False,
        )
        response.raise_for_status()
        data = response.json()
        answer = data.get('response')
        if not isinstance(answer, str) or not answer.strip():
            raise RuntimeError('Ollama no devolvió respuesta durante la precarga')
        from app.mind.turn import AssistantTurn
        turn = AssistantTurn.model_validate_json(answer)
        if len(turn.tool_calls) != 1 or turn.tool_calls[0].name != 'get_system_status':
            raise RuntimeError('El modelo no supera el contrato funcional de herramientas')
        reported = data.get('model')
        if reported is not None and reported != model and reported.removesuffix(':latest') != model.removesuffix(':latest'):
            raise RuntimeError('Ollama respondió con un modelo distinto del solicitado')
        return {key: data[key] for key in ('total_duration', 'load_duration', 'prompt_eval_duration',
                                         'eval_duration', 'prompt_eval_count', 'eval_count')
                if isinstance(data.get(key), (int, float)) and not isinstance(data.get(key), bool)}

    def _confirm_ready(self, profile: str = 'mid') -> None:
        _check_transition()
        self._transition_event(profile, 'waiting_api')
        if not self._wait_ollama_ready(timeout_sec=90):
            raise TimeoutError('Ollama no abrió su API dentro del plazo de arranque (90s)')
        self._transition_event(profile, 'warmup_started')
        metrics = self._warmup_model(profile)
        _check_transition()
        self._transition_event(profile, 'warmup_completed', **(metrics if isinstance(metrics, dict) else {}))

    def _mutation(self, method, url, **kwargs):
        self._require_transition_owner()
        token = transition_token.get()
        if token is not None:
            return token.mutate(method, url, **kwargs)
        _check_transition()
        return getattr(requests, method)(url, **kwargs)

    @_model_audit('model_vm_delete')
    def _delete_instance(self, *, wait: bool = True) -> None:
        self._require_transition_owner()
        current = self.get_instance()
        if current is None:
            return
        response = self._mutation('delete',
            self._gce_url(f'instances/{quote(self.instance)}'),
            headers=self._headers(),
            timeout=20,
        )
        if response.status_code == 404:
            return
        response.raise_for_status()
        if wait:
            self._wait_operation(response.json()['name'])

    def _activation_error(self, profile: str, exc: Exception) -> ValueError:
        if isinstance(exc, (requests.Timeout, TimeoutError)):
            detail = 'El arranque o la precarga excedieron el tiempo permitido.'
        elif isinstance(exc, requests.HTTPError):
            status = getattr(getattr(exc, 'response', None), 'status_code', None)
            detail = f'El proveedor respondió HTTP {status}.' if status else 'El proveedor rechazó la solicitud.'
        elif isinstance(exc, RuntimeError):
            detail = str(exc).strip()[:180] or 'La activación fue rechazada.'
        else:
            detail = f'Fallo interno de activación ({type(exc).__name__}).'
        return ValueError(
            f'[Modo Nano]\nNo se pudo activar Dolphin {profile}. '
            f'Khai continúa con Gemini. {detail}'
        )

    @_model_audit('model_rollback')
    def _rollback_activation(self) -> None:
        self._require_transition_owner()
        self._record_stop()
        self._set_mode_state('nano', mark_notified=True)
        if self.gcp_profiles_enabled:
            try:
                self._delete_instance(wait=True)
            except Exception as exc:
                logger.warning('No se pudo limpiar la VM tras una activacion fallida (%s)', type(exc).__name__)

    @_model_audit('model_change')
    def set_mode(self, mode: str, notifier=None) -> str:
        mode = (mode or '?').strip().lower()
        aliases = {'h': 'high', 'm': 'mid', 'l': 'low', 'medium': 'mid', 'n': 'nano', 'off': 'nano'}
        mode = aliases.get(mode, mode)
        if mode in {'?', 'status', 'info'}:
            return self.status()
        if mode in {'nano', 'off'}:
            return self.stop()
        if mode not in PROFILES:
            raise ValueError("Modo inválido. Usa '/m nano' (Gemini), '/m low' (Dolphin CPU), '/m mid' (Dolphin GPU 8B), '/m high' (GPU L4 32B) o '/m ?'.")
        if not self.gcp_profiles_enabled:
            raise ValueError("[Modo nano conectado] Perfiles low/mid/high deshabilitados en esta fase (Azure Nano).")
        ladder = [mode]
        last_exc = None
        for idx, profile in enumerate(ladder):
            if idx > 0 and notifier is not None:
                notifier(f"[Conectando con Modo {profile}]")
            try:
                return self.start(profile)
            except (requests.RequestException, RuntimeError, TimeoutError, KeyError, ValueError) as exc:
                last_exc = exc
                reason = _format_error_reason(exc)
                logger.warning('Activacion Dolphin %s fallida (%s): %s', profile, type(exc).__name__, exc)
                if notifier is not None:
                    notifier(f"[Modo {profile} falló por: {reason}]")
        self._rollback_activation()
        reason = _format_error_reason(last_exc) if last_exc else 'no disponible'
        if notifier is not None:
            # Failures were already emitted above; the command reply is the
            # single notification of the resulting mode.
            raise ValueError("[Modo nano conectado]")
        raise ValueError(
            f"[Modo {mode} falló por: {reason}]\n[Modo nano conectado]\n"
            f"Khai continúa con Gemini."
        )

    def start(self, profile: str = 'mid') -> str:
        token = _attempt.set(uuid.uuid4().hex)
        started = time.monotonic()
        cycle = self.journal.start('model_attempt', _attempt.get(),
                                   refs={'profile': profile if profile in PROFILES else 'unrecognized'})
        try:
            with self.journal.activate(cycle):
                return self._audited_start(profile, started, cycle)
        finally:
            _attempt.reset(token)

    def _audited_start(self, profile, started, cycle):
        try:
            self._transition_event(profile, 'activation_started')
            result = self._start(profile)
            self._transition_event(profile, 'activation_completed', elapsed_seconds=time.monotonic()-started)
            self.journal.finish(cycle, data={'effective_mode': self.get_active_mode()})
            return result
        except Exception as exc:
            self._transition_event(profile, 'activation_failed', error_type=type(exc).__name__,
                                   reason=_format_error_reason(exc), elapsed_seconds=time.monotonic()-started)
            self.journal.finish(cycle, 'cancelled' if type(exc).__name__ == 'TransitionCancelled' else 'failed',
                                data={'error_type': type(exc).__name__})
            raise

    def _start(self, profile: str = 'mid') -> str:
        self._require_transition_owner()
        profile = (profile or 'mid').strip().lower()
        aliases = {'h': 'high', 'm': 'mid', 'l': 'low', 'medium': 'mid', 'n': 'nano', 'off': 'nano'}
        profile = aliases.get(profile, profile)
        if profile in {'nano', 'off'}:
            return self.stop()
        if profile not in PROFILES:
            raise ValueError("Modo inválido. Usa '/m nano', '/m low', '/m mid', '/m high' o '/m ?'.")
        if not self.gcp_profiles_enabled:
            raise RuntimeError('Perfiles GCP low/mid/high deshabilitados; Khai opera en Modo nano')
        spec = PROFILES[profile]
        target_mt = spec['machine_type']
        label = PROFILE_LABELS.get(profile, profile.capitalize())
        current = self.get_instance()
        _check_transition()
        if current is not None:
            curr_mt = current.get('machineType', '').rsplit('/', 1)[-1]
            curr_status = current.get('status', '')
            if curr_mt == target_mt and curr_status == 'RUNNING':
                self._confirm_ready(profile)
                self._set_mode_state(profile, mark_notified=True)
                return f"[Modo {label} conectado]"
            if curr_mt == target_mt and curr_status == 'TERMINATED':
                resp = self._mutation('post',
                    self._gce_url(f'instances/{quote(self.instance)}/start'),
                    headers=self._headers(),
                    timeout=20,
                )
                resp.raise_for_status()
                self._wait_operation(resp.json()['name'])
                self._record_start(profile, target_mt, spec['rate_clp_per_hour'])
                self._confirm_ready(profile)
                self._set_mode_state(profile, mark_notified=True)
                return f"[Modo {label} conectado]"
            del_resp = self._mutation('delete',
                self._gce_url(f'instances/{quote(self.instance)}'),
                headers=self._headers(),
                timeout=20,
            )
            if del_resp.status_code != 404:
                del_resp.raise_for_status()
                self._wait_operation(del_resp.json()['name'])

        target_candidates = [target_mt] + spec.get('fallback_machine_types', [])
        last_create_err = None
        for candidate_mt in target_candidates:
            _check_transition()
            body = {
                'name': self.instance,
                'machineType': f'zones/{self.zone}/machineTypes/{candidate_mt}',
                'scheduling': {
                    'provisioningModel': 'SPOT',
                    'instanceTerminationAction': 'STOP',
                    'onHostMaintenance': 'TERMINATE',
                    'automaticRestart': False,
                },
                'disks': [
                    {
                        'boot': True,
                        'autoDelete': False,
                        'source': f'projects/{self.project}/zones/{self.zone}/disks/{self.disk}',
                    }
                ],
                'networkInterfaces': [
                    {
                        'network': 'global/networks/default',
                        'accessConfigs': [{'name': 'External NAT', 'type': 'ONE_TO_ONE_NAT'}],
                    }
                ],
                'metadata': {
                    'items': [
                        {
                            'key': 'startup-script',
                            'value': '#!/bin/bash\nfor dev in /dev/sd[a-z] /dev/vd[a-z] /dev/nvme*n[0-9]; do\n  [ -b "$dev" ] && blockdev --setra 8192 "$dev" 2>/dev/null || true\ndone\n',
                        }
                    ]
                },
            }
            ins_resp = self._mutation('post',
                self._gce_url('instances'),
                headers=self._headers(),
                json=body,
                timeout=20,
            )
            if not ins_resp.ok:
                last_create_err = RuntimeError(f'No se pudo crear instancia Spot ({candidate_mt}): {ins_resp.text[:300]}')
                logger.warning('Spot %s rechazado; intentando alternativa...', candidate_mt)
                continue
            try:
                self._wait_operation(ins_resp.json()['name'])
            except RuntimeError as op_err:
                last_create_err = op_err
                logger.warning('Operación Spot %s falló (%s)', candidate_mt, op_err)
                continue
            # Capacity alternatives apply to insertion only. An inference failure
            # must retain its evidence rather than create another machine attempt.
            self._record_start(profile, candidate_mt, spec['rate_clp_per_hour'])
            self._confirm_ready(profile)
            self._set_mode_state(profile, mark_notified=True)
            return f"[Modo {label} conectado]"
        if last_create_err:
            raise last_create_err
        raise RuntimeError(f'No se pudo activar ningún tipo de máquina para {profile}')

    @_model_audit('model_stop')
    def stop(self) -> str:
        self._require_transition_owner()
        if not self.gcp_profiles_enabled:
            self._record_stop()
            self._set_mode_state('nano', mark_notified=True)
            return "[Modo nano conectado]"
        current = self.get_instance()
        self._record_stop()
        self._set_mode_state('nano', mark_notified=True)
        if current is None:
            return "[Modo nano conectado]"
        self._delete_instance(wait=True)
        return "[Modo nano conectado]"

    def status(self) -> str:
        if not self.gcp_profiles_enabled:
            return (f"[Modo nano]\nGemini activo; perfiles GCP low/mid/high deshabilitados en esta fase. "
                    f"{self.billing_summary()}")
        current = self.get_instance()
        if getattr(self, '_transition_manager', None) is not None:
            mode = self.get_active_mode()
            remote = (current or {}).get('status', 'ABSENT')
            return f'[Modo {mode}]\nEstado Dolphin: {remote}. {self.billing_summary()}'
        if current is None:
            self._record_stop()
            self._set_mode_state('nano', mark_notified=True)
            return (
                f"[Modo Nano]\nEstado: Gemini activo (Dolphin APAGADO; sin VM activa, disco {self.disk} de 100 GB en reposo). "
                f"{self.billing_summary()}"
            )
        curr_mt = current.get('machineType', '').rsplit('/', 1)[-1]
        curr_status = current.get('status', 'UNKNOWN')
        if curr_status != 'RUNNING':
            self._record_stop()
            self._set_mode_state('nano', mark_notified=True)
            return (
                f"[Modo Nano]\nEstado: Gemini activo (instancia Dolphin en estado {curr_status}, máquina {curr_mt}, disco {self.disk}). "
                f"{self.billing_summary()}"
            )
        inferred_mode = MACHINE_TO_MODE.get(curr_mt, 'mid')
        self._set_mode_state(inferred_mode, mark_notified=True)
        label = PROFILE_LABELS.get(inferred_mode, inferred_mode.capitalize())
        return (
            f"[Modo {label}]\nEstado Dolphin: {curr_status} (máquina {curr_mt}, disco {self.disk}). "
            f"{self.billing_summary()}"
        )


# Backward-compatibility alias
DolphinController = ModelController
