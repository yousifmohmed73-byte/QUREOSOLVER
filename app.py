
import os
import sqlite3
import uuid
import html
import secrets
import hashlib
import base64
from datetime import datetime
from functools import wraps

import psycopg
from psycopg.rows import dict_row
from cryptography.fernet import Fernet, InvalidToken

from flask import (
    Flask, request, redirect, url_for,
    session, render_template_string, flash
)
from werkzeug.security import generate_password_hash, check_password_hash


# =====================================
# إعدادات التطبيق
# =====================================

app = Flask(__name__)

SECRET_KEY = os.environ.get("SECRET_KEY")
if not SECRET_KEY:
    raise RuntimeError("يجب ضبط SECRET_KEY في Environment Variables")

app.secret_key = SECRET_KEY

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=True,
    MAX_CONTENT_LENGTH=2 * 1024 * 1024
)

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
DATABASE_PATH = os.environ.get("DATABASE_PATH", "qureo.db")

ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")

# تشفير بيانات دخول QUREO المحفوظة مؤقتاً للـ Worker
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
    student_id, student_password = raw.split("\n", 1)
    return student_id, student_password


# =====================================
# قاعدة البيانات
# =====================================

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
            self.connection.execute("PRAGMA foreign_keys = ON")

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
                    is_active INTEGER NOT NULL DEFAULT 1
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
                    credential_blob TEXT
                )
            """)

            con.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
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

        else:
            con.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    password TEXT NOT NULL,
                    credits INTEGER NOT NULL DEFAULT 0,
                    is_admin INTEGER NOT NULL DEFAULT 0,
                    is_active INTEGER NOT NULL DEFAULT 1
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
                    FOREIGN KEY(user_id) REFERENCES users(id)
                )
            """)

            con.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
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

            job_columns = {
                row["name"] for row in
                con.execute("PRAGMA table_info(jobs)").fetchall()
            }

            if "charged_credits" not in job_columns:
                con.execute("""
                    ALTER TABLE jobs
                    ADD COLUMN charged_credits INTEGER NOT NULL DEFAULT 0
                """)

            if "refunded" not in job_columns:
                con.execute("""
                    ALTER TABLE jobs
                    ADD COLUMN refunded INTEGER NOT NULL DEFAULT 0
                """)

            if "credential_blob" not in job_columns:
                con.execute("""
                    ALTER TABLE jobs
                    ADD COLUMN credential_blob TEXT
                """)

        con.execute("""
            INSERT INTO settings(key, value)
            VALUES ('job_price', '1')
            ON CONFLICT(key) DO NOTHING
        """)

        if ADMIN_PASSWORD:
            admin = con.execute(
                "SELECT id FROM users WHERE username=?",
                (ADMIN_USERNAME,)
            ).fetchone()

            if not admin:
                con.execute("""
                    INSERT INTO users
                    (username, password, credits, is_admin)
                    VALUES (?, ?, 0, 1)
                """, (
                    ADMIN_USERNAME,
                    generate_password_hash(ADMIN_PASSWORD)
                ))


setup()


# =====================================
# الحماية و CSRF
# =====================================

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
    if request.method == "POST":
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


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("is_admin"):
            flash("ليس لديك صلاحية الدخول.")
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapper


def esc(value):
    return html.escape(str(value or ""), quote=True)


# =====================================
# واجهة الموقع
# =====================================

