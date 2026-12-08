"""Redact contact information in user-authored chat text."""

import re

_SEPARATOR = r"[ .\-\u00a0\u2010\u2011\u202f]"
_COUNTRY_CODE = rf"[+＋]\d{{1,3}}{_SEPARATOR}?"
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DOMAIN = rf"(?:{_LABEL}\.)+(?:xn--[a-z0-9-]{{2,59}}|[a-z]{{2,63}})(?![a-z0-9_-])"
_URL_CHAR = r'''[^\s\u0085<>"'()\[\]{}，。！？、；：‘’“”（）【】《》]'''
_URL_UNIT = rf"(?:{_URL_CHAR}|\({_URL_CHAR}*\))"

# Match whole URLs and formatted phone numbers before their individual digit runs.
# Keep in sync with the Flutter filter for pending and failed messages.
_SENSITIVE_TEXT = re.compile(
    rf"(?P<link>(?:https?|ftp)://(?:\[[a-f0-9:.]+\]{_URL_UNIT}*|{_URL_UNIT}+)"
    rf"|(?<![a-z0-9_@.\-]){_DOMAIN}(?::\d{{1,5}})?(?:[/?#]{_URL_UNIT}*)?)"
    rf"|(?<![a-z0-9_+%.\-])(?:mailto:)?[a-z0-9_+%-]+(?:\.[a-z0-9_+%-]+)*@{_DOMAIN}"
    rf"|(?<!\d)(?:{_COUNTRY_CODE}\d{{5}}{_SEPARATOR}\d{{5}}"
    rf"|(?:{_COUNTRY_CODE})?(?:"
    rf"[(（]\d{{2,5}}[)）]{_SEPARATOR}?\d{{3,4}}{_SEPARATOR}?\d{{4}}"
    rf"|(?:\d{{2,5}}{_SEPARATOR})?\d{{3,4}}{_SEPARATOR}\d{{4}}"
    rf"|\d{{2,5}}{_SEPARATOR}\d{{7,8}}"
    rf"|\d{{1,2}}(?:{_SEPARATOR}\d{{2}}){{4}}))(?!\d)"
    rf"|(?:{_COUNTRY_CODE})?\d{{5,}}",
    re.IGNORECASE,
)


def _replace(match: re.Match[str]) -> str:
    if match.group("link") is None:
        return "***"
    link = match[0]
    # Sentence punctuation after a link is not part of the redaction.
    return "***" + link[len(link.rstrip(".,!?;:")):]


def redact_chat_text(text: str) -> str:
    return _SENSITIVE_TEXT.sub(_replace, text)
