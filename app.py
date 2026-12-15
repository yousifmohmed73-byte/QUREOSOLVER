
import os
import sqlite3
import uuid
import html
import secrets
import hashlib
import base64
import hmac
import json
from datetime import datetime
from functools import wraps
from urllib.parse import urlencode

import psycopg
from psycopg.rows import dict_row
import requests

from cryptography.fernet import Fernet
from flask import (
    Flask, request, redirect, url_for, session,
    render_template_string, flash, jsonify
)
from werkzeug.security import generate_password_hash, check_password_hash


# =========================================================
# CONFIG
# =========================================================

app = Flask(__name__)

SECRET_KEY = os.environ.get("SECRET_KEY")
if not SECRET_KEY:
    raise RuntimeError("SECRET_KEY is missing")

app.secret_key = SECRET_KEY

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=True,
    PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 7,
    MAX_CONTENT_LENGTH=2 * 1024 * 1024
)

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
DATABASE_PATH = os.environ.get("DATABASE_PATH", "qureo.db")

ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
BOT_USERNAME = os.environ.get("BOT_USERNAME", "").strip().lstrip("@")
CHANNEL_ID = os.environ.get("CHANNEL_ID", "").strip()

CHANNEL_URL = "https://t.me/QUREOSOL"


def now():
    return datetime.utcnow().isoformat()


def money_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# =========================================================
# ENCRYPTION
# =========================================================

encryption_key = base64.urlsafe_b64encode(
    hashlib.sha256(
        (SECRET_KEY + "|QUREO-JOB-ENCRYPTION").encode()
    ).digest()
)

fernet = Fernet(encryption_key)


def encrypt_credentials(student_id, student_password):
    raw = (student_id + "\n" + student_password).encode()
    return fernet.encrypt(raw).decode()


def decrypt_credentials(blob):
    raw = fernet.decrypt(blob.encode()).decode()
    return raw.split("\n", 1)


# =========================================================
# DATABASE
# =========================================================

class Database:

    def __init__(self):
        self.is_postgres = bool(DATABASE_URL)

        if self.is_postgres:
            self.connection = psycopg.connect(
                DATABASE_URL,
                row_factory=dict_row,
                connect_timeout=20
            )
        else:
            self.connection = sqlite3.connect(
                DATABASE_PATH,
                timeout=30
            )
            self.connection.row_factory = sqlite3.Row
            self.connection.execute("PRAGMA foreign_keys=ON")

    def execute(self, sql, params=()):
        if self.is_postgres:
            sql = sql.replace("?", "%s")
        return self.connection.execute(sql, params)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            if exc_type:
                self.connection.rollback()
            else:
                self.connection.commit()
        finally:
            self.connection.close()


def db():
    return Database()


def setting(con, key, default=""):
    row = con.execute(
        "SELECT value FROM settings WHERE key=?",
        (key,)
    ).fetchone()
    return row["value"] if row else default


def save_setting(con, key, value):
    con.execute("""
        INSERT INTO settings(key,value)
        VALUES (?,?)
        ON CONFLICT(key)
        DO UPDATE SET value=excluded.value
    """, (key, str(value)))


# =========================================================
# DATABASE SETUP AND MIGRATIONS
# =========================================================

