"""Tests for generic OAuth 2.0 login portal in Voice (PKCE, callback, refresh, /connect)."""
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
from fastapi.testclient import TestClient

from app.voice.oauth import OAuthManager
from app.voice.secrets import Secrets
from app.voice.voice import app, command, urgent_command


def _make_oauth(tmp_path, with_client_creds=True):
    data_dir = tmp_path / 'data'
    sec = Secrets(data_dir)
    if with_client_creds:
        sec.put('GOOGLE_OAUTH_CLIENT_ID', 'cid-123', 0)
        sec.put('GOOGLE_OAUTH_CLIENT_SECRET', 'csec-456', 0)
    cfg_dir = Path(__file__).resolve().parents[1] / 'config'
    return OAuthManager(cfg_dir, sec, data_dir / 'voice' / 'voice.sqlite3', base_url='https://carlosperales.dev:8443'), sec


def test_connect_command_menu_and_link(tmp_path):
    assert urgent_command('/connect')
    assert urgent_command('/connect google_calendar')

    oauth, _ = _make_oauth(tmp_path, with_client_creds=False)
    mgr = SimpleNamespace(oauth=oauth, telegram=SimpleNamespace(user_id='1'), coordinator=SimpleNamespace())
    menu = command(mgr, 'telegram:1', '/connect')
    assert isinstance(menu, dict) and 'google_calendar' in menu['text'] and 'microsoft_calendar' in menu['text']

    missing = command(mgr, 'telegram:2', '/connect google_calendar')
    assert 'GOOGLE_OAUTH_CLIENT_ID' in missing
    assert 'https://carlosperales.dev:8443/oauth/callback/google' in missing

    oauth2, _ = _make_oauth(tmp_path / 'configured', with_client_creds=True)
    mgr2 = SimpleNamespace(oauth=oauth2, telegram=SimpleNamespace(user_id='1'), coordinator=SimpleNamespace())
    reply = command(mgr2, 'telegram:3', '/connect google_calendar')
    assert 'https://carlosperales.dev:8443/oauth/start/' in reply


def test_oauth_pkce_callback_single_use_and_refresh(tmp_path):
    oauth, sec = _make_oauth(tmp_path, with_client_creds=True)
    session = oauth.start_session('google_calendar', '1', '1', secret_request_id='sr_1')
    assert session['ready'] is True
    redirect_url = oauth.build_authorize_redirect(session['state'])
    assert 'https://accounts.google.com/o/oauth2/v2/auth?' in redirect_url
    assert 'code_challenge_method=S256' in redirect_url
    assert 'calendar.readonly' in redirect_url
    assert 'access_type=offline' in redirect_url

    token_resp = Mock(ok=True, status_code=200)
    token_resp.json.return_value = {
        'access_token': 'ya29.initial',
        'refresh_token': '1//refresh-xyz',
        'expires_in': 3600,
    }
    with patch('app.voice.oauth.requests.post', return_value=token_resp):
        done = oauth.handle_callback('google', 'auth-code-1', session['state'])
    assert done['service_key'] == 'google_calendar'
    assert done['has_refresh_token'] is True
    assert sec.get('GOOGLE_CALENDAR_ACCESS_TOKEN') == 'ya29.initial'
    assert sec.get('GOOGLE_CALENDAR_REFRESH_TOKEN') == '1//refresh-xyz'

    # Replay of same state must be rejected
    with pytest.raises(PermissionError):
        oauth.handle_callback('google', 'auth-code-1', session['state'])

    # Force expiry and verify automatic refresh
    sec.put('GOOGLE_CALENDAR_TOKEN_EXPIRES_AT', str(int(time.time()) - 10), sec.version('GOOGLE_CALENDAR_TOKEN_EXPIRES_AT'))
    refresh_resp = Mock(ok=True, status_code=200)
    refresh_resp.raise_for_status = Mock()
    refresh_resp.json.return_value = {'access_token': 'ya29.refreshed', 'expires_in': 3600}
    with patch('app.voice.oauth.requests.post', return_value=refresh_resp):
        fresh = oauth.ensure_fresh_access_token('GOOGLE_CALENDAR_ACCESS_TOKEN')
    assert fresh == 'ya29.refreshed'
    assert sec.get('GOOGLE_CALENDAR_ACCESS_TOKEN') == 'ya29.refreshed'


def test_oauth_fastapi_routes_redirect_and_complete_secret_request(tmp_path):
    oauth, _ = _make_oauth(tmp_path, with_client_creds=True)
    secret_port = MagicMock()
    coordinator = MagicMock()
    prev_manager = getattr(app.state, 'manager', None)
    app.state.manager = SimpleNamespace(oauth=oauth, secret_port=secret_port, coordinator=coordinator)
    try:
        client = TestClient(app)
        session = oauth.start_session('google_calendar', '1', '1', secret_request_id='sr_99')

        r_start = client.get(f"/oauth/start/{session['state']}", follow_redirects=False)
        assert r_start.status_code == 302
        assert r_start.headers['location'].startswith('https://accounts.google.com/o/oauth2/v2/auth?')

        token_resp = Mock(ok=True, status_code=200)
        token_resp.json.return_value = {'access_token': 'ya29.route', 'refresh_token': '1//ref', 'expires_in': 3600}
        with patch('app.voice.oauth.requests.post', return_value=token_resp):
            r_cb = client.get(f"/oauth/callback/google?code=abc&state={session['state']}")
        assert r_cb.status_code == 200
        assert 'Conexión completada' in r_cb.text
        secret_port.complete.assert_called_once()
        assert secret_port.complete.call_args.args[0] == 'sr_99'
        coordinator.notify.assert_called_once()
    finally:
        app.state.manager = prev_manager
