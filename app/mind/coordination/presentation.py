"""Presentation and manifest normalization helpers for Coordinator."""
import json
import logging
import re
from app.pixy.budget import current_budget

logger = logging.getLogger('app.mind.coordinator')

def _typing_loop(telegram, chat_id, thread_id, stop_event, delay=0.5, interval=4.0):
    if stop_event.wait(delay):
        return
    while not stop_event.is_set():
        try:
            telegram.send_chat_action(
                'typing', chat_id=chat_id, message_thread_id=thread_id)
        except Exception:
            logger.warning('No se pudo actualizar el indicador de escritura')
        if stop_event.wait(interval):
            return


def normalize_manifest(raw, default_purpose):
    """Limpia y valida el manifiesto tolerando markdown, JSON anidado y listas de capacidades en string."""
    data = raw
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("```"):
            lines = [l for l in text.splitlines() if not l.strip().startswith("```")]
            text = "\n".join(lines).strip()
        try:
            data = json.loads(text)
        except Exception:
            start = text.find('{')
            end = text.rfind('}')
            if start != -1 and end != -1 and end > start:
                try:
                    data = json.loads(text[start:end + 1])
                except Exception:
                    data = {}
            else:
                data = {}

    if not isinstance(data, dict):
        data = {}

    for key in ('manifest', 'data', 'result', 'response'):
        if isinstance(data.get(key), dict):
            data = data[key]
            break

    purpose = data.get('purpose')
    if not isinstance(purpose, str) or not purpose.strip():
        purpose = str(default_purpose or 'Objetivo no especificado').strip()

    caps = data.get('capabilities')
    if isinstance(caps, str):
        caps = [c.strip() for c in caps.split(',') if c.strip()]
    elif isinstance(caps, list):
        caps = [str(c).strip() for c in caps if str(c).strip()]
    else:
        caps = []

    allowed = {'Network', 'FileSystem', 'Database'}
    caps = [c for c in caps if c in allowed]

    lower_purpose = purpose.lower()
    if not caps and any(kw in lower_purpose for kw in (
            'clima', 'tiempo', 'api', 'http', 'web', 'descargar', 'buscar', 'url',
            'correo', 'email', 'mail', 'noticia', 'enviar',
            'calendario', 'agenda', 'mcp', 'oauth')):
        caps = ['Network']

    return {'purpose': purpose, 'capabilities': caps}


def _humanize_missing_question(missing, schema=None):
    labels = {
        'city': 'la ciudad',
        'ciudad': 'la ciudad',
        'country': 'el país',
        'pais': 'el país',
        'país': 'el país',
        'date': 'la fecha',
        'fecha': 'la fecha',
        'query': 'el término o tema a consultar',
        'consulta': 'el término o tema a consultar',
        'url': 'el enlace o dirección web',
        'username': 'el nombre de usuario',
        'usuario': 'el nombre de usuario',
    }
    props = (schema or {}).get('properties', {})
    items = []
    for m in missing:
        desc = props.get(m, {}).get('description') or props.get(m, {}).get('title')
        if desc and len(desc) < 30:
            items.append(desc.lower())
        else:
            items.append(labels.get(m.lower(), f"'{m}'"))
    if len(items) == 1:
        return f"¿Podrías indicarme {items[0]} para continuar con la consulta?"
    return f"¿Podrías indicarme los siguientes datos necesarios: {', '.join(items)}?"


def humanize_worker_output(raw_text: str, request: str = None, llm = None) -> str:
    text = str(raw_text or '').strip()
    if not text:
        return ""

    # Principio constitucional de mínimo hardcoding:
    # Si hay un LLM disponible y el usuario hizo una pregunta/objetivo concreto,
    # el LLM sintetiza y formatea la respuesta adaptándose a la naturaleza de la solicitud.
    if llm is not None and request and len(text) > 10:
        token = current_budget.set(None)
        try:
            prompt = (
                f'Eres Khai, el asistente personal del usuario.\n'
                f'El usuario solicitó: "{request}".\n'
                f'El resultado técnico devuelto por la herramienta interna es:\n{text[:4000]}\n\n'
                'Instrucciones:\n'
                '- Formatea y redacta la respuesta en español adaptándote con naturalidad a la pregunta del usuario (por ejemplo, si pidió un resumen, haz un resumen fluido y ordenado; si pidió un dato, entrégalo con claridad).\n'
                '- No reproduzcas sintaxis JSON, llaves {{}}, etiquetas HTML ni estructuras de diccionarios; extrae la información sustantiva y útil.\n'
                '- Traduce al español lo que esté en inglés u otro idioma.\n'
                '- Mantén un tono cercano, profesional y humano, sin inventar datos que no estén en la salida técnica.'
            )
            llm_result = llm.generate_content(prompt)
            if isinstance(llm_result, str) and llm_result.strip():
                return llm_result.strip()
        except Exception as exc:
            logger.warning('Fallo en síntesis con LLM en humanize_worker_output: %s', exc)
        finally:
            current_budget.reset(token)

    # Fallback determinista limpio
    if text.startswith('```'):
        lines = text.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == '```':
            inner = '\n'.join(lines[1:-1]).strip()
            if inner.startswith('json\n') or inner.startswith('json '):
                inner = inner[4:].strip()
            text = inner
    parsed = None
    if (text.startswith('{') and text.endswith('}')) or (text.startswith('[') and text.endswith(']')):
        try:
            import json
            parsed = json.loads(text)
        except Exception:
            pass
    if isinstance(parsed, dict):
        for key in ('weather_info', 'result', 'message', 'summary', 'text', 'output', 'content', 'description'):
            if key in parsed and isinstance(parsed[key], str) and parsed[key].strip():
                text = parsed[key].strip()
                break
        else:
            items = []
            for k, v in parsed.items():
                k_clean = k.replace('_', ' ').capitalize()
                items.append(f"• {k_clean}: {v}")
            if items:
                text = '\n'.join(items)
    text = re.sub(r'^(?:Paso\s+\d+:\s*)+', '', text, flags=re.IGNORECASE)
    text = re.sub(r'^(?:[a-zA-Z0-9_-]+\s+info:\s*)+', '', text, flags=re.IGNORECASE)
    text = re.sub(r'^(?:Resultado:\s*)+', '', text, flags=re.IGNORECASE).strip()
    weather_translations = {
        r'\bbroken clouds\b': 'cielo nuboso',
        r'\bscattered clouds\b': 'nubes dispersas',
        r'\bfew clouds\b': 'parcialmente nublado',
        r'\bclear sky\b': 'cielo despejado',
        r'\bovercast clouds\b': 'completamente nublado',
        r'\blight rain\b': 'lluvia ligera',
        r'\bmoderate rain\b': 'lluvia moderada',
        r'\bheavy rain\b': 'lluvia intensa',
        r'\bthunderstorm\b': 'tormenta eléctrica',
        r'\bsnow\b': 'nieve',
        r'\bmist\b': 'neblina',
    }
    for pat, repl in weather_translations.items():
        text = re.sub(pat, repl, text, flags=re.IGNORECASE)
    return text.strip()

