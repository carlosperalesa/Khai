"""Tests for /models catalog, Azure OpenAI routing, and FastAPI hardening."""
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.voice.models import DEFAULT_MODEL_ID, MODEL_CATALOG, format_models_menu, resolve_model
from app.voice.voice import app, command, urgent_command
from app.voice.gateway.llm_gateway import LLMManager


def test_model_catalog_ordered_and_credit_only():
    ids = [m['id'] for m in MODEL_CATALOG]
    levels = [m['level'] for m in MODEL_CATALOG]
    assert levels == [1, 2, 3, 4, 5]
    assert ids == [
        'gemini-2.5-flash',
        'gpt-6-luna',
        'gemini-3.8-flash',
        'gpt-6.1-terra',
        'gpt-6-sol',
    ]
    assert DEFAULT_MODEL_ID == 'gemini-2.5-flash'
    assert resolve_model('4')['id'] == 'gpt-6.1-terra'
    assert resolve_model('GPT-6-SOL')['id'] == 'gpt-6-sol'
    assert resolve_model('5')['reasoning_effort'] == 'xhigh'
    assert resolve_model('1')['thinking_config'] == {'thinkingBudget': -1}
    assert resolve_model('3')['thinking_config'] == {'thinkingLevel': 'HIGH'}
    assert resolve_model('unknown-model') is None


def test_models_menu_and_urgent_command():
    menu = format_models_menu('gpt-6-luna')
    assert '[ACTIVO]' in menu['text']
    assert 'gpt-6-luna' in menu['text']
    assert len(menu['buttons']) == 5
    assert urgent_command('/models')
    assert urgent_command('/models 4')
    assert urgent_command('/models?')


def test_fastapi_public_docs_disabled():
    assert app.openapi_url is None
    assert app.docs_url is None
    assert app.redoc_url is None


def test_models_command_switches_active_model(tmp_path):
    secrets = {'GEMINI_API_KEY': 'test-g', 'AZURE_OPENAI_API_KEY': 'test-a'}
    gw = LLMManager(config_dir=str(tmp_path), data_dir=str(tmp_path / 'data'),
                    secrets=secrets, provider_db=str(tmp_path / 'diag.sqlite3'))
    brain_wrapper = SimpleNamespace(_gateway=gw)
    manager = SimpleNamespace(llm=brain_wrapper, coordinator=SimpleNamespace())

    listing = command(manager, 'telegram:1', '/models')
    assert isinstance(listing, dict)
    assert 'gemini-2.5-flash [ACTIVO]' in listing['text']

    reply = command(manager, 'telegram:2', '/models 4')
    assert 'Nivel 4' in reply and 'gpt-6.1-terra' in reply
    assert gw.get_active_api_model() == 'gpt-6.1-terra'

    bad = command(manager, 'telegram:3', '/models 99')
    assert isinstance(bad, dict) and 'Modelo inválido' in bad['text']


def test_nano_call_routes_azure_and_falls_back_to_gemini(tmp_path):
    secrets = {'GEMINI_API_KEY': 'test-g', 'AZURE_OPENAI_API_KEY': 'test-a'}
    gw = LLMManager(config_dir=str(tmp_path), data_dir=str(tmp_path / 'data'),
                    secrets=secrets, provider_db=str(tmp_path / 'diag.sqlite3'))
    gw.set_active_api_model('gpt-6-luna')

    gw._generate_azure = MagicMock(return_value='AZURE_OK')
    gw._generate_gemini = MagicMock(return_value='GEMINI_OK')
    assert gw._nano_call('generate', 'hola', None, {}) == 'AZURE_OK'
    assert gw._generate_azure.call_args.args[2]['model'] == 'gpt-6-luna'

    gw._generate_azure.side_effect = RuntimeError('azure down')
    assert gw._nano_call('generate', 'hola', None, {}) == 'GEMINI_OK'
    assert gw._generate_gemini.call_args.args[2]['model'] == 'gemini-2.5-flash'


