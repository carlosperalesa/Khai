"""E2E regression tests for real production Pixy -> Heart context handoff & repair failures."""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.heart.recovery import Recovery
from app.mind.conversation import current_turn
from app.mind.coordinator import Coordinator
from app.mind.memory import MemoryEngine
from app.mind.recovery_attempt import build_attempt
from app.pixy.authorization import AuthorizationStore
from app.pixy.control import ControlStore
from app.pixy.pixy import PixyMind
from app.pixy.rules import Rules


def _build_env(tmp_path, heart_llm_reply):
    db_path = tmp_path / 'control.sqlite3'
    mem = MemoryEngine(data_dir=str(tmp_path), db_path=str(db_path))
    store = ControlStore(str(db_path))
    auths = AuthorizationStore(str(db_path))
    llm = MagicMock()
    llm.generate_content.return_value = json.dumps(heart_llm_reply)
    hand = MagicMock()
    hand.llm = llm
    hand.catalog.active.return_value = [{'skill_id': 'current-weather-openweather'}]
    senses = MagicMock()
    senses.listen.return_value = {
        'oauth_connections': [{'service_key': 'microsoft_calendar', 'status': 'connected'}],
        'active_skills': [{'skill_id': 'current-weather-openweather'}],
    }

    def _evidence(reason, phase, resources=None):
        return {
            'storage': {
                'vitals': {'status': 'ok', 'ram_percent': 30, 'disk_free': 10 * 1024 ** 3},
                'integrity': {'status': 'ok', 'databases': {'control.sqlite3': 'ok'}},
            },
            'container_core': {'running': True, 'oom_killed': False},
            'container_proxy': {'running': True, 'scheduler_age': 1},
            'core_logs': {'text': ''},
            'pixy': {'recent_tasks': store.all()},
        }

    senses.evidence.side_effect = _evidence
    recovery = Recovery(str(db_path), senses, hand, auths)
    heart = SimpleNamespace(recovery=recovery)
    mgr = SimpleNamespace(
        memory=mem,
        identity=mem.identity,
        store=store,
        coordinator_control=store,
        state=SimpleNamespace(db_path=str(db_path)),
        data_dir=str(tmp_path),
        control_db=str(db_path),
        llm=llm,
        telegram=SimpleNamespace(user_id='owner', send_message=MagicMock()),
        runtime=MagicMock(),
        hand=hand,
        heart=heart,
        senses=senses,
        audit_db=str(db_path),
        authorizations=auths,
        rules=Rules(str(db_path)),
    )
    mgr.pixy = PixyMind(mgr)
    coord = Coordinator(mgr)
    mgr.coordinator = coord
    recovery.coordinator = coord
    return mgr, coord, recovery, llm


def test_real_case_1_goal_assessment_cognitive_fault_produces_repair_plan(tmp_path):
    """Reproduces case-202612224e5b2a40: skill returned 'No pude consultar Outlook' with rc=0."""
    mgr, coord, recovery, llm = _build_env(tmp_path, {
        'cause_code': 'cognitive_discrepancy',
        'root_cause': 'La skill calendar-microsoft-calendar falló al invocar graph.microsoft.com y devolvió mensaje de error.',
        'corrective_instruction': 'Corregir el formato de parámetros y zona horaria America/Santiago en calendar-microsoft-calendar.',
        'steps': [{
            'id': 'paso_1',
            'use_existing_skill': None,
            'new_skill': {
                'skill_id': 'calendar-microsoft-calendar',
                'description': 'Consulta eventos en Microsoft Outlook Calendar con zona America/Santiago.',
                'capabilities': ['Network'],
                'inputs': {'fecha': 'string'},
                'outputs': {'resultado': 'string'},
            },
        }],
    })
    try:
        task = coord.store.create(
            'tg:outlook-1',
            'Consulta mis eventos de hoy en Outlook con microsoft_calendar, hora America/Santiago',
            state='DIAGNOSING',
            kind='objective',
            skill_name='calendar-microsoft-calendar',
            version_id='5f0d48fc7f624df39786eead798b9e5a',
            artifact_hash='4' * 64,
            skill_artifact_hash='4' * 64,
            execution_id='run_' + 'a' * 32,
            result={
                'status': 'finished',
                'returncode': 0,
                'stdout': '{"resultado": "No pude consultar Outlook en este momento."}\n',
                'stderr': '',
            },
        )
        # Exact payload sent by _check_goal_result in recipes_mixin.py:259
        case = recovery.open_incident_case(task, {
            'status': 'cognitive_fault',
            'cause_code': 'cognitive_discrepancy',
            'error': 'El proceso terminó, pero su salida indica que no pudo consultar Outlook.',
            'feedback': {'reason': 'No pudo consultar Outlook.'},
        })
        assert case['cause_code'] == 'cognitive_discrepancy'
        assert case['state'] == 'SOLUTION_PROPOSED'
        assert case['plan'] is not None
        assert case['plan']['steps'][0]['action'] == 'evolve_skill'
        # Verify LLM received actual stdout from task['result']
        prompt_sent = llm.generate_content.call_args[0][0]
        assert 'No pude consultar Outlook' in prompt_sent
    finally:
        coord._llm_executor.shutdown(wait=True)
        coord._mailbox_executor.shutdown(wait=True)


