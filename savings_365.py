import csv
import functools
import hmac
import io
import os
import re
import sqlite3
import urllib.parse
from datetime import date, datetime, timedelta
from flask import Flask, Response, jsonify, redirect, render_template_string, request, url_for

app = Flask(__name__)
TARGET_DAYS = 365
TARGET_TOTAL = TARGET_DAYS * (TARGET_DAYS + 1) // 2
DEFAULT_START_DATE = "2027-01-01"
UPI_REGEX = re.compile(r"^[a-zA-Z0-9._-]{2,64}@[a-zA-Z0-9.-]{2,32}$")
DB_PATH = os.environ.get("SAVINGS_DB_PATH", "savings_365.db")
APP_PIN = os.environ.get("APP_PIN", "").strip()


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def parse_start_date(start_str):
    try:
        return date.fromisoformat((start_str or "").strip())
    except ValueError:
        return date.fromisoformat(DEFAULT_START_DATE)


def init_db():
    parent = os.path.dirname(os.path.abspath(DB_PATH))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                upi_id TEXT NOT NULL DEFAULT '',
                payee_name TEXT NOT NULL DEFAULT 'Savings 365',
                start_date TEXT NOT NULL DEFAULT '2027-01-01'
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS paid_days (
                day INTEGER PRIMARY KEY CHECK (day BETWEEN 1 AND 365),
                amount INTEGER NOT NULL,
                utr TEXT NOT NULL,
                upi_id TEXT NOT NULL DEFAULT '',
                scheduled_date TEXT NOT NULL,
                confirmed_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT OR IGNORE INTO settings (id, upi_id, payee_name, start_date) VALUES (1, '', 'Savings 365', ?)",
            (DEFAULT_START_DATE,),
        )


