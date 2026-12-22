"""Catálogo unificado de modelos API para Khai (ordenado por nivel de potencia)."""

DEFAULT_MODEL_ID = 'gemini-2.5-flash'

MODEL_CATALOG = [
    {
        'level': 1,
        'id': 'gemini-2.5-flash',
        'provider': 'gemini',
        'tier': 'Base',
        'cost': '$0 (AI Studio Free Tier)',
        'summary': 'Chat diario (<1s), búsquedas y tareas simples.',
    },
    {
        'level': 2,
        'id': 'gpt-6-luna',
        'provider': 'azure',
        'tier': 'Ligero+',
        'cost': 'Crédito Azure ($0.10/$0.50 por 1M)',
        'summary': 'Rápido y económico; respaldo si Gemini satura o rechaza.',
    },
    {
        'level': 3,
        'id': 'gemma-4-31b-it',
        'provider': 'gemini',
        'tier': 'Intermedio',
        'cost': '$0 (AI Studio Free Tier)',
        'summary': 'Open-weights 256K ctx; razonamiento sin gastar crédito Azure.',
    },
    {
        'level': 4,
        'id': 'gpt-6.1-terra',
        'provider': 'azure',
        'tier': 'Potente',
        'cost': 'Crédito Azure ($1.00/$5.00 por 1M)',
        'summary': 'Creación y evolución de skills (Hand) y recetas multi-paso.',
    },
    {
        'level': 5,
        'id': 'gpt-6-sol',
        'provider': 'azure',
        'tier': 'Máximo',
        'cost': 'Crédito Azure ($2.00/$10.00 por 1M)',
        'summary': 'Razonamiento profundo, arquitectura y autopsias complejas (Heart).',
    },
]

_BY_ID = {m['id'].casefold(): m for m in MODEL_CATALOG}
_BY_LEVEL = {str(m['level']): m for m in MODEL_CATALOG}


def resolve_model(selector: str):
    """Resolve a model by numeric level ('1'..'5') or exact model ID."""
    key = str(selector or '').strip().casefold()
    if key in _BY_LEVEL:
        return _BY_LEVEL[key]
    if key in _BY_ID:
        return _BY_ID[key]
    return None


def format_models_menu(active_id: str = DEFAULT_MODEL_ID):
    """Return text and inline keyboard buttons ordered from lightest to strongest."""
    active_key = str(active_id or DEFAULT_MODEL_ID).casefold()
    lines = ['Modelos disponibles (ordenados por potencia):']
    buttons = []
    for m in MODEL_CATALOG:
        marker = ' [ACTIVO]' if m['id'].casefold() == active_key else ''
        lines.append(
            f"{m['level']}. Nivel {m['level']} ({m['tier']}) — {m['id']}{marker}\n"
            f"   {m['cost']} | {m['summary']}"
        )
        btn_label = f"{'✓ ' if marker else ''}N{m['level']} · {m['id']}"[:32]
        buttons.append([{'label': btn_label, 'value': f"/models {m['level']}"}])
    lines.append('\nUsa /models <1-5 o id> para cambiar al instante.')
    return {'text': '\n'.join(lines), 'buttons': buttons}