def test_nano_call_falls_back_from_gemini_to_azure(tmp_path):
    from app.voice.gateway.llm_gateway import LLMContentRejected, ModelUnavailable
    import pytest

    secrets = {
        'GEMINI_API_KEY': 'test-g',
        'AZURE_OPENAI_API_KEY': 'test-a',
        'AZURE_OPENAI_DEPLOYMENT': 'gpt-5.6-luna',
    }
    gw = LLMManager(config_dir=str(tmp_path), data_dir=str(tmp_path / 'data'),
                    secrets=secrets, provider_db=str(tmp_path / 'diag.sqlite3'))
    gw.dolphin = SimpleNamespace(gcp_profiles_enabled=False)

    # Gemini failure -> automatic Azure fallback using configured deployment
    gw._generate_gemini = MagicMock(side_effect=RuntimeError('gemini down'))
    gw._generate_azure = MagicMock(return_value='AZURE_FALLBACK_OK')
    assert gw._nano_call('generate', 'hola', None, {}) == 'AZURE_FALLBACK_OK'
    assert gw._generate_azure.call_args.args[2]['model'] == 'gpt-5.6-luna'

    # Terminal content rejection must NOT bypass to Azure
    gw._load_status = MagicMock(return_value={})
    gw._generate_azure.reset_mock()
    gw._generate_gemini = MagicMock(side_effect=LLMContentRejected('blocked'))
    with pytest.raises(LLMContentRejected):
        gw._nano_call('generate', 'hola', None, {})
    gw._generate_azure.assert_not_called()

    # When both fail and GCP profiles disabled, message suggests /models
    gw._generate_gemini = MagicMock(side_effect=RuntimeError('gemini down'))
    gw._generate_azure = MagicMock(side_effect=RuntimeError('azure down'))
    with pytest.raises(ModelUnavailable, match='/models'):
        gw._nano_call('generate', 'hola', None, {})


def test_generate_gemini_rotates_on_retryable_http_errors(tmp_path):
    from unittest.mock import patch, Mock

    gw = LLMManager(config_dir=str(tmp_path), data_dir=str(tmp_path / 'data'),
                    secrets={'GEMINI_API_KEY': 'test-g'},
                    provider_db=str(tmp_path / 'diag.sqlite3'))
    r429 = Mock(status_code=429, ok=False, text='Quota exceeded')
    r503 = Mock(status_code=503, ok=False, text='Overloaded')
    r200 = Mock(status_code=200, ok=True)
    r200.json.return_value = {
        'modelVersion': 'gemini-3.1-flash-lite',
        'candidates': [{'content': {'parts': [{'text': 'ok'}]}}],
    }
    with patch('app.voice.gateway.llm_gateway.requests.post', side_effect=[r429, r503, r200]) as post:
        out = gw._generate_gemini('ping', 'test-g', {})
    assert out == 'ok'
    assert post.call_count == 3
    assert gw._response_meta.get()['model'] == 'gemini-3.1-flash-lite'


def test_generate_azure_forwards_system_and_schema(tmp_path):
    from unittest.mock import patch, Mock

    secrets = {
        'AZURE_OPENAI_ENDPOINT': 'https://example.openai.azure.com/',
        'AZURE_OPENAI_DEPLOYMENT': 'gpt-6-sol',
    }
    gw = LLMManager(config_dir=str(tmp_path), data_dir=str(tmp_path / 'data'),
                    secrets=secrets, provider_db=str(tmp_path / 'diag.sqlite3'))
    fake_resp = Mock(status_code=200, ok=True)
    fake_resp.raise_for_status = Mock()
    fake_resp.json.return_value = {
        'output': [
            {'type': 'message', 'content': [{'type': 'output_text', 'text': '{"ok":true}'}]},
        ],
    }
    with patch('app.voice.gateway.llm_gateway.requests.post', return_value=fake_resp) as post:
        out = gw._generate_azure(
            'hola', 'test-a',
            {'system_instruction': 'sys', 'response_schema': {'type': 'object'},
             'response_format': {'type': 'json_object'}},
        )
    assert out == '{"ok":true}'
    assert post.call_args.args[0] == 'https://example.openai.azure.com/openai/v1/responses'
    payload = post.call_args.kwargs['json']
    assert payload['reasoning'] == {'effort': 'xhigh'}
    assert payload['text'] == {'format': {'type': 'json_object'}}
    assert payload['input'][0]['role'] == 'developer'
    assert 'sys' in payload['input'][0]['content']
    assert '"type": "object"' in payload['input'][0]['content']
    assert 'json' in payload['input'][1]['content'].lower()
    assert gw._response_meta.get() == {'provider': 'azure', 'model': 'gpt-6-sol', 'reasoning_effort': 'xhigh'}


