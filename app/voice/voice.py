"""Authenticated Telegram ingress. Persist before acknowledging; no model calls here."""
import asyncio
import hmac
import logging
import os
import re
import threading
import uuid
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.bootstrap import ModuleManager
from app.mind.coordinator import Coordinator, _typing_loop
from app.pixy.control import InstanceLock, TERMINAL
from app.kernel.tracing import TracingFilter, trace_scope, new_trace_id
from app.voice.help import HELP_TEXT, HELP_BUTTONS
from app.voice.models import format_models_menu, resolve_model
from app.mind.conversation import current_turn

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app):
    if hasattr(app.state, 'manager') and app.state.manager is not None:
        yield
        return
    if len(os.getenv('TELEGRAM_WEBHOOK_SECRET', '')) < 32:
        raise RuntimeError('Configura TELEGRAM_WEBHOOK_SECRET (mínimo 32 caracteres)')
    if os.getenv('KHAI_RUNTIME', 'docker') == 'docker' and len(os.getenv('PROXY_TOKEN', '')) < 32:
        raise RuntimeError('Configura PROXY_TOKEN (mínimo 32 caracteres)')
    log_path = Path(os.getenv('DATA_DIR', 'data')) / 'logs' / 'openclaw.log'
    log_path.parent.mkdir(parents=True, exist_ok=True)
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    if not any(isinstance(h, logging.FileHandler) and h.baseFilename == str(log_path.resolve()) for h in root_logger.handlers):
        handler = logging.FileHandler(log_path, encoding='utf-8')
        handler.addFilter(TracingFilter())
        handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(trace_id)s %(name)s %(message)s'))
        root_logger.addHandler(handler)
    owner_lock = InstanceLock(Path(os.getenv('DATA_DIR','data'))/'coordinator.lock')
    owner_lock.acquire()
    try:
        manager = ModuleManager(config_dir='config', data_dir=os.getenv('DATA_DIR', 'data'))
        manager.journal.interrupt_open()
        manager.heart.recovery.reconcile_interrupted()
        manager.coordinator = Coordinator(manager)
        manager.coordinator.reconcile_interrupted()
        manager.coordinator.lock = owner_lock
        if hasattr(manager, 'heart') and hasattr(manager.heart, 'recovery') and manager.heart.recovery:
            manager.heart.recovery.coordinator = manager.coordinator
    except Exception:
        owner_lock.release()
        raise
    # Preserve legacy state, but never blindly replay a historical side effect.
    for tid, old in manager.state.get_pending_tasks().items():
        manager.coordinator.store.create('legacy:' + tid, old.get('request', ''),
            state='UNKNOWN', legacy_task_id=tid, error='Tarea anterior a la migración; requiere inspección manual')
    app.state.manager = manager
    worker = asyncio.create_task(manager.coordinator.run())
    inbox_workers = [asyncio.create_task(run_inbox(manager, urgent=urgent))
                     for urgent in (False, True)]
    try:
        yield
    finally:
        for inbox_worker in inbox_workers:
            inbox_worker.cancel()
        await asyncio.gather(*inbox_workers, return_exceptions=True)
        manager.coordinator.stopping = True
        if getattr(manager, 'model_transitions', None) is not None:
            manager.model_transitions.shutdown(wait=False)
        await worker


