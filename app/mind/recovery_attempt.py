"""Pure Coordinator transition, committed together with Hand's authorization claim."""
import copy
import time

from app.heart.catalog import task_binding
from app.pixy.control import ControlStore, INITIAL_TASK_BUDGET


class UnchangedRecoveryError(ValueError):
    """A repaired attempt must change the failing implementation or its inputs."""


def assert_changed_attempt(task, code_hash):
    """A new grant does not make an unchanged failed implementation a repair."""
    for old in task.get('recovery_history') or []:
        if (old.get('artifact_hash') == code_hash and old.get('params') == task.get('params')
                and old.get('services', []) == task.get('services', [])):
            raise UnchangedRecoveryError('Recovery produced unchanged code, inputs and services; execution blocked')


def build_attempt(task, order):
    plan, header = order['plan'], order['header']
    if task_binding(task) != plan['task_binding']:
        raise PermissionError('El objetivo o el intento cambió desde el diagnóstico de Heart')
    instruction = plan['corrective_instruction']
    evolution = plan.get('evolution')
    if evolution:
        if (not task or task.get('version_id') != evolution['version_id']
                or task.get('skill_name') != evolution['skill_id']
                or (task.get('skill_artifact_hash') or task.get('artifact_hash')) != evolution['artifact_hash']):
            raise PermissionError('Evolution base changed since diagnosis')
    resume = plan['steps'] == [{'action': 'resume_prepared_task', 'target': 'task'}]
    preserved = {}
    if resume:
        failure = (task or {}).get('result') or {}
        if (failure.get('stage') != 'dependency_preparation' or failure.get('dispatched') is not False
                or not task.get('dependencies') or not task.get('artifact_hash')
                or task.get('authorized_hash') != task['artifact_hash']
                or (task.get('approval') or {}).get('artifact_hash') != task['artifact_hash']
                or plan['proposed_steps']):
            raise PermissionError('Resume requires an approved artifact and a proven pre-dispatch preparation failure')
        preserved = {key: copy.deepcopy(task.get(key)) for key in (
            'artifact', 'artifact_hash', 'authorized_hash', 'approval', 'version_id', 'selected_version_id')}
    if task is None:
        task = ControlStore.document('heart:' + header['authorization_id'],
            instruction or 'Remediación autorizada por Heart', id=plan['task_id'], kind='objective')
    else:
        if task['state'] not in {'FAILED', 'EXHAUSTED', 'DIAGNOSING'}:
            raise ValueError('La orden no puede revocar una cancelación ni repetir resultados pendientes o inciertos')
        if (task.get('runtime_status') in {'running', 'started', 'cancelling', 'unknown'}
                or task.get('batch_incomplete')):
            raise PermissionError('La ejecución anterior requiere reconciliación antes de repararla')
        archived = {key: copy.deepcopy(task.get(key)) for key in (
            'execution_id', 'artifact_hash', 'version_id', 'result', 'runtime_status',
            'runtime_result', 'error', 'feedback', 'verification', 'machine_verification',
            'manifest', 'authorized_hash', 'approval', 'goal_revision', 'attempt_number',
            'generations', 'executions', 'llm_calls', 'deadline', 'params', 'services',
            'hypothesis_id', 'guidelines', 'recipe_receipts')}
        archived['authorization_id'] = header['authorization_id']
        task.setdefault('recovery_history', []).append(archived)
        extension = dict(INITIAL_TASK_BUDGET, kind='heart_recovery',
                         authorization_id=header['authorization_id'], created_at=time.time())
        task.setdefault('budget_extensions', []).append(extension)
        for key, value in INITIAL_TASK_BUDGET.items():
            task['max_' + key] += value
    task['attempt_number'] = task.get('attempt_number', 1) + 1
    task['goal_revision'] = task.get('goal_revision', 0) + 1
    task['recovery_attempt'] = {'case_id': header['case_id'], 'order_id': header['order_id'],
        'authorization_id': header['authorization_id'], 'goal_revision': task['goal_revision'],
        'attempt_number': task['attempt_number']}
    previous = str(task.get('feedback') or task.get('error') or '').strip()
    task['feedback'] = '\n'.join(part for part in (previous, '[Heart]: ' + instruction if instruction else '') if part)
    reroute = not task.get('manifest') or bool(plan['proposed_steps'])
    task.update(state='ROUTING' if reroute else 'GENERATING',
                execution_id=None, result=None, runtime_status=None, runtime_result=None,
                artifact=None, artifact_hash=None, authorized_hash=None, approval=None,
                selected_version_id=None, version_id=None, verification=None, machine_verification=None,
                diagnosed=False, recovery_case_id=None, recovery_authorization_id=None, alternatives=[], hypothesis_id=None, guidelines=[],
                routing_intent=None, error=None,
                deadline=max(task['deadline'], time.time() + 1800))
    if reroute:
        task.update(manifest=None, recipe=None)
    task['recovery_plan_steps'] = copy.deepcopy(plan['proposed_steps'])
    if plan['proposed_steps']:
        has_new_skill = any(isinstance(s, dict) and s.get('new_skill') for s in plan['proposed_steps'])
        effective_goal = instruction or task['request']
        if instruction:
            task['request'] = effective_goal
        task['routing_intent'] = {
            'action': 'ACTION_REQUIRED',
            'extracted_goal': effective_goal,
            'creation_requested': has_new_skill,
        }
    if evolution:
        task['evolution'] = copy.deepcopy(evolution)
        task['planned_skill_name'] = evolution['skill_id']
        task['feedback'] += '\nEvolucionar la versión fijada; no ampliar servicios ni permisos.'
    if resume:
        task.update(preserved, state='READY', diagnosed=True)
    return task