def require_pin(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if not APP_PIN:
            return fn(*args, **kwargs)
        provided = (request.form.get("pin") or request.headers.get("X-App-Pin") or "").strip()
        if not hmac.compare_digest(provided, APP_PIN):
            return "Invalid or missing PIN", 401
        return fn(*args, **kwargs)

    return wrapper


def get_settings():
    with get_db() as conn:
        row = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
        return dict(row) if row else {
            "upi_id": "",
            "payee_name": "Savings 365",
            "start_date": DEFAULT_START_DATE,
        }


def day_date(start_str, day):
    return parse_start_date(start_str) + timedelta(days=day - 1)


def build_upi_uri(upi_id, payee_name, day):
    upi_id = (upi_id or "").strip().lower()
    if not upi_id:
        return ""
    params = {
        "pa": upi_id,
        "pn": payee_name or "Savings 365",
        "am": f"{day}.00",
        "cu": "INR",
        "tn": f"365 Savings Day {day}",
    }
    return "upi://pay?" + urllib.parse.urlencode(params)


HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>365 Savings Challenge</title>
  <style>
    :root { --bg:#070b14; --surface:#0f172a; --elev:#162036; --border:#23324d; --text:#f8fafc; --muted:#94a3b8; --cyan:#38bdf8; --gold:#fbbf24; --paid:#10b981; --pending:#4c0519; --pending-fg:#fda4af; }
    body { margin:0; font-family:system-ui,-apple-system,sans-serif; background:var(--bg); color:var(--text); padding:16px; }
    .wrap { max-width:1100px; margin:0 auto; }
    .kpis { display:grid; grid-template-columns:repeat(auto-fit,minmax(140px,1fr)); gap:10px; margin:12px 0; }
    .card { background:var(--surface); border:1px solid var(--border); border-radius:10px; padding:12px; }
    .grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(68px,1fr)); gap:6px; margin-top:12px; }
    .tile { border:0; border-radius:8px; padding:8px 4px; font-weight:700; cursor:pointer; background:var(--pending); color:var(--pending-fg); }
    .tile.paid { background:var(--paid); color:#052e16; }
    .tile.due { background:var(--gold); color:#1c1917; }
    .tile.selected { outline:2px solid var(--cyan); }
    input, button, a.btn { border-radius:8px; border:1px solid var(--border); padding:9px 12px; font-size:14px; }
    input { background:var(--elev); color:var(--text); width:100%; box-sizing:border-box; }
    button, a.btn { background:var(--cyan); color:#061018; font-weight:700; text-decoration:none; display:inline-block; cursor:pointer; }
    .row { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin-top:8px; }
  </style>
</head>
<body>
<div class="wrap">
  <h2>365-Day Savings Challenge</h2>
  <div class="kpis">
    <div class="card"><small style="color:var(--muted)">PAID</small><div>Rs.{{ "{:,}".format(saved) }}</div></div>
    <div class="card"><small style="color:var(--muted)">PENDING</small><div>Rs.{{ "{:,}".format(pending) }}</div></div>
    <div class="card"><small style="color:var(--muted)">DAYS</small><div>{{ paid_map|length }} / 365</div></div>
    <div class="card"><small style="color:var(--muted)">PROGRESS</small><div>{{ "%.1f"|format(pct) }}%</div></div>
  </div>

  <div class="card">
    <form method="post" action="{{ url_for('save_settings') }}" class="row">
      <input name="upi_id" placeholder="UPI ID (e.g. name@okicici)" value="{{ settings.upi_id }}" style="max-width:240px" />
      <input name="start_date" value="{{ settings.start_date }}" style="max-width:150px" />
      {% if pin_enabled %}<input type="password" name="pin" placeholder="PIN" style="max-width:120px" required />{% endif %}
      <button type="submit">Save Settings</button>
      <a class="btn" href="{{ url_for('export_csv') }}">Export CSV</a>
    </form>
  </div>

  <div class="card" style="margin-top:12px">
    <h3>Day {{ selected_day }} · Rs.{{ "{:,}".format(selected_day) }} · {{ selected_date }}</h3>
    {% if upi_uri %}
      <div class="row"><a class="btn" href="{{ upi_uri }}">Open UPI App (Rs.{{ selected_day }})</a></div>
    {% endif %}
    <form method="post" action="{{ url_for('confirm_day', day=selected_day) }}" class="row">
      <input name="utr" placeholder="Enter UTR / Bank Ref (min 4 chars)" value="{{ selected_paid.utr if selected_paid else '' }}" style="max-width:260px" required />
      {% if pin_enabled %}<input type="password" name="pin" placeholder="PIN" style="max-width:120px" required />{% endif %}
      <button type="submit">Confirm Paid</button>
    </form>
    {% if selected_paid %}
      <form method="post" action="{{ url_for('unmark_day', day=selected_day) }}" class="row">
        {% if pin_enabled %}<input type="password" name="pin" placeholder="PIN" style="max-width:120px" required />{% endif %}
        <button type="submit" style="background:#334155;color:#f8fafc">Revert to Pending</button>
      </form>
    {% endif %}
  </div>

  <div class="grid">
    {% for d in range(1, 366) %}
      {% set is_paid = d in paid_map %}
      {% set is_due = (dates[d] == today_iso) and not is_paid %}
      <a class="tile {% if is_paid %}paid{% elif is_due %}due{% endif %} {% if d == selected_day %}selected{% endif %}"
         href="{{ url_for('index', day=d) }}" style="text-decoration:none;text-align:center">
        {{ d }}<br><small>Rs.{{ d }}</small>
      </a>
    {% endfor %}
  </div>
</div>
</body>
</html>
"""


@app.route("/")
def index():
    settings = get_settings()
    start = parse_start_date(settings["start_date"])
    today = date.today()
    default_day = max(1, min(TARGET_DAYS, (today - start).days + 1))

    raw_day = request.args.get("day", str(default_day))
    try:
        selected_day = max(1, min(TARGET_DAYS, int(raw_day)))
    except ValueError:
        selected_day = default_day

    with get_db() as conn:
        rows = conn.execute("SELECT * FROM paid_days").fetchall()
    paid_map = {r["day"]: dict(r) for r in rows}
    saved = sum(paid_map.keys())
    pending = TARGET_TOTAL - saved
    pct = (saved / TARGET_TOTAL) * 100
    dates = {d: (start + timedelta(days=d - 1)).isoformat() for d in range(1, TARGET_DAYS + 1)}

    return render_template_string(
        HTML,
        settings=settings,
        paid_map=paid_map,
        saved=saved,
        pending=pending,
        pct=pct,
        dates=dates,
        today_iso=today.isoformat(),
        selected_day=selected_day,
        selected_date=dates[selected_day],
        selected_paid=paid_map.get(selected_day),
        upi_uri=build_upi_uri(settings["upi_id"], settings["payee_name"], selected_day),
        pin_enabled=bool(APP_PIN),
    )


@app.post("/settings")
@require_pin
def save_settings():
    upi_id = request.form.get("upi_id", "").strip().lower()
    start_date = request.form.get("start_date", DEFAULT_START_DATE).strip()
    if upi_id and not UPI_REGEX.match(upi_id):
        return "Invalid UPI ID", 400
    try:
        date.fromisoformat(start_date)
    except ValueError:
        return "Invalid start date", 400
    with get_db() as conn:
        conn.execute("UPDATE settings SET upi_id = ?, start_date = ? WHERE id = 1", (upi_id, start_date))
    return redirect(url_for("index"))


@app.post("/day/<int:day>/confirm")
@require_pin
def confirm_day(day):
    if not (1 <= day <= TARGET_DAYS):
        return "Invalid day", 400
    utr = request.form.get("utr", "").strip()
    if len(utr) < 4:
        return "UTR must be at least 4 characters", 400
    settings = get_settings()
    sched = day_date(settings["start_date"], day).isoformat()
    ts = datetime.now().strftime("%d %b %Y, %I:%M %p")
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO paid_days (day, amount, utr, upi_id, scheduled_date, confirmed_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(day) DO UPDATE SET utr=excluded.utr, upi_id=excluded.upi_id, confirmed_at=excluded.confirmed_at
            """,
            (day, day, utr, settings["upi_id"], sched, ts),
        )
    return redirect(url_for("index", day=day))


@app.post("/day/<int:day>/unmark")
@require_pin
def unmark_day(day):
    with get_db() as conn:
        conn.execute("DELETE FROM paid_days WHERE day = ?", (day,))
    return redirect(url_for("index", day=day))


@app.get("/export.csv")
def export_csv():
    settings = get_settings()
    with get_db() as conn:
        rows = {r["day"]: dict(r) for r in conn.execute("SELECT * FROM paid_days").fetchall()}
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Day", "Amount", "ScheduledDate", "Status", "UPI_ID", "UTR", "ConfirmedAt"])
    for d in range(1, TARGET_DAYS + 1):
        entry = rows.get(d)
        writer.writerow([
            d, d, day_date(settings["start_date"], d).isoformat(),
            "PAID" if entry else "PENDING",
            entry["upi_id"] if entry else "",
            entry["utr"] if entry else "",
            entry["confirmed_at"] if entry else "",
        ])
    return Response(buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=savings_365_2027.csv"})


@app.get("/health")
def health():
    return jsonify({"status": "ok"})


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
