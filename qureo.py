# -*- coding: utf-8 -*-
"""
Qureo client (v3) — المسارات الحقيقية للمنصة.

الخريطة دي اتطلعت من ملفات HAR حقيقية من المتصفح (تسجيل دخول + فتح كورس +
إجابة أسئلة)، وكل المسارات اتأكدت من كود الواجهة نفسه:

  الدخول      POST  https://me-portal.qureo.education/oauth2/password-login
                    body: {"student_id": "...", "password": "..."}
  بياناتي    GET   /api/study/students/me
  كورساتي    GET   /api/study/students/courses
  تفاصيل     GET   /api/study/courses/{course_id}
  قسم         GET   /api/study/sections/{section_id}
  فصولي      GET   /api/study/students/sections/{section_id}/chapters
  فصل         GET   /api/study/chapters/{chapter_id}
  دروس الفصل GET   /api/study/students/chapters/{chapter_id}/lectures
  درس         GET   /api/study/lectures/{lecture_id}     ← فيه الإجابات (model_answer)
  بدء درس    PUT   /api/study/students/lectures/{lecture_id}
  إنهاء درس  PUT   /api/study/students/lectures/{lecture_id}/complete
  اختبار     GET/PUT /api/study/students/chapters/{chapter_id}/test
  إجابة اختيار PUT /api/study/students/{test|review}-questions/{qid}/answer/choice
  إجابة كود  PUT   /api/study/students/{test|review}-questions/{qid}/answer/description

مفيش أي اختراق هنا: نفس الطلبات اللي المتصفح بيعملها بالظبط، بس من كود.
ملاحظة مهمة: المنصة محجوبة جغرافياً (CloudFront) على مصر بس، فأي تشغيل
لازم يعدي من IP مصري.
"""
import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

BASE_URL = "https://me-tp.qureo.education"
PORTAL_URL = "https://me-portal.qureo.education"
API = "/api/study"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

HERE = os.path.dirname(os.path.abspath(__file__))
API_MAP_PATH = os.path.join(HERE, "api_map.json")

# المفاتيح القديمة (متوافقة مع النسخة اللي فاتت) + الجديدة
API_KEYS = ("login", "userinfo", "me", "courses", "course", "section",
            "chapters", "chapter", "lectures", "lecture", "complete_lecture",
            "test", "answer_choice", "answer_description", "test_result")


# ------------------------------------------------------------------ errors
class PlatformBlocked(Exception):
    """المنصة رفضت السيرفر (حجب بلد / CloudFront)."""


class NetworkError(Exception):
    """مفيش اتصال أصلاً (بروكسي واقع، DNS، تايم أوت)."""


class LoginFailed(Exception):
    """كود الطالب أو الباسورد غلط."""


class ApiMissing(Exception):
    """مسار مطلوب مش موجود في الكلاينت (خطأ برمجي نادر)."""


class NotFound(Exception):
    """المنصة رجّعت 404 (العنصر مش موجود / مش مفتوح للطالب)."""


class ApiError(Exception):
    """المنصة رفضت الطلب (4xx/5xx) — الطلب ما اتنفذش.

    بنرفع الاستثناء ده بدل ما نرجّع dict فاضي، عشان محدش في الكود
    يحسب العملية ناجحة وهي مرفوضة.
    """

    def __init__(self, what, status, body=""):
        self.what = what
        self.status = status
        self.body = (body or "")[:400]
        self.data = {}
        try:
            parsed = json.loads(body or "{}")
            if isinstance(parsed, dict):
                self.data = parsed
        except Exception:
            self.data = {}
        super(ApiError, self).__init__("%s -> HTTP %s %s" % (what, status, self.body))

    def flag(self, name):
        """أعلام الأخطاء اللي المنصة بترجّعها في البودي (already_answered …)."""
        return bool(self.data.get(name))


# ------------------------------------------------------------------ helpers
SCHEME_RE = re.compile(r"^(https?|socks5h?|socks4)://", re.I)
HOSTPORT_RE = re.compile(r"^[A-Za-z0-9._\-]+:\d{2,5}$")


