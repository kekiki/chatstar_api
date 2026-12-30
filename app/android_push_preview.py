"""Build short, optional Android chat notification previews."""
import unicodedata

from app.chat_redaction import redact_chat_text


def _short_preview(value: str, limit: int) -> str:
    value = redact_chat_text(value[:4096])
    # Do not allow line breaks or directional overrides to spoof system text.
    value = ''.join(' ' if ch.isspace() else ch for ch in value
                    if ch.isspace() or not unicodedata.category(ch).startswith('C') or ch == '\u200d')
    value = ' '.join(value.split())
    return value if len(value) <= limit else value[:limit - 1].rstrip() + '…'


def safe_notification_name(nickname: str) -> str:
    return _short_preview(nickname, 60)


def preview_fields(nickname: str, kind: str, content: str) -> dict[str, str]:
    if kind not in ('text', 'image', 'video', 'gift'):
        return {}
    title = safe_notification_name(nickname)
    summary = _short_preview(content, 120) if kind == 'text' else ''
    return {
        'preview_type': kind,
        **({'preview_title': title} if title else {}),
        **({'preview_text': summary} if summary else {}),
    }
