# -*- coding: utf-8 -*-
"""QUREOBOT Web — Flask bridge to the original Qureo engine."""
import os, sqlite3, threading, time, secrets
from functools import wraps
from werkzeug.security import generate_password_hash, check_password_hash
from flask import Flask, request, jsonify, session, render_template, g
import qureo
import solver

ROOT=os.path.dirname(os.path.abspath(__file__))
DB=os.path.join(ROOT,"web.db")
app=Flask(__name__, template_folder="templates", static_folder="static")
app.secret_key=os.environ.get("WEB_SECRET") or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE","0")=="1",
                  MAX_CONTENT_LENGTH=1024*1024)
LOCK=threading.Lock()
RUNNING=set()

def db():
    if "db" not in g:
        g.db=sqlite3.connect(DB, timeout=20)
        g.db.row_factory=sqlite3.Row
    return g.db

@app.teardown_appcontext
def close_db(_=None):
    c=g.pop("db",None)
    if c: c.close()

def init_db():
    with sqlite3.connect(DB) as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(
          id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
          password_hash TEXT NOT NULL, credits INTEGER NOT NULL DEFAULT 1,
          is_admin INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS jobs(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
          student_code TEXT NOT NULL, status TEXT NOT NULL, progress TEXT NOT NULL DEFAULT '',
          result TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
        """)
        admin=os.environ.get("WEB_ADMIN_USER","").strip()
        password=os.environ.get("WEB_ADMIN_PASSWORD","")
        if admin and password:
            row=c.execute("SELECT id FROM users WHERE username=?",(admin,)).fetchone()
            if not row:
                c.execute("INSERT INTO users(username,password_hash,credits,is_admin,created_at) VALUES(?,?,?,?,?)",
                          (admin,generate_password_hash(password),999999,1,int(time.time())))

def login_required(fn):
    @wraps(fn)
    def wrapped(*a,**kw):
        if not session.get("uid"): return jsonify(error="سجّل الدخول أولاً"),401
        return fn(*a,**kw)
    return wrapped

def update_job(job_id,status=None,progress=None,result=None):
    with sqlite3.connect(DB) as c:
        fields=[]; vals=[]
        if status is not None: fields.append("status=?"); vals.append(status)
        if progress is not None: fields.append("progress=?"); vals.append(str(progress)[:3000])
        if result is not None: fields.append("result=?"); vals.append(str(result)[:5000])
        fields.append("updated_at=?"); vals.append(int(time.time())); vals.append(job_id)
        c.execute("UPDATE jobs SET "+",".join(fields)+" WHERE id=?",vals)

def worker(job_id,uid,student_code,password,course_id):
    try:
        raw=os.environ.get("QUREO_PROXIES","")
        proxies=qureo.parse_proxies(raw)
        proxy=None
        if proxies:
            proxy,info,_=qureo.pick_proxy(proxies)
            if not proxy: raise qureo.PlatformBlocked("لا يوجد اتصال مصري متاح للمنصة")
        client=qureo.QureoClient(proxy=proxy)
        probe=client.probe()
        if not probe.get("ok"): raise qureo.PlatformBlocked("تعذر الوصول للمنصة من الخادم")
        client.login(student_code,password)
        update_job(job_id,status="running",progress="تم تسجيل الدخول بنجاح، بدأ فحص الكورسات…")
        def say(msg): update_job(job_id,progress=msg)
        if course_id:
            report=solver.solve_syllabus(client,course_id=course_id,say=say)
        else:
            report=solver.solve_all_courses(client,say=say)
        stats=report.stats
        summary=("انتهت العملية\n"
                 f"الفصول المكتملة: {stats.get('chapters_done',0)}\n"
                 f"الفصول الناقصة: {stats.get('chapters_partial',0)}\n"
                 f"الدروس المسجلة: {stats.get('lectures_done',0)}\n"
                 f"الأسئلة: {stats.get('questions',0)}\n"
                 f"الاختبارات المرسلة: {stats.get('test_answered',0)}\n"
                 f"الأسئلة المتخطاة: {stats.get('test_skipped',0)}")
        update_job(job_id,status="done",progress="اكتملت العملية",result=summary)
    except qureo.LoginFailed:
        update_job(job_id,status="failed",progress="فشل تسجيل الدخول",result="كود الطالب أو كلمة المرور غير صحيحة.")
        with sqlite3.connect(DB) as c: c.execute("UPDATE users SET credits=credits+1 WHERE id=?",(uid,))
    except Exception as e:
        update_job(job_id,status="failed",progress="توقفت العملية",result=("تعذر إكمال الحل: "+str(e))[:1200])
        with sqlite3.connect(DB) as c: c.execute("UPDATE users SET credits=credits+1 WHERE id=?",(uid,))
    finally:
        with LOCK: RUNNING.discard(uid)

@app.get("/")
def home(): return render_template("index.html")

@app.post("/api/register")
def register():
    data=request.get_json(silent=True) or {}
    u=str(data.get("username","")).strip().lower()
    p=str(data.get("password",""))
    if len(u)<3 or len(p)<8: return jsonify(error="اسم المستخدم 3 أحرف على الأقل وكلمة المرور 8 أحرف."),400
    try:
        with sqlite3.connect(DB) as c:
            cur=c.execute("INSERT INTO users(username,password_hash,created_at) VALUES(?,?,?)",
                          (u,generate_password_hash(p),int(time.time())))
            session["uid"]=cur.lastrowid
        return jsonify(ok=True)
    except sqlite3.IntegrityError: return jsonify(error="اسم المستخدم مستخدم بالفعل."),409

@app.post("/api/login")
def do_login():
    data=request.get_json(silent=True) or {}
    row=db().execute("SELECT * FROM users WHERE username=?",(str(data.get("username","")).strip().lower(),)).fetchone()
    if not row or not check_password_hash(row["password_hash"],str(data.get("password",""))):
        return jsonify(error="بيانات الدخول غير صحيحة."),401
    session.clear(); session["uid"]=row["id"]
    return jsonify(ok=True)

@app.post("/api/logout")
def logout(): session.clear(); return jsonify(ok=True)

@app.get("/api/me")
@login_required
def me():
    row=db().execute("SELECT username,credits,is_admin FROM users WHERE id=?",(session["uid"],)).fetchone()
    return jsonify(dict(row))

@app.post("/api/solve")
@login_required
def start_solve():
    data=request.get_json(silent=True) or {}
    code=str(data.get("student_code","")).strip()
    password=str(data.get("student_password",""))
    course=str(data.get("course_id","")).strip() or None
    if not code or not password: return jsonify(error="اكتب كود الطالب وكلمة المرور."),400
    uid=session["uid"]
    with LOCK:
        if uid in RUNNING: return jsonify(error="لديك عملية حل قيد التشغيل بالفعل."),409
        row=db().execute("SELECT credits FROM users WHERE id=?",(uid,)).fetchone()
        if not row or row["credits"]<1: return jsonify(error="رصيدك غير كافٍ."),402
        with sqlite3.connect(DB) as c:
            cur=c.execute("INSERT INTO jobs(user_id,student_code,status,progress,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                          (uid,code,"queued","في انتظار بدء المحرك…",int(time.time()),int(time.time())))
            job_id=cur.lastrowid
            c.execute("UPDATE users SET credits=credits-1 WHERE id=?",(uid,))
        RUNNING.add(uid)
    threading.Thread(target=worker,args=(job_id,uid,code,password,course),daemon=True).start()
    return jsonify(ok=True,job_id=job_id)

@app.get("/api/jobs")
@login_required
def jobs():
    rows=db().execute("SELECT id,student_code,status,progress,result,created_at FROM jobs WHERE user_id=? ORDER BY id DESC LIMIT 30",(session["uid"],)).fetchall()
    return jsonify(jobs=[dict(r) for r in rows])

@app.get("/api/admin/users")
@login_required
def admin_users():
    me=db().execute("SELECT is_admin FROM users WHERE id=?",(session["uid"],)).fetchone()
    if not me or not me["is_admin"]: return jsonify(error="غير مصرح."),403
    rows=db().execute("SELECT id,username,credits,created_at FROM users ORDER BY id DESC LIMIT 200").fetchall()
    return jsonify(users=[dict(r) for r in rows])

@app.post("/api/admin/credits")
@login_required
def admin_credits():
    me=db().execute("SELECT is_admin FROM users WHERE id=?",(session["uid"],)).fetchone()
    if not me or not me["is_admin"]: return jsonify(error="غير مصرح."),403
    data=request.get_json(silent=True) or {}
    try: uid=int(data["user_id"]); amount=int(data["amount"])
    except Exception: return jsonify(error="بيانات غير صحيحة."),400
    if amount==0 or abs(amount)>10000: return jsonify(error="قيمة الرصيد غير مقبولة."),400
    with sqlite3.connect(DB) as c: c.execute("UPDATE users SET credits=MAX(0,credits+?) WHERE id=?",(amount,uid))
    return jsonify(ok=True)

init_db()

if __name__=="__main__":
    app.run(host="0.0.0.0",port=int(os.environ.get("PORT",5000)),debug=False)