def parse_proxies(raw):
    """بيقبل بروكسي واحد أو أكتر مفصولين بفاصلة/سطر جديد/مسافة."""
    out = []
    for chunk in re.split(r"[\s,;]+", str(raw or "")):
        chunk = chunk.strip().strip('"\'')
        if not chunk or "=" in chunk:
            continue
        if SCHEME_RE.match(chunk):
            norm = chunk
        elif HOSTPORT_RE.match(chunk):
            norm = "http://" + chunk
        else:
            continue
        if norm not in out:
            out.append(norm)
    return out


# ------------------------------------------------------------------ بركة البروكسي
# قاعدة v8 — «أي حد من أي بلد»:
#   المنصة (CloudFront) بترفض أي IP بره مصر. الـ IP اللي المنصة بتشوفه هو
#   IP البروكسي بتاع السيرفر — **مش IP المستخدم**. يعني المستخدم في أي بلد،
#   وحتى لو فاتح VPN، البوت شغال عنده عادي؛ المهم الخروج بتاعنا يبقى مصري.
#   عشان كده مفيش «اتصال مباشر» خالص: لو مفيش بروكسي شغال، الحل بيوقف
#   بأدب ويرجّع الرصيد، ومش بنحاول نخرج من شبكة السيرفر نفسها.
#
# الكاش ده بيخلّي الفحص رخيص: البروكسي الشغال بنثق فيه 5 دقايق،
# واللي واقع بنستبعده دقيقتين — بدل ما نستناه في كل عملية.
PROBE_TIMEOUT = 8
HEALTH_OK_TTL = 300
HEALTH_BAD_TTL = 120

_health = {}
_health_lock = threading.Lock()


def _health_get(proxy):
    with _health_lock:
        h = _health.get(proxy)
    if not h:
        return None
    ttl = HEALTH_OK_TTL if h.get("ok") else HEALTH_BAD_TTL
    if time.time() - h.get("at", 0) > ttl:
        return None
    return dict(h)


def _health_set(proxy, info):
    info = dict(info or {})
    info["at"] = time.time()
    info["proxy"] = proxy
    with _health_lock:
        _health[proxy] = info
    return dict(info)


def forget_health(proxy=None):
    """يمسح الكاش (بروكسي واحد، أو الكل لو محددتش)."""
    with _health_lock:
        if proxy is None:
            _health.clear()
        else:
            _health.pop(proxy, None)


def probe_proxy(proxy, timeout=PROBE_TIMEOUT, use_cache=True):
    """حالة بروكسي واحد (بالكاش). مستحيل ترمي استثناء."""
    if use_cache:
        h = _health_get(proxy)
        if h is not None:
            return h
    try:
        info = QureoClient(proxy=proxy, timeout=timeout).probe()
    except Exception as e:                      # أي مفاجأة = بروكسي واقع
        info = {"ok": False, "status": 0, "kind": "network", "detail": str(e)[:200]}
    return _health_set(proxy, info)


def check_proxies(proxies, timeout=PROBE_TIMEOUT, use_cache=True):
    """بيفحص كل البروكسيات في نفس الوقت → {proxy: info}.

    التتابع كان بيخلي 5 بروكسيات واقعة = انتظار دقايق؛ بالتوازي = فحص واحد.
    """
    uniq = list(dict.fromkeys([p for p in (proxies or []) if p]))
    if not uniq:
        return {}
    if len(uniq) == 1:
        return {uniq[0]: probe_proxy(uniq[0], timeout=timeout, use_cache=use_cache)}
    out = {}
    with ThreadPoolExecutor(max_workers=min(8, len(uniq))) as ex:
        futs = {ex.submit(probe_proxy, p, timeout, use_cache): p for p in uniq}
        for fut, p in futs.items():
            try:
                out[p] = fut.result()
            except Exception as e:
                out[p] = {"ok": False, "status": 0, "kind": "network",
                          "detail": str(e)[:200], "proxy": p}
    return out


