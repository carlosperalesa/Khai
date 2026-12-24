"""Tests for the deep learning & memory consolidation cycle: Dreams -> Pixy -> MEMORY.md / Mind / Hand / Heart."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.dreams.dreams import Dreams
from app.mind.memory import MemoryEngine
from app.mind.mind import Mind
from app.pixy.pixy import PixyMind
from app.pixy.rules import Rules
from app.hand.hand import Hand
from app.heart.recovery import Recovery


class DeepLearningCycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = self.root / 'control.sqlite3'
        self.memory = MemoryEngine(str(self.root / 'mind'), db_path=self.db)
        self.rules = Rules(self.db)
        self.events = MagicMock()

    def tearDown(self):
        self.tmp.cleanup()

    def test_distillation_semantic_deduplication_and_evidence_refs(self):
        llm = MagicMock()
        dreams = Dreams(self.db, self.rules, self.events, memory=self.memory, llm=llm)

        task1 = {
            'id': 'task_11111111111111111111111111111111',
            'execution_id': 'run_111',
            'request': 'Consulta datos en acme_api',
            'requested_provider': 'acme_api',
            'version_id': 'ver_001',
        }
        res1 = dreams.record_failure(task1, 'execution', {'stderr': 'XMLParseError: expected JSON'})
        self.assertIsNotNone(res1)
        self.assertEqual(res1['status'], 'factual_active')
        self.assertEqual(res1['occurrences'], 1)
        self.assertFalse(res1['deduplicated'])
        self.assertEqual(res1['evidence_refs'][0]['task_id'], task1['id'])

        # Second similar failure should deduplicate, merge evidence_refs, and promote to 'proposed'
        task2 = {
            'id': 'task_22222222222222222222222222222222',
            'execution_id': 'run_222',
            'request': 'Consulta datos en acme_api otra vez',
            'requested_provider': 'acme_api',
            'version_id': 'ver_002',
        }
        res2 = dreams.record_failure(task2, 'execution', {'stderr': 'XMLParseError: expected JSON'})
        self.assertTrue(res2['deduplicated'])
        self.assertEqual(res2['lesson_id'], res1['lesson_id'])
        self.assertEqual(res2['occurrences'], 2)
        self.assertEqual(res2['status'], 'proposed')
        self.assertEqual(len(res2['evidence_refs']), 2)

        # Automatic failure recording stays deterministic; the LLM is reserved for /dream.
        all_lessons = dreams.list_lessons()
        self.assertEqual(len(all_lessons), 1)
        llm.generate_content.assert_not_called()
        search_res = self.memory.search_memory('acme_api XMLParseError')
        self.assertTrue(any('XMLParseError: expected JSON' in ep['summary'] for ep in search_res['episodes']))

    def test_recovery_distillation_and_sleep_consolidation(self):
        dreams = Dreams(self.db, self.rules, self.events, memory=self.memory, llm=None)
        case = {
            'case_id': 'case-20261223aabbccdd',
            'state': 'RECOVERED',
            'task_id': 'task_33333333333333333333333333333333',
            'question': 'Reparar skill de reportes',
            'diagnosis': {'findings': [{'code': 'syntax_or_code', 'detail': 'El endpoint devuelve lista en campo items'}]},
            'plan': {'target': 'task', 'corrective_instruction': 'Iterar sobre payload.get("items", []) en lugar de la raíz'},
            'verification': {'verified_success': True},
        }
        task = {
            'id': 'task_33333333333333333333333333333333',
            'request': 'Generar reporte de servicio externo',
            'requested_provider': 'reports_svc',
        }
        distilled = dreams.record_recovery(case, task=task)
        self.assertIsNotNone(distilled)
        self.assertEqual(distilled['status'], 'proposed')
        self.assertEqual(distilled['evidence_refs'][0]['case_id'], case['case_id'])

        cycle = dreams.consolidate_sleep(max_episodes=20, limit_proposals=5)
        self.assertGreaterEqual(len(cycle['proposals']), 1)
        self.assertEqual(cycle['proposals'][0]['lesson_id'], distilled['lesson_id'])

    def test_pixy_governance_approve_edit_rollback_and_forget(self):
        llm = MagicMock()
        dreams = Dreams(self.db, self.rules, self.events, memory=self.memory, llm=None)
        distilled = dreams.distill_experience(
            event_type='failure',
            task={'id': 'task_44444444444444444444444444444444', 'requested_provider': 'calendar_svc'},
            stage='execution',
            outcome='failure',
            evidence={'error': 'HTTP 400: timezone parameter must be IANA format'},
        )
        self.assertIsNotNone(distilled)
        lid = distilled['lesson_id']

        # Unauthorized approval must fail
        with self.assertRaises(PermissionError):
            dreams.approve_lesson(lid, authorized_by='user:direct')

        mgr = SimpleNamespace(
            memory=self.memory, identity=None, llm=llm, telegram=MagicMock(),
            control_db=self.db, audit_db=self.db, events=self.events, journal=None,
            authorizations=None, coordinator=None, rules=self.rules, dreams=dreams,
            pixy_services=None, oauth=None, hand=None,
        )
        pixy = PixyMind(mgr)

        # 1. SHOW_LEARNINGS
        llm.generate_content.return_value = json.dumps({'action': 'SHOW_LEARNINGS', 'reply': ''})
        report = pixy.direct_response('¿qué has aprendido últimamente?', source='telegram:10')
        self.assertIn(lid, report)
        self.assertIn('task_44444444444444444444444444444444', report)

        # 2. PROPOSE_APPROVE_LEARNING -> y -> writes to MEMORY.md and activates rule
        llm.generate_content.return_value = json.dumps({'action': 'PROPOSE_APPROVE_LEARNING', 'target_id': lid, 'reply': ''})
        prop = pixy.direct_response(f'aprueba la lección {lid}', source='telegram:11')
        self.assertIn("Responde 'y'", prop)
        approved_msg = pixy.direct_response('y', source='telegram:12')
        self.assertIn('aprobados y consolidados', approved_msg.lower())
        self.assertIn(lid, self.memory.curated.read('MEMORY'))
        self.assertEqual(len(self.rules.active()), 1)

        # 3. PROPOSE_EDIT_LEARNING -> y -> updates lesson and MEMORY.md
        llm.generate_content.return_value = json.dumps({
            'action': 'PROPOSE_EDIT_LEARNING',
            'target_id': lid,
            'content': 'En calendar_svc enviar siempre timezone en formato IANA como America/Santiago.',
            'reply': '',
        })
        edit_prop = pixy.direct_response(f'corrige {lid}', source='telegram:13')
        self.assertIn("Responde 'y'", edit_prop)
        edit_done = pixy.direct_response('y', source='telegram:14')
        self.assertIn('America/Santiago', edit_done)
        self.assertIn('America/Santiago', self.memory.curated.read('MEMORY'))

        # 4. ROLLBACK_LEARNING -> y -> reverts MEMORY.md and rolls back rule
        llm.generate_content.return_value = json.dumps({'action': 'ROLLBACK_LEARNING', 'target_id': lid, 'reply': ''})
        rb_prop = pixy.direct_response(f'revierte {lid}', source='telegram:15')
        self.assertIn("Responde 'y'", rb_prop)
        rb_done = pixy.direct_response('y', source='telegram:16')
        self.assertIn('revertido', rb_done.lower())
        self.assertEqual(dreams.get_lesson(lid)['status'], 'rolled_back')
        self.assertEqual(len(self.rules.active()), 0)

    def test_selective_injection_in_mind_hand_and_heart(self):
        dreams = Dreams(self.db, self.rules, self.events, memory=self.memory, llm=None)
        res = dreams.distill_experience(
            event_type='failure',
            task={'id': 'task_55555555555555555555555555555555', 'requested_provider': 'meteo_svc', 'skill_name': 'meteo-fetch'},
            stage='execution',
            outcome='failure',
            evidence={'error': 'HTTP 401: usar header x-api-key y endpoint /v2/forecast'},
        )
        self.assertIsNotNone(res)

        # 1. Mind injects relevant learnings into system instruction AND can inspect_senses('dreams')
        captured_prompts = []
        mind_llm = MagicMock()
        def _fake_mind(prompt, **kwargs):
            captured_prompts.append(kwargs.get('system_instruction', ''))
            return json.dumps({'reply': 'Entendido, usaré ese endpoint.', 'tool_calls': [], 'preference_updates': []})
        mind_llm.generate_content.side_effect = _fake_mind
        mind = Mind(mind_llm, self.memory, dreams=dreams, senses_provider=lambda r: dreams.learning_overview() if r == 'dreams' else {})
        mind.process_message('Consulta el pronóstico en meteo_svc', persist=False)
        self.assertTrue(captured_prompts)
        self.assertIn('x-api-key', captured_prompts[0])
        self.assertIn('meteo_svc', captured_prompts[0])

        # 2. Hand._episode_context retrieves technical lesson for the provider and filters legacy boilerplate
        self.memory.record_episode('task_old', None, 'Consulta meteo_svc', 'failure', 'goal_assessment',
                                   'Fallo técnico en goal_assessment; evidencia conservada para Heart.', {})
        hand = Hand(self.root / 'hand', pixy=MagicMock(), events=self.events, llm=MagicMock(), db_path=self.db)
        hand.manager = SimpleNamespace(dreams=dreams, memory=self.memory)
        ctx = hand._episode_context('Consulta pronostico meteo_svc', task={'requested_provider': 'meteo_svc'})
        self.assertTrue(any(item.get('kind') == 'technical_lesson' and 'x-api-key' in item.get('lesson', '') for item in ctx))
        self.assertFalse(any('evidencia conservada para Heart' in str(item.get('summary', '')) for item in ctx))

        # 3. Heart._llm_analyze_incident injects prior technical lessons from Dreams
        heart_llm = MagicMock()
        heart_prompts = []
        def _fake_heart(prompt, **kwargs):
            heart_prompts.append(prompt)
            return json.dumps({'cause_code': 'syntax_or_code', 'root_cause': 'header incorrecto', 'corrective_instruction': 'usar x-api-key', 'steps': []})
        heart_llm.generate_content.side_effect = _fake_heart
        hand.llm = heart_llm
        rec = Recovery(self.db, senses=MagicMock(), hand=hand, authorizations=MagicMock(), events=self.events)
        rec.dreams = dreams
        task = {'id': 'task_66666666666666666666666666666666', 'request': 'Consulta meteo_svc', 'requested_provider': 'meteo_svc', 'error': 'HTTP 401'}
        rec._llm_analyze_incident({'user_request': 'repara meteo_svc', 'core_logs': {'text': 'HTTP 401'}}, [{'code': 'syntax_or_code'}], latest_task=task)
        self.assertTrue(heart_prompts)
        self.assertIn('Lecciones técnicas previas registradas en Dreams', heart_prompts[0])
        self.assertIn('x-api-key', heart_prompts[0])


if __name__ == '__main__':
    unittest.main()
