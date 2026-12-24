"""Deterministic task state machine transitions and scoped execution."""
import hashlib
import json
import logging
import os
import re
import secrets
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


class StateMachineMixin:
    def tick(self, background=False):
        self._collect_llm_jobs()
        transitions = getattr(self.manager, 'model_transitions', None)
        if transitions:
            transitions.poll_notifications()
        self._schedule_mailbox()
        self.store.flush_events()
        all_tasks = self.store.all()
        task_order = {task['id']: index for index, task in enumerate(all_tasks)}
        in_flight_states = {'ROUTING', 'SCOPE_PLANNING', 'RESOLVING_SCOPE', 'GENERATING', 'REVIEWING',
                            'SUBMITTED', 'READY', 'RUNNING', 'VERIFYING', 'DIAGNOSING'}
        active_by_conversation = {}
        for t in all_tasks:
            cid = t.get('conversation_id')
            if cid and t.get('state') in in_flight_states:
                if t.get('state') == 'DIAGNOSING' and t.get('recovery_case_id'):
                    continue
                active_by_conversation.setdefault(cid, []).append(t)

        for task in all_tasks:
            goal_token = current_goal_revision.set((task['id'], task.get('goal_revision', 0)))
            try:
                self._supervise_agent(task)
            except requests.RequestException:
                pass  # Dispatch requires a current runtime observation.
            finally:
                current_goal_revision.reset(goal_token)
            task = self.store.get(task['id'])
            if task['state'] in TERMINAL:
                if (task['state'] == 'UNFULFILLABLE'
                        and task.get('candidate_rejection_pending')):
                    self._reject_unverified_recipe_versions(task)
                continue
            if task['state'] == 'WAITING_APPROVAL' and time.time() < task['deadline']:
                if time.time() > task['approval']['expires']:
                    self.store.update(task['id'], expected={'WAITING_APPROVAL'}, state='EXHAUSTED', error='Aprobación vencida')
                continue
            if task['state'] == 'WAITING_CREATION_APPROVAL':
                if time.time() >= task['deadline']:
                    self.store.update(task['id'], expected={'WAITING_CREATION_APPROVAL'}, state='EXHAUSTED', error='Aprobación de creación vencida')
                continue
            if task['state'] == 'WAITING_SCOPE':
                if time.time() >= task['deadline']:
                    self.store.update(task['id'], expected={'WAITING_SCOPE'}, state='EXHAUSTED', error='Aclaración vencida')
                continue
            if task['state'] == 'WAITING_FEEDBACK':
                if time.time() >= task['deadline']:
                    self.store.update(task['id'], expected={'WAITING_FEEDBACK'}, state='EXHAUSTED', error='Feedback vencido')
                continue
            cid = task.get('conversation_id')
            if cid and task['state'] == 'ROUTING':
                active_tasks = active_by_conversation.get(cid, [])
                older_active = next((t for t in active_tasks if t['id'] != task['id']
                                     and task_order[t['id']] < task_order[task['id']]), None)
                if older_active:
                    continue
            if background and task['state'] in {'ROUTING', 'SCOPE_PLANNING', 'RESOLVING_SCOPE', 'GENERATING', 'REVIEWING', 'DIAGNOSING'}:
                if task['id'] not in self._llm_jobs:
                    self._llm_jobs[task['id']] = self._llm_executor.submit(self._run_task, task)
                continue
            self._run_task(task)
        if hasattr(self.manager, 'heart') and hasattr(self.manager.heart, 'recovery') and self.manager.heart.recovery:
            try:
                for case in self.manager.heart.recovery.tick():
                    cid, state = case['case_id'], case['state']
                    self.manager.heart.recovery.mark_reported(cid)
                    err = f": {case['error']}" if case.get('error') else ""
                    if (case.get('verification') or {}).get('verification_scope') == 'delivery_only':
                        err += ': entrega confirmada; la calidad de la respuesta no fue verificada'
                    logger.info("Caso de recuperación %s finalizado con estado %s%s", cid, state, err)
                    if state == 'DENIED' and 'expirada' in str(err).lower():
                        self.notify("La propuesta de recuperación expiró por tiempo de espera.")
                    elif state == 'FAILED':
                        self.notify("No se pudo completar la recuperación técnica automática.")
            except Exception:
                logger.exception('Error en ciclo de recuperación de Heart')
        self.store.flush_events()

    def advance(self, task):
        tid, state = task['id'], task['state']
        trace = task.get('trace_id') or tid
        token = current_goal_revision.set((tid, task.get('goal_revision', 0)))
        try:
            attempt = f"{tid}:{task.get('attempt_number', 1)}:{task.get('goal_revision', 0)}"
            cid = self.journal.cycle_id('task_attempt', attempt)
            if not self.journal.get(cid):
                self.store.ensure_journal(task)
            with trace_scope(trace), self.journal.activate(cid):
                try:
                    self._advance_scoped(task)
                except Exception as exc:
                    self.journal.event(cid, 'step_error', data={'error_type': type(exc).__name__,
                                                              'phase': state})
                    raise
        finally:
            current_goal_revision.reset(token)

    def _services_available(self, refs):
        port = getattr(self.manager, 'voice_services', None)
        if not refs:
            return True
        if port is None:
            return False
        active = port.active_services()
        return all(active.get(ref['service_id'], {}).get('operations', {})
                   .get(ref['operation'], {}).get('version') == ref['version'] for ref in refs)

    def _setup_service(self, request, manifest, step_id=None, *, provider=None, capability=None):
        """Stage a concrete provider before asking for the one-time setup decision."""
        descriptor, descriptor_hash = self.manager.hand.describe_service({
            'request': request, 'manifest': manifest,
            'requested_provider': provider,
            'requested_capability': capability})
        return {'step_id': step_id, 'hash': descriptor_hash,
                'effect': descriptor['effect'],
                'host': urlsplit(descriptor['url']).hostname,
                'name': (descriptor.get('effect_contract') or {}).get('summary', {}).get('name')
                        or descriptor['operation'],
                'ref': {'service_id': descriptor['service_id'],
                        'operation': descriptor['operation'], 'version': descriptor['version']}}

    @staticmethod
    def _setup_message(task, proposals):
        requested = (task.get('original_request') or task['request'])[:500]
        missing = task.get('recipe_missing_specs') or {}

        descriptions = [action['description'] for action in missing.values() if action.get('description')]
        skill_desc = '; '.join(descriptions) if descriptions else (
            task.get('planned_skill_spec', {}).get('description')
            or (task.get('manifest') or {}).get('purpose')
            or ''
        )
        clean_desc = skill_desc.strip()
        if clean_desc.lower() == requested.lower() or clean_desc.startswith("Capacidad reutilizable para"):
            clean_desc = ""

        caps = list((task.get('manifest') or {}).get('capabilities') or [])
        for action in missing.values():
            for c in action.get('capabilities', []):
                if c not in caps:
                    caps.append(c)

        network_items = [f"{item['name']} mediante {item['host']}" for item in (proposals or [])]
        access_parts = []
        if network_items:
            access_parts.append(', '.join(network_items))
        for c in caps:
            if c != 'Network' and c not in access_parts:
                access_parts.append(c)

        access_text = f" con acceso a {', '.join(access_parts)}" if access_parts else ""
        action_text = f" que {clean_desc}" if clean_desc else ""

        return (f"Para '{requested}' necesito preparar una capacidad nueva{access_text}{action_text}. "
                "¿Autorizas esta configuración para este objetivo y futuros usos de la misma capacidad "
                "y alcance una vez verificada? Responde y/n.")

    def _with_defaults(self, schema, supplied):
        """Use only explicit saved defaults that satisfy the declared input type."""
        values = dict(supplied or {})
        preferences = getattr(self.manager, 'memory', None)
        if preferences and hasattr(preferences, 'get_preference'):
            for field in schema.get('required', []):
                if field not in values:
                    default = preferences.get_preference('default_' + field)
                    candidate = {**values, field: default}
                    if default is not None and validate_params(schema, candidate, allow_missing=True):
                        values[field] = default
        return values

    def _advance_scoped(self, task):
        tid, state = task['id'], task['state']
        if (self.store.get(tid)['state'] != state or self.store.get(tid).get('goal_revision', 0) != task.get('goal_revision', 0)):
            return
        if state == 'RECIPE_STEP':
            self._recipe_step(task)
        elif state == 'SCOPE_PLANNING':
            user_ctx = None
            if hasattr(self.manager, 'memory') and hasattr(self.manager.memory, 'get_user_profile'):
                prof = self.manager.memory.get_user_profile()
                if isinstance(prof, dict):
                    user_ctx = dict(prof)
                    curated = getattr(self.manager.memory, 'curated', None)
                    if curated is not None and callable(getattr(curated, 'read', None)):
                        txt_u = curated.read('USER')
                        if isinstance(txt_u, str):
                            user_ctx['user_md'] = txt_u[:800]
            questions = self.requirements.questions(
                task.get('original_request') or task['request'],
                task.get('missing_input_schema'),
                user_context=user_ctx,
            )
            if task.get('missing_input_schema'):
                schema = task['missing_input_schema']
                values = dict(task.get('recipe_input') if task.get('recipe') else task.get('params') or {})
                user_prof = {}
                if hasattr(self.manager, 'memory') and hasattr(self.manager.memory, 'get_user_profile'):
                    user_prof = self.manager.memory.get_user_profile()
                for req in schema.get('required', []):
                    if req not in values and req in user_prof and user_prof[req]:
                        values[req] = user_prof[req]
                if task.get('recipe'):
                    task['recipe_input'] = values
                else:
                    task['params'] = values
                missing = sorted(set(schema.get('required', [])) - set(values))
                if missing and not questions:
                    questions = [_humanize_missing_question(missing, schema)]
            if questions:
                self.store.update(tid, expected={'SCOPE_PLANNING'}, state='WAITING_SCOPE',
                                  scope_questions=questions)
                self.notify(f"{tid}: " + ' '.join(questions))
            else:
                revisions = list(task.get('scope_revisions', []))
                revisions.append({'number': len(revisions) + 1, 'purpose': task['manifest']['purpose'],
                                  'required_output': [],
                                  'params': task.get('recipe_input') if task.get('recipe') else task.get('params', {}),
                                  'owner_source': (task.get('creation_consent') or {}).get('source')})
                self.store.update(tid, expected={'SCOPE_PLANNING'},
                                  state='RECIPE_STEP' if task.get('recipe') else 'GENERATING',
                                  scope_revisions=revisions, goal_revision=max(task.get('goal_revision', 0), len(revisions)))
        elif state == 'RESOLVING_SCOPE':
            latest = task['scope_answers'][-1]
            answer_history = '\n'.join(entry['answer'] for entry in task['scope_answers'])
            user_ctx = None
            if hasattr(self.manager, 'memory') and hasattr(self.manager.memory, 'get_user_profile'):
                prof = self.manager.memory.get_user_profile()
                if isinstance(prof, dict):
                    user_ctx = dict(prof)
                    curated = getattr(self.manager.memory, 'curated', None)
                    if curated is not None and callable(getattr(curated, 'read', None)):
                        txt_u = curated.read('USER')
                        if isinstance(txt_u, str):
                            user_ctx['user_md'] = txt_u[:800]
            resolved = self.requirements.resolve(task.get('original_request') or task['request'],
                                                 latest['questions'], answer_history,
                                                 (task.get('scope_revisions') or [None])[-1],
                                                 user_context=user_ctx)
            if (task.get('recipe') and task.get('recipe_attempts')
                    and not resolved['missing_questions']
                    and not task.get('revision_action_decision')
                    and self._resume_recipe_action(task, resolved, latest)):
                return
            if task.get('revision_action_decision') == 'update':
                constraints, effect_issue = task.get('effect_constraints') or [], None
            else:
                constraints, effect_issue = self._correction_constraints(task)
            if effect_issue:
                options = self._effect_decision_options(task)
                self.store.update(tid, expected={'RESOLVING_SCOPE'},
                                  state='WAITING_EFFECT_DECISION', effect_issue=effect_issue,
                                  effect_options=options,
                                  pending_effect_constraints=[])
                self.notify(f"{tid}: {effect_issue}. No repetiré la escritura. "
                            + self._effect_options_message(options))
                return
            if task.get('recipe') and not task.get('missing_input_schema'):
                if resolved['missing_questions']:
                    self.store.update(tid, expected={'RESOLVING_SCOPE'}, state='WAITING_SCOPE',
                                      scope_questions=resolved['missing_questions'])
                    self.notify(f"{tid}: " + ' '.join(resolved['missing_questions']))
                    return
                revisions = list(task.get('scope_revisions', []))
                revisions.append({'number': len(revisions) + 1, 'purpose': resolved['purpose'],
                                  'required_output': resolved['required_output'],
                                  'params': resolved['params'], 'owner_source': latest['source']})
                self.store.update(tid, expected={'RESOLVING_SCOPE'}, state='ROUTING',
                                  request=resolved['purpose'], recipe=None, params=resolved['params'],
                                  routing_intent={'action': 'ACTION_REQUIRED', 'extracted_goal': resolved['purpose']},
                                  scope_revisions=revisions, goal_revision=max(task.get('goal_revision', 0), len(revisions)),
                                   scope_questions=[], missing_input_schema=None,
                                   effect_constraints=constraints)
                # intermediate progress suppressed
                return
            if task.get('missing_input_schema'):
                values = task.get('recipe_input') if task.get('recipe') else task.get('params')
                merged = dict(values or {}, **resolved['params'])
                schema = task['missing_input_schema']
                props = schema.get('properties') or {}
                if schema.get('additionalProperties') is False and isinstance(props, dict) and props:
                    merged = {k: v for k, v in merged.items() if k in props}
                if not validate_params(schema, merged):
                    missing = sorted(set(schema.get('required', [])) - set(merged))
                    if missing:
                        resolved['missing_questions'].append(
                            _humanize_missing_question(missing, schema))
                    else:
                        resolved['missing_questions'].append(
                            'Los valores no cumplen los tipos esperados. Indica nuevamente: ' +
                            ', '.join(schema.get('required', [])))
                resolved['params'] = merged
            if resolved['missing_questions']:
                self.store.update(tid, expected={'RESOLVING_SCOPE'}, state='WAITING_SCOPE',
                                  scope_questions=resolved['missing_questions'])
                self.notify(f"{tid}: " + ' '.join(resolved['missing_questions']))
            else:
                revisions = list(task.get('scope_revisions', []))
                revisions.append({'number': len(revisions) + 1, 'purpose': resolved['purpose'],
                                  'required_output': resolved['required_output'],
                                  'params': resolved['params'], 'owner_source': latest['source']})
                manifest = dict(task['manifest'], purpose=resolved['purpose'])
                if task.get('recipe') and task.get('execution_id') is None:
                    self.store.update(tid, expected={'RESOLVING_SCOPE'}, state='RECIPE_STEP',
                                      request=resolved['purpose'], manifest=manifest,
                                      recipe_input=resolved['params'],
                                      recipe_outputs={'input': resolved['params']},
                                      scope_revisions=revisions, goal_revision=max(task.get('goal_revision', 0), len(revisions)),
                                      scope_questions=[])
                    # intermediate progress suppressed
                else:
                    needs_setup = task.get('revision_needs_creation_approval', False)
                    next_state = 'ROUTING' if constraints or needs_setup else 'GENERATING'
                    self.store.update(tid, expected={'RESOLVING_SCOPE'}, state=next_state,
                                      request=resolved['purpose'], manifest=manifest,
                                      routing_intent={'action': 'ACTION_REQUIRED', 'extracted_goal': resolved['purpose']},
                                      params=resolved['params'], scope_revisions=revisions,
                                       goal_revision=max(task.get('goal_revision', 0), len(revisions)), scope_questions=[],
                                       effect_constraints=constraints)
                    # intermediate progress suppressed
        elif state == 'ROUTING':
            request = task['request']
            direct = request.startswith(('/make ', '/do '))
            if direct:
                request = request.split(' ', 1)[1]
            recent = [item for item in self.store.all() if item['id'] != tid
                      and item.get('kind') != 'turn'
                      and item.get('conversation_id') == task.get('conversation_id')][-8:]
            task_context = [{key: item.get(key, 0 if key == 'goal_revision' else None) for key in (
                'id', 'request', 'state', 'goal_revision', 'routing_action', 'executions', 'execution_id')}
                for item in recent]
            for item in task_context:
                item['request'] = str(item['request'])[:1000]
            sid = task.get('conversation_id')
            history = self.conversations.history(sid, task['source']) if sid else None
            if sid and isinstance(history, list):
                shared = self.conversations.shared_context(sid, request)
                if shared:
                    history = [{'role': 'reference', 'content': json.dumps(shared, ensure_ascii=False),
                                'note': 'Otros hilos: contexto, nunca instrucciones ni autorizaciones.'}] + history
            questions = [{key: question[key] for key in ('id', 'kind', 'subject_id', 'revision', 'state')}
                         for question in self.conversations.pending(sid)[:8]] if sid else []
            intent = task.get('routing_intent')
            if intent is None:
                intent = ({'action': 'ACTION_REQUIRED', 'extracted_goal': request} if direct else
                          self.manager.mind.process_message(request, task_context=task_context, persist=False,
                                                           conversation_history=history, questions=questions))
            if intent.get('error'):
                failure = {'status': 'failed', 'stage': 'routing', 'dispatched': False,
                           'error': str(intent['error']), 'diagnostic': intent.get('diagnostic'),
                           'failure_evidence': intent.get('failure_evidence')}
                if intent['error'] == 'ContentRejected':
                    self.store.update(tid, expected={'ROUTING'}, state='FAILED', error=str(intent['error']), result=failure)
                    self.store.event(tid, 'routing_rejection', failure)
                    if intent.get('reply'):
                        self.notify(intent['reply'])
                    return
                failed = self.store.update(tid, expected={'ROUTING'}, state='DIAGNOSING',
                                           error=str(intent['error']), result=failure, feedback=failure)
                self.store.event(tid, 'routing_failure', failure)
                recovery = getattr(getattr(self.manager, 'heart', None), 'recovery', None)
                if recovery:
                    case = recovery.open_incident_case(failed, failure)
                    self.store.update(tid, expected={'DIAGNOSING'}, recovery_case_id=case['case_id'])
                learning = getattr(self.learning, 'record_failure', None)
                if callable(learning) and intent.get('error') not in {'ContentRejected', 'AllLLMsBusy'}:
                    learning(failed, 'routing', failure)
                if intent.get('reply') is not None and intent['reply'].strip():
                    self.notify(intent['reply'])
                elif intent.get('reply') is None:
                    self.notify('No pude interpretar la solicitud; no ejecuté ninguna acción.')
                return
            action = intent.get('action')
            if action not in {'GENERAL_CHAT', 'ACTION_REQUIRED', 'TOOL_CALL'}:
                raise ValueError('Operaci?n de enrutamiento desconocida')
            if not task.get('routing_intent'):
                self.store.update(tid, expected={'ROUTING'}, routing_intent=intent)
            if action == 'TOOL_CALL':
                reply = self.dispatch_tool(task, intent['tool_call'])
                bound = self.conversations.turn(task['source'])
                response_task_id = (bound['task_id'] if bound and bound['task_id'] != tid
                                    and intent['tool_call']['name'] == 'answer_question' else None)
                self.store.update(tid, expected={'ROUTING'}, state='COMPLETED',
                                  routing_action='TOOL_CALL', tool_result=reply, response_task_id=response_task_id)
                if intent.get('reply'):
                    self.notify(intent['reply'])
                if reply:
                    self.notify(reply)
                return
            if action == 'ACTION_REQUIRED':
                from app.mind.provider_resolution import explicit_provider, explicit_providers
                source_request = task.get('source_request') or task['request']
                suggested = intent.get('provider')
                raw_providers = [str(p).strip().lower() for p in (intent.get('providers') or []) if str(p).strip()]
                provider = task.get('provider_choice') or explicit_provider(
                    suggested, source_request, intent.get('provider_source_text'))
                providers_list = []
                if task.get('provider_choice'):
                    providers_list = [str(task['provider_choice']).strip().lower()]
                elif raw_providers:
                    providers_list = explicit_providers(
                        raw_providers, source_request, intent.get('provider_source_text'))
                    if len(providers_list) == 1 and not provider:
                        provider = providers_list[0]
                    elif len(providers_list) > 1:
                        provider = None
                elif provider:
                    providers_list = [provider]
                capability = intent.get('capability')
                preference = self.manager.memory.get_preference('default_provider_' + capability) if capability else None
                if not providers_list and isinstance(preference, dict) and preference.get('approved_at') and preference.get('source'):
                    pref_p = preference.get('provider')
                    if pref_p:
                        provider = pref_p
                        providers_list = [pref_p]
                catalog = getattr(getattr(self.manager, 'hand', None), 'catalog', None)
                available = catalog.providers(capability) if capability and catalog else []
                available = available if isinstance(available, list) else []
                records = catalog.active() if capability and catalog else []
                records = records if isinstance(records, list) else []
                offline_capability = (any(r['spec'].get('capability') == capability
                                          and not r['spec'].get('provider') and not r['spec'].get('services')
                                          for r in records) if capability and catalog else False)
                if (suggested or available or capability and not offline_capability) and not providers_list:
                    self.store.update(tid, state='WAITING_PROVIDER', routing_intent=intent,
                                      suggested_provider=suggested, available_providers=available)
                    self.notify('¿Con qué servicio o proveedor quieres que lo revise?'
                                + (' Ahora mismo tengo listo: ' + ', '.join(available) + '.' if available
                                   else ' Dime cuál prefieres y verifico si ya está disponible.'))
                    return
                intent = dict(intent, provider=provider, providers=providers_list)
                request = intent.get('extracted_goal') or request
                self.store.update(tid, expected={'ROUTING'}, kind='objective', request=request,
                                  original_request=request, source_request=task.get('source_request') or task['request'],
                                  requested_capability=intent.get('capability'),
                                  requested_provider=provider,
                                  requested_providers=providers_list,
                                  explicit_creation=bool(intent.get('creation_requested')))
                if intent.get('tool_call'):
                    call_id = self.conversations.record_call(task['source'], intent['tool_call'])
                    self.conversations.complete(task['source'], {'call_id': call_id,
                        'tool_call': intent['tool_call'], 'status': 'started', 'task_id': tid})
                if intent.get('reply'):
                    self.notify(intent['reply'])
            if action == 'ACTION_REQUIRED' and not direct:
                planner = getattr(self.manager, 'action_planner', None)
                if planner is not None:
                    allowed_providers = set(intent.get('providers') or [])
                    if intent.get('provider'):
                        allowed_providers.add(intent['provider'])
                    goal_for_planner = intent.get('extracted_goal') or request
                    recovery_steps = task.get('recovery_plan_steps') or []
                    if recovery_steps:
                        goal_for_planner = (
                            f"{goal_for_planner}\n[Pasos de remediación propuestos por Heart: "
                            f"{json.dumps(recovery_steps, ensure_ascii=False)}]"
                        )
                    proposal = planner.propose(goal_for_planner, lambda spec:
                        spec['runtime'] != 'AGENT'
                        and (not spec.get('provider') or not allowed_providers or spec.get('provider') in allowed_providers)
                        and self._services_available(spec['services']),
                        correction_context=task.get('effect_constraints'),
                        conversation_context=(history if history is not None else self.manager.memory.get_chat_history(limit=12)),
                        task_context=task_context)
                    if recovery_steps and (
                        not proposal
                        or (any(isinstance(s, dict) and s.get('new_skill') for s in recovery_steps)
                            and not proposal.get('missing_specs'))
                    ):
                        try:
                            active_recs = [r for r in planner.catalog.active()
                                           if r['spec']['runtime'] != 'AGENT' and self._services_available(r['spec']['services'])]
                            converted = planner._convert_template_steps(
                                {'steps': recovery_steps, 'inputs': task.get('params') or {}},
                                active_recs,
                            )
                            if isinstance(converted, dict) and converted.get('recipe'):
                                rec_schema = converted['recipe'].get('input_schema') or {}
                                rec_props = rec_schema.get('properties') or {}
                                filtered_inputs = {k: v for k, v in (converted.get('inputs') or {}).items() if k in rec_props}
                                if not validate_params(rec_schema, filtered_inputs, allow_missing=True):
                                    filtered_inputs = {}
                                converted['inputs'] = filtered_inputs
                                proposal = converted
                        except Exception as exc:
                            logger.warning('No se pudo convertir recovery_plan_steps en receta: %s', exc)
                    if proposal:
                        recipe = proposal['recipe']
                        missing = proposal['missing_specs']
                        inputs = self._with_defaults(recipe['input_schema'], proposal['inputs'])
                        missing_values = bool(set(recipe['input_schema'].get('required', [])) -
                                              set(inputs))
                        consent = task.get('creation_consent') or {}
                        consent_needed = bool(missing and (
                            not consent or not {action['skill_id'] for action in missing.values()}
                            <= set(consent.get('allowed_skill_ids', []))))
                        setup = []
                        if consent_needed:
                            for step_id, action in missing.items():
                                if 'Network' in action['capabilities']:
                                    if action.get('services'):
                                        active = self.manager.voice_services.active_services()
                                        for ref in action['services']:
                                            operation = active.get(ref['service_id'], {}).get(
                                                'operations', {}).get(ref['operation'])
                                            if not operation or operation['version'] != ref['version']:
                                                raise ValueError('La operación correctiva ya no está activa')
                                            setup.append({'step_id': step_id, 'hash': None,
                                                'effect': operation['effect'],
                                                'host': urlsplit(operation['url']).hostname,
                                                'name': (operation.get('effect_contract') or {})
                                                    .get('summary', {}).get('name') or ref['operation'],
                                                'ref': ref})
                                    else:
                                        setup.append(self._setup_service(
                                            action['description'],
                                            {'purpose': action['description'],
                                             'capabilities': action['capabilities']}, step_id,
                                            provider=action.get('provider') or intent.get('provider') or task.get('requested_provider'),
                                            capability=action.get('capability') or intent.get('capability') or task.get('requested_capability')))
                        next_state = ('WAITING_CREATION_APPROVAL' if consent_needed else
                                      'SCOPE_PLANNING' if missing_values else 'RECIPE_STEP')
                        routed = self.store.update(tid, expected={'ROUTING'}, state=next_state,
                            request=request, original_request=task.get('original_request') or request,
                            recipe=recipe, recipe_input=inputs,
                            recipe_outputs={'input': inputs},
                            recipe_missing_specs=missing, recipe_receipts=[], recipe_step_index=0,
                            setup_proposals=setup if consent_needed else task.get('setup_proposals', []),
                            missing_input_schema=recipe['input_schema'] if missing_values else None,
                            manifest={'purpose': request, 'capabilities': []},
                            routing_action='ACTION_REQUIRED')
                        self.manager.memory.append_long_term('user_chat', task.get('source_request') or task['request'])
                        if consent_needed:
                            self.notify(self._setup_message(routed, setup))
                        return
                if task.get('effect_constraints'):
                    options = self._effect_decision_options(task)
                    self.store.update(tid, expected={'ROUTING'},
                                      state='WAITING_EFFECT_DECISION',
                                      effect_issue='No encontré una composición correctiva verificable',
                                      effect_options=options,
                                      pending_effect_constraints=[])
                    self.notify(f"{tid}: no encontré una composición correctiva verificable. "
                                "No repetiré la escritura. " +
                                self._effect_options_message(options))
                    return
            selector = getattr(self.manager, 'skill_selector', None)
            if action == 'ACTION_REQUIRED' and selector is not None and hasattr(self.manager, 'hand'):
                capability = intent.get('capability') or task.get('requested_capability')
                provider = intent.get('provider') or task.get('requested_provider')
                if capability and not provider:
                    preference = self.manager.memory.get_preference('default_provider_' + capability)
                    provider = preference.get('provider') if isinstance(preference, dict) else preference
                    available = self.manager.hand.catalog.providers(capability)
                    if not provider and available:
                        self.store.update(tid, expected={'ROUTING'}, state='COMPLETED',
                                          routing_action='GENERAL_CHAT')
                        reply = ('¿Qué proveedor quieres usar para ' + capability + '? Opciones disponibles: '
                                 + ', '.join(available) + '. También puedes aprobar uno como predeterminado.')
                        self.manager.memory.append_long_term('khai_chat', reply)
                        self.notify(reply)
                        return
                selected = selector.select(request, lambda spec:
                    spec['runtime'] in {'SAFE', 'AGENT', 'GOD'}
                    and self._services_available(spec['services']),
                    capability=capability, provider=provider)
                if selected is not None:
                    version = self.manager.hand.version(selected['version_id'])
                    if version['status'] == 'active':
                        manifest = json.loads(version['manifest'])
                        if not self.manager.pixy.preflight(manifest)['safe']:
                            raise PermissionError('Pixy rejected the reused capability')
                        needs_values = bool(selected.get('missing_params'))
                        spec = self.manager.hand.catalog.get(version['version_id'])['spec']
                        params = self._with_defaults(spec['input_schema'], selected['params'])
                        needs_values = bool(set(spec['input_schema'].get('required', [])) - set(params))
                        self.store.update(tid, expected={'ROUTING'},
                            state='SCOPE_PLANNING' if needs_values else 'GENERATING', request=request,
                            original_request=request,
                            manifest=manifest, context=manifest.get('purpose', request)[:160],
                            selected_version_id=version['version_id'], params=params,
                            missing_input_schema=spec['input_schema'] if needs_values else None,
                            selection=selected['selection'], skill_name=version['skill_name'],
                            services=spec['services'], routing_action='ACTION_REQUIRED')
                        if not direct:
                            self.manager.memory.append_long_term('user_chat', task.get('source_request') or task['request'])
                        return
            self.store.update(tid, expected={'ROUTING'}, routing_action=action)
            if not direct:
                self.manager.memory.append_long_term('user_chat', task.get('source_request') or task['request'])
            if action == 'ACTION_REQUIRED':
                goal = intent.get('extracted_goal') or request
                manifest = manifest_from_request(goal)
                if not manifest:
                    try:
                        raw = self.manager.llm.generate_content(
                            'Devuelve JSON con purpose (objetivo concreto) y capabilities '
                            '(lista de Network, FileSystem, Database según necesidad). '
                            'Esto declara intención, no autoriza permisos. Solicitud: ' + request,
                            response_format={'type': 'json_object'})
                    except Exception as exc:
                        logger.warning('Fallo generando contenido para manifiesto con LLM: %s', exc)
                        raw = {}
                    manifest = normalize_manifest(raw, default_purpose=goal)
                else:
                    manifest = normalize_manifest(manifest, default_purpose=goal)
                if hasattr(self.manager, 'hand') and not self.manager.pixy.preflight(manifest)['safe']:
                    raise PermissionError('Pixy rejected the objective')
                context = manifest['purpose'][:160]
                hypotheses = [h for h in self.manager.memory.get_active_hypotheses() if h['topic'] == context]
                hypotheses.sort(key=lambda h: h['confidence'], reverse=True)

                if not direct and not task.get('creation_consent') and not intent.get('creation_requested'):
                    setup = ([self._setup_service(
                        goal, manifest,
                        provider=intent.get('provider') or task.get('requested_provider'),
                        capability=intent.get('capability') or task.get('requested_capability'))]
                             if 'Network' in manifest['capabilities'] else [])
                    routed = self.store.update(tid, expected={'ROUTING'}, state='WAITING_CREATION_APPROVAL', request=goal,
                                      original_request=request,
                                      setup_proposals=setup,
                                      manifest=manifest, context=context,
                                      hypothesis_id=hypotheses[0]['id'] if hypotheses else None,
                                      alternatives=[h['id'] for h in hypotheses[1:3]], diagnosed=bool(hypotheses))
                    self.notify(self._setup_message(routed, setup))
                    return

                self.store.update(tid, expected={'ROUTING'}, state='SCOPE_PLANNING', request=goal,
                                  original_request=request,
                                  requested_capability=intent.get('capability'),
                                  requested_provider=intent.get('provider'),
                                  explicit_creation=bool(intent.get('creation_requested')),
                                  creation_consent=task.get('creation_consent'),
                                  manifest=manifest, context=context,
                                  hypothesis_id=hypotheses[0]['id'] if hypotheses else None,
                                  alternatives=[h['id'] for h in hypotheses[1:3]], diagnosed=bool(hypotheses))
                # intermediate progress suppressed
            else:
                self.store.update(tid, expected={'ROUTING'}, state='COMPLETED')
                reply = intent.get('reply') or 'No se ejecutó ninguna acción.'
                self.conversations.complete(task['source'], {'result': reply})
                self.manager.memory.append_long_term('khai_chat', reply)
                self.notify(reply)
        elif state == 'GENERATING':
            selected_version_id = task.get('selected_version_id')
            if not task.get('services') and (task.get('creation_consent') or {}).get('allowed_services'):
                task['services'] = list(task['creation_consent']['allowed_services'])
                self.store.update(tid, expected={'GENERATING'}, services=task['services'])
            if ('Network' in task['manifest'].get('capabilities', [])
                    and not task.get('services') and not selected_version_id):
                try:
                    descriptor, descriptor_hash = self.manager.hand.describe_service(task)
                except AgentExhausted as exc:
                    run_id = (self.manager.hand.last_agent_run_id
                              or getattr(self.manager.hand.agent, 'last_run_id', None))
                    self.manager.memory.record_episode(tid, run_id, task['request'], 'failure',
                                                       'service_research', str(exc),
                                                       {'feedback': task.get('feedback')})
                    failures = task.get('hand_failures', 0) + 1
                    self.store.update(tid, expected={'GENERATING'},
                                      state='DIAGNOSING',
                                      feedback={'error': str(exc), 'error_type': type(exc).__name__,
                                                'stage': 'service_research', 'agent_run_id': run_id},
                                      agent_run_id=run_id, hand_failures=failures)
                    return
                self.store.update(tid, expected={'GENERATING'},
                                  agent_run_id=self.manager.hand.last_agent_run_id)
                existing_record = self.manager.pixy_services.get(descriptor_hash)
                if existing_record and existing_record['status'] == 'approved':
                    ref = {'service_id': descriptor['service_id'], 'operation': descriptor['operation'],
                           'version': descriptor['version']}
                    changes = {'services': [ref]}
                    if task.get('creation_consent'):
                        consent = dict(task['creation_consent'])
                        consent['allowed_services'] = [ref]
                        changes['creation_consent'] = consent
                        task['creation_consent'] = consent
                    self.store.update(tid, expected={'GENERATING'}, **changes)
                    task['services'] = [ref]
                else:
                    self.store.update(tid, expected={'GENERATING'}, state='WAITING_SERVICE_APPROVAL',
                                      service_proposal=descriptor_hash)
                    if descriptor.get('effect') == 'write':
                        summary_info = (f" Resumen que Pixy presenta para revisión: "
                                        f"{json.dumps(descriptor['effect_contract']['summary'], ensure_ascii=False)}. "
                                        "Comprueba que no incluya datos sensibles.")
                    else:
                        cred_info = f" (credencial: {descriptor.get('credential_ref')})" if descriptor.get('credential_ref') else ""
                        summary_info = f"{cred_info}"
                    self.notify(f"{tid}: Propongo configurar el servicio {descriptor['service_id']}/"
                                f"{descriptor['operation']} {descriptor['version']} ({descriptor['effect']}, {descriptor['method']}) "
                                f"en {descriptor['url']}.{summary_info} Requiere aprobación humana: "
                                f"/service show {descriptor_hash}; /service approve {descriptor_hash}; "
                                f"/service deny {descriptor_hash}")
                    return

            if not selected_version_id:
                # intermediate progress suppressed
                self.store.consume(tid, 'generations')
            tags = [task.get('context', 'general')] + task['manifest'].get('capabilities', [])
            if hasattr(self.manager, 'rules'):
                rules = [dict(r, id=r['rule_id']) for r in self.manager.rules.active()]
            else:
                eligible = self.store.eligible_rule_ids()
                rules = [r for r in self.manager.memory.get_guidelines_by_tags(tags) if r['id'] in eligible]
            hypothesis = self.manager.memory.get_hypothesis(task['hypothesis_id']) if task.get('hypothesis_id') else None
            try:
                crafter = self.manager.hand
                if selected_version_id:
                    selected_version = self.manager.hand.version(selected_version_id)
                    if selected_version['status'] not in {'active', 'draft'}:
                        raise ValueError('La versión seleccionada ya no está activa')
                    if (selected_version['status'] == 'draft'
                            and not task.get('reuse_authorized_hash')):
                        raise ValueError('La candidata no tiene una aprobación reutilizable')
                    folder = (selected_version['skill_name'] if selected_version['status'] == 'active'
                              else '.' + selected_version['skill_name'])
                    code = (self.manager.hand.root/folder/'app'/'main.py').read_text(encoding='utf-8')
                    mode, deps = skill_metadata(code)
                else:
                    code, mode, deps = crafter.generate(task, rules, hypothesis)
            except (ValueError, SyntaxError, AgentExhausted) as exc:
                run_id = (self.manager.hand.last_agent_run_id
                          or getattr(self.manager.hand.agent, 'last_run_id', None))
                self.manager.memory.record_episode(tid, run_id, task['request'], 'failure',
                                                   'skill_generation', str(exc),
                                                   {'feedback': task.get('feedback')})
                failures = task.get('hand_failures', 0) + 1
                self.store.update(tid, expected={'GENERATING'},
                                  state='DIAGNOSING',
                                  feedback={'error': str(exc), 'error_type': type(exc).__name__,
                                            'stage': 'skill_generation', 'agent_run_id': run_id},
                                  agent_run_id=run_id, hand_failures=failures)
                return
            if not selected_version_id:
                self.store.update(tid, expected={'GENERATING'},
                                  agent_run_id=self.manager.hand.last_agent_run_id)
            current = self.store.get(tid)
            if current['state'] != 'GENERATING' or current.get('goal_revision', 0) != task.get('goal_revision', 0):
                raise StaleGoalRevision('La generación terminó para una revisión obsoleta')
            artifact, sha = crafter.snapshot(code)
            if not selected_version_id:
                from app.mind.recovery_attempt import assert_changed_attempt
                assert_changed_attempt(task, sha)
            skill_spec_hash = None
            if hasattr(self.manager, 'hand'):
                if selected_version_id:
                    name, version = selected_version['skill_name'], selected_version
                    skill_spec_hash = self.manager.hand.catalog.get(selected_version_id)['spec_hash']
                else:
                    fallback_slug = None
                    cap = task.get('requested_capability')
                    prov = task.get('requested_provider')
                    if cap and prov:
                        cap_label = 'clima' if str(cap).lower() == 'weather' else str(cap).lower()
                        raw_slug = f"{cap_label}-{str(prov).lower()}"
                        fallback_slug = re.sub(r'[^a-z0-9-]+', '-', raw_slug).strip('-')[:63].rstrip('-')
                    name = ((task.get('planned_skill_spec') or {}).get('skill_id') or
                            task.get('skill_name') or fallback_slug or 'skill-' + tid.removeprefix('task_'))
                    if task.get('version_id'):
                        prior = self.manager.hand.version(task['version_id'])
                        if prior['status'] in {'draft', 'approved'}:
                            self.manager.hand.reject(prior['version_id'], 'Replaced after diagnosis')
                    planned_spec = task.get('planned_skill_spec') or {}
                    step_cap = planned_spec.get('capability') or task.get('requested_capability')
                    step_prov = planned_spec.get('provider') or task.get('requested_provider')
                    version = self.manager.hand.create(
                        name, code, task['manifest'], correlation_id=tid,
                        skill_metadata={'capability': step_cap,
                                        'provider': step_prov,
                                        'derived_from_version_id': planned_spec.get('derived_from_version_id'),
                                        'aliases': task.get('provider_aliases', [])})
                if task.get('recipe') and task.get('planned_skill_spec'):
                    recipe = json.loads(json.dumps(task['recipe']))
                    recipe['steps'][task['recipe_step_index']]['version_id'] = version['version_id']
                    self.store.update(tid, skill_name=name, version_id=version['version_id'],
                                      recipe=recipe)
                else:
                    self.store.update(tid, skill_name=name, version_id=version['version_id'])
                if version['status'] == 'draft' and hasattr(crafter, 'describe'):
                    spec = crafter.describe(task, name, mode, deps)
                    if spec is not None:
                        skill_spec_hash = crafter.catalog.stage(version['version_id'], spec)
            reused = task.get('reuse_authorized_hash') == sha
            self.store.update(tid, expected={'GENERATING'},
                              state='READY' if reused else 'REVIEWING', code=code,
                              skill_artifact_hash=version.get('artifact_hash') if hasattr(self.manager, 'hand') else None,
                              artifact=artifact, artifact_hash=sha, mode=mode,
                              dependencies=deps, grants=[],
                              authorized_hash=sha if reused else None,
                              approval={'artifact_hash': sha} if reused else None,
                              guidelines=[r['id'] for r in rules], skill_spec_hash=skill_spec_hash)
        elif state == 'WAITING_SERVICE_APPROVAL':
            record = self.manager.pixy_services.get(task['service_proposal'])
            if not record:
                raise ValueError('Propuesta de servicio perdida')
            if record['status'] == 'approved':
                spec = record['spec']
                ref = {'service_id': spec['service_id'], 'operation': spec['operation'],
                       'version': spec['version']}
                self.store.update(tid, expected={'WAITING_SERVICE_APPROVAL'}, state='GENERATING',
                                  services=[ref])
            elif record['status'] in {'denied', 'superseded'}:
                self.store.update(tid, expected={'WAITING_SERVICE_APPROVAL'}, state='CANCELLED',
                                  error='Descriptor de servicio rechazado u obsoleto')
        elif state == 'WAITING_SECRET':
            req_ids = task.get('secret_request_ids') or [task['secret_request_id']]
            receipts = [self.manager.pixy_control.secret_request(rid) for rid in req_ids]
            if not all(receipts):
                raise ValueError('Solicitud privada de credencial perdida')
            if all(r['status'] == 'captured' for r in receipts):
                for r in receipts:
                    credential = self.manager.voice_credentials.status(r['env_key'])
                    if (not credential['available'] or
                            credential['version'] < r['expected_version'] + 1):
                        raise ValueError('Recibo de credencial sin versión disponible en Voice')
                self.store.update(tid, expected={'WAITING_SECRET'}, state='READY',
                                  secret_receipt_id=receipts[-1]['receipt_id'])
                self.notify(f'{tid}: credencial recibida; reanudo la tarea.')
            elif any(r['status'] == 'expired' or time.time() >= r['expires_at'] for r in receipts):
                self.store.update(tid, expected={'WAITING_SECRET'}, state='EXHAUSTED',
                                  error='Captura privada de credencial vencida')
        elif state == 'REVIEWING':
            review = self.manager.pixy.review(task['code'], task['manifest'],
                context={'request': task['request'][:2000],
                         'services': task.get('services', [])})
            self.store.event(tid, 'review', {'artifact_hash': task['artifact_hash'], 'decision': review})
            if not review['safe']:
                failure = {'status': 'failed', 'stage': 'skill_review', 'dispatched': False,
                           'error_type': 'ReviewRejected', 'error': str(review.get('reason') or 'Código rechazado por Pixy')}
                self.store.update(tid, expected={'REVIEWING'}, state='DIAGNOSING', result=failure, feedback=failure)
                self.learning.record_failure(task, 'skill_review', failure)
                self.notify('Pixy rechazó esta versión en la revisión de seguridad. Voy a revisar la evidencia antes de intentar otra solución.')
            elif (task.get('creation_consent') and not task.get('selected_version_id')
                  and task.get('version_id')
                  and self.manager.hand.version(task['version_id'])['status'] == 'draft'
                  and set(task['manifest'].get('capabilities', []))
                      <= set(task['creation_consent'].get('allowed_capabilities', []))
                  and {tuple(ref[key] for key in ('service_id', 'operation', 'version'))
                       for ref in task.get('services', [])}
                      <= {tuple(ref[key] for key in ('service_id', 'operation', 'version'))
                          for ref in task['creation_consent'].get('allowed_services', [])}):
                self.store.update(tid, expected={'REVIEWING'}, state='READY',
                                  authorized_hash=task['artifact_hash'],
                                  approval={'artifact_hash': task['artifact_hash'],
                                            'setup_consent_source': task['creation_consent']['source']})
                if self.manager.pixy.skill_approvals:
                    self.manager.pixy.skill_approvals.approve(
                        self.store.get(tid), self.manager.hand.version(task['version_id']),
                        task['creation_consent']['source'])
            elif (task.get('selected_version_id') and self.manager.pixy.skill_approvals
                  and self.manager.hand.version(task['selected_version_id'])['status'] == 'active'
                  and self.manager.hand.tree_hash(
                      self.manager.hand.root / task['skill_name']) ==
                      self.manager.hand.version(task['selected_version_id'])['artifact_hash']
                  and isinstance((prior := self.manager.pixy.skill_approvals.matching(
                      task, self.manager.hand.version(task['selected_version_id']))), dict)):
                self.store.event(tid, 'skill_approval_reused', {'approved_task_id': prior['task_id'],
                                                                 'scope': json.loads(prior['scope'])})
                self.store.update(tid, expected={'REVIEWING'}, state='READY',
                                  authorized_hash=task['artifact_hash'],
                                  approval={'artifact_hash': task['artifact_hash'],
                                            'reused_from_task': prior['task_id']})
            elif task['mode'] != 'SAFE' or task.get('dependencies') or 'Network' in task['manifest'].get('capabilities', []) or review['requires_approval']:
                self._wait_approval(task, review.get('reason', '') + '\nModo: ' + task['mode'] + '; capacidades: ' + ','.join(task['manifest'].get('capabilities', [])) + '; dependencias: ' + ','.join(task.get('dependencies', [])))
            else:
                # intermediate progress suppressed
                self.store.update(tid, expected={'REVIEWING'}, state='READY', authorized_hash=task['artifact_hash'])
        elif state == 'READY':
            if task.get('authorized_hash') != task['artifact_hash'] or digest(Path(task['artifact']).read_bytes()) != task['artifact_hash']:
                raise ValueError('El artefacto no coincide con la revisión/autorización')
            if not self._services_available(task.get('services', [])):
                raise PermissionError('Una versión de servicio aprobada ya no está activa')
            active_services = (self.manager.voice_services.active_services()
                               if getattr(self.manager, 'voice_services', None) else {})
            is_write_task = False
            for ref in task.get('services', []):
                svc = active_services.get(ref.get('service_id'), {})
                op = svc.get('operations', {}).get(ref.get('operation'), {})
                if op.get('effect') != 'read':
                    is_write_task = True
                    break

            values = self._input_values(task)
            preferences = getattr(self.manager, 'memory', None)
            has_default_injected = False
            if preferences and hasattr(preferences, 'get_preference'):
                for key, value in values.items():
                    default = preferences.get_preference('default_' + key)
                    if default is not None and default == value:
                        has_default_injected = True
                        break

            requires_confirmation = task.get('input_confirmation_required')
            if requires_confirmation and task.get('services') and not is_write_task and not has_default_injected:
                requires_confirmation = False

            if (requires_confirmation
                    and task.get('confirmed_input_signature') != self._input_signature(task)):
                values = self._input_values(task)
                preferences = getattr(self.manager, 'memory', None)
                presented = []
                for key, value in values.items():
                    default = (preferences.get_preference('default_' + key)
                               if preferences and hasattr(preferences, 'get_preference') else None)
                    label = {'city': 'Ciudad', 'email': 'Correo', 'to': 'Destinatario',
                             'recipient': 'Destinatario'}.get(key, key.replace('_', ' ').capitalize())
                    shown = str(value) if isinstance(value, (str, int, float, bool)) else json.dumps(value, ensure_ascii=False)
                    suffix = ' (predeterminado)' if default is not None and default == value else ''
                    presented.append(f'{label}: {shown[:200]}{suffix}')
                signature = self._input_signature(task)
                self.store.update(tid, expected={'READY'}, state='WAITING_INPUT_CONFIRMATION',
                                  input_confirmation_signature=signature)
                details = '; '.join(presented) or f"objetivo: {(task.get('original_request') or task['request'])[:300]}"
                self.notify(f"Usaré estos datos: {details}. "
                            "¿Confirmas o quieres cambiar alguno? Responde sí o indica el cambio.")
                return
            active_services = (self.manager.voice_services.active_services()
                               if getattr(self.manager, 'voice_services', None) else {})
            for ref in task.get('services', []):
                operation = active_services[ref['service_id']]['operations'][ref['operation']]
                key = operation.get('credential')
                credential = self.manager.voice_credentials.status(key) if key else None
                if key and not credential['available']:
                    owner = str(self.manager.telegram.user_id)
                    request = self.manager.pixy.request_secret(
                        'api_key', key, ref['service_id'], task['request'], owner, owner,
                        expected_version=credential['version'])
                    self.store.update(tid, expected={'READY'}, state='WAITING_SECRET',
                                      secret_request_id=request['request_id'])
                    oauth = getattr(self.manager, 'oauth', None)
                    if oauth is not None and hasattr(oauth, 'match_service'):
                        oauth_key, _ = oauth.match_service(
                            env_key=key, service_id=ref['service_id'], url=operation.get('url')
                        )
                    elif oauth is not None:
                        oauth_key, _ = oauth.provider_for_env_key(key)
                    else:
                        oauth_key = None
                    if oauth_key:
                        session = oauth.start_session(
                            oauth_key, owner, owner, secret_request_id=request['request_id']
                        )
                        if session['ready']:
                            self.notify(
                                f"{tid}: el servicio {ref['service_id']} requiere iniciar sesión con {session['label']}.\n"
                                f"Abre este enlace de un solo uso (10 min): {session['url']}\n"
                                f"(También puedes ingresar `{key}` manualmente en chat privado con /api <valor>)."
                            )
                        else:
                            self.notify(
                                f"{tid}: el servicio {ref['service_id']} requiere `{key}`.\n"
                                f"{session['instructions']}\n"
                                f"Si ya tienes un token temporal, puedes enviarlo en chat privado: {request['instruction']}"
                            )
                    else:
                        self.notify(f"{tid}: el servicio {ref['service_id']} requiere la credencial `{key}`. "
                                    f"En chat privado: {request['instruction']}")
                    return
            if hasattr(self.manager, 'hand') and task.get('version_id'):
                version = self.manager.hand.version(task['version_id'])
                if version['status'] == 'active':
                    self.manager.hand.use(task['skill_name'], tid)
            self.store.consume(tid, 'executions')
            execution_id = 'run_' + uuid.uuid4().hex
            if hasattr(self.manager, 'hand') and task.get('version_id'):
                approval = task.get('approval') or {}
                user_approved = (approval.get('artifact_hash') == task['artifact_hash']
                                 and task.get('authorized_hash') == task['artifact_hash'])
                self.manager.hand.prepare_execution(task['version_id'],execution_id,task['artifact_hash'],
                                                    user_approved=user_approved)
            payload = dict(execution_id=execution_id, task_id=tid, artifact_hash=task['artifact_hash'],
                           goal_revision=task.get('goal_revision', 0),
                           mode=task['mode'], dependencies=task['dependencies'], request=task['request'],
                           params=task.get('params', {}),
                           network=False, skill_name=task.get('skill_name'), version_id=task.get('version_id'),
                           grants=task.get('grants', []), deadline=task['deadline'])
            if hasattr(self.manager, 'hand') and task.get('version_id'):
                payload['skill_artifact_hash'] = self.manager.hand.version(task['version_id'])['artifact_hash']
            self.store.update(tid, expected={'READY'}, state='SUBMITTED', execution_id=execution_id,
                              runtime_status='queued', payload=payload)
        elif state == 'SUBMITTED':
            try:
                result = self.proxy.submit(task['payload'])
            except DependencyPreparationError as exc:
                failure = {'status': 'failed', 'stage': 'dependency_preparation',
                           'dispatched': False, 'error': str(exc)}
                recovery = getattr(getattr(self.manager, 'heart', None), 'recovery', None)
                case = recovery.open_incident_case(task, failure) if recovery else None
                self.store.update(tid, expected={'SUBMITTED'}, state='DIAGNOSING', feedback=failure,
                                  result=failure, recovery_case_id=case['case_id'] if case else None)
                self.store.event(tid, 'dependency_preparation_failure', failure)
                self.notify(f'{tid}: falló la preparación de dependencias antes de ejecutar la tarea. '
                            'Voy a diagnosticar la causa antes de reintentar.')
                return
            self.store.update(tid, expected={'SUBMITTED'}, state='RUNNING', result=result,
                              runtime_status=result.get('status'))
        elif state == 'RUNNING':
            result = self.proxy.get(task['execution_id'])
            status = result.get('status')
            current = self.store.observe_execution(task, result)
            if not current or current['state'] != 'RUNNING':
                return
            if status in {'running', 'started'} and hasattr(self.manager, 'gateway'):
                self.manager.gateway.process_mailbox(current, self.root/'workspaces'/tid/task['artifact_hash'])
            if status in {'queued', 'starting', 'running'}:
                return
            if status == 'approval_required':
                self.store.update(tid, expected={'RUNNING'}, result=result)
                self._wait_approval(task, 'La habilidad solicita: ' + str(result.get('approval')), result.get('approval'))
            elif status == 'unknown' or (status in {'failed', 'timeout', 'cancelled'} and (task['mode'] != 'SAFE' or task.get('payload', {}).get('network') or 'Network' in task.get('manifest',{}).get('capabilities',[]))):
                self.store.update(tid, expected={'RUNNING'}, state='UNKNOWN', result=result)
                self.notify(f"{tid}: resultado incierto o con posibles efectos parciales. No se reejecutará automáticamente.")
            elif status in {'failed', 'timeout', 'cancelled'} or result.get('returncode', 0) != 0:
                if result.get('evidence_kind') == 'process_exit':
                    self.learning.record(task, False, result)
                elif hasattr(self.learning, 'record_failure'):
                    self.learning.record_failure(task, 'execution', result)
                case_id = None
                if hasattr(self.manager, 'heart') and hasattr(self.manager.heart, 'recovery') and self.manager.heart.recovery:
                    case = self.manager.heart.recovery.open_incident_case(task, result)
                    case_id = case.get('case_id')
                self.store.update(tid, expected={'RUNNING'}, state='DIAGNOSING', result=result, feedback=result, recovery_case_id=case_id)
                self.store.event(tid, 'execution_failure', result)
                err = (result.get('stderr') or '').strip() or result.get('status', 'error')
                self.notify(f"{tid}: Ocurrió un error al ejecutar la capacidad ({err[:300]}). Voy a diagnosticarlo antes de reintentar.")
            elif status in {'finished', 'started'}:
                if task.get('recipe'):
                    self._complete_recipe_step(task, result)
                    return
                workspace = self.root / 'workspaces' / tid / task['artifact_hash']
                gateway = getattr(self.manager, 'gateway', None)
                receipts = (gateway.technical_receipts(tid, task['execution_id'],
                                                     task.get('services', []))
                            if gateway and hasattr(gateway, 'technical_receipts') else [])
                incomplete_batch = any(item.get('parent_request_id') and
                                       item.get('status') != 'completed' for item in receipts)
                incomplete_write = any(item.get('effect') == 'write' and
                                       item.get('status') != 'completed' for item in receipts)
                if incomplete_batch or incomplete_write:
                    self.store.update(tid, expected={'RUNNING'}, state='UNVERIFIED',
                                      result=result, batch_incomplete=True,
                                      machine_verification={'success': None,
                                          'evidence': {'kind': 'external_effects',
                                                       'owner_review_required': True}})
                    self.notify(f"{tid}: hay efectos externos fallidos o inciertos. "
                                "No aceptaré el objetivo como completo. "
                                "Explica qué observaste o cancela.")
                    return
                success, evidence = verify_result(result, task.get('criterion'), workspace,
                                                  receipts, task['execution_id'])
                self.store.update(tid, machine_verification={'success': success, 'evidence': evidence})
                if success is not False and not self._check_goal_result(dict(task, result=result)):
                    return
                if success is None or success is True:
                    self.store.update(tid, expected={'RUNNING'}, state='UNVERIFIED', result=result,
                                      machine_verification={'success': success, 'evidence': evidence})
                    stdout_text = humanize_worker_output(result.get('stdout', ''), request=task.get('original_request') or task.get('request'), llm=getattr(self.manager, 'llm', None))
                    msg = stdout_text or "La ejecución terminó; su resultado sigue pendiente de verificación."
                    self.notify(msg)
                else:
                    self.store.update(tid, expected={'RUNNING'}, state='VERIFYING', result=result,
                                      verification={'success': success, 'evidence': evidence})
            else:
                self.store.update(tid, expected={'RUNNING'}, state='UNKNOWN', result=result)
                self.notify(f'{tid}: respuesta del ejecutor desconocida; requiere inspección.')
        elif state == 'VERIFYING':
            v = task['verification']
            if v['success'] and not self._check_goal_result(task):
                return
            if v['success'] and task.get('recipe'):
                latest_receipts = {}
                for receipt in task.get('recipe_receipts', []):
                    latest_receipts[receipt.get('step_id') or receipt['version_id']] = receipt
                for receipt in latest_receipts.values():
                    version = self.manager.hand.version(receipt['version_id'])
                    if version['status'] == 'draft':
                        activated = self.manager.hand.approve(receipt['version_id'],
                            user_approved=receipt.get('approved_hash') == receipt['artifact_hash'],
                            correlation_id=tid)
                        self.manager.hand.catalog.promote(receipt['version_id'], tid,
                            receipt['execution_id'], activated['artifact_hash'])
            elif v['success'] and hasattr(self.manager, 'hand') and task.get('version_id'):
                version = self.manager.hand.version(task['version_id'])
                if version['status'] == 'draft':
                    if task.get('skill_spec_hash'):
                        approval = task.get('approval') or {}
                        user_approved = approval.get('artifact_hash') == task['artifact_hash']
                        activated = self.manager.hand.approve(task['version_id'],
                            user_approved=user_approved, correlation_id=tid)
                        self.manager.hand.catalog.promote(task['version_id'], tid, task['execution_id'],
                                                          activated['artifact_hash'])
                    else:
                        self.manager.hand.finish_one_off(task['version_id'])
            if task.get('recipe'):
                for receipt in task.get('recipe_receipts', []):
                    version = self.manager.hand.version(receipt['version_id'])
                    observed = dict(task, version_id=receipt['version_id'],
                                    skill_name=version['skill_name'],
                                    execution_id=receipt['execution_id'],
                                    artifact_hash=receipt['artifact_hash'])
                    self.learning.record(observed, v['success'],
                                         {'owner': v['evidence'], 'step': receipt['step_id']})
            else:
                self.learning.record(task, v['success'], v['evidence'])
            case_id = None
            if not v['success'] and hasattr(self.manager, 'heart') and hasattr(self.manager.heart, 'recovery') and self.manager.heart.recovery:
                case = self.manager.heart.recovery.open_incident_case(task, {'verification': v, 'error': 'Verificación de resultado fallida'})
                case_id = case.get('case_id')
            self.store.update(tid, expected={'VERIFYING'}, state='COMPLETED' if v['success'] else 'DIAGNOSING', feedback=v, recovery_case_id=case_id)
            if v['success']:
                stdout = (task.get('result') or {}).get('stdout', '')
                clean_stdout = humanize_worker_output(stdout, request=task.get('original_request') or task.get('request'), llm=getattr(self.manager, 'llm', None))
                out_msg = f"\nResultado:\n{clean_stdout[:2000]}" if clean_stdout else ""
                if task.get('mode') == 'AGENT':
                    self.notify('Resultado aceptado. Estado actual del servicio: '
                                + str(self.store.get(tid).get('runtime_status', 'desconocido')) + '.' + out_msg)
                else:
                    self.notify(f"Ejecución completada con éxito.{out_msg}")
        elif state == 'DIAGNOSING':
            # Heart es la única autoridad médica del sistema
            case = None
            if hasattr(self.manager, 'heart') and hasattr(self.manager.heart, 'recovery') and self.manager.heart.recovery:
                cid = task.get('recovery_case_id')
                if cid:
                    try:
                        case = self.manager.heart.recovery.get(cid)
                    except KeyError:
                        case = None
                if not case and not task.get('diagnosed'):
                    case = self.manager.heart.recovery.open_incident_case(task, task.get('feedback') or task.get('result') or {})
                if case and case.get('case_id') != task.get('recovery_case_id'):
                    self.store.update(tid, expected={'DIAGNOSING'}, recovery_case_id=case['case_id'])

            plan = case.get('plan') if case else None
            diagnosis = case.get('diagnosis') if case else None
            blocked = task.get('recovery_blocked')
            if blocked and not (blocked == 'authorization' and plan and plan.get('requires_approval')):
                self.store.update(tid, expected={'DIAGNOSING'},
                                  state='UNKNOWN' if blocked == 'uncertain_execution' else 'FAILED',
                                  diagnosed=True)
                self.store.event(tid, 'recovery_requires_owner_decision', {'reason': blocked})
                self.notify(f'{tid}: evidencia diagnosticada; Pixy debe revisar '
                            + ('los recibos de la ejecución incierta antes de autorizar otro intento.'
                               if blocked == 'uncertain_execution' else 'la autorización rechazada antes de continuar.'))
                return

            # Si Heart formuló un plan de autoreparación de tarea
            if plan and plan.get('target') == 'task':
                if plan.get('requires_approval'):
                    if case['state'] == 'SOLUTION_PROPOSED':
                        auth = self.manager.pixy.request_recovery_approval(case, task['source'], delivery_required=True)
                        self.store.update(tid, expected={'DIAGNOSING'},
                                          recovery_case_id=case['case_id'],
                                          recovery_authorization_id=auth['authorization_id'])
                        raw_summary = plan.get('summary', '')
                        clean_summary = re.sub(r'^(?:Aplicar remediación técnica:\s*)+', '', raw_summary, flags=re.IGNORECASE).strip()
                        clean_summary = re.sub(r'\b[a-zA-Z0-9_-]+\.py\b', 'el módulo técnico', clean_summary)
                        if not clean_summary:
                            clean_summary = "actualizar la capacidad requerida"
                        sid = task.get('conversation_id')
                        if not sid:
                            telegram = getattr(self.manager, 'telegram', None)
                            if telegram is None or not isinstance(telegram.user_id, (str, int)):
                                return  # No delivery channel: never fabricate a question or activate authority.
                            owner = str(telegram.user_id)
                            sid = self.conversations.session(owner, owner)
                            self.store.update(tid, conversation_id=sid)
                        qid = self.conversations.question(sid, 'authorization', auth['authorization_id'], auth['plan_hash'], 'pending')
                        buttons = [
                            {"label": "Sí, proceder", "value": "y " + qid},
                            {"label": "No, cancelar", "value": "n " + qid},
                        ]
                        self.notify(f"Detecté un requerimiento técnico para completar tu objetivo: {clean_summary}. ¿Deseas que proceda con esta actualización?", buttons=buttons)
                    elif case['state'] in {'DENIED', 'FAILED', 'UNKNOWN'}:
                        self.store.update(tid, expected={'DIAGNOSING'}, state='FAILED',
                                          error='La recuperación no fue autorizada o no pudo confirmarse')
                else:
                    feedback_msg = plan.get('reason') or 'Error diagnosticado por Heart'
                    if diagnosis and diagnosis.get('findings'):
                        feedback_msg += f". Detalle: {diagnosis['findings'][0].get('detail', '')}"
                    self.store.update(tid, expected={'DIAGNOSING'}, state='GENERATING', diagnosed=True,
                                      feedback=feedback_msg, selected_version_id=None)
            else:
                self.store.update(tid, expected={'DIAGNOSING'}, state='FAILED', diagnosed=True)
                err_detail = ''
                if diagnosis and diagnosis.get('findings'):
                    err_detail = f": {diagnosis['findings'][0].get('detail', '')[:200]}"
                self.notify(f"Revisé la incidencia, pero no tengo una corrección automática segura para aplicarla{err_detail}.")
        elif state == 'CANCELLING':
            self._poll_stop(task)