def sticky_proxy(uid, proxies):
    """كل مستخدم ليه بروكسي ثابت — جلسته تبقى طبيعية ومش بتتنقّل مع كل طلب."""
    uniq = [p for p in (proxies or []) if p]
    if not uniq:
        return None
    h = hashlib.sha1(str(uid or 0).encode("utf-8")).digest()
    return uniq[h[0] % len(uniq)]


def pick_proxy(proxies, prefer=None, timeout=PROBE_TIMEOUT):
    """أول بروكسي شغال: المفضل الأول (كاش فوري)، وبعدين الباقي بالتوازي.

    بيرجع (proxy|None, info, tried).
    """
    uniq = list(dict.fromkeys([p for p in (proxies or []) if p]))
    if not uniq:
        return None, {"ok": False, "status": 0, "kind": "no_proxy"}, []

    order = ([prefer] if prefer in uniq else []) + [p for p in uniq if p != prefer]
    tried = []
    info = probe_proxy(order[0], timeout=timeout)
    tried.append((order[0], info))
    if info.get("ok"):
        return order[0], info, tried

    rest = order[1:]
    if rest:
        res = check_proxies(rest, timeout=timeout)
        for p in rest:
            i = res.get(p) or {"ok": False, "status": 0, "kind": "network"}
            tried.append((p, i))
            if i.get("ok"):
                return p, i, tried

    return None, tried[-1][1], tried


def health_snapshot(proxies=None):
    """حالة البروكسيات من الكاش — للوحة التحكم والمراقبة."""
    uniq = list(dict.fromkeys([p for p in (proxies or []) if p]))
    ok, bad, unknown = [], [], []
    for p in uniq:
        h = _health_get(p)
        if h is None:
            unknown.append(p)
        elif h.get("ok"):
            ok.append(p)
        else:
            bad.append(p)
    return {"ok": ok, "bad": bad, "unknown": unknown, "total": len(uniq)}


def _absolute(url):
    if not url:
        return url
    if url.startswith("http://") or url.startswith("https://"):
        return url
    return BASE_URL + (url if url.startswith("/") else "/" + url)


def load_api_map(path=None):
    path = path or API_MAP_PATH
    data = {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f) or {}
    except Exception:
        data = {}
    return {k: (_absolute(data.get(k)) if data.get(k) else None) for k in API_KEYS}


def save_api_map(mapping, path=None):
    path = path or API_MAP_PATH
    clean = {k: (mapping.get(k) or None) for k in API_KEYS}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(clean, f, ensure_ascii=False, indent=2)
    return path


def exit_info(proxy=None, timeout=15):
    """بلد و IP الخروج اللي الطلبات طالعة منه. بيرجع {} لو فشل."""
    try:
        r = requests.get(
            "https://ipinfo.io/json",
            headers={"User-Agent": UA},
            proxies={"http": proxy, "https": proxy} if proxy else None,
            timeout=timeout,
        )
        d = r.json() or {}
        return {"ip": d.get("ip"), "country": d.get("country"),
                "org": d.get("org")}
    except Exception:
        return {}


