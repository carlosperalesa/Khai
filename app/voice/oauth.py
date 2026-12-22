"""Generic OAuth 2.0 (PKCE + refresh_token) login portal owned exclusively by Voice."""
import base64
import hashlib
import json
import logging
import os
import secrets as py_secrets
import time
from pathlib import Path
from urllib.parse import urlencode

import requests

from app.kernel.database import connection, migrate

logger = logging.getLogger(__name__)


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode('ascii')).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')


class OAuthManager:
    """Manages one-time OAuth 2.0 login links, callbacks, and automatic token refresh."""

    SESSION_TTL_SEC = 600

    def __init__(self, config_dir, secrets_store, db_path, base_url=None):
        self.config_dir = Path(config_dir)
        self.secrets = secrets_store
        self.db_path = str(db_path)
        self._base_url = base_url
        migrate(self.db_path, [[
            '''CREATE TABLE IF NOT EXISTS oauth_sessions(
                 state TEXT PRIMARY KEY,
                 service_key TEXT NOT NULL,
                 provider_group TEXT NOT NULL,
                 user_id TEXT NOT NULL,
                 chat_id TEXT NOT NULL,
                 secret_request_id TEXT,
                 pkce_verifier TEXT NOT NULL,
                 status TEXT NOT NULL,
                 created_at REAL NOT NULL,
                 expires_at REAL NOT NULL
               )''',
        ]], component='voice-oauth')

    @property
    def base_url(self) -> str:
        if self._base_url:
            return self._base_url.rstrip('/')
        configured = (
            (self.secrets.get('KHAI_PUBLIC_BASE_URL') if self.secrets else '')
            or os.getenv('KHAI_PUBLIC_BASE_URL', '')
        ).strip()
        if configured:
            return configured.rstrip('/')
        return 'https://carlosperales.dev:8443'

    def providers(self) -> dict:
        path = self.config_dir / 'oauth_providers.json'
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}

    def get_provider(self, service_key: str) -> dict | None:
        key = str(service_key or '').strip().lower()
        return self.providers().get(key)

    def provider_for_env_key(self, env_key: str):
        key = str(env_key or '').strip()
        for service_key, spec in self.providers().items():
            if spec.get('access_token_env') == key:
                return service_key, spec
        for service_key, spec in self.providers().items():
            if key in (spec.get('env_aliases') or []):
                return service_key, spec
        return None, None

    def resolve_alias(self, text: str) -> str | None:
        raw = str(text or '').strip().casefold()
        if not raw:
            return None
        providers = self.providers()
        if raw in providers:
            return raw
        normalized = raw.replace('-', ' ').replace('_', ' ')
        has_calendar = any(w in normalized for w in ('calendar', 'calendario', 'agenda'))
        has_mail = any(w in normalized for w in ('gmail', 'correo', 'mail', 'email'))
        has_drive = 'drive' in normalized
        has_google = any(w in normalized for w in ('google', 'gmail', 'gcal'))
        has_ms = any(w in normalized for w in ('outlook', 'microsoft', 'hotmail', 'office'))
        if has_ms and (has_calendar or not has_mail):
            return 'microsoft_calendar' if 'microsoft_calendar' in providers else None
        if has_google:
            if has_calendar:
                return 'google_calendar' if 'google_calendar' in providers else None
            if has_drive:
                return 'google_drive_readonly' if 'google_drive_readonly' in providers else None
            if has_mail:
                return 'google_gmail_readonly' if 'google_gmail_readonly' in providers else None
            return 'google_calendar' if 'google_calendar' in providers else None
        for service_key, spec in providers.items():
            aliases = [a.casefold() for a in (spec.get('service_aliases') or [])]
            if raw in aliases or normalized.replace(' ', '_') in aliases:
                return service_key
        return None

    def match_service(self, env_key: str | None = None, service_id: str | None = None, url: str | None = None):
        if env_key:
            key, spec = self.provider_for_env_key(env_key)
            if key:
                return key, spec
        if url:
            low_url = str(url).lower()
            for service_key, spec in self.providers().items():
                if any(h.lower() in low_url for h in (spec.get('host_hints') or [])):
                    return service_key, spec
        if service_id:
            key = self.resolve_alias(service_id)
            if key:
                return key, self.get_provider(key)
        return None, None

    def status_snapshot(self) -> list[dict]:
        items = []
        for key, spec in self.providers().items():
            if self.is_connected(key):
                state = 'connected'
            elif self.is_configured(key):
                state = 'ready'
            else:
                state = 'missing_client_creds'
            items.append({
                'service_key': key,
                'label': spec['label'],
                'provider_group': spec['provider_group'],
                'status': state,
                'configured': self.is_configured(key),
                'connected': self.is_connected(key),
                'access_token_env': spec['access_token_env'],
                'env_aliases': list(spec.get('env_aliases') or []),
                'host_hints': list(spec.get('host_hints') or []),
                'redirect_uri': self.redirect_uri(spec['provider_group']),
            })
        return items

    def redirect_uri(self, provider_group: str) -> str:
        return f"{self.base_url}/oauth/callback/{provider_group}"

    def _client_credentials(self, spec: dict):
        cid = (self.secrets.get(spec['client_id_env']) if self.secrets else '') or os.getenv(spec['client_id_env'], '')
        csec = (self.secrets.get(spec['client_secret_env']) if self.secrets else '') or os.getenv(spec['client_secret_env'], '')
        return str(cid).strip(), str(csec).strip()

    def is_configured(self, service_key: str) -> bool:
        spec = self.get_provider(service_key)
        if not spec:
            return False
        cid, csec = self._client_credentials(spec)
        return bool(cid and csec)

    def is_connected(self, service_key: str) -> bool:
        spec = self.get_provider(service_key)
        if not spec or not self.secrets:
            return False
        return bool(self.secrets.get(spec['access_token_env']) or self.secrets.get(spec['refresh_token_env']))

    def setup_instructions(self, service_key: str) -> str:
        spec = self.get_provider(service_key)
        if not spec:
            return f"Proveedor OAuth desconocido: {service_key}"
        group = spec['provider_group']
        ruri = self.redirect_uri(group)
        return (
            f"Falta configurar las credenciales de la app OAuth para {spec['label']}.\n"
            f"1. Registra este Redirect URI en la consola de {group.capitalize()}: {ruri}\n"
            f"2. Guarda `{spec['client_id_env']}` y `{spec['client_secret_env']}` en `data/voice/secrets.env`.\n"
            f"3. Luego usa `/connect {service_key}` para abrir la pantalla oficial de login."
        )

    def start_session(self, service_key: str, user_id: str, chat_id: str, *, secret_request_id: str | None = None) -> dict:
        spec = self.get_provider(service_key)
        if not spec:
            raise ValueError(f"Proveedor OAuth desconocido: {service_key}")
        if not self.is_configured(service_key):
            return {
                'ready': False,
                'service_key': service_key,
                'label': spec['label'],
                'instructions': self.setup_instructions(service_key),
                'redirect_uri': self.redirect_uri(spec['provider_group']),
            }
        state = py_secrets.token_urlsafe(32)
        verifier = py_secrets.token_urlsafe(48)
        now = time.time()
        with connection(self.db_path) as conn:
            conn.execute(
                '''INSERT INTO oauth_sessions
                   (state, service_key, provider_group, user_id, chat_id, secret_request_id,
                    pkce_verifier, status, created_at, expires_at)
                   VALUES (?,?,?,?,?,?,?,'pending',?,?)''',
                (state, service_key, spec['provider_group'], str(user_id), str(chat_id),
                 secret_request_id, verifier, now, now + self.SESSION_TTL_SEC),
            )
        return {
            'ready': True,
            'service_key': service_key,
            'label': spec['label'],
            'state': state,
            'url': f"{self.base_url}/oauth/start/{state}",
            'expires_in': self.SESSION_TTL_SEC,
        }

    def build_authorize_redirect(self, state: str) -> str:
        now = time.time()
        with connection(self.db_path) as conn:
            row = conn.execute('SELECT * FROM oauth_sessions WHERE state=?', (state,)).fetchone()
        if not row or row['status'] != 'pending' or now >= row['expires_at']:
            raise PermissionError('Enlace de inicio de sesión inválido o vencido. Genera uno nuevo con /connect.')
        spec = self.get_provider(row['service_key'])
        if not spec:
            raise ValueError('Proveedor OAuth no encontrado')
        cid, _ = self._client_credentials(spec)
        if not cid:
            raise PermissionError('Credenciales de app OAuth no configuradas')
        params = {
            'client_id': cid,
            'redirect_uri': self.redirect_uri(spec['provider_group']),
            'response_type': 'code',
            'scope': ' '.join(spec.get('scopes') or []),
            'state': state,
            'code_challenge': _pkce_challenge(row['pkce_verifier']),
            'code_challenge_method': 'S256',
            **(spec.get('extra_auth_params') or {}),
        }
        return f"{spec['authorize_url']}?{urlencode(params)}"

    def _put_secret(self, key: str, value: str):
        ver = self.secrets.version(key)
        self.secrets.put(key, str(value), expected_version=ver)

    def handle_callback(self, provider_group: str, code: str | None, state: str | None, error: str | None = None) -> dict:
        if error:
            raise PermissionError(f'Autorización cancelada o rechazada por el proveedor ({error}).')
        if not state or not code:
            raise ValueError('Faltan parámetros OAuth (code/state).')
        now = time.time()
        with connection(self.db_path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM oauth_sessions WHERE state=?', (state,)).fetchone()
            if not row or row['status'] != 'pending' or now >= row['expires_at'] or row['provider_group'] != provider_group:
                raise PermissionError('Sesión OAuth inválida, ya utilizada o vencida.')
            conn.execute("UPDATE oauth_sessions SET status='exchanging' WHERE state=?", (state,))
        spec = self.get_provider(row['service_key'])
        if not spec:
            raise ValueError('Proveedor OAuth no encontrado')
        cid, csec = self._client_credentials(spec)
        if not cid or not csec:
            raise PermissionError('Credenciales de app OAuth no configuradas')

        resp = requests.post(
            spec['token_url'],
            data={
                'client_id': cid,
                'client_secret': csec,
                'code': code,
                'code_verifier': row['pkce_verifier'],
                'grant_type': 'authorization_code',
                'redirect_uri': self.redirect_uri(provider_group),
            },
            timeout=15,
        )
        if not resp.ok:
            with connection(self.db_path) as conn:
                conn.execute("UPDATE oauth_sessions SET status='failed' WHERE state=?", (state,))
            raise RuntimeError(f'Error al intercambiar token OAuth (HTTP {resp.status_code})')

        token_data = resp.json()
        access_token = token_data.get('access_token')
        if not isinstance(access_token, str) or not access_token.strip():
            raise RuntimeError('El proveedor OAuth no devolvió access_token')
        self._put_secret(spec['access_token_env'], access_token.strip())
        for alias_env in spec.get('env_aliases') or []:
            self._put_secret(alias_env, access_token.strip())

        refresh_token = token_data.get('refresh_token')
        if isinstance(refresh_token, str) and refresh_token.strip() and spec.get('refresh_token_env'):
            self._put_secret(spec['refresh_token_env'], refresh_token.strip())

        expires_in = token_data.get('expires_in')
        if isinstance(expires_in, (int, float)) and expires_in > 0 and spec.get('expires_at_env'):
            self._put_secret(spec['expires_at_env'], str(int(time.time() + expires_in)))

        with connection(self.db_path) as conn:
            conn.execute("UPDATE oauth_sessions SET status='completed' WHERE state=?", (state,))
        return {
            'service_key': row['service_key'],
            'label': spec['label'],
            'user_id': row['user_id'],
            'chat_id': row['chat_id'],
            'secret_request_id': row['secret_request_id'],
            'has_refresh_token': bool(refresh_token),
        }

    def ensure_fresh_access_token(self, env_key: str) -> str | None:
        """Refresh an OAuth access token automatically if expired/expiring and refresh_token exists."""
        service_key, spec = self.provider_for_env_key(env_key)
        if not spec or not self.secrets:
            return None
        canonical_env = spec['access_token_env']
        current_token = self.secrets.get(env_key) or self.secrets.get(canonical_env)
        refresh_env = spec.get('refresh_token_env')
        expires_env = spec.get('expires_at_env')
        refresh_token = self.secrets.get(refresh_env) if refresh_env else ''
        raw_exp = self.secrets.get(expires_env) if expires_env else ''
        try:
            expires_at = float(raw_exp) if raw_exp else 0.0
        except ValueError:
            expires_at = 0.0

        # Still valid with >60s margin
        if current_token and (not expires_at or time.time() < expires_at - 60):
            return current_token
        if not refresh_token:
            return current_token or None

        cid, csec = self._client_credentials(spec)
        if not cid or not csec:
            return current_token or None

        try:
            resp = requests.post(
                spec['token_url'],
                data={
                    'client_id': cid,
                    'client_secret': csec,
                    'refresh_token': refresh_token,
                    'grant_type': 'refresh_token',
                },
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
            new_token = data.get('access_token')
            if isinstance(new_token, str) and new_token.strip():
                self._put_secret(canonical_env, new_token.strip())
                if env_key != canonical_env:
                    self._put_secret(env_key, new_token.strip())
                for alias_env in spec.get('env_aliases') or []:
                    if self.secrets.get(alias_env):
                        self._put_secret(alias_env, new_token.strip())
                new_refresh = data.get('refresh_token')
                if isinstance(new_refresh, str) and new_refresh.strip() and refresh_env:
                    self._put_secret(refresh_env, new_refresh.strip())
                expires_in = data.get('expires_in')
                if isinstance(expires_in, (int, float)) and expires_in > 0 and expires_env:
                    self._put_secret(expires_env, str(int(time.time() + expires_in)))
                logger.info('OAuth access token renovado automáticamente para %s', service_key)
                return new_token.strip()
        except Exception as exc:
            logger.warning('No se pudo renovar OAuth token para %s (%s)', service_key, type(exc).__name__)
        return current_token or None

    def format_connect_menu(self) -> dict:
        lines = ['Conexiones OAuth 2.0 disponibles (pantalla oficial de login):']
        buttons = []
        for key, spec in self.providers().items():
            if self.is_connected(key):
                state = 'CONECTADO'
            elif self.is_configured(key):
                state = 'LISTO PARA CONECTAR'
            else:
                state = 'FALTA CLIENT_ID/SECRET'
            lines.append(f"- `{key}` — {spec['label']} [{state}]")
            buttons.append([{'label': f"{spec['label'][:28]}", 'value': f"/connect {key}"}])
        lines.append('\nUsa `/connect <servicio>` para recibir tu enlace de inicio de sesión.')
        return {'text': '\n'.join(lines), 'buttons': buttons}
