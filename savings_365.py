import csv
import functools
import hmac
import io
import os
import re
import sqlite3
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from flask import Flask, Response, jsonify, redirect, render_template_string, request, url_for

app = Flask(__name__)
TARGET_DAYS = 365
TARGET_TOTAL = TARGET_DAYS * (TARGET_DAYS + 1) // 2  # 66,795
MAX_DEPOSIT = TARGET_TOTAL  # Raise if you want over-funding beyond 66,795
DEFAULT_START_DATE = "2027-01-01"
DEFAULT_UPI_ID = "7017607578@ybl"
QR_IMAGE_REL_PATH = "qr_pnb_4077.png"  # Place your uploaded QR at static/qr_pnb_4077.png
UPI_REGEX = re.compile(r"^[a-zA-Z0-9._-]{2,64}@[a-zA-Z0-9.-]{2,32}$")
UTR_REGEX = re.compile(r"^\d{12}$")
DB_PATH = os.environ.get("SAVINGS_DB_PATH", "savings_365.db")
APP_PIN = os.environ.get("APP_PIN", "").strip()
INITIAL_SEED_UTR = "SEED-DAY1-RS1"
IST = ZoneInfo("Asia/Kolkata")


def now_ist_str():
    return datetime.now(timezone.utc).astimezone(IST).strftime("%d %b %Y, %I:%M %p IST")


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
            CREATE TABLE IF NOT EXISTS deposits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                amount INTEGER NOT NULL CHECK (amount > 0),
                utr TEXT NOT NULL,
                upi_id TEXT NOT NULL DEFAULT '',
                allocated_days TEXT NOT NULL DEFAULT '',
                confirmed_at TEXT NOT NULL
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
            "INSERT OR IGNORE INTO settings (id, upi_id, payee_name, start_date) VALUES (1, ?, 'Savings 365', ?)",
            (DEFAULT_UPI_ID, DEFAULT_START_DATE),
        )
        seed_initial_deposit(conn)


def seed_initial_deposit(conn):
    """Idempotently records the already-paid Rs.1 deposit (Day 1) on a fresh DB."""
    existing_dep = conn.execute(
        "SELECT id FROM deposits WHERE utr = ?", (INITIAL_SEED_UTR,)
    ).fetchone()
    if existing_dep:
        return
    settings_row = conn.execute("SELECT upi_id, start_date FROM settings WHERE id = 1").fetchone()
    upi_id = settings_row["upi_id"] if settings_row else DEFAULT_UPI_ID
    start = parse_start_date(settings_row["start_date"] if settings_row else DEFAULT_START_DATE)
    ts = now_ist_str()
    conn.execute(
        """
        INSERT INTO paid_days (day, amount, utr, upi_id, scheduled_date, confirmed_at)
        VALUES (1, 1, ?, ?, ?, ?)
        ON CONFLICT(day) DO NOTHING
        """,
        (INITIAL_SEED_UTR, upi_id, start.isoformat(), ts),
    )
    conn.execute(
        """
        INSERT INTO deposits (amount, utr, upi_id, allocated_days, confirmed_at)
        VALUES (1, ?, ?, '1', ?)
        """,
        (INITIAL_SEED_UTR, upi_id, ts),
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
            "upi_id": DEFAULT_UPI_ID,
            "payee_name": "Savings 365",
            "start_date": DEFAULT_START_DATE,
        }


def build_upi_uri(upi_id, payee_name, amount):
    upi_id = (upi_id or "").strip().lower()
    if not upi_id:
        return ""
    params = {
        "pa": upi_id,
        "pn": payee_name or "Savings 365",
        "am": f"{int(amount)}.00",
        "cu": "INR",
        "tn": f"365 Savings Deposit Rs.{int(amount)}",
    }
    return "upi://pay?" + urllib.parse.urlencode(params)


