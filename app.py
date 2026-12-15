import os
import sqlite3
import threading
import uuid
from datetime import datetime
from functools import wraps

from flask import (
    Flask, request, redirect, url_for,
    session, render_template_string, flash
)
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-this-secret-key")

DB = os.environ.get("DATABASE_PATH", "qureo.db")
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")

jobs_lock = threading.Lock()


def db():
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def setup():
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL,
                credits INTEGER DEFAULT 0,
                is_admin INTEGER DEFAULT 0
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                user_id INTEGER,
                status TEXT,
                message TEXT,
                created_at TEXT
            )
        """)
        if ADMIN_PASSWORD:
            exists = con.execute(
                "SELECT id FROM users WHERE username=?",
                (ADMIN_USERNAME,)
            ).fetchone()
            if not exists:
                con.execute(
                    """INSERT INTO users
                    (username,password,credits,is_admin)
                    VALUES (?,?,0,1)""",
                    (ADMIN_USERNAME, generate_password_hash(ADMIN_PASSWORD))
                )


setup()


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
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapper


PAGE = """
<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kiro Solver</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#0b1020;color:white;font-family:Arial;padding:20px}
main{max-width:650px;margin:35px auto}
.card{background:#151e33;padding:22px;border-radius:18px;margin:15px 0}
h1{color:#54d6ff}
input,button{width:100%;padding:14px;margin:8px 0;border:0;border-radius:10px;font-size:16px}
input{background:#26334d;color:white}
button{background:#16b8d4;color:#06111c;font-weight:bold}
a{color:#54d6ff}
small{color:#aab8d0}
</style>
</head>
<body>
<main>
<h1>♛ KIRO SOLVER</h1>
{% with messages = get_flashed_messages() %}
{% for m in messages %}<div class="card">{{m}}</div>{% endfor %}
{% endwith %}
{{ content|safe }}
</main>
</body>
</html>
"""


def page(content):
    return render_template_string(PAGE, content=content)


@app.route("/")
def home():
    if "user_id" in session:
        return redirect(url_for("dashboard"))
    return page("""
    <div class="card">
    <h2>مرحباً بك في Kiro Solver</h2>
    <p>منصة إدارة عمليات الحل.</p>
    <a href="/login">تسجيل الدخول</a>
    <br><br>
    <a href="/register">إنشاء حساب</a>
    </div>
    """)


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        if len(username) < 3 or len(password) < 6:
            flash("اسم المستخدم 3 أحرف على الأقل وكلمة المرور 6 أحرف.")
            return redirect(url_for("register"))

        try:
            with db() as con:
                con.execute(
                    "INSERT INTO users(username,password) VALUES(?,?)",
                    (username, generate_password_hash(password))
                )
            flash("تم إنشاء الحساب. سجل الدخول الآن.")
            return redirect(url_for("login"))
        except sqlite3.IntegrityError:
            flash("اسم المستخدم مستخدم بالفعل.")

    return page("""
    <div class="card">
    <h2>إنشاء حساب</h2>
    <form method="post">
    <input name="username" placeholder="اسم المستخدم" required>
    <input name="password" type="password" placeholder="كلمة المرور" required>
    <button>إنشاء الحساب</button>
    </form>
    <a href="/login">لديك حساب؟ تسجيل الدخول</a>
    </div>
    """)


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

        if user and check_password_hash(user["password"], password):
            session.clear()
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            session["is_admin"] = bool(user["is_admin"])
            return redirect(url_for("dashboard"))

        flash("بيانات الدخول غير صحيحة.")

    return page("""
    <div class="card">
    <h2>تسجيل الدخول</h2>
    <form method="post">
    <input name="username" placeholder="اسم المستخدم" required>
    <input name="password" type="password" placeholder="كلمة المرور" required>
    <button>دخول</button>
    </form>
    <a href="/register">إنشاء حساب جديد</a>
    </div>
    """)


@app.route("/dashboard")
@login_required
def dashboard():
    with db() as con:
        user = con.execute(
            "SELECT * FROM users WHERE id=?",
            (session["user_id"],)
        ).fetchone()
        jobs = con.execute(
            "SELECT * FROM jobs WHERE user_id=? ORDER BY created_at DESC",
            (session["user_id"],)
        ).fetchall()

    items = "".join(
        f"<div class='card'><b>العملية:</b> {j['id']}<br>"
        f"<b>الحالة:</b> {j['status']}<br>"
        f"{j['message'] or ''}</div>"
        for j in jobs
    )

    return page(f"""
    <div class="card">
    <h2>أهلاً {user['username']}</h2>
    <p>رصيدك: {user['credits']} نقطة</p>
    <a href="/new-job">بدء عملية جديدة</a><br><br>
    {"<a href='/admin'>لوحة الإدارة</a><br><br>" if user['is_admin'] else ""}
    <a href="/logout">تسجيل الخروج</a>
    </div>
    <h3>عملياتك السابقة</h3>
    {items or "<div class='card'>لا توجد عمليات حتى الآن.</div>"}
    """)


@app.route("/new-job", methods=["GET", "POST"])
@login_required
def new_job():
    if request.method == "POST":
        student_id = request.form.get("student_id", "").strip()
        student_password = request.form.get("student_password", "")

        if not student_id or not student_password:
            flash("أدخل بيانات حسابك.")
            return redirect(url_for("new_job"))

        job_id = str(uuid.uuid4())[:8]

        with db() as con:
            con.execute(
                """INSERT INTO jobs
                (id,user_id,status,message,created_at)
                VALUES (?,?,?,?,?)""",
                (job_id, session["user_id"], "queued",
                 "تم استلام الطلب.", datetime.utcnow().isoformat())
            )

        threading.Thread(
            target=run_solver,
            args=(job_id, student_id, student_password),
            daemon=True
        ).start()

        flash("تم إرسال العملية.")
        return redirect(url_for("dashboard"))

    return page("""
    <div class="card">
    <h2>عملية حل جديدة</h2>
    <form method="post">
    <input name="student_id" placeholder="رقم الطالب" required>
    <input name="student_password" type="password"
    placeholder="كلمة مرور المنصة" required>
    <button>بدء العملية</button>
    </form>
    <small>لا تشارك بيانات حسابك مع أي شخص.</small>
    </div>
    """)


def update_job(job_id, status, message):
    with db() as con:
        con.execute(
            "UPDATE jobs SET status=?,message=? WHERE id=?",
            (status, message, job_id)
        )


def run_solver(job_id, student_id, student_password):
    try:
        import qureo
        import solver

        update_job(job_id, "running", "جاري تسجيل الدخول.")

        proxy = os.environ.get("QUREO_PROXY")
        client = qureo.QureoClient(proxy=proxy, timeout=35)
        client.login(student_id, student_password)

        update_job(job_id, "running", "تم تسجيل الدخول. جاري بدء الحل.")

        reporter = solver.solve_all_courses(client)

        details = "اكتملت العملية."
        if hasattr(reporter, "stats"):
            details += " " + str(reporter.stats)

        update_job(job_id, "completed", details)

    except Exception as error:
        update_job(job_id, "failed", "فشلت العملية: " + str(error))


@app.route("/admin")
@admin_required
def admin():
    with db() as con:
        users = con.execute(
            "SELECT id,username,credits,is_admin FROM users ORDER BY id DESC"
        ).fetchall()
        jobs = con.execute(
            "SELECT * FROM jobs ORDER BY created_at DESC"
        ).fetchall()

    user_html = "".join(
        f"<div class='card'>{u['username']} — {u['credits']} نقطة</div>"
        for u in users
    )
    job_html = "".join(
        f"<div class='card'>{j['id']} — {j['status']} — {j['message']}</div>"
        for j in jobs
    )

    return page(f"""
    <div class="card"><h2>لوحة الإدارة</h2>
    <a href="/dashboard">العودة للرئيسية</a></div>
    <h3>المستخدمون</h3>{user_html}
    <h3>العمليات</h3>{job_html}
    """)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("home"))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