# ------------------------------------------------------------------ client
class QureoClient:
    def __init__(self, proxy=None, timeout=30, api_map=None):
        self.timeout = timeout
        self.proxy = (proxy or "").strip() or None
        self.api = api_map if api_map is not None else load_api_map()
        self.student = None
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "ar,en-US;q=0.9,en;q=0.8",
            "Origin": BASE_URL,
            "Referer": BASE_URL + "/",
        })
        if self.proxy:
            self.s.proxies = {"http": self.proxy, "https": self.proxy}

    # -- low level -----------------------------------------------------
    def _req(self, method, url, **kw):
        kw.setdefault("timeout", self.timeout)
        try:
            return self.s.request(method, _absolute(url), **kw)
        except requests.RequestException as e:
            raise NetworkError(str(e)[:300])

    def _json(self, r):
        try:
            return r.json()
        except Exception:
            return {"raw": (r.text or "")[:1000]}

    def probe(self):
        """يفحص هل المنصة متاحة من السيرفر/البروكسي ده ولا لأ."""
        try:
            r = self._req("GET", "/", allow_redirects=True)
        except NetworkError as e:
            return {"ok": False, "status": 0, "kind": "network",
                    "detail": str(e), "proxy": self.proxy}
        body = (r.text or "")[:4000]
        if r.status_code in (403, 451) or "block access from your country" in body:
            return {"ok": False, "status": r.status_code, "kind": "country_block",
                    "detail": "CloudFront country block", "proxy": self.proxy}
        if r.status_code >= 400:
            return {"ok": False, "status": r.status_code, "kind": "http",
                    "detail": body[:200], "proxy": self.proxy}
        return {"ok": True, "status": r.status_code, "kind": "ok",
                "detail": "", "proxy": self.proxy}

    # -- auth ----------------------------------------------------------
    def login(self, student_id, password):
        """دخول بكود الطالب + الباسورد (نفس اللي الواجهة بتبعته)."""
        payload = {"student_id": str(student_id).strip(), "password": str(password)}
        r = self._req(
            "POST", PORTAL_URL + "/oauth2/password-login",
            json=payload, allow_redirects=False,
            headers={"Origin": PORTAL_URL,
                     "Referer": PORTAL_URL + "/login",
                     "Content-Type": "application/json"},
        )
        if r.status_code in (400, 401, 403, 422):
            raise LoginFailed("HTTP %s: %s" % (r.status_code, (r.text or "")[:200]))
        if r.status_code >= 500:
            raise NetworkError("HTTP %s" % r.status_code)

        # تثبيت الجلسة على دومين التطبيق (نفس اللي المتصفح بيعمله)
        try:
            self.me()
        except Exception:
            pass
        info = {}
        try:
            rr = self._req("GET", PORTAL_URL + "/oauth2/userinfo",
                           headers={"Referer": PORTAL_URL + "/"})
            if rr.ok:
                info = self._json(rr)
        except Exception:
            pass
        self.student = info or {}
        return self.student

    # -- GETs ----------------------------------------------------------
    def me(self):
        r = self._req("GET", API + "/students/me")
        if r.status_code == 401 or r.status_code == 403:
            raise LoginFailed("students/me -> %s" % r.status_code)
        r.raise_for_status()
        return self._json(r)

    def courses(self):
        r = self._req("GET", API + "/students/courses")
        r.raise_for_status()
        return self._json(r)

    def course(self, course_id):
        r = self._req("GET", API + "/courses/%s" % course_id)
        r.raise_for_status()
        return self._json(r)

    def section(self, section_id):
        r = self._req("GET", API + "/sections/%s" % section_id)
        r.raise_for_status()
        return self._json(r)

    def chapters(self, section_id):
        """فصول القسم مع تقدّم الطالب (completed_at / diamond)."""
        r = self._req("GET", API + "/students/sections/%s/chapters" % section_id)
        r.raise_for_status()
        return self._json(r)

    def chapter(self, chapter_id):
        r = self._req("GET", API + "/chapters/%s" % chapter_id)
        r.raise_for_status()
        return self._json(r)

    def lectures(self, chapter_id):
        r = self._req("GET", API + "/students/chapters/%s/lectures" % chapter_id)
        r.raise_for_status()
        return self._json(r)

    def lecture(self, lecture_id):
        """الدرس كامل — وجواه إجابات الأسئلة (model_answer)."""
        r = self._req("GET", API + "/lectures/%s" % lecture_id)
        if r.status_code == 404:
            raise NotFound("lecture %s" % lecture_id)
        r.raise_for_status()
        return self._json(r)

    # -- writes --------------------------------------------------------
    def start_lecture(self, lecture_id):
        """بيسجّل بداية الدرس. الاستثناء هنا مش قاتل، بس بنرجّع الرد."""
        r = self._req("PUT", API + "/students/lectures/%s" % lecture_id, json={})
        return r

    def save_talk(self, talk_id, payload):
        r = self._req("PUT", API + "/students/lecture-talks/%s" % talk_id,
                      data=json.dumps(payload), headers={"Content-Type": "application/json"})
        return r

    def complete_lecture(self, lecture_id):
        r = self._req("PUT", API + "/students/lectures/%s/complete" % lecture_id, json={})
        return r

    def format_code(self, course_id, code, lang):
        """فحص/تنسيق الكود (نفس زرار التشغيل في المحرر)."""
        r = self._req("POST", API + "/students/courses/%s/format" % course_id,
                      json={"code": code, "lang": lang})
        return self._json(r)

    # -- اختبار الفصل (test / review) ----------------------------------
    def test_status(self, chapter_id):
        r = self._req("GET", API + "/students/chapters/%s/test" % chapter_id)
        self._raise_for(r, "test status %s" % chapter_id)
        return self._json(r)

    def start_test(self, chapter_id):
        """بدء الاختبار. 400 مع last_lecture_not_completed = فصل مش جاهز."""
        r = self._req("PUT", API + "/students/chapters/%s/test" % chapter_id, json={})
        return r

    def test_result(self, chapter_id):
        r = self._req("GET", API + "/students/chapters/%s/test/result" % chapter_id)
        self._raise_for(r, "test result %s" % chapter_id)
        return self._json(r)

    def _raise_for(self, r, what):
        """أي رد >= 400 يتحوّل استثناء — مفيش 'نجاح' وهمي."""
        if r.status_code == 404:
            raise NotFound(what)
        if r.status_code >= 400:
            raise ApiError(what, r.status_code, getattr(r, "text", ""))
        return r

    def answer_choice(self, question_id, choice_id, review=False):
        """إجابة سؤال اختيار — payload واحد بس: {"choice_id": id}.

        (ده بالظبط اللي الواجهة بتبعته: choice_id. مفيش أي محاولة بصيغ
        تانية، لأن كل محاولة زيادة = محاولة غلط محسوبة على الطالب.)
        """
        kind = "review" if review else "test"
        url = API + "/students/%s-questions/%s/answer/choice" % (kind, question_id)
        r = self._req("PUT", url, json={"choice_id": choice_id})
        self._raise_for(r, "answer/choice %s" % question_id)
        return self._json(r)

    def answer_description(self, question_id, code, review=False):
        """إجابة سؤال كود — payload واحد بس: {"answer_code": code}."""
        kind = "review" if review else "test"
        url = API + "/students/%s-questions/%s/answer/description" % (kind, question_id)
        r = self._req("PUT", url, json={"answer_code": code})
        self._raise_for(r, "answer/description %s" % question_id)
        return self._json(r)

    # -- توافق مع النسخة القديمة ---------------------------------------
    def get(self, key, **params):
        if not self.api.get(key):
            raise ApiMissing(key)
        return self._req("GET", self.api[key], params=params or None)

    def post(self, key, payload):
        if not self.api.get(key):
            raise ApiMissing(key)
        return self._req("POST", self.api[key], json=payload)

    def questions(self, chapter_id):
        """كل أسئلة الفصل من دروسه (مع الإجابة الصحيحة)."""
        out = []
        for lec in (self.chapter(chapter_id).get("lectures") or []):
            try:
                data = self.lecture(lec.get("id"))
            except Exception:
                continue
            out.extend(extract_questions(data))
        return out

    def submit(self, question_id, answer):
        """الإجابة بتتحقق في المتصفح، والسيرفر بيسجل الإنجاز بس."""
        return {"ok": True, "question": question_id}


