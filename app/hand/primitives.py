"""Offline construction aids. Outputs are proposals, never approvals."""
import ast
from pathlib import Path
import sys
import yaml


def _pixy_rules():
    path = Path(__file__).resolve().parents[1] / 'pixy' / 'default_rules.yaml'
    try:
        data = yaml.safe_load(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def check_python(code):
    if not isinstance(code, str) or len(code) > 200000:
        raise ValueError('Invalid source')
    try:
        tree = ast.parse(code)
        compile(tree, '<candidate>', 'exec')
    except (SyntaxError, ValueError) as exc:
        return {'valid': False, 'error': str(exc), 'imports': []}
    aliases, imports = {}, set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                aliases[alias.asname or alias.name] = alias.name
                imports.add(alias.name.split('.')[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module.split('.')[0])
            for alias in node.names:
                aliases[alias.asname or alias.name] = node.module + '.' + alias.name

    def qualified(node):
        if isinstance(node, ast.Name):
            return aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return qualified(node.value) + '.' + node.attr
        return ''

    known = set(getattr(sys, 'stdlib_module_names', ())) | {'khai_gateway', 'khai_input', 'khai_documents', 'app'}
    rules = _pixy_rules()
    rules_banned_calls = set(rules.get('banned_calls', []))
    banned_qualified = {r['module'] + '.' + r['call'] for r in rules.get('banned_qualified_calls', [])}
    banned_all = rules_banned_calls | {'__import__', 'getattr', 'setattr', 'compile', 'eval', 'exec'} | banned_qualified
    found_banned = sorted({
        name for node in ast.walk(tree)
        if isinstance(node, (ast.Name, ast.Attribute))
        and (name := qualified(node))
        and (name in banned_all or name.rsplit('.', 1)[-1] in rules_banned_calls)
    })
    if found_banned:
        return {'valid': False, 'imports': sorted(imports),
                'external_imports': sorted(imports - known),
                'banned_references': found_banned,
                'error': 'Referencias prohibidas por Pixy: ' + ', '.join(found_banned)}
    process_escapes = {'subprocess', 'ctypes', 'multiprocessing', 'importlib', 'builtins', 'pty', 'shlex'}
    banned_imports = set(rules.get('banned_imports', [])) | process_escapes
    found_imports = sorted(imports & banned_imports)
    if found_imports:
        return {'valid': False, 'imports': sorted(imports),
                'external_imports': sorted(imports - known),
                'banned_imports': found_imports,
                'error': 'Imports prohibidos por Pixy: ' + ', '.join(found_imports)}
    return {'valid': True, 'imports': sorted(imports),
            'external_imports': sorted(imports - known),
            'note': 'Static check only; imports and runtime behavior are not verified.'}


def descriptor_seed(name):
    import json
    from pathlib import Path
    seeds = json.loads((Path(__file__).resolve().parents[2] / 'config/service_templates.json').read_text(encoding='utf-8'))
    if name not in seeds:
        raise ValueError('Unknown seed')
    return {'descriptor': dict(seeds[name]), 'status': 'unreviewed_template',
            'note': 'Verify provider documentation, credentials and quota; Pixy approval is required.'}