def test_real_case_2_pixy_directs_context_to_heart_and_requests_yn(tmp_path):
    """Reproduces case-20261222a1d5f3f7: '/p dale los datos a heart y solucionalo' after AgentExhausted."""
    mgr, coord, recovery, llm = _build_env(tmp_path, {
        'cause_code': 'missing_capability',
        'root_cause': 'Falta la skill para Outlook Calendar; Microsoft Calendar está conectado.',
        'corrective_instruction': 'Crear skill calendar-outlook usando microsoft_calendar.',
        'steps': [{
            'id': 'paso_1',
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
    try:
        sid = coord.conversations.session('owner', 'owner')
        coord.conversations.begin('tg:10', 'tr-10', 'Consulta mis eventos de hoy en Outlook', 'owner', 'owner')
        failed = coord.store.create(
            'tg:10',
            'Consultar los eventos de hoy en el calendario de Outlook',
            state='FAILED',
            kind='objective',
            conversation_id=sid,
            error='AgentExhausted',
        )
        turn = coord.conversations.begin('tg:11', 'tr-11', '/p dale los datos a heart y solucionalo', 'owner', 'owner')
        tok = current_turn.set(turn)
        try:
            reply = mgr.pixy.direct_response('dale los datos a heart y solucionalo', source='tg:11')
        finally:
            current_turn.reset(tok)

        assert 'apruebas: y/n' in reply
        assert 'remite a Heart' not in reply
        prompt_sent = llm.generate_content.call_args[0][0]
        assert 'dale los datos a heart y solucionalo' in prompt_sent
        assert 'Consulta mis eventos de hoy en Outlook' in prompt_sent
        assert failed['id'] in prompt_sent
    finally:
        coord._llm_executor.shutdown(wait=True)
        coord._mailbox_executor.shutdown(wait=True)


def test_real_case_3_stalled_waiting_creation_approval_repair_plan_is_executable(tmp_path):
    """Reproduces case-2026122247be46be: '/p por que khai no usa la skill que ya tiene? Corrige'."""
    mgr, coord, recovery, llm = _build_env(tmp_path, {
        'cause_code': 'missing_capability',
        'root_cause': 'La tarea quedó en WAITING_CREATION_APPROVAL porque la skill existente no cubre pronóstico futuro.',
        'corrective_instruction': 'Crear skill de pronóstico openweather reutilizando la API aprobada.',
        'steps': [{
            'id': 'paso_1',
            'use_existing_skill': None,
            'new_skill': {
                'skill_id': 'forecast-openweather',
                'description': 'Pronóstico del clima en Celsius con OpenWeather.',
                'capabilities': ['Network'],
                'inputs': {'city': 'string'},
                'outputs': {'resultado': 'string'},
            },
        }],
    })
    try:
        sid = coord.conversations.session('owner', 'owner')
        coord.store.create(
            'tg:20',
            'Consultar el pronóstico del tiempo de mañana para Santiago en Celsius',
            state='WAITING_CREATION_APPROVAL',
            kind='objective',
            conversation_id=sid,
        )
        turn = coord.conversations.begin('tg:21', 'tr-21', '/p por que khai no usa la skill que ya tiene? Corrige', 'owner', 'owner')
        tok = current_turn.set(turn)
        try:
            reply = mgr.pixy.direct_response('por que khai no usa la skill que ya tiene? Corrige', source='tg:21')
        finally:
            current_turn.reset(tok)

        assert 'apruebas: y/n' in reply
        assert 'conversation_evidence_insufficient' not in reply
        cases = recovery.recent(1)
        assert cases[0]['plan'] is not None
        # Ensure build_attempt accepts the generated plan cleanly (new task_id, exists=False)
        order = {
            'header': {
                'case_id': cases[0]['case_id'],
                'order_id': 'order_1',
                'authorization_id': 'auth_1',
            },
            'plan': cases[0]['plan'],
        }
        new_task = build_attempt(None, order)
        assert new_task['state'] == 'ROUTING'
        assert len(new_task['recovery_plan_steps']) == 1
    finally:
        coord._llm_executor.shutdown(wait=True)
        coord._mailbox_executor.shutdown(wait=True)
