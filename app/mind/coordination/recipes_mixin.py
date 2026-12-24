"""Recipe execution, verification, cancellation, and agent supervision."""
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


class RecipeAndControlMixin:
    def intake_recipe(self, source, recipe, inputs, trace_id=None):
        """Start a pinned composition; every execution remains under one task ID."""
        if not hasattr(self.manager, 'hand'):
            raise ValueError('Hand is required for recipe execution')
        records = {}
        for step in recipe.get('steps', []):
            version_id = step.get('version_id')
            version = self.manager.hand.version(version_id)
            record = self.manager.hand.catalog.get(version_id)
            if version['status'] != 'active' or not record or record['status'] != 'active':
                raise ValueError('Recipe requires active pinned skill versions')
            if record['spec']['runtime'] == 'AGENT':
                raise ValueError('Long-running skills cannot be recipe steps')
            records[version_id] = record['spec']
        validate_recipe(recipe, records)
        if not validate_params(recipe['input_schema'], inputs):
            raise ValueError('Recipe inputs do not match the contract')
        task = self.store.create(source, recipe['recipe_id'], trace_id=trace_id or new_trace_id(),
                                 state='RECIPE_STEP', recipe=recipe, recipe_input=inputs,
                                 original_request=recipe['recipe_id'],
                                 input_confirmation_required=True,
                                 recipe_outputs={'input': inputs}, recipe_receipts=[], recipe_step_index=0)
        return task

    def _recipe_step(self, task):
        index = task['recipe_step_index']
        step = task['recipe']['steps'][index]
        missing = step['version_id'].startswith('missing-')
        if missing:
            action = task['recipe_missing_specs'][step['id']]
            step_svcs = action.get('services', [])
            if not step_svcs:
                step_svcs = [p['ref'] for p in task.get('setup_proposals', [])
                             if p.get('step_id') in {step['id'], None} and p.get('ref')]
                if not step_svcs and task.get('creation_consent'):
                    step_svcs = list(task['creation_consent'].get('allowed_services', []))
            spec = {key: action[key] for key in ('skill_id', 'description', 'use_cases',
                                                 'input_schema', 'output_schema')}
            spec.update(runtime='SAFE', dependencies=[], services=step_svcs,
                        verifier={'kind': 'owner_criterion'})
            manifest = {'purpose': action['description'], 'capabilities': action['capabilities']}
            selected_version_id = None
            skill_name = action['skill_id']
        else:
            version = self.manager.hand.version(step['version_id'])
            record = self.manager.hand.catalog.get(step['version_id'])
            prior = task.get('reused_step_receipt')
            reusable_draft = (version['status'] == 'draft' and prior
                              and prior.get('version_id') == step['version_id']
                              and prior.get('skill_artifact_hash') == version['artifact_hash']
                              and record and record['status'] == 'candidate')
            if not record or not (version['status'] == 'active' and record['status'] == 'active'
                                  or reusable_draft):
                raise ValueError('Pinned recipe version is no longer active')
            spec = record['spec']
            manifest = json.loads(version['manifest'])
            selected_version_id = step['version_id']
            skill_name = version['skill_name']
        if not self.manager.pixy.preflight(manifest)['safe']:
            raise PermissionError('Pixy rejected a pinned recipe step')
        params = step_params(task['recipe'], index, task['recipe_outputs'], spec)
        prior = task.get('reused_step_receipt')
        reuse_hash = (prior.get('approved_hash') if prior and
                      prior.get('step_id') == step['id'] and
                      prior.get('version_id') == step['version_id'] and
                      prior.get('params') == params and
                      prior.get('services') == spec['services'] else None)
        resolved_svcs = spec.get('services') or [p['ref'] for p in task.get('setup_proposals', []) if p.get('ref')] or list((task.get('creation_consent') or {}).get('allowed_services', []))
        evolution_updates = {}
        if missing and action.get('previous_version_id') and hasattr(self.manager, 'hand'):
            try:
                prev_record = self.manager.hand.catalog.get(action['previous_version_id'])
                if prev_record:
                    prev_spec = prev_record['spec']
                    if not task.get('requested_capability') and prev_spec.get('capability'):
                        evolution_updates['requested_capability'] = prev_spec['capability']
                    if not task.get('requested_provider') and prev_spec.get('provider'):
                        evolution_updates['requested_provider'] = prev_spec['provider']
                    if not resolved_svcs and prev_spec.get('services'):
                        resolved_svcs = list(prev_spec['services'])
                prev_ver = self.manager.hand.version(action['previous_version_id'])
                prev_dir = self.manager.hand.root / (prev_ver['skill_name'] if prev_ver['status'] == 'active' else '.' + prev_ver['skill_name'])
                prev_main = prev_dir / 'app' / 'main.py'
                if prev_main.is_file() and not task.get('code'):
                    evolution_updates['code'] = prev_main.read_text(encoding='utf-8')
            except Exception:
                pass
        self.store.update(task['id'], expected={'RECIPE_STEP'}, state='GENERATING',
                          selected_version_id=selected_version_id,
                          version_id=selected_version_id,
                          skill_name=skill_name, manifest=manifest,
                          request=manifest.get('purpose', task['request']), params=params,
                          services=resolved_svcs, context=manifest.get('purpose', '')[:160],
                          planned_skill_spec=action if missing else None,
                          reuse_authorized_hash=reuse_hash, reused_step_receipt=None,
                          artifact=None, artifact_hash=None, authorized_hash=None,
                          approval=None, execution_id=None, result=None, grants=[],
                          **evolution_updates)
        if len(task['recipe']['steps']) > 1:
            self.notify(f"{task['id']}: estoy realizando: {spec['description'][:180]}")

    def _complete_recipe_step(self, task, result):
        index = task['recipe_step_index']
        step = task['recipe']['steps'][index]
        record = self.manager.hand.catalog.get(step['version_id'])
        try:
            output = step_output(result, record['spec']['output_schema'])
        except ValueError as exc:
            self.store.update(task['id'], expected={'RUNNING'}, state='DIAGNOSING', result=result,
                              feedback={'error': str(exc), 'step': step['id']})
            self.store.event(task['id'], 'recipe_step_contract_failure',
                             {'step': step['id'], 'execution_id': task['execution_id'], 'error': str(exc)})
            self.notify(f"{task['id']}: el paso {step['id']} no cumplió su contrato: {exc}.")
            return
        version = self.manager.hand.version(step['version_id'])
        gateway = getattr(self.manager, 'gateway', None)
        transport = (gateway.technical_receipts(task['id'], task['execution_id'],
                                               task.get('services', []))
                     if gateway and hasattr(gateway, 'technical_receipts') else [])
        incomplete_batch = [item for item in transport
                            if item.get('parent_request_id') and item.get('status') != 'completed']
        incomplete_write = [item for item in transport
                            if item.get('effect') == 'write' and item.get('status') != 'completed']
        incomplete_effects = incomplete_batch or incomplete_write
        receipt = {'step_id': step['id'], 'version_id': step['version_id'],
                   'execution_id': task['execution_id'], 'artifact_hash': task['artifact_hash'],
                   'skill_artifact_hash': version['artifact_hash'],
                   'skill_spec_hash': task.get('skill_spec_hash'),
                   'approved_hash': (task.get('approval') or {}).get('artifact_hash'),
                   'params': task.get('params', {}), 'services': task.get('services', []),
                    'external_effects': [{'request_id': item['request_id'],
                                          'service_id': item['service_id'],
                                          'operation': item['operation'],
                                          'version': item['version'],
                                          'effect': item['effect'], 'status': item['status'],
                                          'effect_contract': item.get('effect_contract'),
                                          'summary': item.get('summary'),
                                          'parameter_hashes': item.get('parameter_hashes', {}),
                                          'new_effect_authorization_id': item.get('new_effect_authorization_id'),
                                          'parent_request_id': item.get('parent_request_id'),
                                          'item_index': item.get('item_index'),
                                          'resource_id': item.get('resource_id')}
                                        for item in transport],
                   'output': output, 'status': 'completed'}
        last = index == len(task['recipe']['steps']) - 1
        def apply(current):
            if current['state'] != 'RUNNING' or current.get('execution_id') != task['execution_id']:
                raise ValueError('Recipe step changed during completion')
            current.setdefault('recipe_receipts', []).append(receipt)
            current.setdefault('recipe_outputs', {})[step['id']] = output
            current['result'] = result
            if last and not incomplete_effects:
                source, field = current['recipe']['output'].split('.', 1)
                current['recipe_result'] = current['recipe_outputs'][source][field]
                current['machine_verification'] = {'success': None,
                    'evidence': {'kind': 'recipe_schema', 'schema_valid': True,
                                 'steps': len(current['recipe_receipts']),
                                 'owner_review_required': True}}
                current['state'] = 'UNVERIFIED'
            elif incomplete_effects:
                current['batch_incomplete'] = True
                current['machine_verification'] = {
                    'success': None,
                    'evidence': {'kind': 'batch_effects',
                                 'incomplete_items': [item['request_id'] for item in incomplete_effects]}}
                current['state'] = 'UNVERIFIED'
            else:
                current['recipe_step_index'] = index + 1
                current['state'] = 'RECIPE_STEP'
                current['execution_id'] = None
                current['result'] = None
        self.store.mutate(task['id'], apply)
        if incomplete_effects:
            statuses = ', '.join(f"{item.get('item_index', 0) + 1}:{item['status']}"
                                 for item in incomplete_effects)
            self.notify(f"{task['id']}: la operación del paso {step['id']} tiene efectos "
                        f"sin confirmar ({statuses}). No iniciaré el siguiente paso ni aceptaré "
                        "el objetivo como completo. Explica qué observaste o cancela.")
        elif last:
            completed = self.store.get(task['id'])
            if not self._check_goal_result(completed):
                return
            self.notify(f"{task['id']}: " + present_recipe(completed))

    def _check_goal_result(self, task):
        from app.mind.quality import assess_result
        import hashlib
        result = task.get('recipe_result') if task.get('recipe_result') is not None else task.get('result')
        if task.get('recipe'):
            result = {'output': result, 'steps': [{key: receipt.get(key) for key in ('step_id', 'status', 'output')}
                                                for receipt in task.get('recipe_receipts', [])]}
        goal = task.get('original_request') or task['request']
        goal_hash = hashlib.sha256(goal.encode()).hexdigest()
        result_hash = hashlib.sha256(json.dumps(result, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        previous = task.get('goal_assessment') or {}
        if (previous.get('success') is True and (previous.get('evidence') or {}).get('result_sha256') == result_hash
                and previous['evidence'].get('goal_sha256') == goal_hash):
            return True
        llm = getattr(self.manager, 'llm', None)
        if llm is None:
            self.store.update(task['id'], state='UNVERIFIED', goal_assessment={'success': None, 'evidence': {'reason': 'Evaluador no disponible'}})
            return False
        budget_token = current_budget.set(lambda: self.store.consume(task['id'], 'llm_calls', allow_review=True))
        try:
            satisfied, evidence = assess_result(llm, goal, result)
        finally:
            current_budget.reset(budget_token)
        evidence['goal_sha256'] = goal_hash
        self.store.update(task['id'], result=task.get('result'),
                          goal_assessment={'success': satisfied, 'evidence': evidence})
        if satisfied is None:
            self.store.update(task['id'], state='UNVERIFIED')
            self.notify('La ejecución terminó, pero todavía no pude verificar que cubra el objetivo. La evidencia está conservada; no repetiré la ejecución.')
            return False
        if satisfied is False:
            case_id = None
            recovery = getattr(getattr(self.manager, 'heart', None), 'recovery', None)
            if recovery:
                case = recovery.open_incident_case(task, {'status': 'cognitive_fault',
                    'cause_code': 'cognitive_discrepancy', 'error': evidence['reason'], 'feedback': evidence})
                case_id = case.get('case_id')
            if hasattr(self.manager, 'dreams') and self.manager.dreams:
                try:
                    self.manager.dreams.record_failure(task, 'goal_assessment', evidence)
                except Exception as exc:
                    logger.debug('Error registrando fallo en dreams: %s', exc)
            self.store.update(task['id'], state='DIAGNOSING', recovery_case_id=case_id)
            self.notify('El resultado no cubre lo solicitado: ' + evidence['reason'] + '. Revisaré la capacidad antes de repetir.')
            return False
        return True

    def cancel(self, task_id, source):
        def apply(task):
            if (task['state'] in {'FAILED', 'CANCELLED'} and not self._agent_active(task)
                    or task['state'] == 'COMPLETED' and task.get('mode') != 'AGENT'):
                return
            if task.get('execution_id'):
                task['runtime_status'] = 'cancelling'
                if task['state'] != 'COMPLETED':
                    task['state'] = 'CANCELLING'
            else:
                task['state'] = 'CANCELLED'
        task = self.store.command(source, task_id, apply)
        if task and task.get('runtime_status') == 'cancelling':
            try:
                self._poll_stop(task)
            except requests.RequestException:
                pass  # Durable cancellation is retried by tick.
        return self.store.get(task_id) if task else None

    @staticmethod
    def _agent_active(task):
        return (task.get('mode') == 'AGENT' and task.get('execution_id')
                and task.get('runtime_status', (task.get('result') or {}).get('status'))
                in {'running', 'started', 'cancelling'})

    def _poll_stop(self, task):
        result = self.proxy.cancel(task['execution_id'])
        if result.get('status') not in {'cancelled', 'unknown', 'finished', 'failed', 'timeout'}:
            return
        current = self.store.observe_execution(task, result)
        if current and current['state'] == 'CANCELLING':
            self.store.update(task['id'], expected={'CANCELLING'},
                              state='UNKNOWN' if result['status'] == 'unknown' else 'CANCELLED')
        if current:
            self.store.event(task['id'], 'service_stop_result', result)
            pending = current.get('pending_runtime_feedback')
            if pending and result['status'] != 'unknown' and current['state'] == 'WAITING_FEEDBACK':
                token = current_question_revision.set(None)
                try:
                    self._record_scope_refinement(pending['source'] + ':stopped', current, pending['feedback'])
                finally:
                    current_question_revision.reset(token)
            self.notify('No pude confirmar la parada; las nuevas peticiones siguen bloqueadas.'
                        if result['status'] == 'unknown' else 'Parada del servicio confirmada.')

    def _supervise_agent(self, task):
        if not self._agent_active(task) or task['state'] in {'RUNNING', 'CANCELLING'}:
            return
        if task.get('runtime_status') == 'cancelling':
            self._poll_stop(task)
            return
        if time.time() >= task['deadline'] or task['state'] not in {
                'UNVERIFIED', 'WAITING_FEEDBACK', 'VERIFYING', 'COMPLETED'}:
            self.cancel(task['id'], 'runtime-stop:' + task['execution_id'])
            return
        result = self.proxy.get(task['execution_id'])
        current = self.store.observe_execution(task, result)
        if not current:
            return
        if result.get('status') in {'running', 'started'}:
            gateway = getattr(self.manager, 'gateway', None)
            if gateway:
                gateway.process_mailbox(current, self.root/'workspaces'/task['id']/task['artifact_hash'])
        else:
            self.store.event(task['id'], 'service_stopped', result)
            self.notify(f"{task['id']}: estado del servicio: {result.get('status')}. "
                        'La aceptación conserva la evidencia observada en su momento.')

    def retry_task(self, task_id, authorization_id=None, corrective_instruction=None,
                   proposed_steps=None, order=None):
        from app.mind.recovery_attempt import build_attempt
        if (not order or order.get('plan', {}).get('task_id') != task_id
                or order.get('header', {}).get('authorization_id') != authorization_id):
            raise PermissionError('An exact Heart order is required; an authorization ID alone is insufficient')
        plan = order['plan']
        if (corrective_instruction is not None and corrective_instruction != plan['corrective_instruction']
                or proposed_steps is not None and proposed_steps != plan['proposed_steps']):
            raise PermissionError('Remediation instructions differ from the approved plan')
        def _transition(task):
            updated = build_attempt(task, order)
            if not updated.get('conversation_id'):
                owner = str(getattr(getattr(self.manager, 'telegram', None), 'user_id', '') or '')
                if owner and hasattr(self, 'conversations'):
                    try:
                        updated['conversation_id'] = self.conversations.session(owner, owner)
                    except Exception:
                        pass
            return updated

        retried = self.manager.hand.remediate_task(order, _transition)
        self.notify('Reparacion autorizada programada; su resultado sigue pendiente de verificacion.')
        return retried

    def approval(self, task_id, token, approve, source):
        def apply(task):
            pending = task.get('approval', {})
            if task['state'] != 'WAITING_APPROVAL' or not secrets.compare_digest(pending.get('token', ''), token):
                raise ValueError('AprobaciÃ³n desconocida u obsoleta')
            if time.time() > pending['expires'] or pending['artifact_hash'] != task['artifact_hash']:
                raise ValueError('AprobaciÃ³n vencida o artefacto cambiado')
            if digest(Path(task['artifact']).read_bytes()) != pending['artifact_hash']:
                raise ValueError('El archivo cambiÃ³ despuÃ©s de la revisiÃ³n')
            if pending.get('scope') is not None and pending['scope'] != scope_for(task):
                raise ValueError('El alcance cambió después de solicitar aprobación')
            if pending.get('version_id') != task.get('version_id'):
                raise ValueError('La versión cambió después de solicitar aprobación')
            if pending.get('skill_hash') is not None:
                version = self.manager.hand.version(task['version_id'])
                if version['artifact_hash'] != pending['skill_hash']:
                    raise ValueError('La versión de la skill cambió después de solicitar aprobación')
            if not approve:
                task['state'] = 'CANCELLED'
                return
            task['authorized_hash'] = task['artifact_hash']
            if pending.get('operation'):
                task.setdefault('grants', []).append(pending['operation'])
            task['state'] = 'READY'
        decided = self.store.command(source, task_id, apply)
        if (approve and decided.get('version_id') and not (decided.get('approval') or {}).get('operation')
                and self.manager.pixy.skill_approvals):
            version = self.manager.hand.version(decided['version_id'])
            if version['status'] in {'active', 'draft'}:
                self.manager.pixy.skill_approvals.approve(decided, version, source)
        return decided

    def verify(self, task_id, execution_id, success, source):
        gateway = getattr(self.manager, 'gateway', None)
        snapshot = self.store.get(task_id)
        receipts = (gateway.technical_receipts(task_id, execution_id, snapshot.get('services', []))
                    if gateway and hasattr(gateway, 'technical_receipts') else [])
        unresolved = any(item.get('effect') == 'write' and item.get('status') != 'completed'
                         for item in receipts)
        def apply(task):
            if task['state'] != 'UNVERIFIED' or task.get('execution_id') != execution_id:
                raise ValueError('La verificaciÃ³n no corresponde al resultado pendiente')
            if success and (task.get('batch_incomplete') or unresolved):
                raise PermissionError('hay efectos externos sin confirmar')
            task['verification'] = {'success': success, 'evidence': {'owner': source, 'execution_id': execution_id}}
            task['state'] = 'VERIFYING'
        return self.store.command(source, task_id, apply)

    def set_criterion(self, task_id, relative, sha, source):
        import re
        if not re.fullmatch('[0-9a-f]{64}', sha) or Path(relative).is_absolute() or '..' in Path(relative).parts:
            raise ValueError('Usa una ruta relativa y SHA256 hexadecimal')
        def apply(task):
            if task['state'] not in {'ROUTING', 'GENERATING', 'REVIEWING', 'WAITING_APPROVAL', 'READY'}:
                raise ValueError('El criterio debe fijarse antes de ejecutar')
            task['criterion'] = {'kind': 'file_sha256', 'path': relative, 'sha256': sha}
        return self.store.command(source, task_id, apply)

    def _wait_approval(self, task, reason, operation=None):
        if operation:
            reason += "\nReanudar vuelve a iniciar el script: revisa checkpoints y efectos anteriores."
        scope = scope_for(task)
        version_id = task.get('version_id')
        skill_hash = (self.manager.hand.version(version_id)['artifact_hash']
                      if version_id and hasattr(self.manager, 'hand') else None)
        approval = dict(token=secrets.token_hex(12), artifact_hash=task['artifact_hash'], scope=scope,
                        version_id=version_id, skill_hash=skill_hash,
                        expires=min(task['deadline'], time.time() + 900), reason=reason, operation=operation)
        self.store.update(task['id'], expected={task['state']}, state='WAITING_APPROVAL', approval=approval)
        self.notify(f"Permiso requerido para ejecutar: {task.get('original_request') or task['request']}.\n"
                    f"{reason}\n¿Autorizas esta ejecución? Responde sí o no.")

