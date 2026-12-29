"""Resolve stored copy without exposing pipe-delimited text to older Apps."""

# Positional format shared with Flutter's ChatstarLanguageType and the admin.
LANGUAGE_CODES = ('en', 'id', 'ar', 'th', 'vi', 'hi', 'fil', 'es', 'pt', 'tr', 'zh')
LANGUAGE_HEADER = 'user-languageCode'


def localized_parts(value: str) -> list[str] | None:
    parts = value.split('|', len(LANGUAGE_CODES))
    if len(parts) == len(LANGUAGE_CODES):
        return [part.strip() for part in parts]
    return None


def localized_text(value: str, language: str | None = None) -> str:
    parts = localized_parts(value)
    if parts is None:
        return value.strip()
    code = (language or '').strip().lower().replace('_', '-').split('-', 1)[0]
    index = LANGUAGE_CODES.index(code) if code in LANGUAGE_CODES else 0
    return parts[index] or next((part for part in parts if part), '')