# ------------------------------------------------------------------ parsing
TAG_RE = re.compile(r"\[\[/?(?:bdi|code|copy|inlineCode)\]\]")


def clean_text(text):
    return TAG_RE.sub("", text or "").strip()


def _fill(code, placeholders):
    """بيركّب الكود النهائي: بيحط إجابة كل فراغ في مكانه."""
    out = code or ""
    for ph in (placeholders or []):
        name = ph.get("name")
        val = ph.get("model_answer") or ph.get("alternative_code") or ""
        if name:
            out = out.replace(name, val)
    return out


def extract_questions(lecture_json):
    """
    يطلع من رد الدرس كل سؤال مع الإجابة النموذجية بتاعته.

    بيرجع list من dicts:
      {lecture_id, question_id, no, text, lang, answer, editor_type}
    """
    out = []
    data = lecture_json or {}
    lecture_id = (data.get("lecture") or {}).get("id")
    for talk in (data.get("talks") or []):
        body = talk.get("body") or {}
        question = body.get("question") or {}
        codes = body.get("codes") or []
        if not question and not codes:
            continue
        for code in codes:
            answer = (code.get("model_answer") or "").strip()
            editor_type = body.get("editor_type") or ("part" if code.get("placeholders") else "code")
            if editor_type == "part" and code.get("placeholders"):
                assembled = _fill(code.get("code"), code.get("placeholders"))
                if assembled.strip():
                    answer = assembled
            out.append({
                "lecture_id": lecture_id,
                "question_id": question.get("no") or talk.get("id"),
                "no": question.get("no"),
                "text": clean_text(question.get("text")),
                "lang": code.get("lang") or "python",
                "answer": answer,
                "editor_type": editor_type,
                "guide": clean_text(body.get("guide")),
            })
    # شيل أي سؤال من غير إجابة (مش هنقدر نحله من غير تخمين)
    return [q for q in out if q.get("answer")]


