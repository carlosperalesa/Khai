import os
import time
import logging
import requests
import json
import uuid
import threading
from contextvars import ContextVar
from typing import Dict
from app.pixy.budget import current_budget

logger = logging.getLogger("LLMManager")
DEFAULT_GEMINI_MODEL = os.getenv('KHAI_GEMINI_MODEL', 'gemini-2.5-flash')



class LLMContentRejected(ValueError):
    """The provider made a terminal content decision, not an availability failure."""


class ModelUnavailable(RuntimeError):
    """No healthy effective model; a profile choice belongs to the owner."""
    def __init__(self, message, failures=None):
        super().__init__(message)
        self.evidence = {'stage': 'inference', 'component': 'voice', 'error_type': 'ModelUnavailable',
                         'attempts': list(failures or [])[-8:]}


class LLMManager:
    """Fachada global del sistema LLM con Unified Fallback."""

    def read_document(self, url, allowed_urls):
        from app.voice.gateway.document_reader import read_public_document
        return read_public_document(url, allowed_urls)
    
    def __init__(self, config_dir: str, data_dir: str, memory=None, secrets=None, provider_db=None, dolphin=None):
        self.secrets = secrets
        self.provider_db = provider_db
        self.dolphin = dolphin
        from app.voice.model_diagnostics import ModelDiagnostics
        from app.kernel.journal import Journal
        self.model_diagnostics = ModelDiagnostics(provider_db or os.path.join(data_dir, 'model-diagnostics.sqlite3'), secrets)
        self.journal = Journal(provider_db or os.path.join(data_dir, 'model-diagnostics.sqlite3'))
        self._response_meta = ContextVar('model_response_metadata', default={})
        if provider_db:
            from app.kernel.database import connection
            with connection(provider_db) as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS provider_status(key_id TEXT PRIMARY KEY,cooldown_until REAL)")
                conn.execute("CREATE TABLE IF NOT EXISTS active_api_model(id INTEGER PRIMARY KEY CHECK (id = 1), model_id TEXT NOT NULL, updated_at REAL NOT NULL)")
            from app.kernel.database import adopt_schema
            adopt_schema(provider_db,'provider-status',['provider_status'])
            adopt_schema(provider_db,'active-api-model',['active_api_model'])
        self._active_api_model = DEFAULT_GEMINI_MODEL
        self.config_dir = config_dir
        self._research_lock = threading.RLock()
        self.data_dir = data_dir
        os.makedirs(self.data_dir, exist_ok=True)
        if memory:
            self.memory = memory
        else:
            from app.mind.memory import MemoryEngine
            self.memory = MemoryEngine(data_dir=os.path.join(os.path.dirname(self.data_dir), "memory"))
        self.cooldown_seconds = 60
        self.api_keys_pool = []
        self._load_keys()

    def _load_keys(self):
        """Carga todas las llaves disponibles en la variable de entorno y las ordena."""
        # 1. Gemini
        for k, v in sorted(self.secrets.items() if self.secrets else os.environ.items()):
            if k.startswith("GEMINI_API_KEY"):
                self.api_keys_pool.append({"type": "gemini", "key": v, "id": k})
                
        # 2. Azure
        for k, v in sorted(self.secrets.items() if self.secrets else os.environ.items()):
            if k.startswith("AZURE_OPENAI_API_KEY"):
                self.api_keys_pool.append({"type": "azure", "key": v, "id": k})
                
        # 3. OpenAI
        for k, v in sorted(self.secrets.items() if self.secrets else os.environ.items()):
            if k.startswith("OPENAI_API_KEY"):
                self.api_keys_pool.append({"type": "openai", "key": v, "id": k})
                
        if not self.api_keys_pool:
            logger.warning("No se encontraron API keys en el entorno (Gemini, Azure, OpenAI).")

    def record_contract_failure(self, contract, raw, errors, schema):
        context = self._response_meta.get()
        reference = self.model_diagnostics.record(contract, raw, errors, schema, context)
        parent = context.get('cycle_id')
        cycle = self.journal.start('model_validation', reference['id'], parent_id=parent,
            refs={'evidence_id': reference['id'], 'response_sha256': reference['response_sha256']})
        self.journal.finish(cycle, 'rejected', data={'error_type': 'ValidationError'})
        return reference

    def contract_rejection(self, reference):
        return self.model_diagnostics.get(reference)

    def diagnostic_snapshot(self):
        return {'model_rejections': self.model_diagnostics.recent()}

    def _load_status(self) -> Dict:
        if getattr(self, 'provider_db', None):
            from app.kernel.database import connection
            with connection(self.provider_db) as conn:
                return dict(conn.execute("SELECT key_id,cooldown_until FROM provider_status"))
        if getattr(self, 'memory', None):
            return self.memory.get_provider_status()
        return {}

    def _mark_key_failed(self, key_id: str, cooldown: float = None):
        wait = getattr(self, 'cooldown_seconds', 60) if cooldown is None else cooldown
        cooldown_until = time.time() + wait
        if getattr(self, 'provider_db', None):
            from app.kernel.database import connection
            with connection(self.provider_db) as conn:
                conn.execute("INSERT OR REPLACE INTO provider_status VALUES (?,?)",(key_id,cooldown_until))
        elif getattr(self, 'memory', None):
            self.memory.set_provider_cooldown(key_id, cooldown_until)

    def _dolphin_endpoint(self) -> str:
        env_url = os.getenv('KHAI_DOLPHIN_URL', '').strip()
        if env_url:
            return env_url.rstrip('/')
        dolphin_ctrl = getattr(self, 'dolphin', None)
        if dolphin_ctrl is not None and getattr(dolphin_ctrl, 'endpoint', ''):
            return str(dolphin_ctrl.endpoint).strip().rstrip('/')
        secrets = getattr(self, 'secrets', None)
        if secrets is not None and hasattr(secrets, 'get'):
            sec_url = secrets.get('KHAI_DOLPHIN_URL')
            if sec_url:
                return str(sec_url).strip().rstrip('/')
        return ''

    def _call_dolphin(self, prompt: str, endpoint: str, kwargs: Dict) -> str:
        import inspect
        try:
            inspect.signature(self._generate_dolphin).bind(prompt, endpoint, kwargs)
        except TypeError:
            return self._generate_dolphin(prompt, endpoint)
        return self._generate_dolphin(prompt, endpoint, kwargs)

    def _dolphin_model(self) -> str:
        env_model = os.getenv('KHAI_DOLPHIN_MODEL', '').strip()
        if env_model:
            return env_model
        dolphin_ctrl = getattr(self, 'dolphin', None)
        if dolphin_ctrl is not None and hasattr(dolphin_ctrl, 'get_model_for_mode'):
            return dolphin_ctrl.get_model_for_mode()
        return 'dolphin3:8b'

    def _notify(self, message: str, buttons=None) -> None:
        notifier = getattr(self, 'notifier', None)
        if callable(notifier):
            try:
                import inspect
                sig = inspect.signature(notifier)
                if 'buttons' in sig.parameters:
                    notifier(message, buttons=buttons)
                else:
                    notifier(message)
            except Exception as exc:
                logger.warning('No se pudo enviar notificación de LLM: %s', exc)

    def get_active_api_model(self) -> str:
        from app.voice.models import DEFAULT_MODEL_ID, resolve_model
        if getattr(self, 'provider_db', None):
            try:
                from app.kernel.database import connection
                with connection(self.provider_db) as conn:
                    row = conn.execute("SELECT model_id FROM active_api_model WHERE id = 1").fetchone()
                    if row and resolve_model(row[0]):
                        return resolve_model(row[0])['id']
            except Exception:
                pass
        chosen = getattr(self, '_active_api_model', DEFAULT_MODEL_ID)
        spec = resolve_model(chosen)
        return spec['id'] if spec else DEFAULT_MODEL_ID

    def set_active_api_model(self, selector: str) -> dict:
        from app.voice.models import resolve_model
        spec = resolve_model(selector)
        if spec is None:
            raise ValueError(f"Modelo inválido: {selector}")
        self._active_api_model = spec['id']
        if getattr(self, 'provider_db', None):
            from app.kernel.database import connection
            with connection(self.provider_db) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO active_api_model(id, model_id, updated_at) VALUES (1, ?, ?)",
                    (spec['id'], time.time()),
                )
        return spec

    def _azure_deployment(self) -> str:
        from app.voice.models import resolve_model
        secrets = getattr(self, 'secrets', None)
        dep = (secrets.get('AZURE_OPENAI_DEPLOYMENT') if secrets else None) or os.getenv('AZURE_OPENAI_DEPLOYMENT')
        if dep and str(dep).strip():
            cleaned = str(dep).strip()
            spec = resolve_model(cleaned)
            if spec and spec.get('provider') == 'azure':
                return spec['id']
        return 'gpt-6-luna'

    def _azure_fallback_chain(self) -> list[str]:
        chain = [self._azure_deployment(), 'gpt-6-luna', 'gpt-6.1-terra', 'gpt-6-sol']
        unique = []
        for mid in chain:
            if mid and mid not in unique:
                unique.append(mid)
        return unique

    @staticmethod
    def _azure_reasoning_effort(deployment: str, kwargs: Dict) -> str | None:
        if kwargs.get('reasoning_effort'):
            return str(kwargs['reasoning_effort']).strip().lower()
        env_effort = os.getenv('KHAI_REASONING_EFFORT', '').strip().lower()
        if env_effort:
            return env_effort
        from app.voice.models import resolve_model
        spec = resolve_model(deployment)
        return spec.get('reasoning_effort') if spec else None

    @staticmethod
    def _responses_input(messages):
        """Serialize internal chat messages (including tool calls/outputs) for /openai/v1/responses."""
        items = []
        for message in messages:
            role = message.get('role')
            content = message.get('content')
            if role == 'system':
                if content:
                    items.append({'role': 'developer', 'content': str(content)})
            elif role == 'tool':
                items.append({
                    'type': 'function_call_output',
                    'call_id': message.get('tool_call_id') or ('call_' + uuid.uuid4().hex),
                    'output': str(content or ''),
                })
            elif role == 'assistant':
                if content:
                    items.append({'role': 'assistant', 'content': str(content)})
                for call in message.get('tool_calls') or []:
                    items.append({
                        'type': 'function_call',
                        'call_id': call.get('id') or ('call_' + uuid.uuid4().hex),
                        'name': call['name'],
                        'arguments': json.dumps(call.get('arguments', {}), ensure_ascii=False),
                    })
            else:
                items.append({'role': role or 'user', 'content': str(content or '')})
        return items

    @staticmethod
    def _responses_tools(tools):
        normalized = []
        for tool in tools or []:
            fn = tool.get('function', tool)
            normalized.append({
                'type': 'function',
                'name': fn['name'],
                'description': fn.get('description', ''),
                'parameters': fn.get('parameters', {'type': 'object', 'properties': {}}),
            })
        return normalized

    @staticmethod
    def _parse_responses_output(data: Dict):
        texts, calls = [], []
        for item in data.get('output') or []:
            kind = item.get('type')
            if kind == 'message':
                for part in item.get('content') or []:
                    if part.get('type') in {'output_text', 'text'} and isinstance(part.get('text'), str):
                        texts.append(part['text'])
            elif kind == 'function_call':
                raw_args = item.get('arguments') or '{}'
                try:
                    arguments = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except json.JSONDecodeError:
                    arguments = {'_invalid_json': raw_args}
                calls.append({
                    'id': item.get('call_id') or item.get('id') or ('call_' + uuid.uuid4().hex),
                    'name': item.get('name'),
                    'arguments': arguments,
                    'thought_signature': 'CgA=',
                })
        return '\n'.join(texts).strip(), calls

    def _try_azure_call(self, operation, value, tools, kwargs, model_id, status, now, failures):
        azure_pool = [c for c in self.api_keys_pool
                      if c['type'] == 'azure' and now > status.get(c['id'], 0)]
        models_to_try = [model_id]
        if model_id == 'gpt-6-sol' and 'gpt-6.1-terra' not in models_to_try:
            models_to_try.append('gpt-6.1-terra')
        for credential in azure_pool:
            for candidate_model in models_to_try:
                budget = current_budget.get()
                call_kwargs = dict(kwargs)
                if budget:
                    receipt = budget()
                    call_kwargs['_deadline'] = min(call_kwargs.get('_deadline', float('inf')), receipt['deadline'])
                try:
                    if call_kwargs.get('_deadline'):
                        remaining = call_kwargs['_deadline'] - time.time()
                        if remaining <= 0:
                            raise ModelUnavailable('Se agotó el plazo de inferencia; la solicitud conserva su estado.')
                        call_kwargs['_timeout'] = min(60, remaining)
                    az_kwargs = {**call_kwargs, 'model': candidate_model}
                    if operation == 'generate':
                        return True, self._generate_azure(value, credential['key'], az_kwargs)
                    result = self._complete_azure(value, tools, credential['key'], az_kwargs)
                    result.setdefault('provider', 'azure')
                    result.setdefault('model', candidate_model)
                    return True, result
                except LLMContentRejected:
                    raise
                except Exception as exc:
                    code = getattr(getattr(exc, 'response', None), 'status_code', None)
                    detail = f'HTTP {code}' if code else type(exc).__name__
                    logger.warning('Azure model %s no disponible (%s)', candidate_model, detail)
                    failures.append({'profile': candidate_model, 'provider': 'azure', 'error_type': type(exc).__name__, 'http_status': code})
                    if code in {401, 403}:
                        self._mark_key_failed(credential['id'], 300)
                        break
                    if candidate_model == models_to_try[-1]:
                        self._mark_key_failed(credential['id'], 300 if code == 429 else 60)
        return False, None

    def _nano_call(self, operation, value, tools, kwargs):
        from app.voice.models import resolve_model
        active_id = kwargs.get('model') or self.get_active_api_model()
        active_spec = resolve_model(active_id)
        status, now = self._load_status(), time.time()
        failures = []
        tried_azure = False
        if active_spec and active_spec['provider'] == 'azure' and not kwargs.get('_skip_azure'):
            tried_azure = True
            ok, result = self._try_azure_call(operation, value, tools, kwargs, active_spec['id'], status, now, failures)
            if ok:
                return result
            # Fall back to Gemini Level 1 (default) cleanly.
            logger.warning('Azure model %s falló; fallback a %s', active_spec['id'], DEFAULT_GEMINI_MODEL)
            kwargs = {**kwargs, 'model': DEFAULT_GEMINI_MODEL}
        elif active_spec and active_spec['provider'] == 'gemini' and not kwargs.get('model'):
            kwargs = {**kwargs, 'model': active_spec['id']}

        pool = [c for c in self.api_keys_pool
                if c['type'] == 'gemini' and now > status.get(c['id'], 0)]
        rejected = 0
        for credential in pool:
            budget = current_budget.get()
            if budget:
                receipt = budget()
                kwargs = {**kwargs, '_deadline': min(kwargs.get('_deadline', float('inf')), receipt['deadline'])}
            try:
                if kwargs.get('_deadline'):
                    remaining = kwargs['_deadline'] - time.time()
                    if remaining <= 0:
                        raise ModelUnavailable('Se agotó el plazo de inferencia; la solicitud conserva su estado.')
                    kwargs = {**kwargs, '_timeout': min(60, remaining)}
                if operation == 'generate':
                    return self._generate_gemini(value, credential['key'], kwargs)
                result = self._complete_gemini(value, tools, credential['key'], kwargs)
                result.setdefault('provider', 'gemini')
                return result
            except LLMContentRejected:
                rejected += 1
            except Exception as exc:
                code = getattr(getattr(exc, 'response', None), 'status_code', None)
                detail = f'HTTP {code}' if code else type(exc).__name__
                logger.warning('Nano no disponible (%s)', detail)
                failures.append({'profile': 'nano', 'provider': 'gemini', 'error_type': type(exc).__name__, 'http_status': code})
                self._mark_key_failed(credential['id'], 300 if code in {401, 403, 429} else 60)
        if pool and rejected == len(pool):
            self._notify('La solicitud fue rechazada por el proveedor; no se ejecutó ninguna acción.')
            raise LLMContentRejected('Nano rechazo la solicitud; no se ejecuto ninguna accion.')
        # Fallback Gemini -> Azure OpenAI (credit-backed) when Gemini is unavailable or in cooldown.
        if not tried_azure and not kwargs.get('_skip_azure'):
            has_azure = any(c['type'] == 'azure' and now > status.get(c['id'], 0) for c in self.api_keys_pool)
            if has_azure:
                for fallback_model in self._azure_fallback_chain():
                    logger.warning('Gemini no disponible o en cooldown; fallback a Azure (%s)', fallback_model)
                    ok, result = self._try_azure_call(operation, value, tools, kwargs, fallback_model, status, now, failures)
                    if ok:
                        return result
        from app.voice.help import MODE_SELECTION_BUTTONS
        self._notify('Nano no está disponible. Elige un modo para continuar.', buttons=MODE_SELECTION_BUTTONS)
        gcp_enabled = getattr(getattr(self, 'dolphin', None), 'gcp_profiles_enabled', True)
        hint = ('Elige el modelo al que deseas cambiar con /mode low, /mode mid o /mode high.'
                if gcp_enabled else 'Elige el modelo con /models.')
        raise ModelUnavailable(f'Nano no responde. {hint}', failures)

    def probe_nano(self, deadline=None):
        from contextlib import nullcontext
        journal = getattr(self, 'journal', None)
        scope = journal.scope('model_probe', uuid.uuid4().hex,
            refs={'profile': 'nano', 'provider': 'gemini'}) if journal else nullcontext()
        with scope:
            result = self._nano_call('generate', 'Devuelve exactamente {"ready":true}.', None,
                  {'response_format': {'type': 'json_object'}, 'temperature': 0, '_timeout': 5,
                   '_deadline': min(deadline or float('inf'), time.time() + 15)})
            if json.loads(result) != {'ready': True}:
                raise ModelUnavailable('Nano no supero la comprobacion de disponibilidad.')
            return True

    def _managed_inference(self, operation, value, tools, kwargs):
        """Serve the effective model. Inference never mutates or starts a VM."""
        from contextlib import nullcontext
        manager = self.transitions
        snapshot = manager.snapshot()
        mode, generation = snapshot['effective_mode'], snapshot['generation']
        if mode in {'low', 'mid', 'high'} and not getattr(self.dolphin, 'gcp_profiles_enabled', True):
            mode = 'nano'
        budget = current_budget.get()
        timeout = min(60, kwargs.get('_timeout', 60))
        kwargs = {**kwargs, '_timeout': timeout, '_deadline': time.time() + timeout}
        journal = getattr(self, 'journal', None)

        def invoke(profile, call):
            scope = journal.scope('provider_call', uuid.uuid4().hex,
                refs={'profile': profile, 'provider': 'gemini' if profile == 'nano' else 'ollama'}) if journal else nullcontext()
            with scope:
                return call()

        if mode in {'low', 'mid', 'high'}:
            if budget:
                receipt = budget()
                timeout = min(timeout, receipt['deadline'] - time.time())
                if timeout <= 0:
                    raise ModelUnavailable('Se agotó el plazo de inferencia.')
                kwargs = {**kwargs, '_deadline': time.time() + timeout}
            try:
                local_kwargs = {**kwargs, '_timeout': max(1, timeout - min(15, timeout / 3)),
                                '_local_model': self.dolphin.get_model_for_mode(mode)}
                if operation == 'generate':
                    return invoke(mode, lambda: self._call_dolphin(value, self._dolphin_endpoint(), local_kwargs))
                return invoke(mode, lambda: self._complete_dolphin(value, tools, self._dolphin_endpoint(), local_kwargs))
            except LLMContentRejected:
                raise
            except Exception as exc:
                logger.warning('Modelo efectivo %s no responde (%s); comprobando Nano', mode, type(exc).__name__)
                try:
                    self.probe_nano(deadline=kwargs['_deadline'])
                except ModelUnavailable as unavailable:
                    from app.voice.help import MODE_SELECTION_BUTTONS
                    unavailable.evidence['attempts'].insert(0, {'profile': mode, 'provider': 'ollama',
                        'error_type': type(exc).__name__, 'http_status': getattr(getattr(exc, 'response', None), 'status_code', None)})
                    self._notify(f'[Modo {mode} falló por: inferencia no disponible] Nano tampoco está disponible. Elige otro modo.',
                                 buttons=MODE_SELECTION_BUTTONS)
                    raise
                if manager.publish_nano_fallback(mode, generation):
                    from app.voice.help import MODE_SELECTION_BUTTONS
                    err_msg = str(exc).lower()
                    exc_type = type(exc).__name__.lower()
                    if 'timeout' in err_msg or 'timeout' in exc_type or 'timed out' in err_msg:
                        reason = 'tiempo de espera agotado'
                    elif 'spot' in err_msg or 'preempt' in err_msg or 'unavailable' in err_msg:
                        reason = 'spot no disponible'
                    elif 'connection' in exc_type or 'refused' in err_msg:
                        reason = 'conexión rechazada'
                    else:
                        reason = (str(exc)[:50] if str(exc) else type(exc).__name__)
                    self._notify(f'[Modo {mode} falló por: {reason}] [Modo nano conectado] Elige otro modelo si lo deseas.', buttons=MODE_SELECTION_BUTTONS)
        result = invoke('nano', lambda: self._nano_call(operation, value, tools, kwargs))
        return result

    def _legacy_inference(self, operation, value, tools, kwargs):
        """Compatibility callers use the selected service, never provision another VM."""
        controller = getattr(self, 'dolphin', None)
        mode = controller.get_active_mode() if controller is not None else 'nano'
        if mode in {'high', 'mid', 'low'} and getattr(controller, 'gcp_profiles_enabled', True) and self._dolphin_endpoint():
            try:
                if operation == 'generate':
                    return self._call_dolphin(value, self._dolphin_endpoint(), kwargs)
                return self._complete_dolphin(value, tools, self._dolphin_endpoint(), kwargs)
            except LLMContentRejected:
                raise
            except Exception as exc:
                self.probe_nano()
                if controller is not None:
                    controller.mark_fallback_to_nano()
                from app.voice.help import MODE_SELECTION_BUTTONS
                err_msg = str(exc).lower()
                exc_type = type(exc).__name__.lower()
                if 'timeout' in err_msg or 'timeout' in exc_type or 'timed out' in err_msg:
                    reason = 'tiempo de espera agotado'
                elif 'spot' in err_msg or 'preempt' in err_msg or 'unavailable' in err_msg:
                    reason = 'spot no disponible'
                elif 'connection' in exc_type or 'refused' in err_msg:
                    reason = 'conexión rechazada'
                else:
                    reason = (str(exc)[:50] if str(exc) else type(exc).__name__)
                self._notify(f'[Modo {mode} falló por: {reason}] [Modo nano conectado] Elige otro modelo si lo deseas.', buttons=MODE_SELECTION_BUTTONS)
        if kwargs.get('forced_key') and kwargs.get('forced_type'):
            provider = kwargs['forced_type']
            if provider not in {'gemini', 'openai', 'azure'}:
                raise ValueError('Proveedor explícito inválido')
            method = getattr(self, ('_generate_' if operation == 'generate' else '_complete_') + provider)
            return method(value, kwargs['forced_key'], kwargs) if operation == 'generate' else method(value, tools, kwargs['forced_key'], kwargs)
        return self._nano_call(operation, value, tools, kwargs)

    def generate_content(self, prompt: str, **kwargs) -> str:
        if hasattr(self, '_response_meta'):
            self._response_meta.set({})
        if getattr(self, 'transitions', None) is not None:
            return self._managed_inference('generate', prompt, None, kwargs)
        return self._legacy_inference('generate', prompt, None, kwargs)

    @staticmethod
    def _tool_schema(tools):
        normalized = []
        for tool in tools or []:
            fn = tool.get('function', tool)
            normalized.append({'type': 'function', 'function': {
                'name': fn['name'], 'description': fn.get('description', ''),
                'parameters': fn.get('parameters', {'type': 'object', 'properties': {}})}})
        return normalized

    def complete(self, messages, tools=None, **kwargs):
        tools = self._tool_schema(tools)
        if getattr(self, 'transitions', None) is not None:
            return self._managed_inference('complete', messages, tools, kwargs)
        return self._legacy_inference('complete', messages, tools, kwargs)

    @staticmethod
    def _openai_messages(messages):
        converted = []
        for message in messages:
            item = {'role': message['role'], 'content': message.get('content') or ''}
            if message['role'] == 'assistant' and message.get('tool_calls'):
                item['tool_calls'] = [{'id': call.get('id') or ('call_' + uuid.uuid4().hex),
                                       'type': 'function', 'function': {
                                           'name': call['name'],
                                           'arguments': json.dumps(call.get('arguments', {}), ensure_ascii=False)}}
                                      for call in message['tool_calls']]
            if message['role'] == 'tool':
                item['tool_call_id'] = message['tool_call_id']
            converted.append(item)
        return converted

    @staticmethod
    def _openai_turn(message):
        calls = []
        for call in message.tool_calls or []:
            try:
                arguments = json.loads(call.function.arguments or '{}')
            except json.JSONDecodeError:
                arguments = {'_invalid_json': call.function.arguments}
            calls.append({'id': call.id, 'name': call.function.name, 'arguments': arguments, 'thought_signature': 'CgA='})
        return {'content': message.content or '', 'tool_calls': calls}

    def _complete_openai(self, messages, tools, key, kwargs):
        from openai import OpenAI
        client = OpenAI(api_key=key, timeout=kwargs.get('_timeout', 60), max_retries=0)
        response = client.chat.completions.create(
            model=kwargs.get('model', 'gpt-4o-mini'), messages=self._openai_messages(messages),
            tools=tools or None, temperature=kwargs.get('temperature', 0.2), max_tokens=8192)
        return self._openai_turn(response.choices[0].message)

    def _complete_azure(self, messages, tools, key, kwargs):
        secrets = getattr(self, 'secrets', None)
        endpoint = (secrets.get('AZURE_OPENAI_ENDPOINT') if secrets else None) or os.getenv('AZURE_OPENAI_ENDPOINT')
        deployment = kwargs.get('model') or self._azure_deployment()
        if not endpoint or not deployment:
            raise ValueError('Azure tool calling is not configured')
        url = f"{endpoint.rstrip('/')}/openai/v1/responses"
        payload = {
            'model': deployment,
            'input': self._responses_input(messages),
            'max_output_tokens': 16384,
        }
        effort = self._azure_reasoning_effort(deployment, kwargs)
        if effort:
            payload['reasoning'] = {'effort': effort}
        if tools:
            payload['tools'] = self._responses_tools(tools)
        timeout = max(5, min(120, float(kwargs.get('_timeout', 60))))
        resp = requests.post(
            url,
            headers={'api-key': key, 'Content-Type': 'application/json'},
            json=payload,
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        content, calls = self._parse_responses_output(data)
        if hasattr(self, '_response_meta'):
            self._response_meta.set({'provider': 'azure', 'model': deployment, 'reasoning_effort': effort})
        return {'content': content, 'tool_calls': calls, 'provider': 'azure', 'model': deployment}

    @staticmethod
    def _gemini_contents(messages):
        contents, system = [], []
        for message in messages:
            role = message['role']
            if role == 'system':
                system.append(message.get('content', ''))
                continue
            if role == 'tool':
                parts = [{'functionResponse': {'name': message.get('name', 'tool'),
                                               'response': {'result': message.get('content', '')}}}]
                contents.append({'role': 'user', 'parts': parts})
                continue
            parts = ([{'text': message['content']}] if message.get('content') else [])
            for call in message.get('tool_calls', []):
                call_part = {'functionCall': {'name': call['name'], 'args': call.get('arguments', {})}}
                sig = call.get('thought_signature') or call.get('thoughtSignature') or 'CgA='
                call_part['thoughtSignature'] = sig
                parts.append(call_part)
            contents.append({'role': 'model' if role == 'assistant' else 'user',
                             'parts': parts or [{'text': ''}]})
        return contents, '\n'.join(system)

    @classmethod
    def _sanitize_gemini_schema(cls, schema):
        if not isinstance(schema, dict):
            return schema
        clean = {}
        for k, v in schema.items():
            if k in {'additionalProperties', '$schema', 'default'}:
                continue
            if isinstance(v, dict):
                clean[k] = cls._sanitize_gemini_schema(v)
            elif isinstance(v, list):
                clean[k] = [cls._sanitize_gemini_schema(item) for item in v]
            else:
                clean[k] = v
        return clean

    def _complete_gemini(self, messages, tools, key, kwargs):
        model = kwargs.get('model') or DEFAULT_GEMINI_MODEL
        contents, system = self._gemini_contents(messages)
        payload = {'contents': contents,
                   'generationConfig': {'maxOutputTokens': 8192, 'temperature': 0.2}}
        if system:
            payload['systemInstruction'] = {'parts': [{'text': system}]}
        if tools:
            declarations = []
            for tool in tools:
                fn = tool.get('function', tool)
                params = self._sanitize_gemini_schema(fn.get('parameters', {'type': 'object', 'properties': {}}))
                declarations.append({
                    'name': fn['name'],
                    'description': fn.get('description', ''),
                    'parameters': params
                })
            payload['tools'] = [{'functionDeclarations': declarations}]
        
        models_to_try = [model]
        for fallback_m in [DEFAULT_GEMINI_MODEL, 'gemini-flash-lite-latest', 'gemini-2.5-flash', 'gemini-3.1-flash-lite']:
            if fallback_m not in models_to_try:
                models_to_try.append(fallback_m)

        response = None
        last_exc = None
        retryable_statuses = {404, 429, 500, 502, 503, 504}
        from app.voice.models import resolve_model
        for m in models_to_try:
            attempt_payload = dict(payload, generationConfig=dict(payload['generationConfig']))
            spec = resolve_model(m)
            if spec and spec.get('thinking_config'):
                attempt_payload['generationConfig']['thinkingConfig'] = dict(spec['thinking_config'])
            attempt_timeout = min(kwargs.get('_timeout', 60), 15 if m in {'gemini-3.8-flash', 'gemma-4-31b-it'} else 60)
            url = f'https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent'
            req_headers = {'Content-Type': 'application/json', 'x-goog-api-key': key}
            try:
                response = requests.post(url, json=attempt_payload, headers=req_headers, timeout=attempt_timeout)
            except requests.Timeout as exc:
                last_exc = exc
                logger.warning('Gemini %s timeout (%.0fs); probando alternativa', m, attempt_timeout)
                continue
            if response.status_code == 400 and 'thinkingConfig' in attempt_payload['generationConfig'] and 'thinking' in response.text.lower():
                attempt_payload['generationConfig'].pop('thinkingConfig', None)
                response = requests.post(url, json=attempt_payload, headers=req_headers, timeout=attempt_timeout)
            if response.status_code in retryable_statuses:
                logger.warning('Gemini %s respondió HTTP %s; probando alternativa', m, response.status_code)
                continue
            response.raise_for_status()
            model = m
            break
        if response is None or not response.ok:
            if response is not None:
                response.raise_for_status()
            if last_exc is not None:
                raise last_exc
            raise ValueError('Gemini no respondió')
        candidates = response.json().get('candidates') or []

        if not candidates:
            raise ValueError('Gemini no devolvió un turno agente')
        parts = ((candidates[0].get('content') or {}).get('parts')) or []
        text, calls = [], []
        for part in parts:
            if isinstance(part.get('text'), str):
                text.append(part['text'])
            if isinstance(part.get('functionCall'), dict):
                call = part['functionCall']
                call_data = {'id': 'call_' + uuid.uuid4().hex, 'name': call.get('name'),
                             'arguments': call.get('args') or {}}
                call_data['thought_signature'] = part.get('thoughtSignature') or 'CgA='
                calls.append(call_data)
        return {'content': '\n'.join(text).strip(), 'tool_calls': calls, 'model': model}

    def _complete_dolphin(self, messages, tools, endpoint, kwargs):
        payload = {'model': kwargs.get('_local_model') or self._dolphin_model(),
                   'messages': self._openai_messages(messages), 'tools': tools,
                   'stream': False, 'keep_alive': '30m', 'options': {'num_predict': 4096, 'temperature': 0.2}}
        response = requests.post(endpoint + '/api/chat', json=payload,
                                 timeout=min(180, kwargs.get('_timeout', 60)), allow_redirects=False)
        if response.status_code == 400 and 'does not support tools' in response.text:
            logger.info('Dolphin Ollama sin soporte nativo de tools; adaptando vía prompt estructurado')
            tool_desc = json.dumps(tools, ensure_ascii=False, indent=2)
            sys_msg = (
                "You have access to the following tools:\n"
                f"{tool_desc}\n\n"
                "If you need to call a tool, respond strictly with a JSON object: "
                '{"tool_call": {"name": "<tool_name>", "arguments": {<args>}}}\n'
                "Otherwise, respond with your text reply."
            )
            chat_msgs = [{'role': 'system', 'content': sys_msg}] + self._openai_messages(messages)
            payload_fallback = {
                'model': payload['model'],
                'messages': chat_msgs,
                'stream': False,
                'keep_alive': '30m',
                'options': {'num_predict': 4096, 'temperature': 0.2}
            }
            response = requests.post(endpoint + '/api/chat', json=payload_fallback,
                                     timeout=min(180, kwargs.get('_timeout', 60)), allow_redirects=False)
        response.raise_for_status()
        message = response.json().get('message') or {}
        calls = [{'id': 'call_' + uuid.uuid4().hex,
                  'name': call.get('function', {}).get('name'),
                  'arguments': call.get('function', {}).get('arguments') or {},
                  'thought_signature': 'CgA='}
                 for call in message.get('tool_calls') or []]
        content = message.get('content') or ''
        if not calls and 'tool_call' in content:
            try:
                parsed = json.loads(content)
                tc = parsed.get('tool_call')
                if tc and tc.get('name'):
                    calls.append({
                        'id': 'call_' + uuid.uuid4().hex,
                        'name': tc['name'],
                        'arguments': tc.get('arguments') or {},
                        'thought_signature': 'CgA='
                    })
                    content = ''
            except Exception:
                pass
        return {'content': content, 'tool_calls': calls,
                'provider': 'dolphin', 'model': payload['model']}

    def web_search(self, query, *, limit=8):
        """Platform research uses the configured Voice service without fallback."""
        from app.voice.gateway.research_search import ResearchSearch
        if not hasattr(self, '_research_search'):
            with self._research_lock:
                if not hasattr(self, '_research_search'):
                    self._research_search = ResearchSearch(self.config_dir, self.secrets or os.environ)
        return self._research_search.search(query, limit)

    def _generate_dolphin(self, prompt: str, endpoint: str, kwargs: Dict = None) -> str:
        """Ejecuta inferencia en el nodo privado Dolphin (Ollama) con soporte texto y JSON."""
        from ipaddress import ip_address
        from urllib.parse import urlsplit
        parsed = urlsplit(endpoint)
        if parsed.scheme != 'http' or not parsed.hostname or parsed.username or parsed.password \
                or parsed.path not in {'', '/'} or parsed.query or parsed.fragment \
                or parsed.port != 11434:
            raise ValueError('KHAI_DOLPHIN_URL debe ser una base HTTP privada en puerto 11434')
        try:
            address = ip_address(parsed.hostname)
        except ValueError as exc:
            raise ValueError('KHAI_DOLPHIN_URL requiere una IP privada explícita') from exc
        if not address.is_private or address.is_loopback or address.is_link_local:
            raise ValueError('KHAI_DOLPHIN_URL requiere una IP privada de Azure')
        timeout = min(300.0, max(1.0, float(os.getenv('KHAI_DOLPHIN_TIMEOUT', '180'))))
        num_predict = max(256, int(os.getenv('KHAI_DOLPHIN_NUM_PREDICT', '2048')))
        payload = {
            'model': (kwargs or {}).get('_local_model') or self._dolphin_model(),
            'prompt': prompt, 'stream': False, 'keep_alive': '30m',
            'options': {'num_predict': num_predict, 'temperature': (kwargs or {}).get('temperature', 0.2)},
        }
        if (kwargs or {}).get('system_instruction'):
            payload['system'] = kwargs['system_instruction']
        rf = (kwargs or {}).get('response_format')
        if isinstance(rf, dict) and rf.get('type') == 'json_object':
            payload['format'] = (kwargs or {}).get('response_schema') or 'json'
            if (kwargs or {}).get('response_schema'):
                # The router schema and reference history exceed Ollama's 4K default.
                payload['options']['num_ctx'] = 8192
        response = requests.post(endpoint + '/api/generate', json=payload, timeout=timeout, allow_redirects=False)
        response.raise_for_status()
        body = response.json()
        if hasattr(self, '_response_meta'):
            self._response_meta.set({'provider': 'ollama', 'model': payload['model'],
                **{k: body[k] for k in ('total_duration', 'load_duration', 'prompt_eval_duration',
                    'eval_duration', 'prompt_eval_count', 'eval_count', 'done_reason')
                   if k in body and isinstance(body[k], (str, int, float))}})
        answer = body['response']
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError('Dolphin devolvió una respuesta vacía')
        return answer.strip()

    def _generate_gemini(self, prompt: str, key: str, kwargs: Dict) -> str:
        model_name = kwargs.get("model") or DEFAULT_GEMINI_MODEL
        generation_config = {"maxOutputTokens": 8192}
        rf = kwargs.get("response_format")
        if isinstance(rf, dict) and rf.get("type") == "json_object":
            generation_config["responseMimeType"] = "application/json"
            
        payload = {"contents": [{"parts": [{"text": prompt}]}]}
        if kwargs.get('system_instruction'):
            system = kwargs['system_instruction']
            if kwargs.get('response_schema'):
                system += '\nEsquema: ' + json.dumps(kwargs['response_schema'], ensure_ascii=False)
            payload['systemInstruction'] = {'parts': [{'text': system}]}
        if 'temperature' in kwargs:
            generation_config['temperature'] = kwargs['temperature']
        if generation_config:
            payload["generationConfig"] = generation_config
            
        if kwargs.get("use_web_search", False):
            payload["tools"] = [{"googleSearch": {}}]
            
        headers = {"Content-Type": "application/json", "x-goog-api-key": key}
        models_to_try = [model_name]
        if model_name != DEFAULT_GEMINI_MODEL:
            models_to_try.append(DEFAULT_GEMINI_MODEL)
        for m_candidate in ('gemini-flash-lite-latest', 'gemini-2.5-flash', 'gemini-3.1-flash-lite'):
            if m_candidate not in models_to_try:
                models_to_try.append(m_candidate)

        response = None
        last_exc = None
        selected_model = model_name
        retryable_statuses = {404, 429, 500, 502, 503, 504}
        from app.voice.models import resolve_model
        for m in models_to_try:
            attempt_payload = dict(payload, generationConfig=dict(payload.get('generationConfig', {})))
            spec = resolve_model(m)
            if spec and spec.get('thinking_config'):
                attempt_payload['generationConfig']['thinkingConfig'] = dict(spec['thinking_config'])
            attempt_timeout = min(kwargs.get('_timeout', 60), 15 if m in {'gemini-3.8-flash', 'gemma-4-31b-it'} else 60)
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
            try:
                response = requests.post(url, json=attempt_payload, headers=headers, timeout=attempt_timeout)
            except requests.Timeout as exc:
                last_exc = exc
                logger.warning('Gemini %s timeout (%.0fs); probando alternativa', m, attempt_timeout)
                continue
            if response.status_code == 400 and 'thinkingConfig' in attempt_payload['generationConfig'] and 'thinking' in response.text.lower():
                attempt_payload['generationConfig'].pop('thinkingConfig', None)
                response = requests.post(url, json=attempt_payload, headers=headers, timeout=attempt_timeout)
            if response.status_code in retryable_statuses:
                logger.warning('Gemini %s respondió HTTP %s; probando alternativa', m, response.status_code)
                continue
            response.raise_for_status()
            selected_model = m
            break
        if response is None or not response.ok:
            if response is not None:
                response.raise_for_status()
            if last_exc is not None:
                raise last_exc
            raise ValueError('Gemini no respondió')
        data = response.json()
        if hasattr(self, '_response_meta'):
            self._response_meta.set({'provider': 'gemini', 'model': data.get('modelVersion', selected_model)})

        candidates = data.get("candidates") or []
        if not candidates:
            reason = (data.get("promptFeedback") or {}).get("blockReason") or "sin_candidatos"
            if reason != 'sin_candidatos':
                raise LLMContentRejected(f"Gemini rechazó la solicitud ({reason})")
            raise ValueError(f"Gemini no devolvió candidatos ({reason})")
        parts = ((candidates[0].get("content") or {}).get("parts")) or []
        if not parts or not isinstance(parts[0].get("text"), str):
            reason = candidates[0].get("finishReason") or "sin_texto"
            if reason in {'SAFETY', 'BLOCKLIST', 'PROHIBITED_CONTENT', 'SPII'}:
                raise LLMContentRejected(f"Gemini rechazó la solicitud ({reason})")
            raise ValueError(f"Gemini devolvió candidato vacío ({reason})")
        return parts[0]["text"].strip()

    def _generate_azure(self, prompt: str, key: str, kwargs: Dict) -> str:
        secrets = getattr(self, 'secrets', None)
        endpoint = (secrets.get("AZURE_OPENAI_ENDPOINT") if secrets else None) or os.getenv("AZURE_OPENAI_ENDPOINT")
        deployment = kwargs.get("model") or self._azure_deployment()
        if not endpoint or not deployment:
            raise ValueError("Falta configurar AZURE_OPENAI_ENDPOINT o AZURE_OPENAI_DEPLOYMENT.")

        rf = kwargs.get("response_format")
        wants_json = isinstance(rf, dict) and rf.get("type") == "json_object"
        user_text = str(prompt)
        if wants_json and 'json' not in user_text.lower():
            user_text = f"Responde únicamente en JSON válido.\n{user_text}"

        messages = []
        if kwargs.get('system_instruction'):
            system = kwargs['system_instruction']
            if kwargs.get('response_schema'):
                system += '\nEsquema JSON: ' + json.dumps(kwargs['response_schema'], ensure_ascii=False)
            messages.append({"role": "developer", "content": system})
        elif kwargs.get('response_schema'):
            messages.append({"role": "developer", "content": 'Esquema JSON: ' + json.dumps(kwargs['response_schema'], ensure_ascii=False)})
        messages.append({"role": "user", "content": user_text})

        url = f"{endpoint.rstrip('/')}/openai/v1/responses"
        payload = {
            "model": deployment,
            "input": messages,
            "max_output_tokens": 16384,
        }
        effort = self._azure_reasoning_effort(deployment, kwargs)
        if effort:
            payload["reasoning"] = {"effort": effort}
        if wants_json:
            payload["text"] = {"format": {"type": "json_object"}}
        timeout = max(5, min(120, float(kwargs.get("_timeout", 60))))
        resp = requests.post(
            url,
            headers={"api-key": key, "Content-Type": "application/json"},
            json=payload,
            timeout=timeout,
        )
        resp.raise_for_status()
        text, _ = self._parse_responses_output(resp.json())
        if hasattr(self, '_response_meta'):
            self._response_meta.set({'provider': 'azure', 'model': deployment, 'reasoning_effort': effort})
        return text

    def _generate_openai(self, prompt: str, key: str, kwargs: Dict) -> str:
        try:
            from openai import OpenAI
            client = OpenAI(api_key=key, timeout=kwargs.get("_timeout", 60), max_retries=0)
            model = kwargs.get("model", "gpt-4o-mini")
            
            call_kwargs = {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": 8192, "temperature": kwargs.get("temperature", 0.7)
            }
            if kwargs.get("response_format"):
                call_kwargs["response_format"] = kwargs["response_format"]
                
            response = client.chat.completions.create(**call_kwargs)
            return response.choices[0].message.content.strip()
        except ImportError:
            raise ValueError("El paquete 'openai' no está instalado.")

    def test_all_connections(self) -> Dict[str, Dict]:
        return {"unified_pool": {"status": "ok", "keys_loaded": len(self.api_keys_pool)}}
