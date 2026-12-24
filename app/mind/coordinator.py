"""Coordinator shell: composes conversation, replies, recipes, and state machine mixins."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import logging
import os
import queue
import secrets
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit
import re
import requests

from app.pixy.budget import current_budget, current_goal_revision, current_question_revision, StaleGoalRevision
from app.mind.conversation import ConversationStore, ReplyResult, current_turn
from app.pixy.control import ControlStore, InstanceLock, BudgetExceeded, TERMINAL, INITIAL_TASK_BUDGET
from app.voice.runtime.contract import digest, manifest_from_request, proxy_url, proxy_headers, skill_metadata
from app.voice.runtime.dependencies import DependencyPreparationError
from app.mind.verifier import verify_result
from app.mind.recipe import RevisionPlanner, step_params, step_output
from app.mind.result_presenter import present_recipe
from app.hand.skill_spec import validate_recipe
from app.hand.agent_loop import AgentExhausted
from app.dreams.dreams import Dreams
from app.mind.requirements import RequirementsPlanner
from app.mind.skill_selector import validate_params
from app.kernel.tracing import trace_scope, get_trace_id, new_trace_id
from app.pixy.skill_approvals import scope_for
from app.voice.runtime.docker_runtime import DockerRuntime as ProxyClient
from app.mind.coordination import (
    _typing_loop,
    normalize_manifest,
    _humanize_missing_question,
    humanize_worker_output,
    ConversationCoordinationMixin,
    ReplyCoordinationMixin,
    RecipeAndControlMixin,
    StateMachineMixin,
)

logger = logging.getLogger(__name__)


class Coordinator(
    ConversationCoordinationMixin,
    ReplyCoordinationMixin,
    RecipeAndControlMixin,
    StateMachineMixin,
):
    def __init__(self, manager, proxy=None):
        self.manager = manager
        self.store = getattr(manager, 'coordinator_control', None) or ControlStore(
            manager.state.db_path, getattr(manager,'events',None))
        self.learning = getattr(manager, "dreams", None) or Dreams(
            self.store.db_path, getattr(manager, 'rules', None), getattr(manager, 'events', None),
            memory=getattr(manager, 'memory', None))
        self.proxy = proxy or manager.runtime
        data_dir = getattr(manager, "data_dir", None)
        self.root = Path(data_dir) if data_dir is not None else Path(manager.state.db_path).parent
        self.lock = InstanceLock(self.root / 'coordinator.lock')
        self.stopping = False
        configured = int(os.getenv('KHAI_LLM_CONCURRENCY', '2'))
        self.llm_concurrency = max(1, min(4, configured))
        self._llm_executor = ThreadPoolExecutor(max_workers=self.llm_concurrency,
                                                thread_name_prefix='khai-llm')
        self._mailbox_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='khai-mailbox')
        self._llm_jobs = {}
        self._mailbox_job = None
        self._notifications = queue.Queue()
        self.requirements = RequirementsPlanner(getattr(manager, 'llm', None))
        self.revision_planner = RevisionPlanner(getattr(manager, 'llm', None))
        raw_db = getattr(manager, 'control_db', None)
        if not isinstance(raw_db, (str, Path)):
            raw_db = None
        session_db = (raw_db or getattr(self.store, 'db_path', None)
                      or getattr(getattr(manager, 'state', None), 'db_path', None))
        if not isinstance(session_db, (str, Path)):
            session_db = ':memory:' 
        self.conversations = ConversationStore(session_db)
        self.journal = self.conversations.journal
        mailbox = getattr(manager, 'voice_mailbox', None)
        if mailbox is not None:
            mailbox.on_delivered = self._notification_delivered
        if hasattr(manager, 'llm') and hasattr(manager.llm, '_gateway'):
            manager.llm._gateway.notifier = self.notify

    def notify(self, text, buttons=None, message_thread_id=None, chat_id=None):
        if not text or not str(text).strip():
            return
        cleaned = str(text).strip()
        cleaned = re.sub(r'^(task_[a-f0-9]{32}|run_[a-f0-9]{32}|auth_[a-f0-9]{32}|case-[a-f0-9]{16,32}|transition_[a-f0-9]{32}|req_[a-zA-Z0-9_-]+):\s*', '', cleaned)
        cleaned = re.sub(r'\btask_[a-f0-9]{32}\b', 'la tarea', cleaned)
        cleaned = re.sub(r'\bcase-[a-f0-9]{16,32}\b', 'el caso', cleaned)
        cleaned = re.sub(r'\bauth_[a-f0-9]{32}\b', 'la autorización', cleaned)
        cleaned = re.sub(r'\btransition_[a-f0-9]{32}\b', '', cleaned)
        cleaned = re.sub(r'\b(?:sr|order|run)_[a-f0-9]{16,32}\b', '', cleaned)
        cleaned = re.sub(r'\s*Solicitud\s*\.?\s*$', '', cleaned)
        cleaned = re.sub(r'\s*\((syntax_or_code|unknown_contract|uncertain_execution|model_unavailable|schema_violation|execution_uncertain)\)', '', cleaned)
        cleaned = re.sub(r'\b[a-zA-Z0-9_-]+\.py\b', 'el módulo', cleaned)
        cleaned = cleaned.replace('plan médico de Heart', 'propuesta de recuperación')
        cleaned = re.sub(r'^(?:Paso\s+\d+:\s*)+', '', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'^(?:[a-zA-Z0-9_-]+\s+info:\s*)+', '', cleaned, flags=re.IGNORECASE)
        dolphin = getattr(self.manager, 'dolphin', None)
        if dolphin is not None and not cleaned.startswith('[Mode =') and not cleaned.startswith('[Modo '):
            banner = dolphin.consume_transition_banner(dolphin.get_active_mode())
            if isinstance(banner, str):
                cleaned = banner + cleaned
        context = current_turn.get() or {}
        goal = current_goal_revision.get()
        routing_task = self.store.get(goal[0]) if goal else None
        if goal and routing_task and routing_task.get('goal_revision', 0) != goal[1]:
            return
        task_id = ((routing_task.get('response_task_id') or goal[0]) if goal
                   else context.get('task_id'))
        task = self.store.get(task_id) if task_id else None
        sid = (task or {}).get('conversation_id') or context.get('conversation_id')
        metadata = {'conversation_id': sid, 'task_id': task_id,
                    'execution_id': (task or {}).get('execution_id'),
                    'trace_id': (task or {}).get('trace_id') or context.get('trace_id') or get_trace_id(),
                    'source': context.get('source') or (task or {}).get('source'),
                    'cycle_id': self.journal.current()}
        if not metadata['cycle_id'] and task:
            attempt = f"{task_id}:{task.get('attempt_number', 1)}:{task.get('goal_revision', 0)}"
            candidate = self.journal.cycle_id('task_attempt', attempt)
            if self.journal.get(candidate):
                metadata['cycle_id'] = candidate
        if buttons:
            metadata['buttons'] = buttons
        th_id = message_thread_id or context.get('thread_id') or context.get('message_thread_id')
        ch_id = chat_id or context.get('chat_id')
        if sid and (not th_id or not ch_id) and hasattr(self, 'conversations'):
            conv = self.conversations.get_conversation(sid)
            if conv:
                ch_id = ch_id or conv.get('chat_id')
                th_id = th_id or conv.get('thread_id')
        if th_id:
            metadata['message_thread_id'] = th_id
        if ch_id:
            metadata['chat_id'] = ch_id
        if sid:
            destination = self.conversations.get_conversation(sid)
            if destination and destination.get('status') == 'deleted':
                return
            kinds = {'WAITING_PROVIDER': 'provider', 'WAITING_SCOPE': 'scope', 'WAITING_INPUT_CONFIRMATION': 'inputs',
                     'WAITING_CREATION_APPROVAL': 'creation', 'WAITING_APPROVAL': 'execution',
                     'WAITING_SERVICE_APPROVAL': 'service', 'UNVERIFIED': 'review',
                     'WAITING_FEEDBACK': 'review', 'WAITING_EFFECT_DETAIL': 'effect_detail',
                     'WAITING_EFFECT_DECISION': 'effect_decision'}
            if task and task['state'] in kinds:
                metadata['question_id'] = self.conversations.question(
                    sid, kinds[task['state']], task_id, task['revision'], task['state'])
            elif task and task.get('recovery_authorization_id'):
                auth = self.manager.pixy.authorizations.get(task['recovery_authorization_id'])
                if auth and auth['status'] in {'pending', 'pending_delivery'}:
                    metadata['authorization_id'] = auth['authorization_id']
                    metadata['question_id'] = self.conversations.question(
                        sid, 'authorization', auth['authorization_id'], auth['plan_hash'], 'pending')
            elif context.get('source'):
                auths = (self.manager.pixy.authorizations.pending_all(include_undelivered=True)
                         if getattr(getattr(self.manager, 'pixy', None), 'authorizations', None) else [])
                for auth in reversed(auths):
                    if auth.get('requested_by') == context['source']:
                        metadata['authorization_id'] = auth['authorization_id']
                        metadata['question_id'] = self.conversations.question(
                            sid, 'authorization', auth['authorization_id'], auth['plan_hash'], 'pending')
                        break
        if metadata.get('question_id') and not metadata.get('buttons') and task and task['state'] in {
                'WAITING_CREATION_APPROVAL', 'WAITING_APPROVAL', 'WAITING_SERVICE_APPROVAL'}:
            qid = metadata['question_id']
            metadata['buttons'] = [[{'label': 'Sí', 'value': 'y ' + qid},
                                    {'label': 'No', 'value': 'n ' + qid}]]
        mailbox = getattr(self.manager, 'voice_mailbox', None)
        if mailbox is not None:
            delivery = mailbox.enqueue(cleaned, metadata=metadata)
            if metadata.get('question_id'):
                self.conversations.attach(metadata['question_id'], delivery)
            self._schedule_mailbox()
            return
        self._notifications.put((cleaned, metadata))
        self._schedule_mailbox()

    def _deliver_notifications(self):
        mailbox = getattr(self.manager, 'voice_mailbox', None)
        if mailbox is not None:
            try:
                def _do_send(text, meta=None):
                    kwargs = {'parse_mode': None}
                    if meta:
                        if meta.get('buttons'):
                            kwargs['buttons'] = meta['buttons']
                        if meta.get('message_thread_id'):
                            kwargs['message_thread_id'] = meta['message_thread_id']
                        if meta.get('chat_id'):
                            kwargs['chat_id'] = meta['chat_id']
                    return self.manager.telegram.send_message(text, **kwargs)

                while mailbox.deliver_one(_do_send):
                    pass
            except Exception:
                logger.warning('Entrega Telegram incierta; revisar outbox durable')
            return
        while True:
            try:
                text, metadata = self._notifications.get_nowait()
            except queue.Empty:
                return
            try:
                message_ids = []
                for offset in range(0, min(len(text), 64000), 3900):
                    kwargs = {'parse_mode': None}
                    if metadata.get('buttons'):
                        kwargs['buttons'] = metadata['buttons']
                    if metadata.get('message_thread_id'):
                        kwargs['message_thread_id'] = metadata['message_thread_id']
                    if metadata.get('chat_id'):
                        kwargs['chat_id'] = metadata['chat_id']
                    receipt = self.manager.telegram.send_message(text[offset:offset + 3900], **kwargs)
                    if isinstance(receipt, dict) and type((receipt.get('result') or {}).get('message_id')) is int:
                        message_ids.append(receipt['result']['message_id'])
                if metadata.get('conversation_id'):
                    self.conversations.delivered(metadata['conversation_id'], 'delivery-' + uuid.uuid4().hex,
                        text, metadata.get('task_id'), metadata.get('question_id'), message_ids)
            except Exception:
                logger.warning('No se pudo notificar; el estado durable permanece disponible')

    def _notification_delivered(self, row, message_ids):
        metadata = json.loads(row['metadata'])
        if metadata.get('conversation_id'):
            self.conversations.delivered(metadata['conversation_id'], row['delivery_id'], row['text'],
                metadata.get('task_id'), metadata.get('question_id'), message_ids)

    def _schedule_mailbox(self):
        if self._mailbox_job is None or self._mailbox_job.done():
            self._mailbox_job = self._mailbox_executor.submit(self._deliver_notifications)

    def _run_task(self, task):
        typing_stop = threading.Event()
        typing_thread = None
        try:
            conversation = (self.conversations.get_conversation(task.get('conversation_id'))
                            if task.get('conversation_id') else None)
            send_action = getattr(getattr(self.manager, 'telegram', None), 'send_chat_action', None)
            if conversation and callable(send_action):
                typing_thread = threading.Thread(
                    target=_typing_loop,
                    args=(self.manager.telegram, conversation['chat_id'],
                          conversation.get('thread_id'), typing_stop),
                    daemon=True,
                    name='khai-telegram-typing',
                )
                typing_thread.start()
        except Exception:
            logger.warning('No se pudo iniciar el indicador de escritura')
        token = current_budget.set(lambda: self.store.consume(task['id'], 'llm_calls'))
        goal_token = current_goal_revision.set((task['id'], task.get('goal_revision', 0)))
        try:
            if time.time() >= task['deadline'] and task['state'] != 'CANCELLING':
                if task.get('execution_id'):
                    self.store.update(task['id'], state='CANCELLING', stop_reason='deadline')
                else:
                    self.store.update(task['id'], state='EXHAUSTED')
                return
            self.advance(task)
        except StaleGoalRevision:
            logger.info('Resultado obsoleto descartado para %s', task['id'])
        except BudgetExceeded as exc:
            try:
                current = self.store.get(task['id']) or task
                recovery = getattr(getattr(self.manager, 'heart', None), 'recovery', None)
                case = None
                if recovery is not None and hasattr(recovery, 'open_incident_case'):
                    try:
                        case = recovery.open_incident_case(
                            current,
                            {'error': str(exc), 'error_type': 'BudgetExceeded', 'stage': current.get('state', '').lower()},
                        )
                    except Exception:
                        case = None
                self.store.update(task['id'], state='EXHAUSTED', error=str(exc),
                                  recovery_case_id=case['case_id'] if isinstance(case, dict) else current.get('recovery_case_id'))
                if isinstance(case, dict) and case.get('case_id'):
                    self.notify(f"{task['id']}: Alcancé el límite de pasos para esta tarea ({str(exc)}). Ya abrí un diagnóstico interno para revisarlo.")
                else:
                    self.notify(f"{task['id']}: Alcancé el límite de pasos para esta tarea ({str(exc)}) y no pude abrir un diagnóstico automático.")
            except StaleGoalRevision:
                pass
        except (requests.RequestException, ConnectionError) as exc:
            self.store.event(task['id'], 'transport_error', {'type': type(exc).__name__})
            current = self.store.get(task['id'])
            if current['state'] == 'DIAGNOSING':
                self._coordination_failure(task, exc)
            elif not current.get('execution_id') and current['state'] not in TERMINAL:
                failure = {'status': 'failed', 'stage': current['state'].lower(),
                           'dispatched': False, 'error': type(exc).__name__}
                self.store.update(task['id'], expected={current['state']}, state='DIAGNOSING',
                                  result=failure, feedback=failure)
        except Exception as exc:
            try:
                self._coordination_failure(task, exc)
            except StaleGoalRevision:
                logger.info('Fallo de una revisión obsoleta descartado para %s', task['id'])
            logger.exception('Error de coordinación')
        finally:
            typing_stop.set()
            if typing_thread is not None:
                typing_thread.join(timeout=0.2)
            current_budget.reset(token)
            current_goal_revision.reset(goal_token)

    def _coordination_failure(self, snapshot, exc):
        """Stop the failing step before asking Heart; never replay an uncertain effect."""
        current = self.store.get(snapshot['id'])
        if (not current or current['state'] in TERMINAL | {'CANCELLING'}
                or current.get('goal_revision', 0) != snapshot.get('goal_revision', 0)):
            return
        tid, state = current['id'], current['state']
        if state == 'DIAGNOSING':
            # An error inside Heart (including a failed authorization handoff) is
            # evidence about this diagnosis, never another request to diagnose it.
            uncertain = (current.get('result') or {}).get('status') == 'unknown'
            self.store.update(tid, expected={'DIAGNOSING'}, state='UNKNOWN' if uncertain else 'FAILED',
                              diagnosed=True, diagnosis_error=type(exc).__name__)
            self.store.event(tid, 'diagnosis_failed', {'error_type': type(exc).__name__})
            self.notify(f'{tid}: no pude completar el diagnóstico automático; conservé la evidencia para revisión con Pixy.')
            return
        dispatched = bool(current.get('execution_id'))
        stage = 'routing_recipe' if state == 'RECIPE_STEP' else state.lower()
        failure = {'status': 'unknown' if dispatched else 'failed', 'stage': stage,
                   'dispatched': dispatched, 'error': type(exc).__name__,
                   'error_type': type(exc).__name__}
        diagnostic = getattr(exc, 'diagnostic', None)
        if isinstance(diagnostic, dict) and diagnostic.get('id'):
            failure['diagnostic'] = diagnostic
        if dispatched:
            failure['execution_id'] = current['execution_id']
        blocked = ('uncertain_execution' if dispatched else
                   'authorization' if isinstance(exc, PermissionError) else None)
        failed = self.store.update(tid, expected={state}, state='DIAGNOSING',
                                   result=failure, feedback=failure, error=type(exc).__name__,
                                   recovery_blocked=blocked)
        self.store.event(tid, 'coordination_failure', failure)
        learning = getattr(self.learning, 'record_failure', None)
        if not dispatched and callable(learning):
            try:
                learning(failed, stage, failure)
            except Exception as learning_error:
                self.store.event(tid, 'failure_learning_error', {'error_type': type(learning_error).__name__})
        self.notify('Se detectó una incidencia técnica; analizando la evidencia antes de continuar.')

    def _collect_llm_jobs(self):
        for task_id, future in list(self._llm_jobs.items()):
            if not future.done():
                continue
            del self._llm_jobs[task_id]
            try:
                future.result()
            except Exception:
                logger.exception('Falló el job aislado de LLM para %s', task_id)

    def reconcile_interrupted(self):
        """Reconcile non-terminal tasks interrupted mid-flight by a process restart."""
        interrupted_states = {'ROUTING', 'GENERATING', 'REVIEWING', 'SCOPE_PLANNING'}
        count = 0
        for task in self.store.all():
            state = task.get('state')
            if state not in interrupted_states:
                continue
            cycle = self.journal.get(self.journal.cycle_id('task', task['id']))
            attempt_id = f"{task['id']}:{task.get('attempt_number', 1)}:{task.get('goal_revision', 0)}"
            attempt_cycle = self.journal.get(self.journal.cycle_id('task_attempt', attempt_id))
            if (cycle and cycle.get('status') == 'unknown') or (attempt_cycle and attempt_cycle.get('status') == 'unknown'):
                failure = {
                    'status': 'failed',
                    'stage': state.lower(),
                    'dispatched': False,
                    'error_type': 'ProcessInterrupted',
                    'error': f'Proceso reiniciado mientras la tarea estaba en {state}.',
                }
                try:
                    self.store.update(task['id'], expected={state}, state='DIAGNOSING',
                                      result=failure, feedback=failure,
                                      error='ProcessInterrupted')
                    count += 1
                except Exception:
                    pass
        return count

    async def run(self):
        if self.lock.file is None:
            self.lock.acquire()
        try:
            last_health = 0
            last_scheduler = 0
            while not self.stopping:
                await asyncio.to_thread(self.tick, True)
                if time.monotonic() - last_scheduler >= 5:
                    try:
                        sched = getattr(self.manager, 'scheduler', None)
                        mbox = getattr(self.manager, 'voice_mailbox', None)
                        if sched is not None and hasattr(sched, 'tick'):
                            dispatched = await asyncio.to_thread(sched.tick, mailbox=mbox)
                            if dispatched:
                                self._schedule_mailbox()
                    except Exception:
                        logger.exception('Falló el tick del Scheduler; el coordinador continúa')
                    last_scheduler = time.monotonic()
                if time.monotonic() - last_health > 60:
                    try:
                        await self.manager.heart._fast_beat_basal()
                    except Exception:
                        logger.exception('Falló el diagnóstico; el coordinador continúa')
                    last_health = time.monotonic()
                await asyncio.sleep(1)
        finally:
            self.stopping = True
            for future in self._llm_jobs.values():
                future.cancel()
            self._llm_executor.shutdown(wait=False, cancel_futures=True)
            self._mailbox_executor.shutdown(wait=False, cancel_futures=True)
            self.lock.release()

