import pytest

from app.chat_redaction import redact_chat_text


@pytest.mark.parametrize(('text', 'expected'), [
    ('验证码12345，订单1234567890，尾号1234。', '验证码***，订单***，尾号1234。'),
    ('全角１２３４５或١٢٣٤٥', '全角***或***'),
    ('12345 67890', '*** ***'),
    ('Call +1 (202) 555-0123 or 010-87654321.', 'Call *** or ***.'),
    ('手机：+86 13800138000 / 138‑0013‑8000 / （010）87654321', '手机：*** / *** / ***'),
    ('+44 20 7946 0958 / +33 6 12 34 56 78 / +91 98765 43210', '*** / *** / ***'),
    ('See HTTPS://example.org:8080/a?q=12345#b, or www.example.com!', 'See ***, or ***!'),
    ('看（example.co.uk/path），邮箱 me+12345@example.com。', '看（***），邮箱 ***。'),
    ('(https://example.com/wiki/a_(b)).', '(***).'),
    ('http://[2001:db8::1]:8080/a', '***'),
    ('台北 2026-12-08，差 50 元。\n1234\n5678', '台北 2026-12-08，差 50 元。\n1234\n5678'),
    ('已隐藏 ***，保留原文。', '已隐藏 ***，保留原文。'),
])
def test_redact_chat_text(text, expected):
    assert redact_chat_text(text) == expected
    assert redact_chat_text(expected) == expected
