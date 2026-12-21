from base64 import b64encode
from hashlib import sha256

from fastapi.responses import HTMLResponse


PAGE_STYLE = """* { box-sizing: border-box; }
:root {
  color-scheme: light dark;
  --background: #f4f2fb;
  --surface: #fff;
  --text: #221b38;
  --muted: #615972;
  --line: #eae5f2;
  --accent: #6743cc;
  --soft: #f3edff;
  --muted-surface: #f7f5fa;
  --shadow: #3524591c;
}
@media (prefers-color-scheme: dark) {
  :root {
    --background: #161225;
    --surface: #231d33;
    --text: #fbf8ff;
    --muted: #c4b9d6;
    --line: #3e3550;
    --accent: #c9b5ff;
    --soft: #3a2c56;
    --muted-surface: #2c253d;
    --shadow: #0b071e66;
  }
}
body {
  margin: 0;
  min-height: 100vh;
  min-height: 100svh;
  display: grid;
  place-items: center;
  padding: clamp(16px, 5vw, 40px);
  background: radial-gradient(ellipse at 50% 0%, #9368ff26, transparent 60%), var(--background);
  color: var(--text);
  font: 16px/1.55 system-ui, -apple-system, sans-serif;
}
.card {
  width: min(100%, 448px);
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: 24px;
  background: var(--surface);
  box-shadow: 0 20px 56px var(--shadow);
}
.banner {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 18px clamp(20px, 6vw, 32px);
  color: #fff;
  background: linear-gradient(115deg, #4724a7, #6734ce 65%, #5940be);
}
.brand { font-size: 20px; font-weight: 750; letter-spacing: -.03em; }
.badges { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.badge {
  border: 1px solid #ffffff55;
  border-radius: 999px;
  padding: 3px 9px;
  color: #fff;
  font-size: 12px;
  font-weight: 650;
}
.sandbox { background: #fff; color: #46229f; }
.content { padding: 32px clamp(20px, 6vw, 32px) 28px; }
.symbol {
  display: grid;
  place-items: center;
  width: 60px;
  height: 60px;
  border-radius: 18px;
  color: var(--accent);
  background: var(--soft);
}
.closed .symbol { color: var(--muted); background: var(--muted-surface); }
.label {
  margin: 20px 0 6px;
  color: var(--accent);
  font-size: 12px;
  font-weight: 750;
  letter-spacing: .12em;
  text-transform: uppercase;
}
.closed .label { color: var(--muted); }
h1 { margin: 0; font-size: clamp(26px, 7vw, 34px); line-height: 1.15; letter-spacing: -.035em; }
.description { margin: 12px 0 24px; color: var(--muted); }
.next {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  padding: 14px;
  border: 1px solid var(--line);
  border-radius: 14px;
  background: var(--muted-surface);
}
.next svg { flex: none; margin-top: 2px; color: var(--accent); }
.next strong { display: block; }
.next p { margin: 2px 0 0; color: var(--muted); font-size: 14px; }
"""
STYLE_HASH = b64encode(sha256(PAGE_STYLE.encode('utf-8')).digest()).decode('ascii')


def payment_page(*, live: bool = False, cancelled: bool = False) -> HTMLResponse:
    if cancelled:
        label, heading = 'Checkout ended', 'Checkout closed'
        message = 'Check your order history in ChatStar before trying again.'
        symbol = '<path d="m8 8 8 8m0-8-8 8"/>'
    else:
        label, heading = 'Payment status', 'Check your payment'
        message = 'Payment confirmation can take a moment. Check your balance or order history in ChatStar.'
        symbol = '<path d="M12 7v5l3 2"/>'
    environment = '' if live else '<span class="badge sandbox">Sandbox</span>'
    state = 'closed' if cancelled else 'returned'
    return HTMLResponse(
        f'''<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{heading} · ChatStar</title>
  <style>{PAGE_STYLE}</style>
</head>
<body>
  <main class="card {state}" aria-labelledby="payment-title">
    <header class="banner">
      <span class="brand">ChatStar</span>
      <div class="badges"><span class="badge">PayPal</span>{environment}</div>
    </header>
    <div class="content">
      <div class="symbol" aria-hidden="true">
        <svg width="32" height="32" viewBox="0 0 24 24" fill="none" stroke="currentColor"
             stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">
          <circle cx="12" cy="12" r="9"/>{symbol}
        </svg>
      </div>
      <p class="label">{label}</p>
      <h1 id="payment-title">{heading}</h1>
      <p class="description">{message}</p>
      <div class="next">
        <svg aria-hidden="true" width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor"
             stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">
          <rect x="7" y="2.5" width="10" height="19" rx="2"/>
          <path d="M11 18.5h2"/>
        </svg>
        <div><strong>Return to ChatStar</strong><p>Close this tab and reopen the app.</p></div>
      </div>
    </div>
  </main>
</body>
</html>''',
        headers={
            'Cache-Control': 'no-store',
            'Referrer-Policy': 'no-referrer',
            'Content-Security-Policy': (
                f"default-src 'none'; style-src 'sha256-{STYLE_HASH}'; "
                "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
            ),
        },
    )
