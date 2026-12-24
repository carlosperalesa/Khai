"""Source text establishes provenance; model guesses never establish authority."""
import re


def _negates_token(source: str, token_pattern: str) -> bool:
    neg_pattern = (
        r"(?:\b(?:no|sin|excepto|evita\w*|nunca|never|except|avoid)\b|don['’]t)"
        r"(?:\s+\w+){0,3}\s+" + token_pattern + r"(?!\w)"
    )
    return bool(re.search(neg_pattern, source))


def explicit_provider(provider, source, evidence=None):
    if not isinstance(provider, str) or not provider:
        return None
    source_low = str(source or '').casefold()
    parts = [p for p in re.split(r'[_-]+', provider.casefold()) if p]
    if not parts:
        return None
    full_token = r'[\s_-]+'.join(re.escape(p) for p in parts)
    if _negates_token(source_low, full_token):
        return None
    if evidence:
        ev = str(evidence).strip().casefold()
        if ev and ev in source_low and not _negates_token(source_low, re.escape(ev)):
            return provider
    if re.search(r'(?<!\w)' + full_token + r'(?!\w)', source_low):
        return provider
    # Match brand/provider head token (e.g. 'google' in 'google_calendar', 'microsoft' in 'microsoft_calendar')
    # when not explicitly negated.
    head = parts[0]
    if len(head) >= 4 and re.search(r'(?<!\w)' + re.escape(head) + r'(?!\w)', source_low):
        if not _negates_token(source_low, re.escape(head)):
            return provider
    return None


def explicit_providers(providers, source, evidence=None):
    """Validate a dynamic 0..N provider list against explicit mention and negation in source text."""
    result = []
    for item in (providers or []):
        cleaned = str(item or '').strip().lower()
        if not cleaned:
            continue
        validated = explicit_provider(cleaned, source, evidence)
        if validated and validated not in result:
            result.append(validated)
    return result
