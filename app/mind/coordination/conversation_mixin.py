"""Conversation intake, reply routing, and tool dispatch."""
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


class ConversationCoordinationMixin:
    def intake(self, source, text, trace_id=None):
        tid = trace_id or get_trace_id() or new_trace_id()
        direct = str(text).lstrip().startswith(('/make ', '/do '))
        context = current_turn.get() or self.conversations.turn(source) or {}
        cid = context.get('conversation_id')
        if cid and not direct:
            for t in reversed(self.store.all()):
                if (t.get('conversation_id') == cid and t.get('state') == 'ROUTING'
                        and t['id'] not in self._llm_jobs
                        and (time.time() - t.get('created_at', 0)) < 3.0):
                    combined = f"{t['request']}\n\n{text}"
                    self.store.update(t['id'], expected={'ROUTING'}, request=combined,
                                      source_request=combined)
                    self.conversations.bind(source, t['id'])
                    return self.store.get(t['id'])
        task = self.store.create(source, text, trace_id=tid,
                                 conversation_id=cid,
                                 kind='objective' if direct else 'turn',
                                 input_confirmation_required=not direct)
        self.conversations.bind(source, task['id'])
        return task

    def classify_reply_intent(self, question, text: str) -> dict:
        """Classify user reply intent dynamically using LLM context with telegraphic fast-path."""
        if not text:
            return {'intent': 'unrelated', 'confidence': 0.0}

        import json
        words = text.strip().split()
        norm = text.strip().casefold().strip(' .!?,:;\t\n')
        first_w = words[0].casefold().strip(' .!?,:;\t\n') if words else ''
        q_dict = dict(question) if question else {}
        kind = q_dict.get('kind')

        # 1. Telegraphic fast-path (0 ms, 0 token cost, mock-safe)
        if norm in {'y', 'yes', 'si', 'sí', 's'}:
            return {'intent': 'approve', 'confidence': 1.0}
        if norm in {'n', 'no'}:
            return {'intent': 'reject', 'confidence': 1.0}

        # Clear new goal directives take precedence over pending questions without explicit ID
        if any(norm.startswith(p) for p in ('además ', 'ademas ', 'crea ', 'crear ', 'busca ', 'buscar ', 'ejecuta ', 'ejecutar ')):
            return {'intent': 'unrelated', 'confidence': 1.0}

        # 2. Scope questions: open-ended parameters (unless explicitly cancelling)
        if kind == 'scope':
            if norm in {'cancela', 'cancelar', 'abortar', 'olvídalo', 'olvidalo', 'no quiero', 'salir'}:
                return {'intent': 'reject', 'confidence': 1.0}

        # 3. Dynamic evaluation via LLM if available and not a raw mock
        llm = getattr(getattr(self, 'manager', None), 'llm', None)
        if llm is not None and hasattr(llm, 'generate_content'):
            is_mock = 'Mock' in type(llm).__name__ or 'Mock' in type(getattr(llm, 'generate_content', None)).__name__
            if not is_mock:
                try:
                    q_text = q_dict.get('text', '')
                    prompt = (
                        "Determina la intención de la respuesta del usuario ante una pregunta o propuesta del asistente.\n\n"
                        f"Contexto de la solicitud ({kind}): {q_text}\n"
                        f"Respuesta del usuario: \"{text}\"\n\n"
                        "Clasifica la intención estrictamente en una de las siguientes opciones:\n"
                        "- 'approve': el usuario acepta, aprueba, confirma, autoriza o da el visto bueno para proceder.\n"
                        "- 'reject': el usuario rechaza, cancela, aborta, deniega o pide no hacerlo.\n"
                        "- 'modify': el usuario aprueba condicionalmente, o pide cambiar, agregar o ajustar datos (ej. 'sí, y además dame el viento', 'mejor en Valparaíso').\n"
                        "- 'answer': aporta el dato solicitado por una pregunta de alcance. Un saludo o consulta de estado no es una respuesta de alcance.\n"
                        "- 'unrelated': el usuario formula un objetivo o consulta totalmente desconectado de la pregunta.\n\n"
                        "Devuelve únicamente un JSON con la clave intent."
                    )
                    resp = llm.generate_content(prompt)
                    if isinstance(resp, str):
                        data = json.loads(resp.strip().removeprefix('```json').removesuffix('```').strip())
                        if data.get('intent') in {'approve', 'reject', 'modify', 'unrelated', 'answer'}:
                            return {'intent': data['intent'], 'confidence': 0.95}
                except Exception as exc:
                    logger.debug('Fallo en clasificación contextual LLM, usando evaluador semántico: %s', exc)

        # 4. Semantic contextual evaluator (fallback for offline mode or test mocks)
        # 4a. Strong negative / rejection cues take absolute precedence over affirmative words
        # Prevents 'claro que no', 'ok no lo hagas', 'bien, cancela', 'por favor no', 'bueno, olvídalo' from approving.
        negative_keywords = {
            'cancela', 'cancelar', 'abortar', 'olvídalo', 'olvidalo', 'no quiero',
            'rechazo', 'rechazar', 'negativo', 'para nada', 'de ninguna manera',
            'detén', 'detener', 'alto', 'nunca', 'jamás', 'jamas', 'no lo hagas',
            'no procedas', 'claro que no', 'por favor no'
        }
        has_negative_keyword = any(k in norm for k in negative_keywords)
        starts_with_negation = norm == 'no' or norm.startswith(('no ', 'no,', 'tampoco'))
        has_negated_action = re.search(r'\bno\s+(?:lo\s+hagas|procedas|quiero|hacer|ejecutar|avances|toques)\b', norm) is not None

        if has_negative_keyword or starts_with_negation or has_negated_action:
            return {'intent': 'reject', 'confidence': 0.95}

        # 4b. Refinement cues (modification requests during questions)
        refinement_cues = ('además', 'ademas', 'pero', 'también', 'tambien', 'ahora quiero', 'mejor', 'cambia', 'en vez de', 'agreg')
        has_refinement = any(c in norm for c in refinement_cues)
        if has_refinement and len(words) > 1:
            return {'intent': 'modify', 'confidence': 0.9}

        # 4c. Explicit affirmative cues (strictly excluding ambiguous fillers like 'por favor', 'bien', 'bueno')
        affirmative_cues = {
            'dale', 'procede', 'adelante', 'de acuerdo', 'confirmo',
            'confirmar', 'afirmativo', 'acepto', 'aceptar', 'hazlo',
            'perfecto', 'me parece bien', 'me parece'
        }
        # 'ok' and 'claro' are only affirmative if not followed by rejection
        if norm in {'ok', 'claro'} or norm.startswith(('ok ', 'claro ')):
            return {'intent': 'approve', 'confidence': 0.9}

        if any(norm == cue or norm.startswith(cue + ' ') or first_w == cue for cue in affirmative_cues):
            return {'intent': 'approve', 'confidence': 0.9}

        if kind == 'scope' and norm and not norm.startswith('/') and '?' not in norm:
            if not any(norm == w or norm.startswith(w + ' ') for w in ('hola', 'buenas', 'gracias', 'modo')):
                return {'intent': 'answer', 'confidence': 0.8}

        return {'intent': 'unrelated', 'confidence': 0.5}

    def _reconcile_pending_questions(self, conversation_id):
        """Auto-stale expired or superseded questions so dead prompts never hijack the conversation."""
        raw_pending = self.conversations.pending(conversation_id)
        if not raw_pending:
            return []
        now = time.time()
        pixy = getattr(self.manager, 'pixy', None)
        auth_store = getattr(pixy, 'authorizations', None) if pixy else None
        live = []
        for q in raw_pending:
            kind = q.get('kind')
            subj = q.get('subject_id')
            stale = False
            if kind == 'authorization':
                if auth_store is not None and callable(getattr(auth_store, 'get', None)):
                    auth = auth_store.get(subj)
                    if (not auth or auth.get('status') != 'pending'
                            or str(auth.get('plan_hash') or '') != str(q.get('revision') or '')
                            or (auth.get('expires_at') and now >= auth['expires_at'])):
                        stale = True
            elif kind in {'creation', 'execution', 'scope', 'inputs', 'provider', 'review'}:
                task = self.store.get(subj)
                if (not task or task.get('state') != q.get('state')
                        or str(task.get('revision')) != str(q.get('revision'))
                        or (task.get('deadline') and now >= task['deadline'])):
                    stale = True
            if stale:
                try:
                    self.conversations.stale(q['id'])
                except Exception:
                    pass
                continue
            live.append(q)
        return live

    def _handle_scheduler_callback(self, source, text, conversation_id):
        """Handle deterministic inline button callbacks and free-text 'Otro' snooze replies."""
        sched = getattr(self.manager, 'scheduler', None)
        if sched is None:
            return None
        from app.kernel.scheduler import format_local_dt
        raw = str(text or '').strip()
        if raw.startswith('rem_snooze:'):
            parts = raw.split(':')
            if len(parts) == 3 and parts[2].isdigit():
                job_id, mins = parts[1], int(parts[2])
                try:
                    updated = sched.snooze_job(job_id, minutes=mins)
                    when = format_local_dt(updated['next_run_at'], updated['timezone'])
                    return ReplyResult(True, f"Pospuesto {mins} min. Te volveré a avisar el {when}.")
                except Exception as exc:
                    return ReplyResult(True, f"No pude posponer el recordatorio: {exc}")
        if raw.startswith('rem_done:'):
            job_id = raw.split(':', 1)[1].strip()
            try:
                sched.mark_done(job_id)
                return ReplyResult(True, 'Recordatorio marcado como listo.')
            except Exception as exc:
                return ReplyResult(True, f'No pude marcar el recordatorio como listo: {exc}')
        if raw.startswith('rem_other:'):
            job_id = raw.split(':', 1)[1].strip()
            job = sched.get_job(job_id)
            if not job:
                return ReplyResult(True, f'No encontré el recordatorio {job_id}.')
            mem = getattr(self.manager, 'memory', None)
            if mem and hasattr(mem, 'set_preference'):
                mem.set_preference(f'pending_snooze_{conversation_id}', job['job_id'])
            return ReplyResult(
                True,
                f"¿En cuánto tiempo o a qué hora quieres posponer «{job['message']}»? "
                "(ej. '25 min', '2 horas' o 'mañana a las 10:00'; escribe 'cancelar' para dejarlo igual)."
            )
        if raw.startswith('rem_exec_yes:'):
            fire_id = raw.split(':', 1)[1].strip()
            try:
                res = sched.confirm_fire(
                    fire_id, True, decided_by=source,
                    mailbox=getattr(self.manager, 'voice_mailbox', None),
                )
                if res.get('already_decided'):
                    return ReplyResult(True, f"Esta ejecución programada ya fue decidida ({res['status']}).")
                if hasattr(self, '_schedule_mailbox'):
                    self._schedule_mailbox()
                return ReplyResult(True, f"Confirmado. Ejecutando ahora: «{res['message']}».")
            except Exception as exc:
                return ReplyResult(True, f'No pude confirmar la ejecución programada: {exc}')
        if raw.startswith('rem_exec_no:'):
            fire_id = raw.split(':', 1)[1].strip()
            try:
                res = sched.confirm_fire(fire_id, False, decided_by=source)
                if res.get('already_decided'):
                    return ReplyResult(True, f"Esta ejecución programada ya fue decidida ({res['status']}).")
                return ReplyResult(True, 'Omitido. No se ejecutó esta instancia.')
            except Exception as exc:
                return ReplyResult(True, f'No pude omitir la ejecución programada: {exc}')

        # Check pending free-text 'Otro' snooze for this conversation
        mem = getattr(self.manager, 'memory', None)
        pref_key = f'pending_snooze_{conversation_id}'
        pending_jid = mem.get_preference(pref_key) if (mem and hasattr(mem, 'get_preference')) else None
        if pending_jid:
            low = raw.casefold().strip()
            if low in {'cancelar', 'cancela', 'n', 'no', 'olvídalo', 'olvidalo'}:
                mem.set_preference(pref_key, None)
                return ReplyResult(True, 'Cancelado. El recordatorio se mantiene sin cambios.')
            try:
                updated = sched.snooze_job(pending_jid, time_text=raw)
                mem.set_preference(pref_key, None)
                when = format_local_dt(updated['next_run_at'], updated['timezone'])
                return ReplyResult(True, f"Listo, recordatorio reprogramado para el {when}.")
            except ValueError as exc:
                return ReplyResult(True, str(exc))
            except Exception as exc:
                mem.set_preference(pref_key, None)
                return ReplyResult(True, f'No pude reprogramar el recordatorio: {exc}')
        return None

    def handle_reply(self, source, text, conversation_id, reply_to=None):
        """Resolve one delivered question, never run successive reply handlers."""
        sched_res = self._handle_scheduler_callback(source, text, conversation_id)
        if sched_res is not None:
            return sched_res
        words = text.strip().split()
        norm = text.strip().casefold().strip(' .!?,:;\t\n')
        first_w = words[0].casefold().strip(' .!?,:;\t\n') if words else ''
        pending = self._reconcile_pending_questions(conversation_id)
        conv = self.conversations.get_conversation(conversation_id)
        if (conv and reply_to == conv.get('thread_id')
                and not self.conversations.question_for_message(conversation_id, reply_to)):
            reply_to = None  # Telegram topic root is not an explicit reply to a decision.
        explicit = next((q for q in pending if q['id'] in words or q['subject_id'] in words), None)
        if reply_to is not None:
            by_message = next((q for q in pending if reply_to in json.loads(q['message_ids'])), None)
            if explicit and by_message and explicit['id'] != by_message['id']:
                return ReplyResult(True, 'El mensaje señala dos preguntas distintas. Responde a la que quieres resolver.')
            explicit = by_message
            if explicit is None:
                if self.conversations.question_for_message(conversation_id, reply_to):
                    return ReplyResult(True, 'Esa pregunta ya no está pendiente; no apliqué la respuesta.')
                if first_w in {'y', 'n', 'si', 'sí', 'no'} or norm in {'dale', 'acepto', 'rechazo', 'cancela'}:
                    return ReplyResult(True, 'El mensaje al que respondes no tiene una decisión pendiente registrada.')
                return ReplyResult(False)

        is_decision = bool(words and len(words) <= 2 and (
            first_w in {'y', 'n', 'si', 'sí', 'yes', 'no'} or
            norm in {'dale', 'acepto', 'rechazo', 'cancela', 'ok', 'procede'}
        ))
        bare = is_decision and len(words) == 1
        if is_decision and len(words) == 2 and explicit is None:
            return ReplyResult(True, 'No encontré una pregunta enviada pendiente con esa referencia.')
        if bare and explicit is None and self.conversations.uncertain_question(conversation_id):
            return ReplyResult(True, 'Hay una pregunta cuya entrega no pude confirmar. Responde al mensaje concreto o consulta /p antes de aprobar.')
        if not pending:
            if words and len(words) == 1 and first_w in {'y', 'n', 'si', 'sí', 'yes', 'no'}:
                pixy = getattr(self.manager, 'pixy', None)
                root_prop = (pixy.get_pending_root_proposal()
                             if pixy and callable(getattr(pixy, 'get_pending_root_proposal', None)) else None)
                auth_obj = getattr(pixy, 'authorizations', None) if pixy else None
                pending_auths = (auth_obj.pending_all()
                                 if auth_obj and callable(getattr(auth_obj, 'pending_all', None)) else [])
                has_pixy_pending = bool(
                    isinstance(root_prop, dict)
                    or (isinstance(pending_auths, list) and len(pending_auths) > 0)
                    or any(t.get('state') == 'WAITING_CREATION_APPROVAL' for t in self.store.all())
                )
                if has_pixy_pending:
                    return ReplyResult(False)
                if first_w in {'y', 'n'}:
                    return ReplyResult(True, 'No hay una pregunta enviada pendiente de respuesta.')
            return ReplyResult(False)

        if not explicit and len(pending) > 1:
            if is_decision:
                return ReplyResult(True, 'Hay varias preguntas pendientes. Responde al mensaje de la propuesta que quieres resolver o usa su botón.')
            input_qs = [q for q in pending if q.get('kind') in {'scope', 'inputs', 'provider'}]
            if len(input_qs) == 1:
                explicit = input_qs[0]
            else:
                return ReplyResult(False)
        question = explicit or pending[0]
        answer = ' '.join(word for word in words if word not in {question['id'], question['subject_id']})
        if not answer:
            answer = text.strip()
        if question['kind'] == 'provider':
            norm_q = answer.strip().casefold()
            if norm_q in {'cancela', 'cancelar', 'abortar', 'olvídalo', 'olvidalo', 'salir'}:
                classification = {'intent': 'reject', 'confidence': 1.0}
            elif (norm_q in {'explica', 'explicame', 'explícame', 'por que', 'por qué', 'como', 'cómo', 'ayuda', 'help', '?'}
                  or '?' in answer
                  or any(p in norm_q for p in ('qué opciones', 'que opciones', 'cuáles', 'cuales', 'no entiendo'))):
                classification = {'intent': 'explain', 'confidence': 0.95}
            else:
                classification = {'intent': 'answer'}
        else:
            classification = self.classify_reply_intent(question, answer)
        intent = classification.get('intent', 'unrelated')
        if not explicit and intent == 'unrelated':
            return ReplyResult(False)

        return self.answer_question(source, question, answer, conversation_id, classification=classification)

    def answer_question(self, source, question, answer, conversation_id, classification=None):
        if (question['conversation_id'] != conversation_id or question['status'] != 'open'):
            return ReplyResult(True, 'La pregunta ya no está pendiente.')
        if self.store.has_command(source):
            return ReplyResult(True, 'La decisión ya quedó registrada.')

        if classification is None:
            classification = self.classify_reply_intent(question, answer)
        intent = classification.get('intent', 'answer')

        kind, subject = question['kind'], question['subject_id']
        if kind == 'provider':
            task = self.store.get(subject)
            if (not task or task['state'] != 'WAITING_PROVIDER' or str(task['revision']) != question['revision']
                    or task.get('conversation_id') != conversation_id or time.time() >= task['deadline']):
                self.conversations.stale(question['id'])
                return ReplyResult(True, 'La selección de proveedor ya no está pendiente.')
            if intent == 'reject':
                self.cancel(subject, source)
                self.conversations.answered(question['id'], source)
                return ReplyResult(True, 'Solicitud cancelada.', subject)
            if intent == 'explain':
                oauth = getattr(self.manager, 'oauth', None)
                oauth_list = [f"{item['service_key']} ({item['label']}, estado: {item['status']})"
                              for item in (oauth.status_snapshot() if oauth is not None else [])]
                available = task.get('available_providers') or []
                parts = [f"Necesito que elijas qué proveedor usar para: {task.get('request', '')[:160]}."]
                if available:
                    parts.append("Proveedores con skill instalada: " + ', '.join(available) + ".")
                if oauth_list:
                    parts.append("Conexiones OAuth disponibles (/connect): " + '; '.join(oauth_list) + ".")
                parts.append("Responde con el proveedor (por ejemplo: google_calendar, microsoft_calendar u openweather) o 'cancela'.")
                return ReplyResult(True, '\n'.join(parts), subject)
            oauth = getattr(self.manager, 'oauth', None)
            raw_answer = answer.strip()
            available = list(task.get('available_providers') or [])
            oauth_keys = [item['service_key'] for item in (oauth.status_snapshot() if oauth is not None else [])]
            known_providers = sorted(set(available + oauth_keys))
            resolved_oauth = oauth.resolve_alias(raw_answer) if oauth is not None and hasattr(oauth, 'resolve_alias') else None
            provider = None
            raw_low = raw_answer.casefold()
            if raw_low in {p.casefold() for p in known_providers}:
                provider = next(p for p in known_providers if p.casefold() == raw_low)
            elif resolved_oauth:
                provider = resolved_oauth
            elif re.fullmatch(r'[a-z][a-z0-9_-]{0,63}', raw_low):
                provider = raw_low
            else:
                # Natural-language reply: let Brain/LLM interpret it instead of slugifying sentences.
                llm = getattr(self.manager, 'brain', None) or getattr(self.manager, 'llm', None)
                if llm is not None and callable(getattr(llm, 'generate_content', None)):
                    try:
                        prompt = (
                            'El usuario está respondiendo a una selección de proveedor. '
                            'Interpreta su mensaje en lenguaje natural y devuelve JSON: '
                            '{"kind": "selected|explain|cancel|unrelated", "provider": "slug_o_null", "reply": "texto_opcional"}.\n'
                            f'Tarea: {task.get("request", "")}\n'
                            f'Proveedores instalados/OAuth conocidos: {json.dumps(known_providers, ensure_ascii=False)}\n'
                            f'Respuesta del usuario: {raw_answer}\n'
                            'Ejemplos: "Openweather esta bien" -> {"kind":"selected","provider":"openweather"}. '
                            '"decide tú, quiero Outlook" -> {"kind":"selected","provider":"microsoft_calendar"}. '
                            '"cancela" -> {"kind":"cancel","provider":null}. '
                            'Una pregunta de otro tema -> {"kind":"unrelated","provider":null}.'
                        )
                        llm_raw = llm.generate_content(prompt, response_format={'type': 'json_object'})
                        parsed = json.loads(llm_raw) if isinstance(llm_raw, str) else llm_raw
                        if isinstance(parsed, dict):
                            pkind = str(parsed.get('kind') or '').lower().strip()
                            if pkind == 'cancel':
                                self.cancel(subject, source)
                                self.conversations.answered(question['id'], source)
                                return ReplyResult(True, 'Solicitud cancelada.', subject)
                            if pkind == 'unrelated':
                                return ReplyResult(False)
                            if pkind == 'explain':
                                msg = str(parsed.get('reply') or '').strip()
                                return ReplyResult(True, msg or f"Opciones conocidas: {', '.join(known_providers) or 'indica el nombre del proveedor'}.", subject)
                            cand = str(parsed.get('provider') or '').strip().casefold()
                            if cand and re.fullmatch(r'[a-z][a-z0-9_-]{0,63}', cand):
                                provider = cand
                    except Exception:
                        provider = None
            if not provider:
                return ReplyResult(True, 'No logré identificar un único proveedor en tu respuesta. Indica el nombre (por ejemplo: google_calendar, microsoft_calendar u openweather) o escribe cancela.')
            intent = dict(task['routing_intent'], provider=provider, provider_source_text=answer)
            self.store.update(subject, state='ROUTING', routing_intent=intent, provider_choice=provider,
                              provider_authority={'source': source, 'question_id': question['id']})
            self.conversations.answered(question['id'], source)
            capability = intent.get('capability') or task.get('requested_capability')
            if (capability and re.search(r'\b(?:siempre|predeterminad[oa]|por defecto|default|cada vez)\b', raw_low)
                    and hasattr(self.manager, 'memory') and hasattr(self.manager.memory, 'set_preference')):
                self.manager.memory.set_preference(
                    'default_provider_' + capability,
                    {'provider': provider, 'source': source, 'approved_at': time.time()},
                )
                return ReplyResult(True, f'Proveedor seleccionado: {provider} (guardado como predeterminado para {capability}).', subject)
            return ReplyResult(True, f'Proveedor seleccionado: {provider}.', subject)
        if kind == 'authorization':
            auth = self.manager.pixy.authorizations.get(subject)
            if not auth or auth['status'] != 'pending' or auth['plan_hash'] != question['revision']:
                self.conversations.stale(question['id'])
                return ReplyResult(True, 'La autorización cambió o venció; no apliqué la respuesta.')
            if intent == 'approve':
                reply = self.manager.pixy.direct_response('y ' + subject, source=source)
            elif intent == 'reject':
                reply = self.manager.pixy.direct_response('n ' + subject, source=source)
            else:
                return ReplyResult(True, 'Responde sí o no a la propuesta de Pixy.')
            self.conversations.answered(question['id'], source)
            self.conversations.complete(source, {'question_id': question['id'], 'result': reply})
            return ReplyResult(True, reply)
        task = self.store.get(subject)
        if (not task or task.get('conversation_id') != conversation_id
                or task['state'] != question['state'] or str(task['revision']) != question['revision']
                or time.time() >= task['deadline']):
            self.conversations.stale(question['id'])
            return ReplyResult(True, 'El objetivo o sus datos cambiaron; no apliqué una respuesta obsoleta.')
        self.conversations.bind(source, subject)
        context = current_turn.get()
        if context is not None:
            context['task_id'] = subject
        token = current_question_revision.set((subject, task['revision'], question['id']))
        try:
            if kind == 'scope' and intent == 'reject':
                self.cancel(subject, source)
                reply = 'Solicitud cancelada.'
            elif kind in {'creation', 'execution', 'service'}:
                if intent in {'approve', 'reject'}:
                    approve = (intent == 'approve')
                    if kind == 'creation':
                        reply = self.manager.pixy.direct_response(('y ' if approve else 'n ') + subject, source=source)
                    elif kind == 'execution':
                        operation = (task.get('approval') or {}).get('operation')
                        if operation and set(operation) != {'action', 'details'}:
                            return ReplyResult(True, 'Esta operación necesita la orden de recuperación de Pixy; consulta /p.', subject)
                        self.approval(subject, task['approval']['token'], approve, source)
                        reply = 'Ejecución autorizada.' if approve else 'Ejecución cancelada.'
                    else:
                        self.manager.pixy_services.decide(task['service_proposal'], approve, decided_by=source)
                        reply = 'Servicio autorizado.' if approve else 'Servicio rechazado.'
                elif intent == 'modify':
                    # Modification, refinement, or mixed reply (e.g. "sí, y además dame el viento", "sabes? ahora quiero el clima de Valparaíso")
                    reply = self.revise_goal(task, {'goal_revision': task.get('goal_revision', 0), 'change': answer}, source)
                else:
                    reply = self.revise_goal(task, {'goal_revision': task.get('goal_revision', 0), 'change': answer}, source)
            else:
                handler = {'scope': self.accept_scope_reply, 'inputs': self.accept_input_confirmation,
                           'review': self.accept_review_reply, 'effect_detail': self.accept_effect_detail,
                           'effect_decision': self.accept_effect_decision}[kind]
                reply = handler(source, subject + ' ' + answer)
            after = self.store.get(subject)
            if after['revision'] != task['revision'] or kind == 'service':
                self.conversations.answered(question['id'], source)
                self.conversations.complete(source, {'question_id': question['id'], 'task_id': subject,
                                                       'state': after['state'], 'result': reply})
            return ReplyResult(True, reply, subject)
        except StaleGoalRevision:
            return ReplyResult(True, 'La pregunta cambió antes de aplicar tu respuesta.', subject)
        finally:
            current_question_revision.reset(token)

    def dispatch_tool(self, task, call):
        """Validated model calls use the same transitions as deterministic replies."""
        source, sid = task['source'], task.get('conversation_id')
        previous = self.conversations.turn(source)
        if previous and previous['status'] == 'completed':
            return json.loads(previous['receipt']).get('result')
        call_id = self.conversations.record_call(source, call)
        def finish(reply, status='completed'):
            self.conversations.complete(source, {'call_id': call_id, 'tool_call': call,
                                                   'status': status, 'result': reply})
            return reply
        name, args = call['name'], call['arguments']
        if name == 'answer_question':
            if args['answer'].strip() != task['request'].strip():
                return finish('Necesito tu respuesta literal a la pregunta; no inferiré una aprobación.', 'rejected')
            question = self.conversations.get_question(args['question_id'], sid)
            if not question:
                return finish('No encontré esa pregunta en esta conversación.', 'rejected')
            if previous and previous.get('reply_to') is not None and previous['reply_to'] not in json.loads(question['message_ids']):
                return finish('La respuesta no corresponde al mensaje al que contestaste.', 'rejected')
            result = self.answer_question(source, question, args['answer'], sid)
            reply = result.text
        elif name == 'set_default_provider':
            capability, provider = args['capability'], args['provider']
            catalog = getattr(getattr(self.manager, 'hand', None), 'catalog', None)
            available = catalog.providers(capability) if catalog else []
            if provider not in available:
                return finish('Ese proveedor no está disponible para la capacidad indicada.', 'rejected')
            receipt = {'provider': provider, 'source': source, 'approved_at': time.time()}
            self.manager.memory.set_preference('default_provider_' + capability, receipt)
            reply = (f'{provider} quedó como proveedor predeterminado para {capability}. '
                     'Esta preferencia es auditable y puede cambiarse.')
        elif name == 'set_user_preference':
            raw_key, raw_val = args['key'].strip().lower(), args['value'].strip()
            norm_key = raw_key
            if norm_key in ('signo', 'zodiac', 'zodiac_sign', 'horoscope_sign'):
                norm_key = 'sign'
            elif norm_key in ('nombre',):
                norm_key = 'name'
            elif norm_key in ('ciudad', 'ubicacion', 'location'):
                norm_key = 'city'
            elif norm_key in ('idioma', 'lenguaje', 'lang'):
                norm_key = 'language'
            elif norm_key in ('unidades', 'unidad'):
                norm_key = 'units'
            if hasattr(self.manager, 'memory'):
                self.manager.memory.set_preference(f'user_{norm_key}', raw_val)
                if hasattr(self.manager.memory, 'set_user_profile'):
                    self.manager.memory.set_user_profile(**{norm_key: raw_val})
                curated = getattr(self.manager.memory, 'curated', None)
                if curated is not None:
                    try:
                        if hasattr(curated, 'upsert_key'):
                            curated.upsert_key('USER', norm_key, raw_val,
                                               authorized_by='mind:explicit_user_preference',
                                               reason='set_user_preference')
                        else:
                            curated.append_bullet('USER', f'{norm_key}: {raw_val}',
                                                  authorized_by='mind:explicit_user_preference',
                                                  reason='set_user_preference')
                    except Exception:
                        pass
            reply = f"Entendido, he recordado tu preferencia ({norm_key}: {raw_val})."
        elif name == 'report_issue':
            if args.get('task_id'):
                target = self.store.get(args['task_id'])
                if not target or target.get('conversation_id') != sid:
                    return finish('Ese objetivo no pertenece a esta conversación.', 'rejected')
            reply = self.report_cognitive_issue(source, args, task=task)
        elif name == 'get_system_status':
            reply = json.dumps(self.manager.heart.check_integrity(), ensure_ascii=False)
        elif name == 'connect_oauth':
            oauth = getattr(self.manager, 'oauth', None)
            if oauth is None:
                return finish('El portal OAuth no está habilitado en este entorno.', 'rejected')
            requested = args['service_key']
            service_key = oauth.resolve_alias(requested) if hasattr(oauth, 'resolve_alias') else requested
            if not service_key or not oauth.get_provider(service_key):
                menu = oauth.format_connect_menu()
                return finish(f"No encontré el servicio OAuth '{requested}'.\n\n{menu['text']}", 'rejected')
            owner_id = str(getattr(getattr(self.manager, 'telegram', None), 'user_id', 'owner'))
            turn_ctx = current_turn.get() or {}
            chat_id = str(turn_ctx.get('chat_id') or owner_id)
            session = oauth.start_session(service_key, owner_id, chat_id)
            if not session['ready']:
                reply = session['instructions']
            else:
                reply = (
                    f"Abre este enlace de un solo uso (válido por 10 min) para conectar {session['label']}:\n"
                    f"{session['url']}\n\n"
                    "Inicia sesión en la pantalla oficial del proveedor; guardaré los tokens de forma privada y los renovaré automáticamente."
                )
        elif name == 'inspect_capabilities':
            senses = getattr(self.manager, 'senses', None)
            snapshot = senses.listen('capabilities') if senses is not None else {}
            oauth_items = snapshot.get('oauth_connections') or []
            skills = snapshot.get('active_skills') or []
            commands = snapshot.get('commands') or []
            lines = ['Mis capacidades y conexiones actuales:']
            if oauth_items:
                lines.append('Conexiones OAuth:')
                for item in oauth_items:
                    lines.append(f"- {item['service_key']} ({item['label']}): {item['status']}")
            if skills:
                lines.append('Skills activas:')
                for sk in skills:
                    lines.append(f"- {sk['skill_id']} (cap={sk.get('capability')}, prov={sk.get('provider')})")
            if commands:
                lines.append('Comandos disponibles: ' + ', '.join(commands))
            reply = '\n'.join(lines)
        elif name == 'create_reminder':
            sched = getattr(self.manager, 'scheduler', None)
            if sched is None:
                return finish('El planificador de recordatorios no está disponible en este entorno.', 'rejected')
            from app.kernel.scheduler import format_local_dt
            user_tz = None
            mem = getattr(self.manager, 'memory', None)
            if mem and hasattr(mem, 'get_user_profile'):
                user_tz = (mem.get_user_profile() or {}).get('timezone')
            try:
                job = sched.create_job(
                    message=args['message'],
                    kind=args.get('kind', 'reminder'),
                    effect=args.get('effect', 'none'),
                    run_at_iso=args.get('run_at_iso'),
                    delay_minutes=args.get('delay_minutes'),
                    cron_expr=args.get('cron_expr'),
                    interval_minutes=args.get('interval_minutes'),
                    timezone_name=args.get('timezone') or user_tz,
                    conversation_id=sid,
                )
            except Exception as exc:
                return finish(f'No pude crear la programación: {exc}', 'rejected')
            when = format_local_dt(job['next_run_at'], job['timezone']) if job.get('next_run_at') else 'pronto'
            if job.get('requires_approval'):
                pixy = getattr(self.manager, 'pixy', None)
                if pixy is not None and hasattr(pixy, 'set_pending_root_proposal'):
                    pixy.set_pending_root_proposal({
                        'proposal_id': 'root_' + uuid.uuid4().hex[:12],
                        'type': 'approve_scheduled_job',
                        'job_id': job['job_id'],
                        'created_at': time.time(),
                        'requested_by': source,
                    })
                reply = (
                    f"Propuesta de rutina de alta frecuencia ({job['job_id']}): «{job['message']}» "
                    f"({job.get('approval_reason') or 'requiere aprobación'}).\n"
                    f"Primera ejecución estimada: {when}.\n"
                    "Responde 'y' para aprobar y activar o 'n' para cancelar."
                )
            else:
                kind_label = 'Recordatorio' if job['kind'] == 'reminder' else 'Tarea programada'
                recur = f" (cron: {job['cron_expr']})" if job.get('cron_expr') else (
                    f" (cada {int(job['interval_seconds'] // 60)} min)" if job.get('interval_seconds') else ''
                )
                extra = (
                    "\nPor seguridad, al llegar cada disparo te preguntaré por Telegram si quieres que lo ejecute."
                    if (job['kind'] == 'task' and job['effect'] == 'write') else ''
                )
                reply = f"{kind_label} {job['job_id']} programado para el {when}{recur}: «{job['message']}».{extra}"
        elif name == 'list_reminders':
            sched = getattr(self.manager, 'scheduler', None)
            if sched is None:
                return finish('El planificador de recordatorios no está disponible.', 'rejected')
            from app.kernel.scheduler import format_local_dt
            jobs = sched.list_jobs(statuses=['active', 'pending_approval'], limit=20)
            if not jobs:
                reply = 'No tienes recordatorios ni tareas programadas activas.'
            else:
                lines = ['Recordatorios y tareas programadas:']
                for j in jobs:
                    when = format_local_dt(j['next_run_at'], j['timezone']) if j.get('next_run_at') else 'sin fecha'
                    tag = f"{j['kind']}/{j['effect']}" if j['kind'] == 'task' else 'recordatorio'
                    st = ' [pendiente y/n]' if j['status'] == 'pending_approval' else ''
                    lines.append(f"- {j['job_id']} ({tag}{st}) -> {when}: {j['message']}")
                reply = '\n'.join(lines)
        elif name == 'cancel_reminder':
            sched = getattr(self.manager, 'scheduler', None)
            if sched is None:
                return finish('El planificador de recordatorios no está disponible.', 'rejected')
            try:
                res = sched.cancel_job(args['job_id'])
                reply = f"Programación {res['job_id']} cancelada: «{res['message']}»."
            except Exception as exc:
                return finish(str(exc), 'rejected')
        elif name == 'snooze_reminder':
            sched = getattr(self.manager, 'scheduler', None)
            if sched is None:
                return finish('El planificador de recordatorios no está disponible.', 'rejected')
            from app.kernel.scheduler import format_local_dt
            try:
                updated = sched.snooze_job(
                    args['job_id'],
                    minutes=args.get('delay_minutes'),
                    time_text=args.get('run_at_iso'),
                )
                when = format_local_dt(updated['next_run_at'], updated['timezone'])
                reply = f"Programación {updated['job_id']} reprogramada para el {when}."
            except Exception as exc:
                return finish(str(exc), 'rejected')
        else:
            target = self.store.get(args['task_id'])
            if not target or target.get('conversation_id') != sid or target.get('kind') == 'turn':
                return finish('Ese objetivo no pertenece a esta conversación.', 'rejected')
            if name == 'get_task_status':
                services = (self.manager.voice_services.active_services()
                            if getattr(self.manager, 'voice_services', None) else {})
                hosts = []
                for ref in target.get('services', []):
                    spec = services.get(ref['service_id'], {}).get('operations', {}).get(ref['operation'])
                    if spec and spec['version'] == ref['version']:
                        hosts.append(urlsplit(spec['url']).hostname or ref['service_id'])
                reply = (f"Solicitud: {target['request']}. "
                         f"Estado: {target['state']}. Ejecuciones registradas: {target['executions']}. "
                         f"Servicios aprobados: {', '.join(sorted(set(hosts))) or 'ninguno todavía'}.")
                if target.get('mode') == 'AGENT' and target.get('execution_id'):
                    reply += ' Estado observado del servicio: ' + str(target.get(
                        'runtime_status', (target.get('result') or {}).get('status', 'desconocido'))) + '.'
            elif name == 'cancel_task':
                self.cancel(target['id'], source)
                reply = 'Cancelación solicitada; los efectos ya enviados conservan sus recibos.'
            elif name == 'revise_task':
                norm_change = re.sub(r'\s+', ' ', args['change'].strip()).casefold().strip(' .,!?:;')
                norm_req = re.sub(r'\s+', ' ', task['request'].strip()).casefold().strip(' .,!?:;')
                if not norm_change or (norm_change != norm_req and norm_change not in norm_req and norm_req not in norm_change):
                    return finish('Necesito el cambio literal que pediste; no añadí una modificación inferida.', 'rejected')
                reply = self.revise_goal(target, args, source)
            elif name == 'select_provider':
                if target['state'] != 'WAITING_PROVIDER':
                    return finish(f"La tarea {target['id']} no está esperando selección de proveedor (estado actual: {target['state']}).", 'rejected')
                provider = str(args['provider']).strip().casefold()
                intent = dict(target.get('routing_intent') or {}, provider=provider, provider_source_text=task['request'])
                self.store.update(target['id'], state='ROUTING', routing_intent=intent, provider_choice=provider,
                                  provider_authority={'source': source, 'via': 'mind_select_provider'})
                reply = f'Proveedor seleccionado: {provider}.'
            elif name == 'resolve_scope':
                if target['state'] != 'WAITING_SCOPE':
                    return finish(f"La tarea {target['id']} no está esperando aclaración de alcance (estado actual: {target['state']}).", 'rejected')
                res = self.accept_scope_reply(source, f"{target['id']} {args['answer']}")
                reply = res or 'Aclaración registrada; continúo con la solicitud.'
            elif name == 'recover_task':
                reply = self.report_cognitive_issue(
                    source,
                    {'issue': args['reason'], 'task_id': target['id']},
                    task=target,
                )
            elif name == 'report_issue':
                reply = self.report_cognitive_issue(source, args, task=task)
            else:
                raise ValueError('Operación conversacional no disponible')
        return finish(reply)

    def report_cognitive_issue(self, source, args, task=None):
        issue = args.get('issue', '').strip()
        task_id = args.get('task_id')
        skill_name = args.get('skill_name')

        target_task = self.store.get(task_id) if task_id else None
        if not target_task and task_id:
            sid = task.get('conversation_id') if task else None
            recent = [t for t in self.store.all() if t.get('kind') != 'turn'
                      and (not sid or t.get('conversation_id') == sid)]
            if recent:
                target_task = recent[-1]

        if not skill_name and target_task:
            skill_name = target_task.get('skill_name') or (target_task.get('recipe', {}) or {}).get('steps', [{}])[0].get('skill_id')

        recovery = getattr(getattr(self.manager, 'heart', None), 'recovery', None)
        case_id = None
        if recovery:
            failure_info = {
                'cause_code': 'cognitive_discrepancy',
                'error': issue,
                'feedback': issue,
                'skill_name': skill_name,
                'kind': 'cognitive_discrepancy',
                'status': 'cognitive_fault'
            }
            case = recovery.open_incident_case(target_task or task or {'id': 'task_cognitive', 'state': 'FAILED', 'request': issue},
                                              failure_info, requested_by=source)
            if isinstance(case, dict):
                case_id = case.get('case_id')

        learning = getattr(self, 'learning', None)
        if learning is not None and target_task:
            evidence = {'status': 'cognitive_fault', 'error': issue, 'feedback': issue}
            if callable(getattr(learning, 'record_failure', None)):
                try:
                    learning.record_failure(target_task, 'cognitive_discrepancy', evidence)
                except Exception:
                    pass
            elif callable(getattr(learning, 'record', None)):
                try:
                    learning.record(target_task, False, evidence)
                except Exception:
                    pass

        if not case_id:
            return 'No pude registrar tu corrección en mi diagnóstico interno; sigue pendiente.'
        finding_note = ''
        if isinstance(case, dict):
            findings = ((case.get('diagnosis') or {}).get('findings') or [])
            if findings and isinstance(findings[0], dict):
                detail = str(findings[0].get('detail') or '').strip()
                if detail:
                    finding_note = f"\nDiagnóstico de Heart ({case_id}): {detail[:500]}"
            plan = case.get('plan') or {}
            instr = str(plan.get('corrective_instruction') or '').strip() if isinstance(plan, dict) else ''
            if instr and instr[:120] not in finding_note:
                finding_note += f"\nPropuesta de acción: {instr[:350]}"
        if skill_name:
            return f"Listo, ya registré tu corrección para la habilidad '{skill_name}' y la voy a revisar antes de repetir.{finding_note}"
        return f"Listo, ya registré tu corrección y la tendré presente en mis próximas respuestas.{finding_note}"

    def revise_goal(self, selected, args, source):
        if selected.get('goal_revision', 0) != args['goal_revision']:
            return 'El objetivo cambió mientras respondías; revisa su estado antes de corregirlo.'
        if selected['state'] in {'UNVERIFIED', 'WAITING_FEEDBACK'}:
            return self.accept_review_reply(source, selected['id'] + ' ' + args['change'])
        if selected['state'] in {'FAILED', 'EXHAUSTED'}:
            return self.report_cognitive_issue(
                source,
                {'issue': args['change'], 'task_id': selected['id']},
                task=selected,
            )
        allowed = {'ROUTING', 'WAITING_CREATION_APPROVAL', 'SCOPE_PLANNING', 'WAITING_SCOPE',
                   'RESOLVING_SCOPE', 'RECIPE_STEP', 'GENERATING', 'REVIEWING', 'READY',
                   'WAITING_INPUT_CONFIRMATION', 'WAITING_APPROVAL', 'WAITING_SERVICE_APPROVAL'}
        if selected['state'] not in allowed or selected.get('execution_id'):
            return 'Ese trabajo ya se ejecutó o está en ejecución; consulta su estado antes de aplicar otro cambio.'
        def apply(current):
            if (current.get('goal_revision', 0) != args['goal_revision']
                    or current['state'] not in allowed or current.get('execution_id')):
                raise StaleGoalRevision('El objetivo avanzó antes de aplicar el cambio')
            current['goal_revision'] = current.get('goal_revision', 0) + 1
            extension = {'kind': 'owner_revision', 'source': source, 'created_at': time.time(),
                         **INITIAL_TASK_BUDGET}
            current.setdefault('budget_extensions', []).append(extension)
            for counter in INITIAL_TASK_BUDGET:
                current['max_' + counter] += extension[counter]
            current['deadline'] = max(current['deadline'], time.time() + 1800)
            current['revision_needs_creation_approval'] = (
                current['state'] == 'WAITING_CREATION_APPROVAL' or
                current.get('revision_needs_creation_approval', False))
            current.setdefault('scope_answers', []).append({
                'questions': ['¿Qué cambia en el objetivo?'], 'answer': args['change'],
                'source': source, 'revision': current['revision']})
            current['state'] = 'RESOLVING_SCOPE'
            current['manifest'] = current.get('manifest') or {'purpose': current['request'], 'capabilities': []}
            current['approval'] = None
            current['authorized_hash'] = None
            current['confirmed_input_signature'] = None
            current['selected_version_id'] = None
        try:
            self.store.command(source, selected['id'], apply)
        except StaleGoalRevision:
            return 'El objetivo avanzó mientras llegaba el cambio; no modifiqué una revisión distinta.'
        return 'Cambio registrado en el mismo objetivo; revisaré los datos antes de continuar.'

