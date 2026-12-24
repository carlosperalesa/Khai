"""Tests for Azure fallback hardening, /mode + /models unification, CoreEyes read-only source inspection, and Heart handoff."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.voice.gateway.observation_gateway import CoreEyes, _deduplicate_log_lines
from app.voice.gateway.llm_gateway import LLMManager
from app.voice.voice import _command
from app.heart.recovery import Recovery


class CoreDiagnosticsAndFallbackTests(unittest.TestCase):
    def test_azure_deployment_ignores_stale_env_and_builds_fallback_chain(self):
        mgr = object.__new__(LLMManager)
        mgr.secrets = MagicMock()
        mgr.secrets.get.return_value = 'gpt-5.6-luna'
        self.assertEqual(mgr._azure_deployment(), 'gpt-6-luna')
        self.assertEqual(mgr._azure_fallback_chain(), ['gpt-6-luna', 'gpt-6.1-terra', 'gpt-6-sol'])

        mgr.secrets.get.return_value = 'gpt-6.1-terra'
        self.assertEqual(mgr._azure_deployment(), 'gpt-6.1-terra')
        self.assertEqual(mgr._azure_fallback_chain(), ['gpt-6.1-terra', 'gpt-6-luna', 'gpt-6-sol'])

    def test_mode_command_accepts_model_levels_and_names(self):
        gateway = MagicMock()
        gateway.get_active_api_model.return_value = 'gemini-2.5-flash'
        mgr = SimpleNamespace(
            llm=SimpleNamespace(_gateway=gateway),
            brain=MagicMock(),
            coordinator=MagicMock(),
            pixy=MagicMock(),
        )
        res = _command(mgr, 'telegram:1', '/mode 2')
        self.assertIn('gpt-6-luna', res)
        gateway.set_active_api_model.assert_called_with('gpt-6-luna')

        res2 = _command(mgr, 'telegram:2', '/mode gpt-6-sol')
        self.assertIn('gpt-6-sol', res2)
        gateway.set_active_api_model.assert_called_with('gpt-6-sol')

    def test_core_eyes_read_only_source_inspection_and_secret_blocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            eyes = CoreEyes(tmp)
            # Allowed: reading a real file in app/
            out = eyes.observe('source_read:voice/models.py:1-25', reason='test')
            self.assertIn('# app/voice/models.py', out)
            self.assertIn('1:', out)

            # Allowed: searching inside app/**/*.py
            hits = eyes.observe('source_search:_azure_fallback_chain', reason='test')
            self.assertIn('app/voice/gateway/llm_gateway.py', hits)

            # Strictly blocked: path traversal, .env, data/, secrets
            for forbidden in (
                'source_read:../.env',
                'source_read:../data/voice/secrets.env',
                'source_read:/etc/passwd',
                'source_read:voice/models.py/../../.env',
                'source_read:../config/config.yaml',
            ):
                blocked = eyes.observe(forbidden, reason='test')
                self.assertIn('Acceso denegado', blocked, forbidden)

    def test_core_eyes_deduplicates_log_storms(self):
        lines = [
            '2026-12-23 13:54:38,923 WARNING LLMManager Gemini no disponible; fallback a Azure (gpt-5.6-luna)',
        ] + [
            f'2026-12-23 14:{i:02d}:00,000 WARNING LLMManager Gemini gemini-2.5-flash respondió HTTP 503; probando alternativa'
            for i in range(40)
        ]
        deduped = _deduplicate_log_lines('\n'.join(lines), max_chars=4000)
        self.assertIn('fallback a Azure (gpt-5.6-luna)', deduped)
        self.assertIn('(x40)', deduped)

    def test_heart_can_inspect_core_source_via_senses_before_final_diagnosis(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'control.sqlite3'
            eyes = CoreEyes(tmp)
            senses = MagicMock()
            senses.listen.return_value = {}
            senses.observe.side_effect = lambda rid, reason='': eyes.observe(rid, reason)
            hand = MagicMock()
            hand.catalog.active.return_value = []
            hand.manager = None
            llm = MagicMock()
            llm.generate_content.side_effect = [
                json.dumps({
                    'cause_code': 'core_fault',
                    'root_cause': 'Necesito inspeccionar el fallback Azure en llm_gateway.py',
                    'corrective_instruction': '',
                    'inspect_source': 'source_search:_azure_fallback_chain',
                    'steps': [],
                }),
                json.dumps({
                    'cause_code': 'core_fault',
                    'root_cause': 'Verificado en app/voice/gateway/llm_gateway.py: _azure_fallback_chain activo.',
                    'corrective_instruction': 'Mantener _azure_fallback_chain actualizado con el catálogo.',
                    'inspect_source': None,
                    'steps': [],
                }),
            ]
            hand.llm = llm
            rec = Recovery(db, senses, hand, MagicMock())
            res = rec._llm_analyze_incident(
                {'user_request': 'revisa fallback azure', 'core_logs': {'text': 'fallback a Azure'}},
                [{'code': 'task_failure'}],
                latest_task={'id': 'task_' + '1' * 32, 'request': 'revisa fallback azure'},
            )
            self.assertIsNotNone(res)
            self.assertIn('llm_gateway.py', res['root_cause'])
            senses.observe.assert_called_once()


if __name__ == '__main__':
    unittest.main()