def allocate_deposit_to_days(conn, amount, utr, upi_id, start_str, ts):
    start = parse_start_date(start_str)
    remaining = amount
    allocated = []

    if 1 <= remaining <= TARGET_DAYS:
        existing = conn.execute("SELECT day FROM paid_days WHERE day = ?", (remaining,)).fetchone()
        if not existing:
            sched = (start + timedelta(days=remaining - 1)).isoformat()
            conn.execute(
                """
                INSERT INTO paid_days (day, amount, utr, upi_id, scheduled_date, confirmed_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (remaining, remaining, utr, upi_id, sched, ts),
            )
            allocated.append(remaining)
            remaining = 0

    while remaining > 0:
        cap = min(TARGET_DAYS, remaining)
        row = conn.execute(
            """
            WITH RECURSIVE seq(x) AS (
                SELECT ?
                UNION ALL
                SELECT x - 1 FROM seq WHERE x > 1
            )
            SELECT x FROM seq
            WHERE x NOT IN (SELECT day FROM paid_days)
            LIMIT 1
            """,
            (cap,),
        ).fetchone()
        if not row:
            break
        day_num = row["x"]
        sched = (start + timedelta(days=day_num - 1)).isoformat()
        conn.execute(
            """
            INSERT INTO paid_days (day, amount, utr, upi_id, scheduled_date, confirmed_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (day_num, day_num, utr, upi_id, sched, ts),
        )
        allocated.append(day_num)
        remaining -= day_num

    return allocated


HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>365 Savings Atelier</title>
  {% if not has_static_qr %}
    <script src="https://cdnjs.cloudflare.com/ajax/libs/qrcodejs/1.0.0/qrcode.min.js" defer></script>
  {% endif %}
  <style>
    :root {
      --bg: #060913;
      --panel: rgba(15, 23, 42, 0.88);
      --elev: #131f38;
      --border: rgba(148, 163, 184, 0.18);
      --text: #f8fafc;
      --muted: #94a3b8;
      --cyan: #38bdf8;
      --emerald: #10b981;
      --emerald-ink: #042f22;
      --gold: #fbbf24;
      --gold-ink: #1c1917;
      --rose-bg: #2a0d18;
      --rose-fg: #fecdd3;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: "Inter", system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      color: var(--text);
      background:
        radial-gradient(900px 420px at 10% -10%, rgba(56, 189, 248, 0.16), transparent 60%),
        radial-gradient(700px 380px at 95% 0%, rgba(16, 185, 129, 0.14), transparent 55%),
        var(--bg);
      padding: 20px 16px 48px;
    }
    .wrap { max-width: 1220px; margin: 0 auto; }
    .topbar {
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px;
      margin-bottom: 16px;
    }
    .title h1 { margin: 0; font-size: clamp(22px, 3vw, 30px); letter-spacing: -0.02em; }
    .title p { margin: 4px 0 0; color: var(--muted); font-size: 13px; }
    .badge {
      padding: 6px 12px; border-radius: 999px; font-size: 12px; font-weight: 700;
      background: rgba(56, 189, 248, 0.14); color: var(--cyan); border: 1px solid rgba(56, 189, 248, 0.35);
    }
    .card {
      background: var(--panel); border: 1px solid var(--border); border-radius: 16px; padding: 16px;
      box-shadow: 0 12px 32px rgba(0, 0, 0, 0.28);
    }
    .kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); gap: 12px; margin-bottom: 14px; }
    .kpi .label { font-size: 11px; letter-spacing: 0.08em; text-transform: uppercase; color: var(--muted); font-weight: 700; }
    .kpi .val { font-size: 24px; font-weight: 800; margin-top: 6px; }
    .kpi .val.ok { color: #34d399; }
    .kpi .val.cyan { color: var(--cyan); }
    .kpi .val.gold { color: var(--gold); }
    .prog-wrap { margin-bottom: 14px; }
    .prog-meta { display: flex; justify-content: space-between; font-size: 13px; color: var(--muted); margin-bottom: 6px; }
    .prog-track { height: 10px; border-radius: 999px; background: var(--elev); overflow: hidden; }
    .prog-fill { height: 100%; background: linear-gradient(90deg, var(--cyan), var(--emerald)); border-radius: 999px; }

    .layout { display: grid; grid-template-columns: 380px 1fr; gap: 16px; align-items: start; }
    @media (max-width: 960px) { .layout { grid-template-columns: 1fr; } }
    .stack { display: flex; flex-direction: column; gap: 14px; }
    h2, h3 { margin: 0 0 8px; font-size: 16px; }
    .sub { color: var(--muted); font-size: 13px; margin: 0 0 12px; line-height: 1.45; }
    .row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
    .col { display: flex; flex-direction: column; gap: 8px; }
    label.field { font-size: 12px; color: var(--muted); display: flex; flex-direction: column; gap: 5px; flex: 1; min-width: 120px; }

    input, button, a.btn { border-radius: 10px; border: 1px solid var(--border); padding: 10px 12px; font-size: 14px; }
    input { background: var(--elev); color: var(--text); width: 100%; }
    input::placeholder { color: #94a3b8; }
    button, a.btn {
      background: var(--cyan); color: #05111b; font-weight: 700; text-decoration: none;
      display: inline-flex; align-items: center; justify-content: center; gap: 6px; cursor: pointer; border: 0;
    }
    .btn-emerald { background: var(--emerald); color: var(--emerald-ink); }
    .btn-ghost { background: var(--elev); color: var(--text); border: 1px solid var(--border); }
    .btn-danger { background: #3f1320; color: #fecdd3; border: 1px solid rgba(253, 164, 175, 0.25); }

    .qr-box {
      margin-top: 12px; padding: 14px; border-radius: 14px;
      background: var(--elev); border: 1px solid var(--border);
      display: flex; flex-direction: column; align-items: center; gap: 8px; text-align: center;
    }
    .qr-frame {
      background: #ffffff; padding: 10px; border-radius: 12px;
      display: inline-flex; align-items: center; justify-content: center;
      min-width: 184px; min-height: 184px;
    }
    .qr-frame img { width: 190px; max-width: 100%; height: auto; border-radius: 8px; display: block; }
    .toast { min-height: 18px; font-size: 12px; color: #34d399; font-weight: 600; }

    .chips { display: flex; flex-wrap: wrap; gap: 6px; }
    .chip {
      padding: 6px 10px; border-radius: 999px; font-size: 12px; font-weight: 700;
      background: var(--elev); color: var(--text); text-decoration: none; border: 1px solid var(--border);
    }
    .chip.active { background: var(--cyan); color: #05111b; border-color: transparent; }
    .legend { display: flex; flex-wrap: wrap; gap: 14px; font-size: 12px; color: var(--muted); margin-bottom: 10px; }
    .dot { width: 10px; height: 10px; border-radius: 50%; display: inline-block; margin-right: 5px; vertical-align: middle; }

    .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(66px, 1fr)); gap: 7px; }
    .tile {
      border-radius: 10px; padding: 8px 4px; font-weight: 700; font-size: 13px;
      background: var(--rose-bg); color: var(--rose-fg); text-decoration: none; text-align: center;
      border: 1px solid rgba(253, 164, 175, 0.14);
    }
    .tile small { display: block; font-size: 10px; font-weight: 600; opacity: 0.85; margin-top: 2px; }
    .tile.paid { background: rgba(16, 185, 129, 0.2); color: #6ee7b7; border-color: rgba(16, 185, 129, 0.45); }
    .tile.due { background: var(--gold); color: var(--gold-ink); border-color: transparent; }
    .tile.selected { outline: 2px solid var(--cyan); outline-offset: 1px; }

    .ledger { display: flex; flex-direction: column; gap: 8px; max-height: 260px; overflow: auto; }
    .tx { padding: 10px 12px; border-radius: 10px; background: var(--elev); border: 1px solid var(--border); font-size: 13px; }
    .tx strong { color: #34d399; font-size: 14px; }
    .tx small { color: var(--muted); display: block; }
  </style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div class="title">
      <h1>365 Savings Atelier</h1>
      <p>Flexible lump-sum deposits (Rs.1 – Rs.{{ "{:,}".format(max_deposit) }}) · Auto-completes matching tiles</p>
    </div>
    <div class="badge">{{ "PIN LOCKED" if pin_enabled else "OPEN MODE" }} · Goal Rs.{{ "{:,}".format(target_total) }}</div>
  </div>

  <div class="kpis">
    <div class="card kpi"><div class="label">Total Deposited</div><div class="val ok">Rs.{{ "{:,}".format(total_deposited) }}</div></div>
    <div class="card kpi"><div class="label">Remaining Goal</div><div class="val gold">Rs.{{ "{:,}".format(remaining_goal) }}</div></div>
    <div class="card kpi"><div class="label">Completed Tiles</div><div class="val cyan">{{ paid_days|length }} / 365</div></div>
    <div class="card kpi"><div class="label">Deposits Logged</div><div class="val">{{ deposit_count }}</div></div>
  </div>

  <div class="card prog-wrap">
    <div class="prog-meta"><span>Overall Challenge Progress</span><strong>{{ "%.1f"|format(pct) }}%</strong></div>
    <div class="prog-track"><div class="prog-fill" style="width: {{ "%.2f"|format(pct) }}%"></div></div>
  </div>

  <div class="layout">
    <div class="stack">
      <div class="card">
        <h2>Record Deposit</h2>
        <p class="sub">Scan your PNB 4077 QR below, pay the amount, then paste the 12-digit UTR to auto-mark tiles.</p>
        <form method="post" action="{{ url_for('add_deposit') }}" class="col">
          <div class="row">
            <label class="field">Amount (Rs.)
              <input id="amtInput" type="number" name="amount" min="1" max="{{ max_deposit }}" value="{{ suggested_amount }}" required />
            </label>
            <label class="field">UTR / Ref
              <input name="utr" pattern="\d{12}" maxlength="12" placeholder="12-digit UTR" required />
            </label>
          </div>
          {% if pin_enabled %}
            <label class="field">App PIN
              <input type="password" name="pin" placeholder="Enter PIN" required />
            </label>
          {% endif %}
          <button type="submit" class="btn-emerald">Record &amp; Auto-Mark</button>
        </form>

        <div class="qr-box">
          {% if has_static_qr %}
            <div class="qr-frame">
              <img src="{{ url_for('static', filename=qr_rel_path) }}" alt="PNB 4077 PhonePe QR" />
            </div>
            <div style="font-size:13px;font-weight:700">Scan to Pay PNB · 4077 (Rs.<span id="qrAmt">{{ suggested_amount }}</span>)</div>
            <small class="sub" style="margin:0">Enter amount manually in PhonePe/GPay · On mobile, save/screenshot &amp; scan from gallery</small>
          {% else %}
            <div class="qr-frame"><div id="qrCanvas"></div></div>
            <div style="font-size:13px;font-weight:700">Scan to Pay Rs.<span id="qrAmt">{{ suggested_amount }}</span></div>
            <small class="sub" style="margin:0">Upload QR to <code>static/{{ qr_rel_path }}</code> for your PNB 4077 QR</small>
          {% endif %}
          {% if settings.upi_id %}
            <div class="row" style="width:100%">
              <button type="button" class="btn-ghost" style="flex:1" onclick="copyText('{{ settings.upi_id }}', 'UPI ID copied')">Copy {{ settings.upi_id }}</button>
              <button type="button" class="btn-ghost" style="flex:1" onclick="copyAmount()">Copy Amount</button>
            </div>
          {% endif %}
          <div id="toast" class="toast"></div>
        </div>
      </div>

      <div class="card">
        <h3>Selected Tile · Day {{ selected_day }}</h3>
        <p class="sub">Scheduled: {{ dates[selected_day] }} · Slot value: Rs.{{ selected_day }}</p>
        {% if selected_paid %}
          <p class="sub" style="color:#6ee7b7">Completed · UTR {{ selected_paid.utr }} · {{ selected_paid.confirmed_at }}</p>
          <form method="post" action="{{ url_for('unmark_day', day=selected_day) }}" class="col">
            {% if pin_enabled %}<input type="password" name="pin" placeholder="App PIN" required />{% endif %}
            <button type="submit" class="btn-danger">Unmark Day {{ selected_day }}</button>
          </form>
        {% else %}
          <p class="sub">Pending — deposit any amount above to automatically cover this tile or larger ones.</p>
        {% endif %}
      </div>

      <div class="card">
        <h3>Settings &amp; Export</h3>
        <form method="post" action="{{ url_for('save_settings') }}" class="col">
          <label class="field">UPI Handle
            <input name="upi_id" placeholder="7017607578@ybl" value="{{ settings.upi_id }}" />
          </label>
          <label class="field">Start Date
            <input name="start_date" value="{{ settings.start_date }}" />
          </label>
          {% if pin_enabled %}
            <label class="field">App PIN
              <input type="password" name="pin" placeholder="Enter PIN" required />
            </label>
          {% endif %}
          <div class="row">
            <button type="submit" class="btn-ghost" style="flex:1">Save Settings</button>
            <a class="btn btn-ghost" href="{{ url_for('export_csv') }}">Export CSV</a>
          </div>
        </form>
      </div>

      <div class="card">
        <h3>Recent Deposits</h3>
        {% if recent_deposits %}
          <div class="ledger">
            {% for dep in recent_deposits %}
              <div class="tx">
                <strong>Rs.{{ "{:,}".format(dep.amount) }}</strong>
                <small>UTR: {{ dep.utr }} · {{ dep.confirmed_at }}</small>
                {% if dep.allocated_days %}<small>Tiles: {{ dep.allocated_days }}</small>{% endif %}
              </div>
            {% endfor %}
          </div>
        {% else %}
          <p class="sub">No deposits recorded yet.</p>
        {% endif %}
      </div>
    </div>

    <div class="card">
      <div class="topbar" style="margin-bottom:8px">
        <h2 style="margin:0">365-Day Grid</h2>
        <div class="chips">
          {% for mode, label in [('all','All'), ('pending','Pending'), ('paid','Paid'), ('due','Due Today')] %}
            <a class="chip {% if filter_mode == mode %}active{% endif %}"
               href="{{ url_for('index', day=selected_day, amt=suggested_amount, filter=mode) }}">{{ label }}</a>
          {% endfor %}
        </div>
      </div>

      <div class="legend">
        <span><i class="dot" style="background:#10b981"></i>Paid</span>
        <span><i class="dot" style="background:#fbbf24"></i>Due Today</span>
        <span><i class="dot" style="background:#fda4af"></i>Pending</span>
        <span><i class="dot" style="background:#38bdf8"></i>Selected</span>
      </div>

      <div class="grid">
        {% for d in range(1, 366) %}
          {% set is_paid = d in paid_days %}
          {% set is_due = (dates[d] == today_iso) and not is_paid %}
          {% set show = (filter_mode == 'all') or (filter_mode == 'paid' and is_paid) or (filter_mode == 'pending' and not is_paid) or (filter_mode == 'due' and is_due) %}
          {% if show %}
            <a class="tile {% if is_paid %}paid{% elif is_due %}due{% endif %} {% if d == selected_day %}selected{% endif %}"
               href="{{ url_for('index', day=d, amt=d, filter=filter_mode) }}">
              {{ d }}<small>Rs.{{ d }}</small>
            </a>
          {% endif %}
        {% endfor %}
      </div>
    </div>
  </div>
</div>

<script>
const HAS_STATIC_QR = {{ has_static_qr|tojson }};
const UPI_ID = {{ settings.upi_id|tojson }};
const PAYEE = {{ settings.payee_name|tojson }};

function buildPayload(amt) {
  const cleanAmt = Math.max(1, parseInt(amt || 1, 10));
  const params = new URLSearchParams({
    pa: UPI_ID,
    pn: PAYEE || "Savings 365",
    am: `${cleanAmt}.00`,
    cu: "INR",
    tn: `365 Savings Deposit Rs.${cleanAmt}`
  });
  return `upi://pay?${params.toString()}`;
}

function updateAmountLabel() {
  const amtInput = document.getElementById("amtInput");
  const label = document.getElementById("qrAmt");
  if (!amtInput) return;
  const amt = Math.max(1, parseInt(amtInput.value || 1, 10));
  if (label) label.textContent = amt.toLocaleString("en-IN");
  return amt;
}

function renderQR() {
  const amt = updateAmountLabel();
  if (HAS_STATIC_QR) return;
  const el = document.getElementById("qrCanvas");
  if (!el || !UPI_ID || typeof QRCode === "undefined") return;
  el.innerHTML = "";
  new QRCode(el, {
    text: buildPayload(amt),
    width: 164,
    height: 164,
    correctLevel: QRCode.CorrectLevel.M
  });
}

function showToast(msg) {
  const t = document.getElementById("toast");
  if (!t) return;
  t.textContent = msg;
  setTimeout(() => { if (t.textContent === msg) t.textContent = ""; }, 2000);
}

function copyText(val, msg) {
  if (navigator.clipboard) navigator.clipboard.writeText(val);
  showToast(msg || "Copied");
}

function copyAmount() {
  const amt = document.getElementById("amtInput")?.value || "";
  copyText(amt, `Amount Rs.${amt} copied`);
}

window.addEventListener("DOMContentLoaded", () => {
  const amtInput = document.getElementById("amtInput");
  if (amtInput) amtInput.addEventListener("input", renderQR);
  updateAmountLabel();
  if (HAS_STATIC_QR) return;
  const waitQR = setInterval(() => {
    if (typeof QRCode !== "undefined") {
      clearInterval(waitQR);
      renderQR();
    }
  }, 80);
  setTimeout(() => clearInterval(waitQR), 4000);
});
</script>
</body>
</html>
"""


@app.route("/")
def index():
    settings = get_settings()
    start = parse_start_date(settings["start_date"])
    today = date.today()
    default_day = max(1, min(TARGET_DAYS, (today - start).days + 1))

    try:
        selected_day = max(1, min(TARGET_DAYS, int(request.args.get("day", default_day))))
    except ValueError:
        selected_day = default_day

    try:
        suggested_amount = max(1, min(MAX_DEPOSIT, int(request.args.get("amt", selected_day))))
    except ValueError:
        suggested_amount = selected_day

    filter_mode = request.args.get("filter", "all")
    if filter_mode not in {"all", "paid", "pending", "due"}:
        filter_mode = "all"

    with get_db() as conn:
        paid_rows = conn.execute("SELECT * FROM paid_days").fetchall()
        dep_stats = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS total, COUNT(*) AS cnt FROM deposits"
        ).fetchone()
        recent_rows = conn.execute("SELECT * FROM deposits ORDER BY id DESC LIMIT 12").fetchall()

    paid_days = {r["day"]: dict(r) for r in paid_rows}
    total_deposited = int(dep_stats["total"]) if dep_stats else 0
    deposit_count = int(dep_stats["cnt"]) if dep_stats else 0
    remaining_goal = max(0, TARGET_TOTAL - total_deposited)
    pct = min(100.0, (total_deposited / TARGET_TOTAL) * 100)
    dates = {d: (start + timedelta(days=d - 1)).isoformat() for d in range(1, TARGET_DAYS + 1)}
    static_qr_full = os.path.join(app.static_folder or "static", QR_IMAGE_REL_PATH)
    has_static_qr = os.path.isfile(static_qr_full)

    return render_template_string(
        HTML,
        settings=settings,
        paid_days=paid_days,
        total_deposited=total_deposited,
        deposit_count=deposit_count,
        remaining_goal=remaining_goal,
        pct=pct,
        dates=dates,
        today_iso=today.isoformat(),
        selected_day=selected_day,
        selected_paid=paid_days.get(selected_day),
        suggested_amount=suggested_amount,
        filter_mode=filter_mode,
        target_total=TARGET_TOTAL,
        max_deposit=MAX_DEPOSIT,
        upi_uri=build_upi_uri(settings["upi_id"], settings["payee_name"], suggested_amount),
        recent_deposits=[dict(r) for r in recent_rows],
        pin_enabled=bool(APP_PIN),
        has_static_qr=has_static_qr,
        qr_rel_path=QR_IMAGE_REL_PATH,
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


@app.post("/deposits/add")
@require_pin
def add_deposit():
    try:
        amount = int(request.form.get("amount", "0"))
    except ValueError:
        return "Invalid amount", 400
    if not (1 <= amount <= MAX_DEPOSIT):
        return f"Amount must be between Rs.1 and Rs.{MAX_DEPOSIT:,}", 400

    utr = request.form.get("utr", "").strip()
    if not UTR_REGEX.match(utr):
        return "Enter a valid 12-digit numeric UPI UTR", 400

    settings = get_settings()
    ts = now_ist_str()

    with get_db() as conn:
        dup = conn.execute("SELECT id FROM deposits WHERE utr = ?", (utr,)).fetchone()
        if dup:
            return "This UTR has already been recorded", 409

        allocated = allocate_deposit_to_days(
            conn, amount, utr, settings["upi_id"], settings["start_date"], ts
        )
        conn.execute(
            """
            INSERT INTO deposits (amount, utr, upi_id, allocated_days, confirmed_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (amount, utr, settings["upi_id"], ",".join(map(str, allocated)), ts),
        )

    return redirect(url_for("index", amt=amount))


@app.post("/day/<int:day>/unmark")
@require_pin
def unmark_day(day):
    with get_db() as conn:
        conn.execute("DELETE FROM paid_days WHERE day = ?", (day,))
    return redirect(url_for("index", day=day))


@app.get("/export.csv")
def export_csv():
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM deposits ORDER BY id ASC").fetchall()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["DepositID", "Amount", "UPI_ID", "UTR", "AllocatedDays", "ConfirmedAt"])
    for r in rows:
        writer.writerow([r["id"], r["amount"], r["upi_id"], r["utr"], r["allocated_days"], r["confirmed_at"]])
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=savings_365_deposits.csv"},
    )


@app.get("/health")
def health():
    return jsonify({"status": "ok"})


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
