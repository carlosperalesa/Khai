"""Telegram help and buttons whose callbacks carry the complete command."""
import os

_GCP_ENABLED = os.getenv('KHAI_GCP_PROFILES_ENABLED', 'true').strip().lower() not in {'0', 'false', 'no', 'off'}
_MODE_LINES_ENABLED = """/mode low o /m l - Dolphin CPU (e2-standard-8, 8B).
/mode mid o /m m - Dolphin GPU (g2-standard-4, L4 8B).
/mode high o /m h - Qwen 32B GPU (g2-standard-8, L4 32B).
"""

HELP_TEXT = """Comandos disponibles:
/help o /? - muestra esta ayuda.

Modelos:
/models - lista y selecciona modelos por nivel de potencia (1-5).
/models <1-5 o id> - cambia el modelo activo al instante.

Modo:
/mode nano o /m n - Gemini (Cloud API sin VM).
""" + (_MODE_LINES_ENABLED if _GCP_ENABLED else "Perfiles low/mid/high deshabilitados en esta fase.\n") + """/mode ? o /m ? - muestra el modo actual.
/mode cancel - cancela el cambio de modelo pendiente.
Los cambios se preparan en segundo plano y devuelven su ID.

Sistema:
/dream - ejecuta Dreams bajo demanda y prepara lecciones para revisar.
/connect [servicio] - lista o conecta servicios OAuth (Google Calendar, Gmail, Drive, Outlook).
/pixy o /p - habla con Pixy.
/health - muestra el estado del sistema.
/cancel o /stop - detiene los objetivos y el cambio de modelo en curso.
/restart - reinicia Khai.

Conversaciones:
/chats o /c [número] - muestra o activa un chat.
/new [nombre] - crea un chat nuevo.
/rename [número] <nombre> - renombra un chat.
/clear - limpia el chat actual e inicia uno nuevo.
/delete [número] - elimina el chat actual o el indicado."""

HELP_BUTTONS = [
    [
        {'label': 'Mode nano', 'value': '/mode nano'},
        *([
            {'label': 'Mode low', 'value': '/mode low'},
            {'label': 'Mode medium', 'value': '/mode mid'},
            {'label': 'Mode high', 'value': '/mode high'},
        ] if _GCP_ENABLED else []),
    ],
    [{'label': 'Ver modo actual', 'value': '/mode ?'}, {'label': 'Modelos (N1-N5)', 'value': '/models'}],
    [{'label': 'Conexiones (/connect)', 'value': '/connect'}, {'label': 'Mis Chats', 'value': '/c'}],
]

MODE_SELECTION_BUTTONS = [
    [
        {'label': 'Modo High (32B GPU)', 'value': '/mode high'},
        {'label': 'Modo Mid (8B GPU)', 'value': '/mode mid'},
    ],
    [
        {'label': 'Modo Low (CPU)', 'value': '/mode low'},
        {'label': 'Modo Nano (Gemini)', 'value': '/mode nano'},
    ],
] if _GCP_ENABLED else [
    [
        {'label': 'Modo Nano (Gemini)', 'value': '/mode nano'},
        {'label': 'Ver modo actual', 'value': '/mode ?'},
    ],
]
