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


def test_oauth_aliases_and_match_service(tmp_path):
    oauth, sec = _make_oauth(tmp_path, with_client_creds=True)
    sec.put('MICROSOFT_OAUTH_CLIENT_ID', 'ms-cid', 0)
    sec.put('MICROSOFT_OAUTH_CLIENT_SECRET', 'ms-csec', 0)

    assert oauth.resolve_alias('Calendar de Google') == 'google_calendar'
    assert oauth.resolve_alias('calendar de gmail') == 'google_calendar'
    assert oauth.resolve_alias('Outlook') == 'microsoft_calendar'
    assert oauth.resolve_alias('Primero al calendario de outlook') == 'microsoft_calendar'

    key, spec = oauth.match_service(
        env_key='OUTLOOK_ACCESS_TOKEN',
        service_id='outlook',
        url='https://graph.microsoft.com/v1.0/me/calendarView',
    )
    assert key == 'microsoft_calendar'
    assert spec['access_token_env'] == 'MICROSOFT_CALENDAR_ACCESS_TOKEN'

    snap = oauth.status_snapshot()
    assert all('client_secret' not in str(item) and 'csec-456' not in str(item) for item in snap)


def test_waiting_provider_explains_and_normalizes_natural_reply(tmp_path):
    from app.mind.coordinator import Coordinator
    from app.mind.memory import MemoryEngine
    from app.pixy.control import ControlStore

    oauth, _ = _make_oauth(tmp_path, with_client_creds=True)
    db_path = str(tmp_path / 'control.sqlite3')
    mem = MemoryEngine(data_dir=str(tmp_path), db_path=db_path)
    store = ControlStore(db_path)
    mgr = SimpleNamespace(memory=mem, store=store, state=SimpleNamespace(db_path=db_path),
                          oauth=oauth, voice_services=None, heart=MagicMock(), telegram=SimpleNamespace(user_id='1'))
    coord = Coordinator(mgr, MagicMock())
    conv = coord.conversations.begin('tg:1', 'tr1', 'ver calendario', '1', '1')
    task = store.create('tg:1', 'ver calendario', state='WAITING_PROVIDER', conversation_id=conv['conversation_id'],
                        routing_intent={'action': 'ACTION_REQUIRED', 'extracted_goal': 'ver calendario', 'capability': 'calendar'})
    qid = coord.conversations.question(conv['conversation_id'], 'provider', task['id'], str(task['revision']), 'WAITING_PROVIDER')
    coord.conversations.delivered(conv['conversation_id'], 'del_1', '¿Qué proveedor quieres utilizar?', task_id=task['id'], question_id=qid, message_ids=[100])

    # "Explica" must explain options and keep task in WAITING_PROVIDER
    res_exp = coord.handle_reply('tg:2', 'Explica', conv['conversation_id'])
    assert res_exp.handled is True
    assert 'google_calendar' in res_exp.text
    assert store.get(task['id'])['state'] == 'WAITING_PROVIDER'

    # "Calendar de Google" must normalize to google_calendar and advance to ROUTING
    res_ok = coord.handle_reply('tg:3', 'Calendar de Google', conv['conversation_id'])
    assert res_ok.handled is True
    assert 'google_calendar' in res_ok.text
    assert store.get(task['id'])['provider_choice'] == 'google_calendar'
    assert store.get(task['id'])['state'] == 'ROUTING'


def test_pixy_connect_oauth_action(tmp_path):
    import json
    from app.pixy.pixy import PixyMind

    oauth, _ = _make_oauth(tmp_path, with_client_creds=True)
    llm = MagicMock()
    llm.generate_content.return_value = json.dumps({'action': 'CONNECT_OAUTH', 'target_id': 'google_calendar', 'reply': ''})
    mgr = SimpleNamespace(llm=llm, telegram=SimpleNamespace(user_id='1'), oauth=oauth,
                          audit_db=None, journal=None, rules=None, coordinator=None, heart=None, memory=None)
    pixy = PixyMind(mgr)
    reply = pixy.direct_response('dame el link para conectar google calendar', source='telegram:9')
    assert 'https://carlosperales.dev:8443/oauth/start/' in reply
