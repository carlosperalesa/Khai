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
        'gemma-4-31b-it',
        'gpt-6.1-terra',
        'gpt-6-sol',
    ]
    assert DEFAULT_MODEL_ID == 'gemini-2.5-flash'
    assert resolve_model('4')['id'] == 'gpt-6.1-terra'
    assert resolve_model('GPT-6-SOL')['id'] == 'gpt-6-sol'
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