def setup():
    with db() as con:

        if DATABASE_URL:
            con.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id BIGSERIAL PRIMARY KEY,
                    username TEXT UNIQUE NOT NULL,
                    password TEXT NOT NULL,
                    credits INTEGER NOT NULL DEFAULT 0,
                    is_admin INTEGER NOT NULL DEFAULT 0,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    role TEXT NOT NULL DEFAULT 'student'
                )
            """)

            con.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    user_id BIGINT REFERENCES users(id),
                    status TEXT,
                    message TEXT,
                    created_at TEXT,
                    charged_credits INTEGER NOT NULL DEFAULT 0,
                    refunded INTEGER NOT NULL DEFAULT 0,
                    credential_blob TEXT,
                    grade TEXT
                )
            """)

            con.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)

            con.execute("""
                CREATE TABLE IF NOT EXISTS purchase_requests (
                    id TEXT PRIMARY KEY,
                    user_id BIGINT REFERENCES users(id),
                    package_name TEXT NOT NULL,
                    points INTEGER NOT NULL,
                    amount TEXT NOT NULL,
                    transfer_ref TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    reviewed_at TEXT
                )
            """)

            con.execute("""
                CREATE TABLE IF NOT EXISTS redeem_codes (
                    id BIGSERIAL PRIMARY KEY,
                    code TEXT UNIQUE NOT NULL,
                    points INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'unused',
                    created_at TEXT NOT NULL,
                    used_by BIGINT REFERENCES users(id),
                    used_at TEXT,
                    request_id TEXT
                )
            """)

            con.execute("""
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'student'
            """)

            con.execute("""
                ALTER TABLE jobs
                ADD COLUMN IF NOT EXISTS grade TEXT
            """)

            con.execute("""
                ALTER TABLE jobs
                ADD COLUMN IF NOT EXISTS charged_credits
                INTEGER NOT NULL DEFAULT 0
            """)

            con.execute("""
                ALTER TABLE jobs
                ADD COLUMN IF NOT EXISTS refunded
                INTEGER NOT NULL DEFAULT 0
            """)

            con.execute("""
                ALTER TABLE jobs
                ADD COLUMN IF NOT EXISTS credential_blob TEXT
            """)

            con.execute("""
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS is_active
                INTEGER NOT NULL DEFAULT 1
            """)

        else:
            con.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    password TEXT NOT NULL,
                    credits INTEGER NOT NULL DEFAULT 0,
                    is_admin INTEGER NOT NULL DEFAULT 0,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    role TEXT NOT NULL DEFAULT 'student'
                )
            """)

            con.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    user_id INTEGER,
                    status TEXT,
                    message TEXT,
                    created_at TEXT,
                    charged_credits INTEGER NOT NULL DEFAULT 0,
                    refunded INTEGER NOT NULL DEFAULT 0,
                    credential_blob TEXT,
                    grade TEXT,
                    FOREIGN KEY(user_id) REFERENCES users(id)
                )
            """)

            con.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)

            con.execute("""
                CREATE TABLE IF NOT EXISTS purchase_requests (
                    id TEXT PRIMARY KEY,
                    user_id INTEGER,
                    package_name TEXT NOT NULL,
                    points INTEGER NOT NULL,
                    amount TEXT NOT NULL,
                    transfer_ref TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    reviewed_at TEXT,
                    FOREIGN KEY(user_id) REFERENCES users(id)
                )
            """)

            con.execute("""
                CREATE TABLE IF NOT EXISTS redeem_codes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT UNIQUE NOT NULL,
                    points INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'unused',
                    created_at TEXT NOT NULL,
                    used_by INTEGER,
                    used_at TEXT,
                    request_id TEXT
                )
            """)

            user_columns = {
                row["name"] for row in
                con.execute("PRAGMA table_info(users)").fetchall()
            }

            if "is_active" not in user_columns:
                con.execute("""
                    ALTER TABLE users
                    ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1
                """)

            if "role" not in user_columns:
                con.execute("""
                    ALTER TABLE users
                    ADD COLUMN role TEXT NOT NULL DEFAULT 'student'
                """)

            job_columns = {
                row["name"] for row in
                con.execute("PRAGMA table_info(jobs)").fetchall()
            }

            for column, definition in (
                ("charged_credits", "INTEGER NOT NULL DEFAULT 0"),
                ("refunded", "INTEGER NOT NULL DEFAULT 0"),
                ("credential_blob", "TEXT"),
                ("grade", "TEXT")
            ):
                if column not in job_columns:
                    con.execute(
                        f"ALTER TABLE jobs ADD COLUMN {column} {definition}"
                    )

        defaults = {
            "job_price": "1",
            "billing_mode": "paid",
            "telegram_gate": "1",
            "package_1_name": "باقة 100 نقطة",
            "package_1_points": "100",
            "package_1_amount": "50",
            "package_2_name": "باقة 250 نقطة",
            "package_2_points": "250",
            "package_2_amount": "100",
            "package_3_name": "باقة 500 نقطة",
            "package_3_points": "500",
            "package_3_amount": "180",
            "payment_number": "",
            "payment_instructions": "حوّل المبلغ ثم أرسل رقم مرجع التحويل."
        }

        for key, value in defaults.items():
            con.execute("""
                INSERT INTO settings(key,value)
                VALUES (?,?)
                ON CONFLICT(key) DO NOTHING
            """, (key, value))

        # ترحيل المدير القديم إلى مالك
        con.execute("""
            UPDATE users
            SET role='owner'
            WHERE is_admin=1
              AND (role IS NULL OR role='student')
        """)

        # إنشاء حساب المالك من متغيرات البيئة
        if ADMIN_PASSWORD:
            existing = con.execute("""
                SELECT id FROM users WHERE username=?
            """, (ADMIN_USERNAME,)).fetchone()

            if existing:
                con.execute("""
                    UPDATE users
                    SET is_admin=1, role='owner', is_active=1
                    WHERE username=?
                """, (ADMIN_USERNAME,))
            else:
                con.execute("""
                    INSERT INTO users
                    (username,password,credits,is_admin,is_active,role)
                    VALUES (?,?,0,1,1,'owner')
                """, (
                    ADMIN_USERNAME,
                    generate_password_hash(ADMIN_PASSWORD)
                ))


setup()


# =========================================================
# SECURITY AND CSRF
# =========================================================

def csrf_input():
    token = session.get("csrf_token")

    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token

    return (
        '<input type="hidden" name="csrf_token" value="'
        + html.escape(token, quote=True)
        + '">'
    )


@app.before_request
def protect_posts():
    if request.method == "POST" and request.path != "/telegram-auth":
        sent = request.form.get("csrf_token", "")
        saved = session.get("csrf_token", "")

        if not saved or not secrets.compare_digest(sent, saved):
            return "طلب غير صالح. حدّث الصفحة وحاول مرة أخرى.", 400


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapper


def current_user():
    if "user_id" not in session:
        return None

    with db() as con:
        return con.execute(
            "SELECT * FROM users WHERE id=?",
            (session["user_id"],)
        ).fetchone()


def roles_required(*roles):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = current_user()

            if not user or not user["is_active"]:
                session.clear()
                return redirect(url_for("login"))

            if user["role"] not in roles:
                flash("ليس لديك صلاحية لهذه الصفحة.")
                return redirect(url_for("dashboard"))

            return fn(*args, **kwargs)
        return wrapper
    return decorator


admin_required = roles_required("owner", "admin", "supervisor")
owner_required = roles_required("owner")


def esc(value):
    return html.escape(str(value or ""), quote=True)


# =========================================================
# DESIGN
# =========================================================

