"""Tests for strictly read-only MCP Streamable HTTP support in Voice."""
import json
from unittest.mock import Mock, patch
import pytest

from app.voice.gateway.service_registry import validate_descriptor
from app.voice.gateway.external_gateway import ExternalGateway


def _mcp_descriptor(**overrides):
    spec = {
        'service_id': 'mcp_calendar',
        'operation': 'rpc',
        'version': 'v1',
        'url': 'https://mcp.example.org/v1',
        'method': 'POST',
        'parameters': ['jsonrpc', 'id', 'method', 'params'],
        'content_types': ['application/json', 'text/event-stream'],
        'max_bytes': 65536,
        'timeout': 15,
        'per_minute': 30,
        'effect': 'read',
        'credential_ref': 'MCP_CALENDAR_TOKEN',
        'credential_header': 'Authorization',
        'credential_prefix': 'Bearer ',
        'effect_contract': None,
    }
    spec.update(overrides)
    return spec


def test_validate_descriptor_allows_sse_for_mcp():
    assert validate_descriptor(_mcp_descriptor())['content_types'] == [
        'application/json', 'text/event-stream'
    ]


def test_external_gateway_blocks_non_readonly_mcp_method(tmp_path):
    registry = Mock()
    registry.active_services.return_value = {
        'mcp_calendar': {
            'operations': {
                'rpc': {
                    'version': 'v1',
                    'url': 'https://mcp.example.org/v1',
                    'method': 'POST',
                    'parameters': ['jsonrpc', 'id', 'method', 'params'],
                    'content_types': ['application/json', 'text/event-stream'],
                    'max_bytes': 65536,
                    'timeout': 15,
                    'per_minute': 30,
                    'effect': 'read',
                    'credential': 'MCP_CALENDAR_TOKEN',
                    'credential_header': 'Authorization',
                    'credential_prefix': 'Bearer ',
                }
            }
        }
    }
    gw = ExternalGateway(tmp_path / 'gateways.yaml', {'MCP_CALENDAR_TOKEN': 'tok'}, registry=registry)
    fake_sock = Mock()
    fake_ssl_sock = Mock()
    fake_conn = Mock()
    with patch('app.voice.gateway.external_gateway.socket.getaddrinfo',
               return_value=[(2, 1, 6, '', ('93.184.216.34', 443))]), \
         patch('app.voice.gateway.external_gateway.socket.create_connection', return_value=fake_sock), \
         patch('app.voice.gateway.external_gateway.ssl.create_default_context') as ssl_ctx, \
         patch('app.voice.gateway.external_gateway.http.client.HTTPSConnection', return_value=fake_conn):
        ssl_ctx.return_value.wrap_socket.return_value = fake_ssl_sock
        with pytest.raises(PermissionError, match='read-only'):
            gw.request('mcp_calendar', 'rpc', {'jsonrpc': '2.0', 'id': 1, 'method': 'events/delete', 'params': {}})


def test_external_gateway_parses_sse_and_tracks_mcp_session(tmp_path):
    registry = Mock()
    registry.active_services.return_value = {
        'mcp_calendar': {
            'operations': {
                'rpc': {
                    'version': 'v1',
                    'url': 'https://mcp.example.org/v1',
                    'method': 'POST',
                    'parameters': ['jsonrpc', 'id', 'method', 'params'],
                    'content_types': ['application/json', 'text/event-stream'],
                    'max_bytes': 65536,
                    'timeout': 15,
                    'per_minute': 30,
                    'effect': 'read',
                    'credential': 'MCP_CALENDAR_TOKEN',
                    'credential_header': 'Authorization',
                    'credential_prefix': 'Bearer ',
                }
            }
        }
    }
    gw = ExternalGateway(tmp_path / 'gateways.yaml', {'MCP_CALENDAR_TOKEN': 'tok'}, registry=registry)

    sse_body = b'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{"tools":[{"name":"list_events"}]}}\n\n'
    init_resp = Mock(status=200)
    init_resp.getheader.side_effect = lambda h: {'Mcp-Session-Id': 'sess-abc', 'Content-Type': 'text/event-stream'}.get(h)
    init_resp.read.side_effect = [sse_body, b'']

    notif_resp = Mock(status=202)
    notif_resp.getheader.side_effect = lambda h: None

    fake_conn = Mock()
    fake_conn.getresponse.side_effect = [init_resp, notif_resp]

    with patch('app.voice.gateway.external_gateway.socket.getaddrinfo',
               return_value=[(2, 1, 6, '', ('93.184.216.34', 443))]), \
         patch('app.voice.gateway.external_gateway.socket.create_connection', return_value=Mock()), \
         patch('app.voice.gateway.external_gateway.ssl.create_default_context') as ssl_ctx, \
         patch('app.voice.gateway.external_gateway.http.client.HTTPSConnection', return_value=fake_conn):
        ssl_ctx.return_value.wrap_socket.return_value = Mock()
        res1 = gw.request('mcp_calendar', 'rpc', {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}})
        assert res1['content_type'] == 'application/json'
        assert json.loads(res1['body'])['result']['tools'][0]['name'] == 'list_events'

        res2 = gw.request('mcp_calendar', 'rpc', {'jsonrpc': '2.0', 'method': 'notifications/initialized', 'params': {}})
        assert res2['content_type'] == 'application/json'
        assert json.loads(res2['body']) == {'ok': True}
        sent_headers = fake_conn.request.call_args_list[1].kwargs['headers']
        assert sent_headers['Mcp-Session-Id'] == 'sess-abc'
        assert sent_headers['MCP-Protocol-Version'] == '2025-03-26'