app = FastAPI(title='Khai', lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def actionable_update(data):
    """Return whether an authenticated Telegram update contains user input."""
    if not isinstance(data, dict):
        raise ValueError("Se requiere un objeto JSON")
    if type(data.get('update_id')) is not int:
        raise ValueError('update_id requerido')
    if isinstance(data.get('callback_query'), dict):
        return True
    message = data.get('message')
    return (isinstance(message, dict)
            and isinstance(message.get('text'), str)
            and bool(message['text'].strip()))


def authenticated_message(data, user_id):
    if not isinstance(data, dict):
        raise ValueError("Se requiere un objeto JSON")
    update_id = data.get('update_id')
    if type(update_id) is not int:
        raise ValueError('update_id requerido')
    msg = data.get('callback_query') or data.get('message') or {}
    if not isinstance(msg, dict) or not isinstance(msg.get('from'), dict):
        raise ValueError('Identidad del mensaje ausente')
    if str(msg.get('from', {}).get('id')) != str(user_id):
        raise PermissionError('Usuario no autorizado')
    text = msg.get('data') if 'callback_query' in data else msg.get('text')
    if not isinstance(text, str) or not text.strip() or len(text) > 32000:
        raise ValueError('Mensaje de texto inválido')
    return 'telegram:' + str(update_id), text.strip()


def authenticated_private_context(data, user_id):
    source, text = authenticated_message(data, user_id)
    message = data.get('message') or {}
    chat = message.get('chat') or {}
    if chat.get('type') != 'private' or chat.get('id') is None:
        return source, text, str(user_id), None
    return source, text, str(user_id), str(chat['id'])


_SECRET_CMD_RE = re.compile(r'(?:^|\s+)(/us|/pas|/api)(?:@[a-zA-Z0-9_]+)?(?=\s|$)', flags=re.IGNORECASE)


def _contains_secret_command(text):
    return bool(text and _SECRET_CMD_RE.search(text))


def secret_command(manager, text, user_id, chat_id):
    if not _contains_secret_command(text):
        return None
    if chat_id is None:
        raise PermissionError('La captura de credenciales requiere un chat privado')
    matches = list(_SECRET_CMD_RE.finditer(text))
    if not matches:
        raise ValueError('Captura de credencial inválida')
    pairs = []
    for idx, match in enumerate(matches):
        cmd = match.group(1).lower()
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        value = text[start:end].strip()
        if not value:
            raise ValueError('Captura de credencial inválida')
        pairs.append((cmd, value))
    receipts = [manager.secret_capture.capture(cmd, val, user_id, chat_id) for cmd, val in pairs]
    if len(receipts) == 1:
        return 'Credencial guardada. Recibo: ' + receipts[0]
    return 'Credenciales guardadas. Recibos: ' + ', '.join(receipts)


def _command_name(text):
    """Return Telegram's command without its optional ``@botname`` suffix."""
    parts = str(text or '').split(maxsplit=1)
    if not parts:
        return ''
    name = parts[0].casefold()
    if name.startswith('/'):
        name = name.split('@', 1)[0]
    return name


def urgent_command(text):
    name = _command_name(text)
    return name in {'/cancel', '/stop', '/health', '/restart', '/dream', '/mode', '/m', '/mode?', '/m?',
                    '/models', '/models?', '/model', '/model?',
                    '/connect', '/connect?',
                    '/chats', '/c', '/new', '/clear', '/delete', '/rename', '/r',
                    'y', 'yes', 'sí', 'si', 'n', 'no'}


def process_ordinary(manager, source, trace_id, text):
    journal = getattr(manager.coordinator.store, 'journal', None)
    if journal is None:
        return _process_ordinary(manager, source, trace_id, text)
    with journal.scope('interaction', source, trace_id=trace_id, source=source):
        return _process_ordinary(manager, source, trace_id, text)


def _process_ordinary(manager, source, trace_id, text):
    from app.mind.conversation import current_turn
    c = manager.coordinator
    turn = c.conversations.turn(source)
    if turn is None:
        owner = str(manager.telegram.user_id)
        turn = c.conversations.begin(source, trace_id, text, owner, owner)
    if turn['status'] in {'completed', 'routed', 'calling'}:
        return
    typing_stop = threading.Event()
    typing_thread = None
    if callable(getattr(manager.telegram, 'send_chat_action', None)):
        typing_thread = threading.Thread(
            target=_typing_loop,
            args=(manager.telegram, turn.get('chat_id'), turn.get('thread_id'), typing_stop),
            daemon=True,
            name='khai-telegram-command-typing',
        )
        typing_thread.start()
    token = current_turn.set(turn)
    try:
        with trace_scope(trace_id):
            cmd_name = _command_name(text)
            if cmd_name in {'/p', '/pixy'}:
                result = None
            else:
                result = (c.handle_reply(source, text, turn['conversation_id'], turn['reply_to'])
                          if text and not text.startswith('/') else None)
            if result is not None and result.handled:
                c.conversations.complete(source, {'task_id': result.task_id, 'result': result.text})
                if result.text:
                    c.notify(result.text)
                return
            try:
                reply = command(manager, source, text)
            except ValueError as exc:
                reply = str(exc)
            if reply is not None:
                buttons = None
                reply_turn = None
                if isinstance(reply, dict):
                    buttons = reply.get('buttons')
                    reply_text = reply.get('text', '')
                    reply_turn = reply.get('_turn')
                else:
                    reply_text = str(reply)
                c.conversations.complete(source, {'result': reply_text})
                reply_token = current_turn.set(reply_turn) if reply_turn else None
                try:
                    if buttons:
                        c.notify(reply_text, buttons=buttons)
                    else:
                        c.notify(reply_text)
                finally:
                    if reply_token is not None:
                        current_turn.reset(reply_token)
                return
            c.intake(source, text, trace_id=trace_id)
    finally:
        typing_stop.set()
        if typing_thread is not None:
            typing_thread.join(timeout=0.2)
        current_turn.reset(token)


async def run_inbox(manager, *, urgent):
    while True:
        try:
            handled = await asyncio.to_thread(
                manager.voice_mailbox.process_one,
                lambda source, trace_id, text: process_ordinary(manager, source, trace_id, text),
                urgent=urgent)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning('Mensaje ordinario requiere reconciliación: %s', type(exc).__name__)
            handled = False
        if not handled:
            await asyncio.sleep(0.5)


def command(manager, source, text):
    return _command(manager, source, text)


def _format_health(manager):
    if not hasattr(manager, 'heart') or manager.heart is None:
        return 'Mi diagnóstico interno no está disponible en este momento.'
    if hasattr(manager.heart, 'run_diagnostic_fast'):
        report = manager.heart.run_diagnostic_fast()
        vitals = report.get('vitals') or {}
        integrity = report.get('integrity') or {}
        dbs = integrity.get('databases') or {}
        db_summary = ', '.join(f'{k}={v}' for k, v in sorted(dbs.items())) or 'sin bases'
        free_gb = round((vitals.get('disk_free') or 0) / (1024 ** 3), 2)
        overall = 'ok' if vitals.get('status') == 'ok' and integrity.get('status') == 'ok' else 'alerta'
        return (f"Estado del sistema: {overall} | RAM: {vitals.get('ram_percent', '?')}% | "
                f"Disco: {vitals.get('disk_percent', '?')}% ({free_gb} GB libres) | "
                f"SQLite ({integrity.get('status', '?')}): {db_summary}")
    return str(manager.heart.check_integrity())


def _command(manager, source, text):
    c = manager.coordinator
    parts = text.split()
    if not parts:
        return None
    name = _command_name(text)
    if name in {'/help', '/?'}:
        return {'text': HELP_TEXT, 'buttons': HELP_BUTTONS}
    if name == '/dream':
        dreams = getattr(manager, 'dreams', None)
        if dreams is None or not hasattr(dreams, 'consolidate_sleep'):
            return 'Dreams no está disponible en este momento.'
        cycle = dreams.consolidate_sleep(max_episodes=20, limit_proposals=5)
        proposals = cycle.get('proposals') or []
        if not proposals:
            return cycle['summary'] + '\nNo hay lecciones pendientes nuevas para revisar.'
        lines = [cycle['summary'], '', 'Lecciones preparadas para revisión:']
        for item in proposals:
            lines.append(f"- {item['lesson_id']} [{item['scope']}]: {item['lesson']}")
        lines.append('Puedes revisar o aprobar las lecciones con /p.')
        return '\n'.join(lines)
    if name in {'/models', '/models?', '/model', '/model?'}:
        llm = getattr(manager, 'llm', None)
        gateway = getattr(llm, '_gateway', None) or getattr(llm, 'gateway', None) or llm
        active = gateway.get_active_api_model() if hasattr(gateway, 'get_active_api_model') else 'gemini-2.5-flash'
        arg = '?' if name.endswith('?') else (parts[1].strip() if len(parts) >= 2 else '?')
        if arg in {'?', 'list', 'listar', ''}:
            return format_models_menu(active)
        spec = resolve_model(arg)
        if spec is None:
            menu = format_models_menu(active)
            return {'text': f"Modelo inválido: '{arg}'.\n\n{menu['text']}", 'buttons': menu['buttons']}
        if hasattr(gateway, 'set_active_api_model'):
            gateway.set_active_api_model(spec['id'])
        return (f"Modelo activo: Nivel {spec['level']} ({spec['tier']}) — {spec['id']}\n"
                f"{spec['cost']} | {spec['summary']}")
    if name in {'/connect', '/connect?'}:
        oauth = getattr(manager, 'oauth', None)
        if oauth is None:
            return 'El portal OAuth no está habilitado en este entorno.'
        arg = '?' if name.endswith('?') else (parts[1].strip().lower() if len(parts) >= 2 else '?')
        if arg in {'?', 'list', 'listar', ''}:
            return oauth.format_connect_menu()
        owner_id = str(getattr(getattr(manager, 'telegram', None), 'user_id', 'owner'))
        turn = current_turn.get() or (c.conversations.turn(source) if hasattr(c, 'conversations') else None) or {}
        chat_id = str(turn.get('chat_id') or owner_id)
        try:
            session = oauth.start_session(arg, owner_id, chat_id)
        except ValueError as exc:
            menu = oauth.format_connect_menu()
            return {'text': f"{exc}\n\n{menu['text']}", 'buttons': menu['buttons']}
        if not session['ready']:
            return session['instructions']
        return (
            f"Abre este enlace de un solo uso (válido por 10 min) para conectar {session['label']}:\n"
            f"{session['url']}\n\n"
            "Inicia sesión en la pantalla oficial del proveedor; guardaré los tokens de forma privada."
        )
    if name in {'/mode', '/m', '/mode?', '/m?'}:
        arg = '?' if name.endswith('?') else (parts[1].strip() if len(parts) >= 2 else '?')
        spec = resolve_model(arg) if arg not in {'?', 'nano', 'low', 'mid', 'high', 'h', 'm', 'l', 'medium'} else None
        if spec is not None:
            llm = getattr(manager, 'llm', None)
            gateway = getattr(llm, '_gateway', None) or getattr(llm, 'gateway', None) or llm
            if hasattr(gateway, 'set_active_api_model'):
                gateway.set_active_api_model(spec['id'])
            return (f"Modelo activo: Nivel {spec['level']} ({spec['tier']}) — {spec['id']}\n"
                    f"{spec['cost']} | {spec['summary']}")
        ctrl = getattr(manager, 'brain', None) or getattr(manager, 'dolphin', None) or getattr(manager, 'llm', None)
        if ctrl is None or not hasattr(ctrl, 'set_mode'):
            raise ValueError('Controlador de inferencia no configurado')
        arg_low = arg.lower()
        aliases = {'h': 'high', 'm': 'mid', 'l': 'low', 'medium': 'mid'}
        target_mode = aliases.get(arg_low, arg_low)
        if not getattr(manager, 'model_transitions', None) and target_mode in {'low', 'mid', 'high'} and hasattr(c, 'notify') and c.notify:
            c.notify(f"[Conectando con Modo {target_mode}]")
        raw_res = ctrl.set_mode(arg_low, notifier=getattr(c, 'notify', None))
        if isinstance(raw_res, str):
            raw_res = re.sub(r'\s*ID:\s*transition_[a-f0-9]{32}\.?', '', raw_res)
            raw_res = re.sub(r':\s*transition_[a-f0-9]{32}\.', '.', raw_res)
        return raw_res
    if name in {'/pixy', '/p', '/pixy?', '/p?'}:
        payload = '?' if name.endswith('?') and len(parts) == 1 else text.partition(' ')[2]
        return manager.pixy.direct_response(payload, source=source)
    if name in {'y', 'yes', 'sí', 'si', 'n', 'no'} and len(parts) <= 2:
        return manager.pixy.direct_response(text, source=source)
    if name in {'/chats', '/c'}:
        turn = current_turn.get() or (c.conversations.turn(source) if hasattr(c, 'conversations') else None) or {}
        owner_id = str(getattr(getattr(manager, 'telegram', None), 'user_id', 'owner'))
        chat_id = turn.get('chat_id') or owner_id
        thread_id = turn.get('thread_id')
        if len(parts) > 1:
            target = text.partition(' ')[2].strip()
            switched = c.conversations.switch_conversation(owner_id, chat_id, target, thread_id=thread_id)
            if not switched:
                return f"No se encontró la conversación '{target}'."
            return f"Chat activo: {switched['title']}"
        active = c.conversations.list_conversations(owner_id, chat_id, thread_id=thread_id)
        if not active:
            return "No hay conversaciones activas."
        lines = ["Conversaciones activas:"]
        buttons = []
        for idx, conv in enumerate(active, 1):
            marker = "[Actual] " if conv.get('is_current') else ""
            lines.append(f"{idx}. {marker}{conv['title']}")
            btn_label = f"{idx}. {marker}{conv['title']}"[:30]
            buttons.append([{"label": btn_label, "value": f"/c {idx}"}])
        buttons.append([
            {"label": "Nuevo chat", "value": "/new"},
            {"label": "Limpiar actual", "value": "/clear"},
            {"label": "Eliminar", "value": "/delete"},
        ])
        return {"text": "\n".join(lines), "buttons": buttons}
    if name in {'/rename', '/r'}:
        turn = current_turn.get() or (c.conversations.turn(source) if hasattr(c, 'conversations') else None) or {}
        owner_id = str(getattr(getattr(manager, 'telegram', None), 'user_id', 'owner'))
        chat_id = turn.get('chat_id') or owner_id
        thread_id = turn.get('thread_id')
        if len(parts) < 2:
            return "Uso: /rename [número] <nuevo nombre>"
        if parts[1].isdigit() and len(parts) >= 3:
            target = parts[1]
            new_title = text.split(maxsplit=2)[2].strip()
        else:
            target = None
            new_title = text.partition(' ')[2].strip()
        renamed = c.conversations.rename_conversation(owner_id, chat_id, new_title, target=target, thread_id=thread_id)
        if not renamed:
            return "No se encontró la conversación para renombrar."
        return f"Conversación renombrada a: {renamed['title']}"
    if name == '/new':
        turn = current_turn.get() or (c.conversations.turn(source) if hasattr(c, 'conversations') else None) or {}
        owner_id = str(getattr(getattr(manager, 'telegram', None), 'user_id', 'owner'))
        chat_id = turn.get('chat_id') or owner_id
        thread_id = turn.get('thread_id')
        title = text.partition(' ')[2].strip() or None
        conv = c.conversations.new_conversation(owner_id, chat_id, title=title, thread_id=thread_id)
        return f"Nueva conversación iniciada: {conv['title']}"
    if name == '/clear':
        turn = current_turn.get() or (c.conversations.turn(source) if hasattr(c, 'conversations') else None) or {}
        owner_id = str(getattr(getattr(manager, 'telegram', None), 'user_id', 'owner'))
        chat_id = turn.get('chat_id') or owner_id
        thread_id = turn.get('thread_id')
        conv = c.conversations.clear_conversation(owner_id, chat_id, thread_id=thread_id)
        return "Conversación reiniciada."
    if name == '/delete':
        turn = current_turn.get() or (c.conversations.turn(source) if hasattr(c, 'conversations') else None) or {}
        owner_id = str(getattr(getattr(manager, 'telegram', None), 'user_id', 'owner'))
        chat_id = turn.get('chat_id') or owner_id
        thread_id = turn.get('thread_id')
        if len(parts) > 2 or (len(parts) == 2 and not parts[1].isdigit()):
            return "Uso: /delete [número]"
        target = parts[1] if len(parts) == 2 else None
        candidate = c.conversations.conversation_for_delete(
            owner_id, chat_id, target=target, thread_id=thread_id)
        if not candidate:
            return "No se encontró el chat indicado."
        for task in c.store.all():
            if (task.get('conversation_id') == candidate['id'] and
                    (task.get('state') not in {'COMPLETED', 'FAILED', 'CANCELLED', 'EXHAUSTED', 'UNFULFILLABLE'} or c._agent_active(task))):
                c.cancel(task['id'], source + ':delete:' + task['id'])
        transitions = getattr(manager, 'model_transitions', None)
        if transitions is not None:
            transitions.cancel_conversation(candidate['id'])
        deleted = c.conversations.delete_conversation(
            owner_id, chat_id, target=target, thread_id=thread_id)
        active = deleted['active']
        next_turn = dict(turn)
        next_turn.update({'conversation_id': active['id'], 'chat_id': active['chat_id'],
                          'thread_id': active.get('thread_id'), 'title': active['title'],
                          'source': None, 'task_id': None})
        return {'text': f"Chat eliminado: {deleted['deleted']['title']}. Cancelación solicitada para sus trabajos pendientes; los efectos ya realizados conservan sus recibos.", '_turn': next_turn}
    if name == '/health':
        return _format_health(manager)
    if name in {'/cancel', '/stop'}:
        if len(parts) == 2:
            c.cancel(parts[1], source)
            return f'Cancelación solicitada para {parts[1]}.'
        transition = (manager.brain.cancel_transition() if getattr(manager, 'model_transitions', None)
                      else {'ids': []})
        active = [t for t in c.store.all()
                  if t.get('state') not in {'COMPLETED', 'FAILED', 'CANCELLED', 'EXHAUSTED', 'UNFULFILLABLE'}
                  or c._agent_active(t)]
        if not active:
            if transition['ids']:
                return 'Cambio de modelo cancelado: ' + ', '.join(transition['ids'])
            return 'No hay objetivos en curso para detener.'
        for idx, t in enumerate(active):
            c.cancel(t['id'], f'{source}:stop:{idx}')
        return 'Cancelación solicitada: ' + ', '.join([t['id'] for t in active] + transition['ids'])
    if name == '/restart':
        targets = ([parts[1].lower()]
                   if len(parts) >= 2 and parts[1].lower() in {'core', 'proxy'}
                   else ['core', 'proxy'])
        if hasattr(manager, 'recovery_executor') and manager.recovery_executor is not None:
            try:
                ids = []
                for t in targets:
                    aid = 'rec_' + uuid.uuid4().hex
                    manager.recovery_executor.submit(aid, 'restart_container', t)
                    ids.append(f'{t}:{aid}')
                return f"Reinicio de contenedores Docker ({', '.join(targets)}) programado ({', '.join(ids)})."
            except Exception as exc:
                logger.warning('Proxy de recuperación no disponible para /restart (%s); forzando salida local', type(exc).__name__)
        threading.Timer(1.0, lambda: os._exit(75)).start()
        return 'Reiniciando proceso principal de Khai...'
    if name.startswith('/'):
        return 'Comando no disponible. Consulta /help.'
    return None


@app.get('/health')
async def health():
    return {'status': 'ok'}


def _oauth_html(title: str, body: str, status_code: int = 200) -> HTMLResponse:
    import html as _html
    safe_title = _html.escape(title)
    safe_body = _html.escape(body)
    page = (
        "<!doctype html><html lang='es'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{safe_title}</title>"
        "<style>body{font-family:system-ui,-apple-system,sans-serif;background:#0f172a;color:#e2e8f0;"
        "display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:1rem;}"
        ".card{max-width:480px;background:#1e293b;border:1px solid #334155;border-radius:14px;padding:1.5rem 1.75rem;}"
        "h1{margin:0 0 .75rem;font-size:1.25rem;}p{margin:0;line-height:1.5;color:#cbd5e1;}</style>"
        f"</head><body><div class='card'><h1>{safe_title}</h1><p>{safe_body}</p></div></body></html>"
    )
    return HTMLResponse(content=page, status_code=status_code)


@app.get('/oauth/start/{state}')
async def oauth_start(state: str, request: Request):
    manager = getattr(request.app.state, 'manager', None)
    oauth = getattr(manager, 'oauth', None)
    if oauth is None:
        return _oauth_html('OAuth no disponible', 'El portal OAuth de Voice no está activo.', 503)
    try:
        target = await asyncio.to_thread(oauth.build_authorize_redirect, state)
        return RedirectResponse(url=target, status_code=302)
    except (PermissionError, ValueError) as exc:
        return _oauth_html('Enlace no válido', str(exc), 400)


@app.get('/oauth/callback/{provider_group}')
async def oauth_callback(provider_group: str, request: Request, code: str = None, state: str = None, error: str = None):
    manager = getattr(request.app.state, 'manager', None)
    oauth = getattr(manager, 'oauth', None)
    if oauth is None:
        return _oauth_html('OAuth no disponible', 'El portal OAuth de Voice no está activo.', 503)
    try:
        result = await asyncio.to_thread(oauth.handle_callback, provider_group, code, state, error)
    except (PermissionError, ValueError) as exc:
        return _oauth_html('Autorización no completada', str(exc), 400)
    except Exception as exc:
        logger.warning('Error en callback OAuth (%s): %s', provider_group, type(exc).__name__)
        return _oauth_html('Error al conectar', 'No se pudo completar el intercambio OAuth con el proveedor. Intenta generar un nuevo enlace con /connect.', 502)

    req_id = result.get('secret_request_id')
    if req_id and getattr(manager, 'secret_port', None) is not None:
        try:
            await asyncio.to_thread(manager.secret_port.complete, req_id, 'oauth_' + uuid.uuid4().hex)
        except Exception as exc:
            logger.warning('No se pudo cerrar secret_request %s tras OAuth: %s', req_id, type(exc).__name__)

    if getattr(manager, 'coordinator', None) is not None:
        msg = (
            f"Conexión OAuth completada para {result['label']}. "
            + ("Renovación automática activa (token de renovación guardado de forma privada)."
               if result.get('has_refresh_token')
               else "Token guardado de forma privada.")
        )
        try:
            await asyncio.to_thread(manager.coordinator.notify, msg)
        except Exception:
            pass
    return _oauth_html('Conexión completada', f"{result['label']} quedó conectado en Khai. Ya puedes cerrar esta ventana y volver a Telegram.", 200)


@app.post('/webhook')
async def webhook(request: Request):
    configured = os.getenv('TELEGRAM_WEBHOOK_SECRET', '')
    provided = request.headers.get('X-Telegram-Bot-Api-Secret-Token', '')
    if len(configured) < 32 or not hmac.compare_digest(configured, provided):
        raise HTTPException(401, 'Unauthorized')
    body = await request.body()
    if len(body) > 65536:
        raise HTTPException(413, 'Mensaje demasiado grande')
    try:
        import json
        data = json.loads(body)
        if not actionable_update(data):
            return {'ok': True}
        manager = request.app.state.manager
        memory = getattr(manager, 'memory', None)
        cutoff = memory.get_preference('history_reset_cutoff') if memory else None
        if isinstance(cutoff, (float, int)):
            origin_message = data.get('message') or (data.get('callback_query') or {}).get('message') or {}
            timestamp = origin_message.get('date')
            if not isinstance(timestamp, int) or timestamp < cutoff:
                return {'ok': True}  # A reset never replays updates or buttons from the old history.
        update_id = data.get('update_id', 'msg')
        trace_id = new_trace_id(prefix=f"req_{update_id}")
        with trace_scope(trace_id):
            source, text, user_id, chat_id = authenticated_private_context(
                data, manager.telegram.user_id)
            if _contains_secret_command(text):
                journal = getattr(manager.coordinator, 'journal', None)
                scope = (journal.scope('interaction', source, trace_id=trace_id, source=source)
                         if journal is not None else nullcontext())
                with scope:
                    reply = await asyncio.to_thread(secret_command, manager, text, user_id, chat_id)
                    await asyncio.to_thread(manager.coordinator.notify, reply)
            elif hasattr(manager, 'voice_mailbox') and manager.voice_mailbox:
                msg = data.get('message') or (data.get('callback_query') or {}).get('message') or {}
                conversation_chat = str((msg.get('chat') or {}).get('id', user_id))
                thread_id = msg.get('message_thread_id')
                manager.coordinator.conversations.begin(
                    source, trace_id, text, user_id, conversation_chat,
                    msg.get('message_id') if 'message' in data else None,
                    (msg.get('reply_to_message') or {}).get('message_id'),
                    thread_id=thread_id)
                manager.voice_mailbox.accept(source, trace_id, text, urgent=urgent_command(text))
            elif hasattr(manager, 'coordinator') and manager.coordinator:
                await asyncio.to_thread(process_ordinary, manager, source, trace_id, text)
            callback_id = (data.get('callback_query') or {}).get('id')
            if callback_id:
                try:
                    await asyncio.to_thread(manager.telegram.answer_callback_query, callback_id)
                except Exception:
                    logger.warning('No se pudo confirmar el botón; la entrada permanece registrada')
        return {'ok': True}
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        logger.exception("Error procesando webhook de Telegram: %s", exc)
        return {'ok': True}


if __name__ == '__main__':
    import uvicorn
    from dotenv import load_dotenv
    load_dotenv()
    kwargs = {}
    if os.path.isfile('data/certs/cert.pem') and os.path.isfile('data/certs/key.pem'):
        kwargs = {'ssl_certfile': 'data/certs/cert.pem', 'ssl_keyfile': 'data/certs/key.pem'}
    uvicorn.run(app, host='0.0.0.0', port=8443 if kwargs else 8000, **kwargs)