PAGE = """
<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#080d19">
<title>QUREO SOLVER</title>
<style>
*{box-sizing:border-box}
body{
 margin:0;background:#080d19;color:#f5f8ff;
 font-family:Arial,sans-serif;padding:14px;
 font-size:17px;line-height:1.7
}
main{width:100%;max-width:1050px;margin:20px auto}
h1{color:#38d5ff;text-align:center;font-size:30px}
h2,h3{color:#65dcff}
.card{
 background:#141e32;border:1px solid #263854;
 padding:23px;border-radius:18px;margin:17px 0;
 overflow-wrap:anywhere;box-shadow:0 8px 28px #0003
}
input,select,textarea,button{
 width:100%;padding:16px;margin:9px 0;
 border:1px solid #344866;border-radius:12px;
 font-size:17px;max-width:100%
}
input,select,textarea{background:#26344e;color:white}
button{
 background:#19c5e5;color:#06111c;
 border:0;font-weight:bold;cursor:pointer
}
button.danger{background:#d94a5b;color:white}
button.secondary{background:#334765;color:white}
a{color:#55dfff}
small{color:#aab8d0}
hr{border-color:#293b58}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:14px}
.stat{background:#0c1729;padding:15px;border-radius:12px}
.badge{display:inline-block;padding:4px 10px;border-radius:20px;background:#263c58}
@media(max-width:600px){
 body{padding:9px;font-size:16px}
 main{margin:8px auto}
 .card{padding:17px}
 h1{font-size:25px}
 input,select,textarea,button{font-size:16px;padding:15px}
}
</style>
</head>
<body>
<main>
<h1>♛ QUREO SOLVER</h1>
{% with messages = get_flashed_messages() %}
{% for m in messages %}
<div class="card">{{m}}</div>
{% endfor %}
{% endwith %}
{{content|safe}}
</main>
</body>
</html>
"""


def page(content):
    return render_template_string(PAGE, content=content)


# =========================================================
# TELEGRAM SUBSCRIPTION VERIFICATION
# =========================================================