def _run_mcp_skill(skill_params, tools_list, call_result=None):
    import io
    import runpy
    import sys
    import types
    from contextlib import redirect_stdout
    from pathlib import Path

    captured = []

    def fake_request(service_id, operation, payload):
        captured.append((service_id, operation, payload))
        method = payload.get('method')
        if method == 'initialize':
            return {'result': {'protocolVersion': '2025-03-26', 'capabilities': {}}}
        if method == 'notifications/initialized':
            return {'ok': True}
        if method == 'tools/list':
            return {'result': {'tools': tools_list}}
        if method == 'resources/list':
            return {'result': {'resources': [{'uri': 'calendar://primary', 'name': 'Main'}]}}
        if method == 'resources/read':
            return {'result': {'contents': [{'uri': payload['params']['uri'], 'text': 'evento'}]}}
        if method == 'tools/call':
            return {'result': call_result or {'events': [{'summary': 'Daily'}]}}
        raise AssertionError(f'Unexpected method: {method}')

    gw_mod = types.ModuleType('khai_gateway')
    gw_mod.request = fake_request
    in_mod = types.ModuleType('khai_input')
    in_mod.params = skill_params

    script = str(Path(__file__).resolve().parents[1] / 'skills' / 'mcp-readonly' / 'app' / 'main.py')
    buf = io.StringIO()
    with patch.dict(sys.modules, {'khai_gateway': gw_mod, 'khai_input': in_mod}), redirect_stdout(buf):
        runpy.run_path(script, run_name='__main__')
    return json.loads(buf.getvalue()), captured


def test_mcp_readonly_skill_filters_and_blocks_writes():
    tools = [
        {'name': 'list_calendar_events', 'annotations': {'readOnlyHint': True}},
        {'name': 'create_calendar_event', 'annotations': {'readOnlyHint': False}},
        {'name': 'delete_event', 'annotations': {'destructiveHint': True}},
        {'name': 'sync_items', 'annotations': {'readOnlyHint': False}},
        {'name': 'unannotated_query'},
    ]
    out, _ = _run_mcp_skill({'action': 'discover'}, tools)
    assert out['read_only_verified'] is True
    assert [t['name'] for t in out['tools']] == ['list_calendar_events']
    assert set(out['blocked_write_tools']) == {'create_calendar_event', 'delete_event', 'sync_items', 'unannotated_query'}
    assert out['resources'][0]['uri'] == 'calendar://primary'

    read_out, _ = _run_mcp_skill(
        {'action': 'call_tool', 'tool_name': 'list_calendar_events', 'arguments_json': '{"days":7}'},
        tools,
    )
    assert read_out['result']['events'][0]['summary'] == 'Daily'

    for bad_tool in ('create_calendar_event', 'delete_event', 'sync_items', 'unannotated_query'):
        with pytest.raises(PermissionError, match='solo lectura'):
            _run_mcp_skill({'action': 'call_tool', 'tool_name': bad_tool}, tools)

    with pytest.raises(PermissionError, match='tools/list'):
        _run_mcp_skill({'action': 'call_tool', 'tool_name': 'unknown_tool'}, tools)


def test_mcp_readonly_skill_passes_static_and_pixy_checks():
    from pathlib import Path
    from app.hand.primitives import check_python
    from app.hand.skill_spec import validate_skill_spec

    root = Path(__file__).resolve().parents[1] / 'skills' / 'mcp-readonly'
    code = (root / 'app' / 'main.py').read_text(encoding='utf-8')
    check = check_python(code)
    assert check['valid'] is True, check
    assert check['external_imports'] == []
    spec = json.loads((root / 'skill.json').read_text(encoding='utf-8'))
    validate_skill_spec(spec)
    template = json.loads((root / 'service.template.json').read_text(encoding='utf-8'))
    validate_descriptor(template)