# ------------------------------------------------------------------ diagnose
def diagnose(proxy_raw=""):
    """تقرير كامل: السيرفر على طول + كل بروكسي متسجل (بالتوازي)."""
    report = {"direct": None, "proxies": [], "health": None}

    direct = QureoClient(proxy=None, timeout=PROBE_TIMEOUT).probe()
    info = exit_info(None, timeout=10)
    direct["country"] = info.get("country") or "?"
    direct["ip"] = info.get("ip") or "?"
    direct["org"] = info.get("org") or "?"
    direct["proxy"] = None
    report["direct"] = direct

    proxies = parse_proxies(proxy_raw)
    report["health"] = health_snapshot(proxies)
    if not proxies:
        return report

    # الفحص + بلد الخروج لكل بروكسي في نفس الوقت (كان تتابع = دقايق مع 5 بروكسيات)
    with ThreadPoolExecutor(max_workers=min(8, len(proxies))) as ex:
        futs = {ex.submit(probe_proxy, p, PROBE_TIMEOUT, False): p for p in proxies}
        infos = {p: f.result() for f, p in futs.items()}
        futs2 = {ex.submit(exit_info, p, 10): p for p in proxies}
        exits = {p: f.result() for f, p in futs2.items()}

    for p in proxies:
        res = dict(infos.get(p) or {})
        info = exits.get(p) or {}
        res["country"] = info.get("country") or "?"
        res["ip"] = info.get("ip") or "?"
        res["org"] = info.get("org") or "?"
        res["proxy"] = p
        report["proxies"].append(res)

    return report


def status_text(proxy=None):
    p = QureoClient(proxy=proxy).probe()
    return p["ok"], (p["status"] or 0)


# ------------------------------------------------------------------ screenshot
def grab_screenshot(url, out_path, proxy=None, timeout=45):
    """صورة حقيقية من الصفحة بمتصفح فعلي. None لو المتصفح مش متاح/الصفحة مش فتحت."""
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return None

    launch = {
        "headless": True,
        "args": ["--no-sandbox", "--disable-dev-shm-usage",
                 "--disable-blink-features=AutomationControlled"],
    }
    if proxy:
        launch["proxy"] = {"server": proxy}
    browser = None
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(**launch)
            ctx = browser.new_context(
                viewport={"width": 1280, "height": 800},
                locale="ar-EG",
                user_agent=UA,
            )
            page = ctx.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
            page.wait_for_timeout(2500)
            page.screenshot(path=out_path, full_page=False)
            return out_path
    except Exception:
        return None
    finally:
        try:
            if browser is not None:
                browser.close()
        except Exception:
            pass
