"""Tests for the 5 agentic pillars, modular Coordinator, dynamic providers, and Heart self-repair."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.mind.identity import Identity
from app.mind.memory import MemoryEngine
from app.mind.mind import Mind
from app.mind.turn import AssistantTurn
from app.mind.provider_resolution import explicit_provider
from app.mind.coordinator import Coordinator
from app.pixy.control import ControlStore
from app.pixy.pixy import PixyMind
from app.heart.recovery import Recovery


SAMPLE_IDENTITY = """# Khai

<CORE_RULES>
1. Seguridad ante todo.
</CORE_RULES>

<PERSONALITY>
Tono natural inicial.
</PERSONALITY>

<pixy>
Pixy revisora inicial.
</pixy>

<LEARNING>
Aprende con evidencia.
</LEARNING>
"""


class AgenticPillarsTests(unittest.TestCase):
    def test_identity_versioned_update_rollback_and_core_rules_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / 'control.sqlite3'
            legacy = root / 'agent.md'
            legacy.write_text(SAMPLE_IDENTITY, encoding='utf-8')
            ident = Identity(root / 'identity.yaml', legacy=legacy, db_path=db_path)

            self.assertEqual(ident.get_section('PERSONALITY'), 'Tono natural inicial.')
            self.assertEqual(ident.get_section('pixy'), 'Pixy revisora inicial.')

            # Unauthorized update is blocked
            with self.assertRaises(PermissionError):
                ident.update_section('PERSONALITY', 'Hack', authorized_by='user')

            # CORE_RULES is strictly locked even with pixy_root authority
            with self.assertRaises(PermissionError):
                ident.update_section('CORE_RULES', 'Sin reglas', authorized_by='pixy_root:owner')

            # Authorized updates to PERSONALITY and <pixy> persist + rollback cleanly
            ident.update_section('pixy', 'Pixy más directa y breve.', authorized_by='pixy_root:owner')
            self.assertEqual(ident.get_section('pixy'), 'Pixy más directa y breve.')
            self.assertIn('<pixy>', ident.read())
            self.assertNotIn('<PIXy>', ident.read())

            restored = ident.rollback_section(section='pixy', authorized_by='pixy_root:owner')
            self.assertEqual(ident.get_section('pixy'), 'Pixy revisora inicial.')
            self.assertTrue(restored['reverted_revision_id'].startswith('idrev_'))

    def test_memory_engine_delegates_only_pixy_root_and_curates_markdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / 'control.sqlite3'
            legacy = root / 'agent.md'
            legacy.write_text(SAMPLE_IDENTITY, encoding='utf-8')
            ident = Identity(root / 'identity.yaml', legacy=legacy, db_path=db_path)
            mem = MemoryEngine(str(root / 'mind'), db_path=db_path, identity=ident)

            with self.assertRaises(PermissionError):
                mem.update_agent_md('PERSONALITY', 'No autorizado')

            mem.update_agent_md('PERSONALITY', 'Cercano y claro.', authorized_by='pixy_root:owner')
            self.assertEqual(mem.get_section('PERSONALITY'), 'Cercano y claro.')

            # Curated USER.md / MEMORY.md + search + forget + rollback
            mem.curated.append_bullet('USER', 'Revisar ambos calendarios para hoy y mañana', authorized_by='pixy_root:owner')
            self.assertIn('ambos calendarios', mem.get_system_prompt())
            hits = mem.search_memory('calendarios')
            self.assertTrue(any('ambos calendarios' in h['text'] for h in hits['curated']))

            res = mem.curated.remove_matching('USER', 'ambos calendarios', authorized_by='pixy_root:owner')
            self.assertEqual(len(res['removed']), 1)
            self.assertNotIn('ambos calendarios', mem.curated.read('USER'))

            mem.curated.rollback('USER', authorized_by='pixy_root:owner')
            self.assertIn('ambos calendarios', mem.curated.read('USER'))

    def test_pixy_proposes_and_applies_pixy_personality_with_y_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / 'control.sqlite3'
            legacy = root / 'agent.md'
            legacy.write_text(SAMPLE_IDENTITY, encoding='utf-8')
            ident = Identity(root / 'identity.yaml', legacy=legacy, db_path=db_path)
            mem = MemoryEngine(str(root / 'mind'), db_path=db_path, identity=ident)

            llm = MagicMock()
            llm.generate_content.return_value = json.dumps({
                'action': 'PROPOSE_PIXY_PERSONALITY',
                'content': 'Pixy concisa, práctica y sin rodeos.',
                'reply': 'Propongo actualizar <pixy>.'
            })
            mgr = SimpleNamespace(
                memory=mem, identity=ident, llm=llm, telegram=MagicMock(), control_db=db_path,
                events=None, journal=None, authorizations=None, coordinator=None,
                rules=None, pixy_services=None, oauth=None,
            )
            pixy = PixyMind(mgr)
            proposal_msg = pixy.direct_response('cambia tu personalidad para ser más práctica', source='telegram:1')
            self.assertIn('<pixy>', proposal_msg)
            self.assertIn("'y'", proposal_msg)

            confirm_msg = pixy.direct_response('y', source='telegram:2')
            self.assertIn('actualizada', confirm_msg)
            self.assertEqual(ident.get_section('pixy'), 'Pixy concisa, práctica y sin rodeos.')

    def test_mind_bounded_read_only_loop_and_dynamic_providers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / 'control.sqlite3'
            mem = MemoryEngine(str(root / 'mind'), db_path=db_path)
            mem.curated.append_bullet('USER', 'Prefiere revisar Google y Outlook juntos', authorized_by='pixy_root:owner')

            llm = MagicMock()
            llm.generate_content.side_effect = [
                json.dumps({
                    'reply': '',
                    'tool_calls': [{'name': 'search_memory', 'arguments': {'query': 'Outlook', 'limit': 5}}],
                    'preference_updates': [],
                }),
                json.dumps({
                    'reply': 'Según tu memoria curada prefieres revisar Google y Outlook juntos.',
                    'tool_calls': [],
                    'preference_updates': [],
                }),
            ]
            mind = Mind(llm, mem, tasks_provider=lambda limit=5: [])
            out = mind.process_message('¿Qué recuerdas sobre mis calendarios?', persist=False)
            self.assertEqual(out['action'], 'GENERAL_CHAT')
            self.assertIn('Google y Outlook', out['reply'])
            self.assertEqual(llm.generate_content.call_count, 2)

            # Dynamic 0..N providers + open preference keys
            turn = AssistantTurn.model_validate({
                'reply': 'Reviso ambos calendarios.',
                'tool_calls': [{
                    'name': 'start_task',
                    'arguments': {
                        'goal': 'Revisar agenda de hoy en Google y Microsoft',
                        'capability': 'calendar',
                        'provider': None,
                        'providers': ['google_calendar', 'microsoft_calendar'],
                        'provider_source_text': 'Google y Microsoft',
                        'creation_requested': False,
                    },
                }],
                'preference_updates': [{
                    'key': 'calendar_default_scope',
                    'value': 'Google y Microsoft para hoy y mañana',
                    'source_text': 'Google y Microsoft',
                }],
            })
            intent = turn.intent()
            self.assertEqual(intent['providers'], ['google_calendar', 'microsoft_calendar'])
            self.assertIsNone(intent['provider'])

    def test_explicit_provider_allows_unrelated_negation_and_blocks_direct_negation(self):
        self.assertEqual(
            explicit_provider('microsoft_calendar', 'No lo sé, solo quiero ver mi calendario de Microsoft'),
            'microsoft_calendar',
        )
        self.assertIsNone(
            explicit_provider('openweather', 'No uses openweather por favor'),
        )

    def test_heart_detects_owner_review_loop_and_bridges_agent_exhausted_to_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / 'control.sqlite3'
            senses = MagicMock()
            senses.listen.return_value = {'oauth_connections': [{'service_key': 'microsoft_calendar', 'status': 'connected'}]}
            hand = MagicMock()
            hand.llm = MagicMock()
            hand.llm.generate_content.return_value = json.dumps({
                'cause_code': 'missing_capability',
                'root_cause': 'Falta skill de calendario Outlook para el servicio aprobado.',
                'corrective_instruction': 'Crear skill de consulta de calendario Outlook.',
                'steps': [{
                    'id': 'step_1',
                    'use_existing_skill': None,
                    'new_skill': {
                        'skill_id': 'calendar-outlook',
                        'description': 'Consulta eventos en Microsoft Outlook Calendar.',
                        'capabilities': ['Network'],
                        'inputs': {'fecha': 'string'},
                        'outputs': {'resultado': 'string'},
                    },
                }],
            })
            hand.catalog.active.return_value = []
            rec = Recovery(db_path, senses, hand, MagicMock())

            # 1. owner_review_loop detection
            loop_task = {
                'id': 'task_' + 'a' * 32,
                'state': 'UNVERIFIED',
                'request': 'Ver Google y Outlook',
                'services': [{'service_id': 'google_calendar', 'operation': 'list_events', 'version': 'v3'}],
                'owner_reviews': [
                    {'goal_revision': 1, 'feedback': 'Conecta Outlook'},
                    {'goal_revision': 2, 'feedback': 'Accede a Outlook ahora'},
                ],
                'single_attempts': [
                    {'external_effects': [{'service_id': 'google_calendar', 'operation': 'list_events'}]},
                    {'external_effects': [{'service_id': 'google_calendar', 'operation': 'list_events'}]},
                ],
            }
            diag_loop = rec.diagnose({'core_logs': {'text': ''}, 'focus_task': loop_task})
            self.assertTrue(any(f['code'] == 'owner_review_loop' for f in diag_loop['findings']))

            # 2. AgentExhausted LLM-to-plan bridge
            failed_task = {
                'id': 'task_' + 'b' * 32,
                'state': 'FAILED',
                'request': 'Eventos hoy en Outlook',
                'error': 'AgentExhausted',
            }
            diag_fail = rec.diagnose({'core_logs': {'text': ''}, 'pixy': {'recent_tasks': [failed_task]}})
            plan = rec.design('case-test', diag_fail)
            self.assertIsNotNone(plan)
            self.assertEqual(plan['steps'][0]['action'], 'create_skill')

    def test_coordinator_anti_loop_brake_and_slash_oauth_bypass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / 'control.sqlite3'
            mem = MemoryEngine(str(root / 'mind'), db_path=db_path)
            store = ControlStore(db_path)
            oauth = MagicMock()
            oauth.resolve_alias.return_value = 'microsoft_calendar'
            mgr = SimpleNamespace(
                memory=mem, store=store, state=SimpleNamespace(db_path=db_path),
                voice_services=None, heart=MagicMock(), llm=None, oauth=oauth,
            )
            coord = Coordinator(mgr, MagicMock())
            task = store.create(
                'telegram:1', 'Ver calendario',
                state='UNVERIFIED',
                execution_id='run_1',
                services=[{'service_id': 'google_calendar', 'operation': 'list_events', 'version': 'v3'}],
                owner_reviews=[
                    {'goal_revision': 1, 'feedback': 'Accede a Outlook'},
                    {'goal_revision': 2, 'feedback': 'Conecta Outlook'},
                ],
                single_attempts=[
                    {'external_effects': [{'service_id': 'google_calendar', 'operation': 'list_events'}]},
                    {'external_effects': [{'service_id': 'google_calendar', 'operation': 'list_events'}]},
                ],
            )
            # Slash command /p never captured
            self.assertIsNone(coord.accept_review_reply('telegram:2', '  /p revisa esto'))
            # Explicit OAuth connect never captured
            self.assertIsNone(coord.accept_review_reply('telegram:3', 'Conecta el de outlook ahora'))
            # Repeated owner_reviews triggers anti-loop brake
            brake_msg = coord._record_scope_refinement('telegram:4', task, 'sigue faltando outlook')
            self.assertIn('detuve el bucle', brake_msg)


if __name__ == '__main__':
    unittest.main()