def test_complete_azure_responses_api_tools_and_xhigh(tmp_path):
    from unittest.mock import patch, Mock

    secrets = {
        'AZURE_OPENAI_ENDPOINT': 'https://example.openai.azure.com/',
        'AZURE_OPENAI_DEPLOYMENT': 'gpt-6-sol',
    }
    gw = LLMManager(config_dir=str(tmp_path), data_dir=str(tmp_path / 'data'),
                    secrets=secrets, provider_db=str(tmp_path / 'diag.sqlite3'))
    fake_resp = Mock(status_code=200, ok=True)
    fake_resp.raise_for_status = Mock()
    fake_resp.json.return_value = {
        'output': [
            {'type': 'function_call', 'call_id': 'call_123', 'name': 'web_search',
             'arguments': '{"query":"openweather"}'},
        ],
    }
    messages = [
        {'role': 'system', 'content': 'Eres Hand.'},
        {'role': 'user', 'content': 'Busca docs'},
        {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'call_0', 'name': 'ping', 'arguments': {}}]},
        {'role': 'tool', 'tool_call_id': 'call_0', 'content': '{"ok":true}'},
    ]
    tools = [{'type': 'function', 'function': {'name': 'web_search', 'description': 'search', 'parameters': {'type': 'object', 'properties': {}}}}]
    with patch('app.voice.gateway.llm_gateway.requests.post', return_value=fake_resp) as post:
        turn = gw._complete_azure(messages, tools, 'test-a', {'model': 'gpt-6-sol'})
    payload = post.call_args.kwargs['json']
    assert payload['reasoning'] == {'effort': 'xhigh'}
    assert payload['tools'][0]['name'] == 'web_search'
    assert payload['input'][0]['role'] == 'developer'
    assert payload['input'][2]['type'] == 'function_call'
    assert payload['input'][3]['type'] == 'function_call_output'
    assert turn['tool_calls'][0]['name'] == 'web_search'
    assert turn['tool_calls'][0]['arguments'] == {'query': 'openweather'}
    assert turn['provider'] == 'azure'
    assert turn['model'] == 'gpt-6-sol'


def test_generate_gemini_rotates_on_timeout(tmp_path):
    from unittest.mock import patch, Mock
    import requests

    gw = LLMManager(config_dir=str(tmp_path), data_dir=str(tmp_path / 'data'),
                    secrets={'GEMINI_API_KEY': 'test-g'},
                    provider_db=str(tmp_path / 'diag.sqlite3'))
    r200 = Mock(status_code=200, ok=True)
    r200.raise_for_status = Mock()
    r200.json.return_value = {
        'modelVersion': 'gemini-2.5-flash',
        'candidates': [{'content': {'parts': [{'text': 'ok'}]}}],
    }
    with patch('app.voice.gateway.llm_gateway.requests.post', side_effect=[requests.ReadTimeout('slow'), r200]) as post:
        out = gw._generate_gemini('ping', 'test-g', {'model': 'gemini-3.8-flash'})
    assert out == 'ok'
    assert post.call_count == 2
    assert gw._response_meta.get()['model'] == 'gemini-2.5-flash'