PAGE = """
<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>QUREO SOLVER</title>
<style>
*{box-sizing:border-box}
body{
    margin:0;background:#080d19;color:#fff;
    font-family:Arial,sans-serif;padding:16px
}
main{max-width:700px;margin:25px auto}
h1{color:#38d5ff;text-align:center}
h2,h3{color:#65dcff}
.card{
    background:#141e32;border:1px solid #263854;
    padding:20px;border-radius:16px;margin:14px 0;
    overflow-wrap:anywhere
}
input,button{
    width:100%;padding:14px;margin:8px 0;
    border:0;border-radius:10px;font-size:16px
}
input{background:#26344e;color:white}
button{
    background:#19c5e5;color:#06111c;
    font-weight:bold;cursor:pointer
}
button.danger{background:#d94a5b;color:white}
a{color:#55dfff}
small{color:#aab8d0}
hr{border-color:#293b58}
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


# =====================================
# الصفحة الرئيسية
# =====================================

@app.route("/")
def home():
    if "user_id" in session:
        return redirect(url_for("dashboard"))

    return page("""
    <div class="card">
        <h2>مرحباً بك في QUREO SOLVER</h2>
        <p>منصة تشغيل عمليات QUREO.</p>
        <a href="/login">تسجيل الدخول</a>
        <br><br>
        <a href="/register">إنشاء حساب جديد</a>
    </div>
    """)


# =====================================
# إنشاء حساب
# =====================================

@app.route("/register", methods=["GET", "POST"])
def register():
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
                    INSERT INTO users(username, password)
                    VALUES (?, ?)
                """, (
                    username,
                    generate_password_hash(password)
                ))

            flash("تم إنشاء الحساب بنجاح. سجل الدخول.")
            return redirect(url_for("login"))

        except (sqlite3.IntegrityError, psycopg.IntegrityError):
            flash("اسم المستخدم مستخدم بالفعل.")

    return page("""
    <div class="card">
        <h2>إنشاء حساب</h2>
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


# =====================================
# تسجيل الدخول
# =====================================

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
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            session["is_admin"] = bool(user["is_admin"])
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


# =====================================
# لوحة الطالب
# =====================================

@app.route("/dashboard")
@login_required
def dashboard():
    with db() as con:
        user = con.execute(
            "SELECT * FROM users WHERE id=?",
            (session["user_id"],)
        ).fetchone()

        if not user or not user["is_active"]:
            session.clear()
            return redirect(url_for("login"))

        jobs = con.execute("""
            SELECT * FROM jobs
            WHERE user_id=?
            ORDER BY created_at DESC
        """, (session["user_id"],)).fetchall()

    items = ""

    for job in jobs:
        items += f"""
        <div class="card">
            <b>رقم العملية:</b> {esc(job['id'])}<br>
            <b>الحالة:</b> {esc(job['status'])}<br>
            <b>التفاصيل:</b> {esc(job['message'])}
        </div>
        """

    admin_link = ""

    if user["is_admin"]:
        admin_link = '<br><br><a href="/admin">لوحة الإدارة</a>'

    return page(f"""
    <div class="card">
        <h2>أهلاً {esc(user['username'])}</h2>
        <h3>رصيدك: {user['credits']} نقطة</h3>
        <a href="/new-job">بدء عملية جديدة</a>
        {admin_link}
        <br><br>
        <a href="/logout">تسجيل الخروج</a>
    </div>
    <h3>سجل العمليات</h3>
    {items or '<div class="card">لا توجد عمليات حتى الآن.</div>'}
    """)


# =====================================
# سعر العملية
# =====================================

def get_job_price():
    with db() as con:
        row = con.execute(
            "SELECT value FROM settings WHERE key='job_price'"
        ).fetchone()

    try:
        return max(0, int(row["value"]))
    except (TypeError, ValueError):
        return 1


# =====================================
# إنشاء عملية وإضافتها إلى قائمة الانتظار
# =====================================

@app.route("/new-job", methods=["GET", "POST"])
@login_required
def new_job():
    if request.method == "POST":
        student_id = request.form.get("student_id", "").strip()
        student_password = request.form.get("student_password", "")

        if not student_id or not student_password:
            flash("أدخل بيانات حساب QUREO.")
            return redirect(url_for("new_job"))

        if len(student_id) > 200 or len(student_password) > 500:
            flash("البيانات المدخلة أطول من المسموح.")
            return redirect(url_for("new_job"))

        job_id = str(uuid.uuid4())[:8]
        price = get_job_price()

        # تُشفّر بيانات QUREO قبل حفظها
        encrypted_credentials = encrypt_credentials(
            student_id,
            student_password
        )

        with db() as con:
            user = con.execute("""
                SELECT credits, is_active
                FROM users
                WHERE id=?
            """, (session["user_id"],)).fetchone()

            if not user or not user["is_active"]:
                flash("الحساب غير متاح.")
                return redirect(url_for("login"))

            # خصم الرصيد بشرط توفره، لمنع الخصم السالب
            result = con.execute("""
                UPDATE users
                SET credits=credits-?
                WHERE id=? AND credits>=? AND is_active=1
            """, (
                price,
                session["user_id"],
                price
            ))

            if result.rowcount != 1:
                flash("رصيدك غير كافٍ لتنفيذ العملية.")
                return redirect(url_for("dashboard"))

            con.execute("""
                INSERT INTO jobs
                (id, user_id, status, message, created_at,
                 charged_credits, refunded, credential_blob)
                VALUES (?, ?, ?, ?, ?, ?, 0, ?)
            """, (
                job_id,
                session["user_id"],
                "queued",
                "تم استلام الطلب وإضافته إلى قائمة الانتظار.",
                datetime.utcnow().isoformat(),
                price,
                encrypted_credentials
            ))

        flash("تم استلام العملية وخصم تكلفتها. انتظر بدء التنفيذ.")
        return redirect(url_for("dashboard"))

    price = get_job_price()

    return page(f"""
    <div class="card">
        <h2>عملية حل جديدة</h2>
        <p>تكلفة العملية: {price} نقطة</p>
        <form method="post">
            {csrf_input()}
            <input name="student_id"
                   placeholder="رقم أو كود QUREO" required>
            <input name="student_password" type="password"
                   placeholder="كلمة مرور QUREO" required>
            <button>إرسال العملية</button>
        </form>
        <small>بيانات دخول QUREO تُحفظ مشفرة لتسليمها إلى عامل التنفيذ.</small>
        <br><br>
        <a href="/dashboard">العودة</a>
    </div>
    """)


# =====================================
# تحديث حالة العملية
# =====================================

def update_job(job_id, status, message):
    with db() as con:
        con.execute("""
            UPDATE jobs SET status=?, message=?
            WHERE id=?
        """, (status, message, job_id))


# =====================================
# استرداد الرصيد عند الفشل
# =====================================

def fail_job_and_refund(job_id):
    with db() as con:
        job = con.execute("""
            SELECT user_id, charged_credits, refunded
            FROM jobs WHERE id=?
        """, (job_id,)).fetchone()

        if not job:
            return

        if not job["refunded"]:
            con.execute("""
                UPDATE users
                SET credits=credits+?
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


# =====================================
# لوحة الإدارة
# =====================================

@app.route("/admin")
@admin_required
def admin():
    with db() as con:
        users = con.execute("""
            SELECT id, username, credits, is_admin, is_active
            FROM users ORDER BY id DESC
        """).fetchall()

        jobs = con.execute("""
            SELECT jobs.*, users.username
            FROM jobs
            LEFT JOIN users ON users.id=jobs.user_id
            ORDER BY created_at DESC
            LIMIT 100
        """).fetchall()

    user_html = ""

    for user in users:
        active_text = "مفعل" if user["is_active"] else "موقوف"

        user_html += f"""
        <div class="card">
            <b>{esc(user['username'])}</b><br>
            الرصيد: {user['credits']} نقطة<br>
            الحالة: {active_text}

            <form method="post" action="/admin/credits">
                {csrf_input()}
                <input type="hidden" name="user_id"
                       value="{user['id']}">
                <input type="number" name="amount"
                       placeholder="تعديل الرصيد (+ أو -)" required>
                <button>تعديل الرصيد</button>
            </form>

            <form method="post" action="/admin/activate">
                {csrf_input()}
                <input type="hidden" name="user_id"
                       value="{user['id']}">
                <input type="hidden" name="active"
                       value="{0 if user['is_active'] else 1}">
                <button class="danger">
                    {"إيقاف الحساب" if user['is_active'] else "تفعيل الحساب"}
                </button>
            </form>
        </div>
        """

    job_html = ""

    for job in jobs:
        job_html += f"""
        <div class="card">
            <b>العملية:</b> {esc(job['id'])}<br>
            <b>المستخدم:</b> {esc(job['username'])}<br>
            <b>الحالة:</b> {esc(job['status'])}<br>
            <b>التفاصيل:</b> {esc(job['message'])}<br>
            <b>التكلفة:</b> {job['charged_credits']} نقطة
        </div>
        """

    price = get_job_price()

    return page(f"""
    <div class="card">
        <h2>لوحة الإدارة</h2>
        <a href="/dashboard">العودة للرئيسية</a>
    </div>

    <div class="card">
        <h3>سعر العملية</h3>
        <p>السعر الحالي: {price} نقطة</p>
        <form method="post" action="/admin/price">
            {csrf_input()}
            <input type="number" name="price"
                   min="0" placeholder="السعر الجديد" required>
            <button>حفظ السعر</button>
        </form>
    </div>

    <h3>المستخدمون</h3>
    {user_html or '<div class="card">لا يوجد مستخدمون.</div>'}

    <h3>آخر 100 عملية</h3>
    {job_html or '<div class="card">لا توجد عمليات.</div>'}
    """)


# =====================================
# تعديل رصيد مستخدم
# =====================================

@app.route("/admin/credits", methods=["POST"])
@admin_required
def admin_credits():
    try:
        user_id = int(request.form.get("user_id", ""))
        amount = int(request.form.get("amount", ""))
    except ValueError:
        flash("القيم المدخلة غير صحيحة.")
        return redirect(url_for("admin"))

    if amount == 0 or abs(amount) > 1000000:
        flash("قيمة تعديل الرصيد غير مقبولة.")
        return redirect(url_for("admin"))

    with db() as con:
        con.execute("""
            UPDATE users
            SET credits=CASE
                WHEN credits+? < 0 THEN 0
                ELSE credits+?
            END
            WHERE id=? AND is_admin=0
        """, (amount, amount, user_id))

    flash("تم تنفيذ تعديل الرصيد.")
    return redirect(url_for("admin"))


# =====================================
# إيقاف أو تفعيل حساب
# =====================================

@app.route("/admin/activate", methods=["POST"])
@admin_required
def admin_activate():
    try:
        user_id = int(request.form.get("user_id", ""))
        active = int(request.form.get("active", ""))
    except ValueError:
        flash("بيانات غير صحيحة.")
        return redirect(url_for("admin"))

    if active not in (0, 1):
        flash("قيمة الحالة غير صحيحة.")
        return redirect(url_for("admin"))

    with db() as con:
        con.execute("""
            UPDATE users
            SET is_active=?
            WHERE id=? AND is_admin=0
        """, (active, user_id))

    flash("تم تحديث حالة الحساب.")
    return redirect(url_for("admin"))


# =====================================
# تغيير سعر العملية
# =====================================

@app.route("/admin/price", methods=["POST"])
@admin_required
def admin_price():
    try:
        price = int(request.form.get("price", ""))
    except ValueError:
        flash("السعر غير صحيح.")
        return redirect(url_for("admin"))

    if price < 0 or price > 1000000:
        flash("السعر خارج النطاق المسموح.")
        return redirect(url_for("admin"))

    with db() as con:
        con.execute("""
            INSERT INTO settings(key, value)
            VALUES ('job_price', ?)
            ON CONFLICT(key)
            DO UPDATE SET value=excluded.value
        """, (str(price),))

    flash("تم حفظ سعر العملية.")
    return redirect(url_for("admin"))


# =====================================
# تسجيل الخروج
# =====================================

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("home"))


# =====================================
# تشغيل التطبيق
# =====================================

if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 5000))
    )