def verify_telegram_login(data):
    if not BOT_TOKEN or not BOT_USERNAME or not CHANNEL_ID:
        return False, "إعدادات تيليجرام غير مكتملة."

    received_hash = str(data.get("hash", ""))
    if not received_hash:
        return False, "بيانات تيليجرام غير صحيحة."

    fields = {
        k: str(v)
        for k, v in data.items()
        if k != "hash" and v is not None
    }

    check_string = "\n".join(
        f"{k}={fields[k]}" for k in sorted(fields)
    )

    secret = hashlib.sha256(BOT_TOKEN.encode()).digest()
    calculated = hmac.new(
        secret,
        check_string.encode(),
        hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(calculated, received_hash):
        return False, "تعذر التحقق من هوية تيليجرام."

    auth_date = money_int(fields.get("auth_date"))
    if not auth_date or abs(datetime.utcnow().timestamp() - auth_date) > 86400:
        return False, "انتهت صلاحية تسجيل تيليجرام. حاول مرة أخرى."

    user_id = money_int(fields.get("id"))
    if not user_id:
        return False, "معرّف تيليجرام غير صالح."

    try:
        response = requests.get(
            f"https://api.telegram.org/bot{BOT_TOKEN}/getChatMember",
            params={"chat_id": CHANNEL_ID, "user_id": user_id},
            timeout=15
        )
        result = response.json()

        if not result.get("ok"):
            return False, "تعذر التأكد من اشتراكك. راجع إعدادات البوت والقناة."

        member = result.get("result", {})
        status = member.get("status")

        subscribed = (
            status in ("creator", "administrator", "member")
            or (
                status == "restricted"
                and member.get("is_member") is True
            )
        )

        if not subscribed:
            return False, "اشترك في القناة أولاً ثم أعد التحقق."

        return True, {
            "id": user_id,
            "name": fields.get("first_name", "")
        }

    except Exception:
        return False, "حدث خطأ أثناء الاتصال بتيليجرام."


@app.route("/telegram-auth", methods=["POST"])
def telegram_auth():
    data = request.get_json(silent=True) or {}
    ok, result = verify_telegram_login(data)

    if not ok:
        return jsonify({"ok": False, "message": result}), 400

    session["telegram_verified"] = True
    session["telegram_user_id"] = result["id"]
    session["csrf_token"] = secrets.token_urlsafe(32)

    return jsonify({"ok": True})


def telegram_gate_enabled():
    with db() as con:
        return setting(con, "telegram_gate", "1") == "1"


def registration_verified():
    if not telegram_gate_enabled():
        return True
    return bool(
        session.get("telegram_verified")
        and session.get("telegram_user_id")
    )


# =========================================================
# HOME
# =========================================================

@app.route("/")
def home():
    if "user_id" in session:
        return redirect(url_for("dashboard"))

    if telegram_gate_enabled():
        if not BOT_USERNAME:
            widget = """
            <p>يلزم ضبط BOT_USERNAME وBOT_TOKEN وCHANNEL_ID
            في إعدادات الاستضافة لتشغيل التحقق.</p>
            """
        else:
            widget = f"""
            <p>اشترك في قناة QUREO SOLVER ثم تحقق من حساب تيليجرام.</p>
            <p><a href="{CHANNEL_URL}" target="_blank">فتح قناة تيليجرام</a></p>
            <div id="telegram-login"></div>
            <script async src="https://telegram.org/js/telegram-widget.js?22"
                data-telegram-login="{esc(BOT_USERNAME)}"
                data-size="large"
                data-userpic="false"
                data-onauth="onTelegramAuth(user)"
                data-request-access="write"></script>
            <script>
            async function onTelegramAuth(user) {{
                const response = await fetch('/telegram-auth', {{
                    method:'POST',
                    headers:{{'Content-Type':'application/json'}},
                    body:JSON.stringify(user)
                }});
                const result = await response.json();
                if(result.ok) {{
                    location.href='/register';
                }} else {{
                    alert(result.message || 'تعذر التحقق');
                }}
            }}
            </script>
            """
    else:
        widget = "<p>يمكنك إنشاء حساب جديد.</p>"

    return page(f"""
    <div class="card">
        <h2>مرحباً بك في QUREO SOLVER</h2>
        {widget}
        <hr>
        <a href="/login">تسجيل الدخول</a>
        <br><br>
        <a href="/register">إنشاء حساب جديد</a>
    </div>
    """)


# =========================================================
# REGISTER
# =========================================================

@app.route("/register", methods=["GET", "POST"])
def register():
    if not registration_verified():
        flash("يجب التحقق من اشتراك تيليجرام أولاً.")
        return redirect(url_for("home"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        if len(username) < 3 or len(username) > 30:
            flash("اسم المستخدم يجب أن يكون بين 3 و30 حرفاً.")
            return redirect(url_for("register"))

        if len(password) < 8:
            flash("كلمة المرور يجب ألا تقل عن 8 أحرف.")
            return redirect(url_for("register"))

        try:
            with db() as con:
                con.execute("""
                    INSERT INTO users(username,password,role)
                    VALUES (?,?, 'student')
                """, (
                    username,
                    generate_password_hash(password)
                ))

            session.pop("telegram_verified", None)
            session.pop("telegram_user_id", None)

            flash("تم إنشاء الحساب بنجاح. سجل الدخول.")
            return redirect(url_for("login"))

        except (sqlite3.IntegrityError, psycopg.IntegrityError):
            flash("اسم المستخدم مستخدم بالفعل.")

    return page("""
    <div class="card">
        <h2>إنشاء حساب طالب</h2>
        <form method="post">
            """ + csrf_input() + """
            <input name="username" placeholder="اسم المستخدم"
                minlength="3" maxlength="30" required>
            <input name="password" type="password"
                placeholder="كلمة المرور" minlength="8" required>
            <button>إنشاء الحساب</button>
        </form>
        <a href="/login">لديك حساب؟ سجل الدخول</a>
    </div>
    """)


# =========================================================
# LOGIN
# =========================================================

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        with db() as con:
            user = con.execute(
                "SELECT * FROM users WHERE username=?",
                (username,)
            ).fetchone()

        if (
            user
            and user["is_active"]
            and check_password_hash(user["password"], password)
        ):
            session.clear()
            session.permanent = True
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            session["csrf_token"] = secrets.token_urlsafe(32)
            return redirect(url_for("dashboard"))

        flash("بيانات الدخول غير صحيحة أو الحساب موقوف.")

    return page("""
    <div class="card">
        <h2>تسجيل الدخول</h2>
        <form method="post">
            """ + csrf_input() + """
            <input name="username" placeholder="اسم المستخدم" required>
            <input name="password" type="password"
                placeholder="كلمة المرور" required>
            <button>دخول</button>
        </form>
        <a href="/register">إنشاء حساب جديد</a>
    </div>
    """)


# =========================================================
# PACKAGES
# =========================================================

def get_packages():
    packages = []

    with db() as con:
        for i in range(1, 4):
            name = setting(con, f"package_{i}_name", "")
            points = money_int(
                setting(con, f"package_{i}_points", "0")
            )
            amount = setting(con, f"package_{i}_amount", "")

            if name and points > 0:
                packages.append({
                    "id": i,
                    "name": name,
                    "points": points,
                    "amount": amount
                })

    return packages


# =========================================================
# STUDENT DASHBOARD
# =========================================================

@app.route("/dashboard")
@login_required
def dashboard():
    user = current_user()

    if not user or not user["is_active"]:
        session.clear()
        return redirect(url_for("login"))

    with db() as con:
        jobs = con.execute("""
            SELECT * FROM jobs
            WHERE user_id=?
            ORDER BY created_at DESC LIMIT 50
        """, (user["id"],)).fetchall()

        purchases = con.execute("""
            SELECT * FROM purchase_requests
            WHERE user_id=?
            ORDER BY created_at DESC LIMIT 20
        """, (user["id"],)).fetchall()

    job_html = ""

    for job in jobs:
        job_html += f"""
        <div class="card">
            <b>العملية:</b> {esc(job['id'])}<br>
            <b>الصف:</b> {esc(job['grade'] or 'غير محدد')}<br>
            <b>الحالة:</b> {esc(job['status'])}<br>
            <b>التفاصيل:</b> {esc(job['message'])}
        </div>
        """

    purchase_html = ""

    for item in purchases:
        code = ""
        if item["status"] == "pending":
            status = "قيد المراجعة"
        elif item["status"] == "approved":
            status = "تمت الموافقة"
        else:
            status = "مرفوض"

        purchase_html += f"""
        <div class="card">
            {esc(item['package_name'])}<br>
            النقاط: {item['points']}<br>
            الحالة: {status}<br>
            رقم الطلب: {esc(item['id'])}
        </div>
        """

    admin_link = ""
    if user["role"] in ("owner", "admin", "supervisor"):
        admin_link = '<a href="/admin">لوحة الإدارة</a><br><br>'

    return page(f"""
    <div class="card">
        <h2>أهلاً {esc(user['username'])}</h2>
        <div class="grid">
            <div class="stat">رصيدك<br><h2>{user['credits']} نقطة</h2></div>
            <div class="stat">نوع الحساب<br><h3>{esc(user['role'])}</h3></div>
        </div>
        <a href="/new-job">حل كيرو</a><br><br>
        <a href="/buy-points">شراء نقاط</a><br><br>
        <a href="/redeem">تفعيل كود نقاط</a><br><br>
        {admin_link}
        <a href="/logout">تسجيل الخروج</a>
    </div>
    <h3>سجل العمليات</h3>
    {job_html or '<div class="card">لا توجد عمليات.</div>'}
    <h3>طلبات شراء النقاط</h3>
    {purchase_html or '<div class="card">لا توجد طلبات.</div>'}
    """)


# =========================================================
# BILLING SETTINGS
# =========================================================

def get_billing():
    with db() as con:
        mode = setting(con, "billing_mode", "paid")
        price = money_int(setting(con, "job_price", "1"), 1)

    return mode, max(0, price)


# =========================================================
# NEW SOLVE JOB
# =========================================================

@app.route("/new-job", methods=["GET", "POST"])
@login_required
def new_job():
    user = current_user()

    if not user or not user["is_active"]:
        session.clear()
        return redirect(url_for("login"))

    mode, price = get_billing()

    if request.method == "POST":
        student_id = request.form.get("student_id", "").strip()
        student_password = request.form.get("student_password", "")
        grade = request.form.get("grade", "").strip()

        if grade not in ("أولى ثانوي", "ثانية ثانوي"):
            flash("اختر الصف الدراسي.")
            return redirect(url_for("new_job"))

        if not student_id or not student_password:
            flash("أدخل بيانات حساب QUREO.")
            return redirect(url_for("new_job"))

        if len(student_id) > 200 or len(student_password) > 500:
            flash("البيانات المدخلة أطول من المسموح.")
            return redirect(url_for("new_job"))

        charged = 0 if mode == "free" else price
        job_id = str(uuid.uuid4())[:8]

        encrypted = encrypt_credentials(
            student_id,
            student_password
        )

        with db() as con:
            result = con.execute("""
                UPDATE users
                SET credits=credits-?
                WHERE id=? AND credits>=? AND is_active=1
            """, (charged, user["id"], charged))

            if result.rowcount != 1:
                flash("رصيدك غير كافٍ لتنفيذ العملية.")
                return redirect(url_for("dashboard"))

            con.execute("""
                INSERT INTO jobs
                (id,user_id,status,message,created_at,
                 charged_credits,refunded,credential_blob,grade)
                VALUES (?,?,?,?,?,?,0,?,?)
            """, (
                job_id,
                user["id"],
                "queued",
                "تم استلام الطلب وإضافته إلى قائمة الانتظار.",
                now(),
                charged,
                encrypted,
                grade
            ))

        flash("تم استلام العملية.")
        return redirect(url_for("dashboard"))

    cost_text = "مجانية" if mode == "free" else f"{price} نقطة"

    return page(f"""
    <div class="card">
        <h2>حل كيرو</h2>
        <p>تكلفة العملية: <b>{cost_text}</b></p>
        <form method="post">
            {csrf_input()}
            <label>الصف الدراسي</label>
            <select name="grade" required>
                <option value="">اختر الصف</option>
                <option>أولى ثانوي</option>
                <option>ثانية ثانوي</option>
            </select>
            <input name="student_id"
                placeholder="المود / رقم حساب QUREO" required>
            <input name="student_password" type="password"
                placeholder="كلمة مرور QUREO" required>
            <button>ابدأ الحل</button>
        </form>
        <small>
        اختيار الصف يُحفظ مع الطلب، لكن محرك الحل الحالي يعالج
        كل الكورسات ولا يفلتر حسب الصف بعد.
        </small>
        <br><br><a href="/dashboard">العودة</a>
    </div>
    """)


# =========================================================
# BUY POINTS
# =========================================================

@app.route("/buy-points", methods=["GET", "POST"])
@login_required
def buy_points():
    packages = get_packages()

    if request.method == "POST":
        package_id = money_int(request.form.get("package_id"))
        package = next(
            (p for p in packages if p["id"] == package_id),
            None
        )

        transfer_ref = request.form.get("transfer_ref", "").strip()

        if not package:
            flash("الباقة غير صحيحة.")
            return redirect(url_for("buy_points"))

        if len(transfer_ref) < 3 or len(transfer_ref) > 150:
            flash("أدخل رقم مرجع التحويل الصحيح.")
            return redirect(url_for("buy_points"))

        request_id = str(uuid.uuid4())[:12]

        with db() as con:
            con.execute("""
                INSERT INTO purchase_requests
                (id,user_id,package_name,points,amount,
                 transfer_ref,status,created_at)
                VALUES (?,?,?,?,?,?,?,?)
            """, (
                request_id,
                session["user_id"],
                package["name"],
                package["points"],
                package["amount"],
                transfer_ref,
                "pending",
                now()
            ))

        flash("تم إرسال طلب الشراء. انتظر مراجعة الإدارة.")
        return redirect(url_for("dashboard"))

    cards = ""

    for p in packages:
        cards += f"""
        <label class="card" style="display:block">
            <input type="radio" name="package_id"
                value="{p['id']}" required style="width:auto">
            <b>{esc(p['name'])}</b><br>
            {p['points']} نقطة — {esc(p['amount'])}
        </label>
        """

    with db() as con:
        number = setting(con, "payment_number", "")
        instructions = setting(
            con, "payment_instructions", ""
        )

    return page(f"""
    <div class="card">
        <h2>شراء النقاط</h2>
        <p>{esc(instructions)}</p>
        <h3>رقم التحويل: {esc(number) or 'لم يحدد بعد'}</h3>
        <form method="post">
            {csrf_input()}
            {cards}
            <input name="transfer_ref"
                placeholder="رقم مرجع التحويل" required>
            <button>إرسال طلب الشراء</button>
        </form>
        <a href="/dashboard">العودة</a>
    </div>
    """)


# =========================================================
# REDEEM CODE
# =========================================================

@app.route("/redeem", methods=["GET", "POST"])
@login_required
def redeem():
    if request.method == "POST":
        code = request.form.get("code", "").strip().upper()

        if not code or len(code) > 100:
            flash("أدخل كود التفعيل.")
            return redirect(url_for("redeem"))

        with db() as con:
            if not DATABASE_URL:
                con.execute("BEGIN IMMEDIATE")

            result = con.execute("""
                UPDATE redeem_codes
                SET status='used', used_by=?, used_at=?
                WHERE code=? AND status='unused'
            """, (
                session["user_id"],
                now(),
                code
            ))

            if result.rowcount != 1:
                flash("الكود غير صحيح أو تم استخدامه من قبل.")
                return redirect(url_for("redeem"))

            row = con.execute("""
                SELECT points FROM redeem_codes
                WHERE code=? AND used_by=?
            """, (code, session["user_id"])).fetchone()

            con.execute("""
                UPDATE users SET credits=credits+?
                WHERE id=?
            """, (row["points"], session["user_id"]))

        flash(f"تم تفعيل الكود وإضافة {row['points']} نقطة.")
        return redirect(url_for("dashboard"))

    return page("""
    <div class="card">
        <h2>تفعيل كود النقاط</h2>
        <form method="post">
            """ + csrf_input() + """
            <input name="code" placeholder="أدخل كود التفعيل"
                autocomplete="off" required>
            <button>تفعيل الكود</button>
        </form>
        <a href="/dashboard">العودة</a>
    </div>
    """)


# =========================================================
# JOB HELPERS
# =========================================================

def update_job(job_id, status, message):
    with db() as con:
        con.execute("""
            UPDATE jobs SET status=?,message=?
            WHERE id=?
        """, (status, message, job_id))


def fail_job_and_refund(job_id):
    with db() as con:
        if not DATABASE_URL:
            con.execute("BEGIN IMMEDIATE")

        job = con.execute("""
            SELECT user_id,charged_credits,refunded
            FROM jobs WHERE id=?
        """, (job_id,)).fetchone()

        if not job:
            return

        if not job["refunded"]:
            con.execute("""
                UPDATE users SET credits=credits+?
                WHERE id=?
            """, (job["charged_credits"], job["user_id"]))

        con.execute("""
            UPDATE jobs
            SET status='failed',
                message='فشلت العملية. تمت إعادة الرصيد.',
                refunded=1,
                credential_blob=NULL
            WHERE id=?
        """, (job_id,))


# =========================================================
# ADMIN DASHBOARD
# =========================================================

@app.route("/admin")
@admin_required
def admin():
    user = current_user()
    role = user["role"]

    with db() as con:
        users = con.execute("""
            SELECT id,username,credits,is_admin,is_active,role
            FROM users ORDER BY id DESC LIMIT 200
        """).fetchall()

        jobs = con.execute("""
            SELECT jobs.*,users.username
            FROM jobs
            LEFT JOIN users ON users.id=jobs.user_id
            ORDER BY jobs.created_at DESC LIMIT 100
        """).fetchall()

        purchases = con.execute("""
            SELECT purchase_requests.*,users.username
            FROM purchase_requests
            LEFT JOIN users ON users.id=purchase_requests.user_id
            ORDER BY purchase_requests.created_at DESC LIMIT 100
        """).fetchall()

        mode = setting(con, "billing_mode", "paid")
        price = setting(con, "job_price", "1")
        payment_number = setting(con, "payment_number", "")
        payment_instructions = setting(con, "payment_instructions", "")
        telegram_gate = setting(con, "telegram_gate", "1")

    user_html = ""

    for u in users:
        user_html += f"""
        <div class="card">
            <b>{esc(u['username'])}</b><br>
            الدور: {esc(u['role'])}<br>
            الرصيد: {u['credits']}<br>
            الحالة: {'مفعل' if u['is_active'] else 'موقوف'}

            <form method="post" action="/admin/credits">
                {csrf_input()}
                <input type="hidden" name="user_id" value="{u['id']}">
                <input type="number" name="amount"
                    placeholder="إضافة أو خصم نقاط" required>
                <button>تعديل الرصيد</button>
            </form>

            <form method="post" action="/admin/activate">
                {csrf_input()}
                <input type="hidden" name="user_id" value="{u['id']}">
                <input type="hidden" name="active"
                    value="{0 if u['is_active'] else 1}">
                <button class="danger">
                    {'إيقاف الحساب' if u['is_active'] else 'تفعيل الحساب'}
                </button>
            </form>
        """

        if role == "owner" and u["role"] != "owner":
            user_html += f"""
            <form method="post" action="/admin/role">
                {csrf_input()}
                <input type="hidden" name="user_id" value="{u['id']}">
                <select name="role">
                    <option value="student">طالب</option>
                    <option value="supervisor">مشرف</option>
                    <option value="admin">مدير</option>
                </select>
                <button>تغيير الدور</button>
            </form>
            """

        user_html += "</div>"

    job_html = ""

    for j in jobs:
        job_html += f"""
        <div class="card">
            <b>{esc(j['username'])}</b><br>
            رقم العملية: {esc(j['id'])}<br>
            الصف: {esc(j['grade'] or 'غير محدد')}<br>
            الحالة: {esc(j['status'])}<br>
            التفاصيل: {esc(j['message'])}<br>
            التكلفة: {j['charged_credits']} نقطة
        </div>
        """

    purchase_html = ""

    for p in purchases:
        action = ""

        if p["status"] == "pending":
            action = f"""
            <form method="post" action="/admin/purchase">
                {csrf_input()}
                <input type="hidden" name="request_id"
                    value="{esc(p['id'])}">
                <button name="decision" value="approve">
                    اعتماد الدفع وإنشاء كود
                </button>
                <button class="danger" name="decision" value="reject">
                    رفض الطلب
                </button>
            </form>
            """

        code_info = ""
        if p["status"] == "approved":
            with db() as con:
                code_row = con.execute("""
                    SELECT code,points,status
                    FROM redeem_codes WHERE request_id=?
                """, (p["id"],)).fetchone()

            if code_row:
                code_info = (
                    "<p><b>كود التفعيل:</b> "
                    + esc(code_row["code"])
                    + "<br>النقاط: "
                    + str(code_row["points"])
                    + "<br>حالة الكود: "
                    + esc(code_row["status"])
                    + "</p>"
                )

        purchase_html += f"""
        <div class="card">
            <b>{esc(p['username'])}</b><br>
            الباقة: {esc(p['package_name'])}<br>
            النقاط: {p['points']}<br>
            المبلغ: {esc(p['amount'])}<br>
            مرجع التحويل: {esc(p['transfer_ref'])}<br>
            الحالة: {esc(p['status'])}
            {code_info}
            {action}
        </div>
        """

    settings_html = ""

    if role == "owner":
        settings_html = f"""
        <div class="card">
            <h3>إعدادات النظام</h3>
            <form method="post" action="/admin/settings">
                {csrf_input()}
                <label>نظام الاستخدام</label>
                <select name="billing_mode">
                    <option value="free" {'selected' if mode=='free' else ''}>
                        مجاني بالكامل
                    </option>
                    <option value="paid" {'selected' if mode=='paid' else ''}>
                        بالنقاط
                    </option>
                </select>
                <label>سعر العملية بالنقاط</label>
                <input type="number" min="0" name="job_price"
                    value="{esc(price)}">
                <label>رقم فودافون كاش</label>
                <input name="payment_number"
                    value="{esc(payment_number)}">
                <label>تعليمات الدفع</label>
                <textarea name="payment_instructions">{esc(payment_instructions)}</textarea>
                <label>التحقق من اشتراك تيليجرام</label>
                <select name="telegram_gate">
                    <option value="1" {'selected' if telegram_gate=='1' else ''}>
                        مفعّل
                    </option>
                    <option value="0" {'selected' if telegram_gate=='0' else ''}>
                        متوقف
                    </option>
                </select>
                <button>حفظ الإعدادات</button>
            </form>
        </div>

        <div class="card">
            <h3>إعداد الباقات</h3>
            <form method="post" action="/admin/packages">
                {csrf_input()}
        """

        for i in range(1, 4):
            with db() as con:
                n = setting(con, f"package_{i}_name", "")
                pts = setting(con, f"package_{i}_points", "")
                amt = setting(con, f"package_{i}_amount", "")

            settings_html += f"""
            <h3>الباقة {i}</h3>
            <input name="name_{i}" value="{esc(n)}"
                placeholder="اسم الباقة">
            <input type="number" min="1" name="points_{i}"
                value="{esc(pts)}" placeholder="عدد النقاط">
            <input name="amount_{i}" value="{esc(amt)}"
                placeholder="السعر">
            """

        settings_html += """
                <button>حفظ الباقات</button>
            </form>
        </div>
        """

    return page(f"""
    <div class="card">
        <h2>لوحة الإدارة</h2>
        <p>صلاحيتك: {esc(role)}</p>
        <a href="/dashboard">العودة للموقع</a>
    </div>
    {settings_html}
    <h3>طلبات شراء النقاط</h3>
    {purchase_html or '<div class="card">لا توجد طلبات.</div>'}
    <h3>المستخدمون</h3>
    {user_html or '<div class="card">لا يوجد مستخدمون.</div>'}
    <h3>العمليات</h3>
    {job_html or '<div class="card">لا توجد عمليات.</div>'}
    """)


# =========================================================
# ADMIN: CHANGE USER CREDITS
# =========================================================

@app.route("/admin/credits", methods=["POST"])
@roles_required("owner", "admin")
def admin_credits():
    user_id = money_int(request.form.get("user_id"), -1)
    amount = money_int(request.form.get("amount"), 0)

    if user_id < 0 or amount == 0 or abs(amount) > 1000000:
        flash("القيم المدخلة غير صحيحة.")
        return redirect(url_for("admin"))

    with db() as con:
        con.execute("""
            UPDATE users
            SET credits=MAX(0,credits+?)
            WHERE id=? AND role='student'
        """ if not DATABASE_URL else """
            UPDATE users
            SET credits=GREATEST(0,credits+?)
            WHERE id=? AND role='student'
        """, (amount, user_id))

    flash("تم تحديث الرصيد.")
    return redirect(url_for("admin"))


# =========================================================
# ADMIN: ACTIVATE USER
# =========================================================

@app.route("/admin/activate", methods=["POST"])
@roles_required("owner", "admin")
def admin_activate():
    user_id = money_int(request.form.get("user_id"), -1)
    active = money_int(request.form.get("active"), -1)

    if user_id < 0 or active not in (0, 1):
        flash("بيانات غير صحيحة.")
        return redirect(url_for("admin"))

    with db() as con:
        con.execute("""
            UPDATE users SET is_active=?
            WHERE id=? AND role='student'
        """, (active, user_id))

    flash("تم تحديث حالة الحساب.")
    return redirect(url_for("admin"))


# =========================================================
# ADMIN: CHANGE ROLE (OWNER ONLY)
# =========================================================

@app.route("/admin/role", methods=["POST"])
@owner_required
def admin_role():
    user_id = money_int(request.form.get("user_id"), -1)
    role = request.form.get("role", "")

    if role not in ("student", "supervisor", "admin"):
        flash("الدور غير صالح.")
        return redirect(url_for("admin"))

    with db() as con:
        con.execute("""
            UPDATE users SET role=?, is_admin=?
            WHERE id=? AND role!='owner'
        """, (
            role,
            1 if role == "admin" else 0,
            user_id
        ))

    flash("تم تحديث دور المستخدم.")
    return redirect(url_for("admin"))


# =========================================================
# ADMIN: APPROVE / REJECT PURCHASE
# =========================================================

def make_redeem_code():
    return "QREO-" + secrets.token_hex(5).upper()


@app.route("/admin/purchase", methods=["POST"])
@roles_required("owner", "admin")
def admin_purchase():
    request_id = request.form.get("request_id", "")
    decision = request.form.get("decision", "")

    if decision not in ("approve", "reject"):
        flash("اختيار غير صحيح.")
        return redirect(url_for("admin"))

    with db() as con:
        if not DATABASE_URL:
            con.execute("BEGIN IMMEDIATE")

        purchase = con.execute("""
            SELECT * FROM purchase_requests
            WHERE id=?
        """ + (" FOR UPDATE" if DATABASE_URL else ""), (
            request_id,
        )).fetchone()

        if not purchase or purchase["status"] != "pending":
            flash("الطلب غير موجود أو تمت مراجعته من قبل.")
            return redirect(url_for("admin"))

        if decision == "approve":
            code = make_redeem_code()

            con.execute("""
                INSERT INTO redeem_codes
                (code,points,status,created_at,request_id)
                VALUES (?,?,'unused',?,?)
            """, (
                code,
                purchase["points"],
                now(),
                request_id
            ))

            con.execute("""
                UPDATE purchase_requests
                SET status='approved',reviewed_at=?
                WHERE id=? AND status='pending'
            """, (now(), request_id))

            flash("تم اعتماد الطلب وإنشاء كود التفعيل. ستجده داخل الطلب.")

        else:
            con.execute("""
                UPDATE purchase_requests
                SET status='rejected',reviewed_at=?
                WHERE id=? AND status='pending'
            """, (now(), request_id))

            flash("تم رفض الطلب.")

    return redirect(url_for("admin"))


# =========================================================
# ADMIN: SETTINGS
# =========================================================

@app.route("/admin/settings", methods=["POST"])
@owner_required
def admin_settings():
    mode = request.form.get("billing_mode", "paid")

    if mode not in ("free", "paid"):
        flash("نظام الاستخدام غير صحيح.")
        return redirect(url_for("admin"))

    price = money_int(request.form.get("job_price"), -1)

    if price < 0 or price > 1000000:
        flash("سعر العملية غير صحيح.")
        return redirect(url_for("admin"))

    gate = request.form.get("telegram_gate", "1")
    if gate not in ("0", "1"):
        gate = "1"

    with db() as con:
        save_setting(con, "billing_mode", mode)
        save_setting(con, "job_price", price)
        save_setting(
            con, "payment_number",
            request.form.get("payment_number", "")[:100]
        )
        save_setting(
            con, "payment_instructions",
            request.form.get("payment_instructions", "")[:1000]
        )
        save_setting(con, "telegram_gate", gate)

    flash("تم حفظ إعدادات النظام.")
    return redirect(url_for("admin"))


# =========================================================
# ADMIN: PACKAGE SETTINGS
# =========================================================

@app.route("/admin/packages", methods=["POST"])
@owner_required
def admin_packages():
    values = {}

    for i in range(1, 4):
        name = request.form.get(f"name_{i}", "").strip()[:80]
        points = money_int(request.form.get(f"points_{i}"), 0)
        amount = request.form.get(f"amount_{i}", "").strip()[:50]

        if points < 0 or points > 10000000:
            flash("عدد نقاط إحدى الباقات غير صالح.")
            return redirect(url_for("admin"))

        values[f"package_{i}_name"] = name
        values[f"package_{i}_points"] = points
        values[f"package_{i}_amount"] = amount

    with db() as con:
        for key, value in values.items():
            save_setting(con, key, value)

    flash("تم حفظ الباقات.")
    return redirect(url_for("admin"))


# =========================================================
# LOGOUT
# =========================================================

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("home"))


# =========================================================
# RUN
# =========================================================

if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 5000))
    )
