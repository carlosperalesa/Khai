"""Pending human replies, confirmations, review feedback, and effect decisions."""
import hashlib
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit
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
from app.mind.coordination.presentation import (
    _typing_loop,
    normalize_manifest,
    _humanize_missing_question,
    humanize_worker_output,
)

logger = logging.getLogger('app.mind.coordinator')


class ReplyCoordinationMixin:
    @staticmethod
    def latest_task(tasks):
        """Elemento pendiente más reciente; el propietario no necesita copiar IDs."""
        if not tasks:
            return None
        return max(enumerate(tasks), key=lambda pair: (
            pair[1].get('updated_at') or pair[1].get('created_at') or 0, pair[0]))[1]

    def accept_scope_reply(self, source, text):
        """Bind an ordinary reply to exactly one pending objective and revision."""
        if text.startswith('/'):
            return None
        pending = [task for task in self.store.all() if task['state'] == 'WAITING_SCOPE']
        if not pending:
            return None
        words = text.strip().split(maxsplit=1)
        selected = next((task for task in pending if words[0] == task['id']), None) if words else None
        if selected:
            answer = words[1].strip() if len(words) == 2 else ''
        else:
            selected, answer = self.latest_task(pending), text.strip()
            # Do not hijack unrelated messages (e.g. a new math question or weather query) into WAITING_SCOPE.
            if answer.casefold().strip(' .!') not in {'cancelar', 'abortar', 'olvidalo', 'olvídalo'}:
                llm = getattr(self.manager, 'brain', None)
                if llm is not None and callable(getattr(llm, 'generate_content', None)):
                    try:
                        check_prompt = (
                            'Decide si el mensaje del usuario responde a la pregunta pendiente de alcance o si es un tema distinto. '
                            'Devuelve JSON: {"answers_pending": true|false}.\n'
                            f'Tarea pendiente: {selected.get("request", "")}\n'
                            f'Preguntas pendientes: {json.dumps(selected.get("scope_questions") or [], ensure_ascii=False)}\n'
                            f'Mensaje del usuario: {answer}'
                        )
                        raw_check = llm.generate_content(check_prompt, response_format={'type': 'json_object'})
                        parsed_check = json.loads(raw_check) if isinstance(raw_check, str) else raw_check
                        if isinstance(parsed_check, dict) and parsed_check.get('answers_pending') is False:
                            return None
                    except Exception:
                        pass
        if not answer:
            return 'Falta la respuesta para ' + selected['id']
        cancelled = answer.casefold().strip(' .!') in {'cancelar', 'abortar', 'olvidalo', 'olvídalo'}
        def apply(task):
            if task['state'] != 'WAITING_SCOPE':
                raise ValueError('La pregunta ya no está pendiente')
            if cancelled:
                task['state'] = 'CANCELLED'
                return
            extension = {'kind': 'scope_reply', 'source': source,
                         'created_at': time.time(), **INITIAL_TASK_BUDGET}
            task.setdefault('budget_extensions', []).append(extension)
            task['max_generations'] += extension['generations']
            task['max_executions'] += extension['executions']
            task['max_llm_calls'] += extension['llm_calls']
            task['deadline'] = max(task['deadline'], time.time() + 1800)
            task.setdefault('scope_answers', []).append({
                'questions': task.get('scope_questions', []), 'answer': answer,
                'source': source, 'revision': task['revision']})
            task['state'] = 'RESOLVING_SCOPE'
        self.store.command(source, selected['id'], apply)
        return ('Objetivo cancelado.' if cancelled else None)

    @staticmethod
    def _input_values(task):
        return task.get('recipe_input', {}) if task.get('recipe') else task.get('params', {})

    @classmethod
    def _input_signature(cls, task):
        values = cls._input_values(task)
        subject = task.get('original_request') or task['request']
        return hashlib.sha256(json.dumps({'request': subject, 'values': values},
                                         sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def accept_input_confirmation(self, source, text):
        """Confirm the exact proposed values before any worker starts."""
        if text.startswith('/'):
            return None
        pending = [task for task in self.store.all()
                   if task['state'] == 'WAITING_INPUT_CONFIRMATION']
        if not pending:
            return None
        words = text.strip().split(maxsplit=1)
        selected = next((task for task in pending if words[0] == task['id']), None) if words else None
        if selected:
            answer = words[1].strip() if len(words) == 2 else ''
        else:
            selected, answer = self.latest_task(pending), text.strip()
        normalized = answer.casefold().strip(' .!')
        cancelled = normalized in {'cancelar', 'abortar', 'olvidalo', 'olvídalo'}
        accepted = normalized in {'y', 'yes', 'sí', 'si', 'confirmo', 'confirmar'}
        needs_change = normalized in {'n', 'no'}
        if not answer:
            return selected['id'] + ': confirma los datos o indica qué cambiar.'
        def apply(task):
            if task['state'] != 'WAITING_INPUT_CONFIRMATION':
                raise ValueError('La confirmación ya no está pendiente')
            if task['input_confirmation_signature'] != self._input_signature(task):
                raise ValueError('Los valores cambiaron antes de confirmarlos')
            if cancelled:
                task['state'] = 'CANCELLED'
            elif accepted:
                task['confirmed_input_signature'] = task['input_confirmation_signature']
                task['state'] = 'READY'
            elif needs_change:
                task['scope_questions'] = ['¿Qué dato quieres cambiar y cuál es el nuevo valor?']
                task['state'] = 'WAITING_SCOPE'
            else:
                task.setdefault('scope_answers', []).append({
                    'questions': ['¿Qué valores debo cambiar?'], 'answer': answer,
                    'source': source, 'revision': task['revision']})
                task['state'] = 'RESOLVING_SCOPE'
        self.store.command(source, selected['id'], apply)
        if cancelled:
            return 'Objetivo cancelado.'
        if accepted:
            return None
        if needs_change:
            return '¿Qué dato quieres cambiar y cuál es el nuevo valor?'
        return None

    def accept_effect_decision(self, source, text):
        """A new external effect requires an explicit decision tied to this objective."""
        pending = [task for task in self.store.all()
                   if task['state'] == 'WAITING_EFFECT_DECISION']
        if not pending or text.startswith('/'):
            return None
        words = text.strip().split()
        selected = next((task for task in pending if task['id'] in words), None)
        if not selected:
            selected = self.latest_task(pending)
        choice = next((word for word in words if word != selected['id']), '')
        options = selected.get('effect_options') or {}
        if choice not in options:
            return selected['id'] + ': elige una de las opciones ofrecidas para este efecto.'
        action = options[choice]
        new_effect = None
        if action == 'create':
            target_step = selected.get('effect_target_step')
            writes = self._challenged_writes(selected, target_step)
            if len(writes) != 1:
                return selected['id'] + ': no hay una escritura única identificada; aclara cuál cuestionas.'
            challenged = writes[0]
            if any(not challenged.get(key) for key in ('service_id', 'operation', 'version')):
                return selected['id'] + ': falta el servicio u operación del recibo; no puedo autorizar otra escritura.'
            if (challenged.get('effect_contract') or {}).get('kind') != 'create':
                return selected['id'] + ': la operación registrada no crea recursos; no puedo ofrecer crear otro.'
            if (challenged.get('effect_contract') or {}).get('batch'):
                return selected['id'] + ': una autorización individual no permite repetir un lote.'
            new_effect = {'id': uuid.uuid4().hex, 'task_id': selected['id'],
                          'challenged_request_id': challenged.get('request_id'),
                          'target_step': target_step, 'service_id': challenged['service_id'],
                          'operation': challenged['operation'], 'version': challenged['version'],
                          'source': source, 'issued_at': time.time(),
                          'risk': 'El recurso anterior puede existir; crear otro puede duplicarlo.'}
        def apply(task):
            if task['state'] != 'WAITING_EFFECT_DECISION':
                raise ValueError('La decisión sobre el efecto ya no está pendiente')
            if task.get('effect_options') != options:
                raise ValueError('Las opciones del efecto cambiaron')
            selected_action = options[choice]
            if selected_action == 'create':
                task['new_effect_authorization'] = new_effect
                task['effect_constraints'] = []
                task['revision_action_decision'] = 'create'
                task['state'] = 'RESOLVING_SCOPE'
            elif selected_action == 'update':
                task['new_effect_authorization'] = None
                task['effect_constraints'] = task.get('pending_effect_constraints', [])
                task['revision_action_decision'] = 'update'
                task['state'] = 'RESOLVING_SCOPE'
            else:
                task['state'] = 'CANCELLED'
        decided = self.store.command(source, selected['id'], apply)
        if decided is None:
            return selected['id'] + ': decisión ya registrada.'
        return (selected['id'] + ': revisaré la corrección del recurso registrado.' if action == 'update'
                else selected['id'] + ': autorizaste una nueva escritura del servicio registrado; '
                     'el recurso anterior puede existir y el nuevo puede duplicarlo.'
                if action == 'create' else selected['id'] + ': objetivo cancelado.')

    def accept_effect_detail(self, source, text):
        """Clarify an owner-reported missing effect before offering another write."""
        pending = [task for task in self.store.all() if task['state'] == 'WAITING_EFFECT_DETAIL']
        if not pending or text.startswith('/'):
            return None
        words = text.strip().split()
        selected = next((task for task in pending if task['id'] in words), None)
        if not selected:
            selected = self.latest_task(pending)
        answer = text.replace(selected['id'], '', 1).strip()
        if answer.casefold().strip(' .!') in {'cancelar', 'abortar', 'olvidalo', 'olvídalo'}:
            self.cancel(selected['id'], source)
            return selected['id'] + ': cancelación solicitada.'
        target_step = selected.get('effect_target_step')
        writes = self._target_writes(selected, target_step) if target_step else []
        if ((len(answer) < 5 and not selected.get('effect_disambiguation_round')
                and not selected.get('effect_required_fields')
                and not (len(writes) > 1 and answer.isdecimal()))
                or answer.casefold() in {'yes', 'sí', 'si'}):
            return selected['id'] + ': describe qué observaste y qué resultado esperabas.'
        target_request_id = selected.get('effect_target_request_id')
        position = selected.get('effect_selected_position')
        if len(writes) > 1 and not target_request_id:
            round_number = selected.get('effect_disambiguation_round', 0)
            token = current_budget.set(lambda: self.store.consume(selected['id'], 'llm_calls'))
            try:
                position = self.revision_planner.effect_index(
                    answer, len(writes), allow_llm=round_number > 0)
            finally:
                current_budget.reset(token)
            identities = [item.get('request_id') for item in writes]
            identifiable = all(identities) and len(set(identities)) == len(identities)
            if position is None or not identifiable:
                if round_number == 0:
                    self.store.command(source, selected['id'], lambda task: task.update(
                        effect_disambiguation_round=1,
                        effect_first_detail=answer))
                    count = {2: 'dos', 3: 'tres'}.get(len(writes), str(len(writes)))
                    labels = '; '.join(
                        f"{index}. {item.get('summary', {}).get('name', 'Escritura')} — "
                        f"{item.get('summary', {}).get('context', 'sin contexto declarado')}"
                        for index, item in enumerate(writes, 1))
                    return (f'Hay {count} escrituras en esa acción. ¿Cuál de ellas debo corregir? '
                            f'{labels}. Puedes decir la primera, la última o describirla de otra forma.')
                cause = 'owner_ambiguity' if identifiable else 'system_identity_gap'
                def close(task):
                    if task['state'] != 'WAITING_EFFECT_DETAIL':
                        raise ValueError('La aclaración ya no está pendiente')
                    task['state'] = 'UNFULFILLABLE'
                    task['stop_reason'] = cause
                    version_ids = {
                        receipt['version_id']
                        for attempt in task.get('recipe_attempts', [])
                        for receipt in attempt.get('receipts', [])
                        if receipt.get('version_id')}
                    if task.get('version_id'):
                        version_ids.add(task['version_id'])
                    task['candidate_rejection_pending'] = sorted(version_ids)
                    task.setdefault('effect_details', []).append({
                        'source': source, 'answer': answer,
                        'target_step': target_step})
                closed = self.store.command(source, selected['id'], close)
                if closed:
                    self._reject_unverified_recipe_versions(closed)
                return ('Lo siento, no puedo distinguir con seguridad cuál recurso modificar. '
                        'No haré otra escritura. ¿Puedo ayudarte en algo más?')
            target_request_id = identities[position - 1]
        constraints, issue = self._correction_constraints(
            selected, target_step=target_step, target_request_id=target_request_id)
        questions = constraints[0].get('questions', {}) if constraints and not issue else {}
        if questions:
            required = selected.get('effect_required_fields') or []
            detail = (answer if required else ' '.join(
                part for part in (selected.get('effect_first_detail'), answer) if part))
            token = current_budget.set(lambda: self.store.consume(selected['id'], 'llm_calls'))
            try:
                identified = self.revision_planner.effect_inputs(detail, questions, required)
            finally:
                current_budget.reset(token)
            if identified is None:
                return (selected['id'] + ': no puedo determinar todavía qué dato necesita la '
                        'corrección. Describe qué debería cambiar en el recurso registrado.')
            provided = {**selected.get('effect_provided_fields', {}),
                        **identified['provided']}
            missing = [field for field in identified['required'] if field not in provided]
            if missing:
                field = missing[0]
                self.store.command(source, selected['id'], lambda task: task.update(
                    effect_target_request_id=target_request_id,
                    effect_selected_position=position,
                    effect_required_fields=identified['required'],
                    effect_provided_fields=provided,
                    effect_pending_answer=(task.get('effect_pending_answer', '') + ' ' + detail).strip()))
                return selected['id'] + ': ' + questions[field]['question']
        else:
            provided = {}
        full_detail = ' '.join(part for part in (
            selected.get('effect_first_detail'), selected.get('effect_pending_answer'), answer)
            if part)
        options = self._effect_decision_options(
            selected, constraints if not issue else None, target_step,
            target_request_id)
        def apply(task):
            if task['state'] != 'WAITING_EFFECT_DETAIL':
                raise ValueError('La aclaración del efecto ya no está pendiente')
            task.setdefault('effect_details', []).append({'source': source, 'answer': full_detail,
                                                           'target_step': task.get('effect_target_step')})
            task.setdefault('scope_answers', []).append({'questions': [task.get('effect_question')],
                                                          'answer': full_detail, 'source': source})
            task['effect_options'] = options
            task['pending_effect_constraints'] = constraints
            task['effect_issue'] = issue
            task['effect_target_request_id'] = target_request_id
            task['effect_selected_position'] = position
            task['effect_provided_fields'] = provided
            task['state'] = 'WAITING_EFFECT_DECISION'
        self.store.command(source, selected['id'], apply)
        if 'update' in options.values():
            chosen = (f' Identifiqué la escritura {position} de {len(writes)}.'
                      if position is not None else '')
            return (selected['id'] + ': registré tu aclaración.' + chosen + ' El contrato permite '
                    + self._effect_options_message(options))
        return (selected['id'] + ': no hay una actualización declarada y verificable. '
                + self._effect_options_message(options))

    def accept_review_reply(self, source, text):
        """Owner satisfaction is distinct from a process or infrastructure failure."""
        pending = [task for task in self.store.all() if task['state'] in {'UNVERIFIED', 'WAITING_FEEDBACK'}
                   and task.get('execution_id')]
        stripped = (text or '').lstrip()
        if not pending or stripped.startswith('/'):
            return None
        # Pillar 5: never hijack explicit OAuth connection requests with an open UNVERIFIED task.
        low = stripped.casefold()
        oauth = getattr(self.manager, 'oauth', None)
        if oauth is not None and any(
            kw in low for kw in ('conecta', 'connect ', 'accede al', 'acceder al', 'enlace de', 'link para', 'oauth', 'iniciar sesión', 'iniciar sesion')
        ):
            try:
                if hasattr(oauth, 'resolve_alias') and oauth.resolve_alias(stripped):
                    return None
            except Exception:
                pass
        words = stripped.split(maxsplit=1)
        selected = next((task for task in pending if words[0] == task['id']), None) if words else None
        selected_by_suffix = (next((task for task in pending if words[1] == task['id']), None)
                              if len(words) == 2 else None)
        if selected_by_suffix:
            selected = selected_by_suffix
        answer = (words[1].strip() if selected and words[0] == selected['id'] and len(words) == 2
                  else words[0] if selected_by_suffix else text.strip())
        if not selected:
            selected = self.latest_task(pending)
        if selected['state'] == 'WAITING_FEEDBACK':
            if answer.casefold().strip(' .!') in {'cancelar', 'abortar', 'olvidalo', 'olvídalo'}:
                self.cancel(selected['id'], source)
                return selected['id'] + ': cancelación solicitada.'
            if len(answer) < 3:
                return 'Explica qué falta en el resultado para ' + selected['id']
            return self._record_scope_refinement(source, selected, answer)
        normalized = answer.casefold().lstrip()
        if normalized.strip(' .!') in {'cancelar', 'abortar', 'olvidalo', 'olvídalo'}:
            self.cancel(selected['id'], source)
            return selected['id'] + ': cancelación solicitada.'
        accepted = normalized in {'y', 'yes', 'sí', 'si', 'sí.', 'si.'}
        ask_feedback = normalized in {'n', 'no', 'n.', 'no.'}
        rejected = normalized.startswith('no,') or normalized.startswith('no ') or normalized.startswith('no:')
        if accepted:
            if selected.get('batch_incomplete'):
                return 'hay efectos externos sin confirmar; explica qué ocurrió o cancela.'
            self.verify(selected['id'], selected['execution_id'], True, source)
            return 'resultado aceptado.'
        if ask_feedback:
            def wait_for_detail(task):
                if task['state'] != 'UNVERIFIED':
                    raise ValueError('Resultado obsoleto')
                task['state'] = 'WAITING_FEEDBACK'
            self.store.command(source, selected['id'], wait_for_detail)
            return '¿Qué falta o qué debería cambiar en la respuesta?'
        feedback = (answer[3:].strip(' :,.') if normalized.startswith('no,') else
                    answer[2:].strip(' :,.') if rejected else answer.strip())
        if not feedback:
            return 'Indica qué falta en el resultado para ' + selected['id']
        # If the user did not explicitly name the task_id or prefix with 'no', ask Brain whether
        # this message is actually feedback on the UNVERIFIED task or a new unrelated topic.
        if not selected_by_suffix and (not words or words[0] != selected['id']) and not rejected:
            llm = getattr(self.manager, 'brain', None)
            if llm is not None and callable(getattr(llm, 'generate_content', None)):
                try:
                    fb_prompt = (
                        'Decide si el mensaje del usuario es una corrección/feedback sobre el resultado pendiente '
                        'o si es una pregunta/orden de un tema distinto. Devuelve JSON: {"is_feedback": true|false}.\n'
                        f'Tarea pendiente: {selected.get("request", "")}\n'
                        f'Mensaje del usuario: {feedback}'
                    )
                    raw_fb = llm.generate_content(fb_prompt, response_format={'type': 'json_object'})
                    parsed_fb = json.loads(raw_fb) if isinstance(raw_fb, str) else raw_fb
                    if isinstance(parsed_fb, dict) and parsed_fb.get('is_feedback') is False:
                        return None
                except Exception:
                    pass
        return self._record_scope_refinement(source, selected, feedback)

    def _record_scope_refinement(self, source, selected, feedback):
        # Pillar 5: anti-loop brake for repeated owner_reviews hitting the exact same services.
        prev_reviews = selected.get('owner_reviews') or []
        prev_attempts = selected.get('single_attempts') or []
        if len(prev_reviews) >= 2 and len(prev_attempts) >= 2:
            svc_sets = [
                tuple(sorted(f"{e.get('service_id')}.{e.get('operation')}" for e in (att.get('external_effects') or [])))
                for att in prev_attempts[-2:]
            ]
            if svc_sets[0] == svc_sets[1]:
                active_svcs = ', '.join(
                    f"{s.get('service_id')}.{s.get('operation')}" for s in (selected.get('services') or [])
                ) or 'ninguno'
                return (
                    f"{selected['id']}: detuve el bucle de re-ejecuciones porque las últimas "
                    f"{len(prev_reviews)} revisiones ejecutaron los mismos servicios ({active_svcs}) "
                    "sin cubrir lo que pediste. No extendí el presupuesto ni volví a correr la skill.\n"
                    "Puedes: (1) conectar el servicio faltante con `/connect <servicio>`, "
                    "(2) escribir una orden nueva independiente, o (3) cancelar esta tarea con `/stop`."
                )
        if (selected.get('mode') == 'AGENT' and selected.get('execution_id')
                and selected.get('runtime_status') == 'unknown'):
            return 'No pude confirmar la parada del servicio. Conservo su ejecución y no iniciaré otra.'
        if self._agent_active(selected):
            def stop_for_change(task):
                if (task['state'] not in {'UNVERIFIED', 'WAITING_FEEDBACK'}
                        or task.get('execution_id') != selected['execution_id']):
                    raise ValueError('La ejecución cambió antes de recibir la corrección')
                task.update(state='WAITING_FEEDBACK', runtime_status='cancelling',
                            pending_runtime_feedback={'source': source, 'feedback': feedback,
                                                      'execution_id': task['execution_id']})
            stopping = self.store.command(source, selected['id'], stop_for_change)
            if stopping:
                try:
                    self._poll_stop(stopping)
                except requests.RequestException:
                    pass
            return ('Corrección registrada en el mismo objetivo. '
                    'Revisaré las acciones cuando se confirme la parada del servicio actual.')
        def apply(task):
            if task['state'] not in {'UNVERIFIED', 'WAITING_FEEDBACK'} or task.get('execution_id') != selected['execution_id']:
                raise ValueError('El resultado cambió antes de recibir la corrección')
            task.pop('pending_runtime_feedback', None)
            task.setdefault('scope_answers', []).append({
                'questions': [], 'answer': feedback, 'source': source,
                'revision': task['revision'], 'previous_execution_id': task['execution_id']})
            task.setdefault('owner_reviews', []).append({
                'execution_id': task['execution_id'], 'goal_revision': task.get('goal_revision'),
                'satisfied': False, 'feedback': feedback, 'source': source})
            extension = {'kind': 'owner_revision', 'source': source,
                         'created_at': time.time(), **INITIAL_TASK_BUDGET}
            task.setdefault('budget_extensions', []).append(extension)
            task['max_generations'] += extension['generations']
            task['max_executions'] += extension['executions']
            task['max_llm_calls'] += extension['llm_calls']
            task['deadline'] = max(task['deadline'], time.time() + 1800)
            if task.get('recipe'):
                task.setdefault('recipe_attempts', []).append({
                    'recipe': task['recipe'], 'receipts': task.get('recipe_receipts', []),
                    'goal_revision': task.get('goal_revision'), 'owner_feedback': feedback})
            else:
                gateway = getattr(self.manager, 'gateway', None)
                transport = (gateway.technical_receipts(task['id'], task['execution_id'],
                                                       task.get('services', []))
                             if gateway and hasattr(gateway, 'technical_receipts') else [])
                task.setdefault('single_attempts', []).append({
                    'execution_id': task['execution_id'],
                    'external_effects': [{key: item.get(key) for key in (
                        'request_id', 'service_id', 'operation', 'version', 'effect',
                        'status', 'effect_contract', 'resource_id', 'summary',
                        'new_effect_authorization_id', 'parent_request_id',
                        'item_index')} for item in transport],
                    'goal_revision': task.get('goal_revision'), 'owner_feedback': feedback})
            task['state'] = 'RESOLVING_SCOPE'
            task['feedback'] = feedback
            task['revision_action_decision'] = None
            task['new_effect_authorization'] = None
            task['batch_incomplete'] = False
            task['effect_options'] = None
            task['pending_effect_constraints'] = []
            task['selected_version_id'] = None
            task['authorized_hash'] = None
            task['approval'] = None
            task['execution_id'] = None
        self.store.command(source, selected['id'], apply)
        return selected['id'] + ': corrección registrada; revisaré las acciones del mismo objetivo.'

    def _target_writes(self, task, target_step):
        attempt = (task.get('recipe_attempts') or [None])[-1]
        return [effect for receipt in (attempt or {}).get('receipts', [])
                if receipt.get('step_id') == target_step
                for effect in receipt.get('external_effects', [])
                if effect.get('effect') == 'write']

    def _challenged_writes(self, task, target_step=None):
        if target_step:
            writes = self._target_writes(task, target_step)
        elif task.get('single_attempts'):
            writes = [effect for effect in task['single_attempts'][-1].get('external_effects', [])
                      if effect.get('effect') == 'write']
        else:
            attempt = (task.get('recipe_attempts') or [{}])[-1]
            writes = [effect for receipt in attempt.get('receipts', [])
                      for effect in receipt.get('external_effects', [])
                      if effect.get('effect') == 'write']
        request_id = task.get('effect_target_request_id')
        return ([effect for effect in writes if effect.get('request_id') == request_id]
                if request_id else writes)

    def _effect_decision_options(self, task, constraints=None, target_step=None,
                                 target_request_id=None):
        writes = self._challenged_writes(task, target_step)
        if target_request_id is not None:
            writes = [effect for effect in writes
                      if effect.get('request_id') == target_request_id]
        create = (len(writes) == 1
                  and (writes[0].get('effect_contract') or {}).get('kind') == 'create'
                  and not (writes[0].get('effect_contract') or {}).get('batch')
                  and all(writes[0].get(key) for key in ('service_id', 'operation', 'version')))
        actions = (['update'] if constraints else []) + (['create'] if create else []) + ['cancel']
        return {str(index): action for index, action in enumerate(actions, 1)}

    @staticmethod
    def _effect_options_message(options):
        actions = set(options.values())
        if actions == {'update', 'create', 'cancel'}:
            return ('1 actualizar el recurso registrado, 2 crear uno nuevo '
                    '(puede duplicarse), o 3 cancelar. ¿Cuál eliges?')
        if actions == {'create', 'cancel'}:
            return '1 permite crear otro recurso (puede duplicarse), o 2 cancela.'
        if actions == {'update', 'cancel'}:
            return '1 permite actualizar el recurso registrado, o 2 cancela.'
        return 'No hay creación ni actualización verificable; responde 1 para cancelar.'

    def _reject_unverified_recipe_versions(self, task):
        """Keep candidate evidence, but do not reuse it after an unresolved effect."""
        try:
            for version_id in task.get('candidate_rejection_pending', []):
                version = self.manager.hand.version(version_id)
                if version and version['status'] in {'draft', 'approved'}:
                    self.manager.hand.reject(version_id, 'Unresolved external effect')
            self.store.update(task['id'], expected={'UNFULFILLABLE'},
                              candidate_rejection_pending=[])
        except Exception:
            logger.exception('Candidate rejection remains pending for %s', task['id'])
            return

    def _correction_constraints(self, task, target_step=None, target_request_id=None):
        """Pin only a challenged recipe effect, leaving other receipts provisional."""
        if target_step is not None:
            effects = self._target_writes(task, target_step)
        else:
            effects = [effect for attempt in task.get('recipe_attempts', [])
                       for receipt in attempt.get('receipts', [])
                       for effect in receipt.get('external_effects', [])]
            effects += [effect for attempt in task.get('single_attempts', [])
                        for effect in attempt.get('external_effects', [])]
        writes = [effect for effect in effects if effect.get('effect') == 'write']
        if target_request_id is not None:
            writes = [effect for effect in writes
                      if effect.get('request_id') == target_request_id]
            if len(writes) != 1:
                return [], 'No hay una escritura única para el recibo seleccionado'
        elif target_step is not None and len(writes) > 1:
            return [], 'El paso cuestionado tiene varias escrituras registradas'
        if not writes or (target_step is None and task.get('new_effect_authorization')):
            return [], None
        services = (self.manager.voice_services.active_services()
                    if getattr(self.manager, 'voice_services', None) else {})
        constraints = []
        for effect in writes:
            contract = effect.get('effect_contract') or {}
            correction = contract.get('correction')
            resource_id = effect.get('resource_id')
            if effect.get('status') != 'completed' or not resource_id or not correction:
                return [], 'Una escritura anterior no tiene identidad y corrección verificadas'
            operation = services.get(correction['service_id'], {}).get('operations', {}).get(
                correction['operation'], {})
            if (operation.get('version') != correction['version']
                    or operation.get('effect') != 'write'
                    or correction['identity_parameter'] not in operation.get('parameters', [])
                    or ('questions' in correction and
                        set(correction['questions']) !=
                        set(operation.get('parameters', [])) - {correction['identity_parameter']})):
                return [], 'La operación correctiva declarada ya no está aprobada o disponible'
            constraints.append({**correction, 'resource_id': resource_id})
        return constraints, None

    def _resume_recipe_action(self, task, resolved, latest):
        """Keep proven earlier steps when the challenged suffix has no write receipt."""
        attempt = (task.get('recipe_attempts') or [None])[-1]
        if not attempt or attempt.get('recipe') != task.get('recipe'):
            return False
        recipe = task['recipe']
        classification = self.revision_planner.target(
            task.get('original_request') or task['request'], latest['answer'],
            recipe, attempt['receipts'])
        target = classification['step_id']
        if target is None:
            options = ', '.join(step['id'] for step in recipe['steps'])
            self.store.update(task['id'], expected={'RESOLVING_SCOPE'},
                              state='WAITING_SCOPE',
                              scope_questions=[f'¿Qué acción debo corregir: {options}?'])
            self.notify(f"{task['id']}: indica qué acción debo corregir: {options}.")
            return True
        index = next(i for i, step in enumerate(recipe['steps']) if step['id'] == target)
        by_id = {receipt['step_id']: receipt for receipt in attempt['receipts']}
        if any(step['id'] not in by_id for step in recipe['steps'][:index]):
            return False
        old_inputs = task.get('recipe_input') or {}
        inputs = dict(old_inputs, **resolved['params'])
        if not validate_params(recipe['input_schema'], inputs):
            return False
        for step in recipe['steps'][:index]:
            for binding in step['bindings'].values():
                if binding.startswith('input.'):
                    field = binding.split('.', 1)[1]
                    if inputs.get(field) != old_inputs.get(field):
                        return False
        suffix = recipe['steps'][index:]
        active_services = (self.manager.voice_services.active_services()
                           if getattr(self.manager, 'voice_services', None) else {})
        for step in suffix:
            receipt = by_id.get(step['id'])
            if receipt and any(effect.get('effect') == 'write'
                               for effect in receipt.get('external_effects', [])):
                if classification['problem'] in {'missing', 'incorrect'}:
                    writes = self._target_writes(task, step['id'])
                    if classification['problem'] == 'incorrect' and len(writes) == 1:
                        constraints, issue = self._correction_constraints(
                            task, target_step=step['id'])
                        questions = (constraints[0].get('questions', {})
                                     if constraints and not issue else {})
                        if questions:
                            token = current_budget.set(
                                lambda: self.store.consume(task['id'], 'llm_calls'))
                            try:
                                identified = self.revision_planner.effect_inputs(
                                    latest['answer'], questions)
                            finally:
                                current_budget.reset(token)
                            if identified is None:
                                question = '¿Qué parte del recurso debería cambiar y cómo debería quedar?'
                                self.store.update(task['id'], expected={'RESOLVING_SCOPE'},
                                    state='WAITING_EFFECT_DETAIL', effect_target_step=step['id'],
                                    effect_question=question,
                                    effect_pending_answer=latest['answer'])
                                self.notify(f"{task['id']}: {question}")
                                return True
                            missing = [field for field in identified['required']
                                       if field not in identified['provided']]
                            if missing:
                                question = questions[missing[0]]['question']
                                self.store.update(task['id'], expected={'RESOLVING_SCOPE'},
                                    state='WAITING_EFFECT_DETAIL', effect_target_step=step['id'],
                                    effect_question=question,
                                    effect_required_fields=identified['required'],
                                    effect_provided_fields=identified['provided'],
                                    effect_pending_answer=latest['answer'])
                                self.notify(f"{task['id']}: {question}")
                                return True
                        options = self._effect_decision_options(
                            task, constraints if not issue else None, step['id'])
                        self.store.update(task['id'], expected={'RESOLVING_SCOPE'},
                            state='WAITING_EFFECT_DECISION', effect_target_step=step['id'],
                            effect_options=options, pending_effect_constraints=constraints,
                            effect_issue=issue,
                            effect_provided_fields=(identified['provided'] if questions else {}))
                        self.notify(f"{task['id']}: " +
                                    self._effect_options_message(options))
                        return True
                    if classification['problem'] == 'incorrect' and len(writes) > 1:
                        question = '¿Cuál de las escrituras de esta acción debo corregir?'
                        self.store.update(task['id'], expected={'RESOLVING_SCOPE'},
                            state='WAITING_EFFECT_DETAIL', effect_target_step=step['id'],
                            effect_question=question, effect_first_detail=latest['answer'])
                        self.notify(f"{task['id']}: {question}")
                        return True
                    question = (f'Registré una operación de escritura en {step["id"]}. '
                                '¿Qué observaste en el servicio y qué resultado esperabas? '
                                'Con esa información te ofreceré la acción correctiva aplicable.')
                    self.store.update(task['id'], expected={'RESOLVING_SCOPE'},
                                      state='WAITING_EFFECT_DETAIL',
                                      effect_target_step=step['id'], effect_question=question,
                                      effect_issue='Se registró una operación de escritura; su efecto remoto debe aclararse')
                    self.notify(f"{task['id']}: {question}")
                    return True
                return False
            references = (receipt or {}).get('services', [])
            if not references:
                version = self.manager.hand.catalog.get(step['version_id'])
                references = version['spec']['services'] if version else []
            write_possible = any(
                active_services.get(ref['service_id'], {}).get('operations', {})
                .get(ref['operation'], {}).get('effect') == 'write' for ref in references)
            if write_possible and not getattr(self.manager, 'gateway', None):
                return False
        prefix_receipts = [by_id[step['id']] for step in recipe['steps'][:index]]
        outputs = {'input': inputs}
        outputs.update({receipt['step_id']: receipt['output'] for receipt in prefix_receipts})
        revisions = list(task.get('scope_revisions', []))
        revisions.append({'number': len(revisions) + 1, 'purpose': resolved['purpose'],
                          'required_output': resolved['required_output'],
                          'params': inputs, 'owner_source': latest['source']})
        self.store.update(task['id'], expected={'RESOLVING_SCOPE'}, state='RECIPE_STEP',
                          request=resolved['purpose'], recipe_input=inputs,
                          recipe_outputs=outputs, recipe_receipts=prefix_receipts,
                          recipe_step_index=index, recipe_result=None,
                          reused_step_receipt=by_id.get(target),
                          scope_revisions=revisions, goal_revision=max(task.get('goal_revision', 0), len(revisions)),
                          scope_questions=[], effect_constraints=[])
        self.notify(f"{task['id']}: revisaré desde la acción {target}; "
                    "las anteriores conservan sus recibos y esperan tu aceptación final.")
        return True

