# -*- coding: utf-8 -*-
"""
محرك الإجابات (v4).

المشكلة اللي كانت في النسخة القديمة: متغيرات الـ AI كانت بتتقرأ من
بيئة التشغيل بس (os.environ). فلو حد كتبها في bot.env والمتغيرات مش
مصدّرة في الشِل، المحرك بيشوف None ويرجّع None — من غير أي سبب واضح.

دلوقتي الملف بيعمل حاجتين:
  1) بيقرأ bot.env و .env لوحده عند التحميل (نفس صيغة KEY=VALUE).
  2) بيراقب الملفين؛ لو اتعدّلوا والسيرفر شغّال، بيعيد القراءة أوتوماتيك
     قبل أول استخدام — يعني تعدّل bot.env وتشتغل من غير restart.

مصادر الإجابة بالترتيب:
  1) answers.json  — خريطة "نص السؤال" -> "الإجابة" (مفتاح نصي أو sha1).
  2) أي API متوافق مع OpenAI (AI_BASE_URL / AI_KEY / AI_MODEL).

لو الاتنين مش موجودين، الدالة بترجع None — والبوت بيقول الحقيقة
وما بيخصمش رصيد. مفيش أي إجابة مزيّفة.
"""
import hashlib
import json
import os
import re
import threading

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
ANSWERS_PATH = os.path.join(HERE, "answers.json")

ENV_FILES = ("bot.env", ".env")
ENV_KEYS = ("AI_BASE_URL", "AI_KEY", "AI_MODEL", "AI_TIMEOUT")

AI_BASE = ""
AI_KEY = ""
AI_MODEL = "gpt-4o-mini"
AI_TIMEOUT = 90

_env_state = {"stamp": None, "loaded": []}


# ------------------------------------------------------------------ env
def _env_paths():
    out = []
    for name in ENV_FILES:
        p = name if os.path.isabs(name) else os.path.join(HERE, name)
        if os.path.exists(p):
            out.append(p)
    return out


def _stamp(paths):
    out = []
    for p in paths:
        try:
            st = os.stat(p)
            out.append((p, st.st_mtime_ns, st.st_size))
        except OSError:
            out.append((p, None, None))
    return tuple(out)


def load_env(force=False):
    """يقرأ bot.env / .env ويحطّهم في os.environ.

    المتغير اللي موجود في البيئة بقيمة مش فاضية بيفضل له الأولوية،
    إلا لو force=True.
    """
    loaded = {}
    for path in _env_paths():
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    if line.startswith("export "):
                        line = line[7:].strip()
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if not k:
                        continue
                    if force or not os.environ.get(k):
                        os.environ[k] = v
                    loaded[k] = v
        except OSError:
            continue
    _env_state["loaded"] = sorted(loaded)
    return loaded


def _apply_env():
    global AI_BASE, AI_KEY, AI_MODEL, AI_TIMEOUT
    AI_BASE = (os.environ.get("AI_BASE_URL") or "").rstrip("/")
    AI_KEY = os.environ.get("AI_KEY") or ""
    AI_MODEL = os.environ.get("AI_MODEL") or "gpt-4o-mini"
    try:
        AI_TIMEOUT = int(os.environ.get("AI_TIMEOUT") or 90)
    except ValueError:
        AI_TIMEOUT = 90
    return bool(AI_BASE and AI_KEY)


def reload_env(force=True):
    """إعادة قراءة الإعدادات (من لوحة التحكم أو بعد تعديل bot.env)."""
    load_env(force=force)
    _env_state["stamp"] = _stamp(_env_paths())
    return _apply_env()


def _maybe_reload():
    """لو الملفات اتغيرت والسيرفر شغّال: اقراها قبل الاستخدام."""
    paths = _env_paths()
    stamp = _stamp(paths)
    if stamp != _env_state["stamp"] or (not AI_KEY and paths):
        _env_state["stamp"] = stamp
        load_env()
        _apply_env()
    return ai_available()


def env_keys():
    """أسماء المفاتيح اللي اتقرأت من الملفات (من غير أي قيم)."""
    return list(_env_state.get("loaded") or [])


load_env()
_apply_env()
_env_state["stamp"] = _stamp(_env_paths())


# ------------------------------------------------------------------ answers.json
def _norm(text):
    text = (text or "").strip().lower()
    return re.sub(r"\s+", " ", text)


def _hash(text):
    return hashlib.sha1(_norm(text).encode("utf-8")).hexdigest()[:16]


_answers_lock = threading.Lock()


def load_answers():
    try:
        with open(ANSWERS_PATH, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def save_answers(data):
    """كتابة ذرّية: ملف مؤقت + استبدال — عشان كذا مستخدم في نفس الوقت
    ما يكتبوش فوق بعض ويكسر ملف الإجابات."""
    tmp = ANSWERS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, ANSWERS_PATH)


def remember(question, answer):
    """يحفظ إجابة صح عشان المرة الجاية تبقى فورية ومجانية."""
    if not answer or not (question or "").strip():
        return False
    with _answers_lock:
        data = load_answers()
        data[_hash(question)] = answer
        data[_norm(question)] = answer
        save_answers(data)
    return True


def local_answer(question):
    with _answers_lock:
        data = load_answers()
    if not data:
        return None
    key = _norm(question)
    return data.get(key) or data.get(_hash(question))


# ------------------------------------------------------------------ AI
def ai_available():
    return bool(AI_BASE and AI_KEY)


def status():
    """حالة المحرك — للعرض في لوحة التحكم (من غير أي مفتاح)."""
    _maybe_reload()
    return {
        "ai": ai_available(),
        "model": AI_MODEL if ai_available() else None,
        "base": AI_BASE if ai_available() else None,
        "keys_file": env_keys(),
        "answers": len(load_answers()),
    }


def ai_answer(question, context=""):
    if not _maybe_reload():
        return None
    system = (
        "أنت مساعد برمجة. هتجاوب على سؤال من منصة تعليم برمجة. "
        "رجّع الكود أو الإجابة النهائية بس، من غير أي شرح ومن غير ``` ."
    )
    user = question if not context else ("السياق:\n%s\n\nالسؤال:\n%s" % (context, question))
    try:
        r = requests.post(
            AI_BASE + "/chat/completions",
            headers={"Authorization": "Bearer " + AI_KEY,
                     "Content-Type": "application/json"},
            json={
                "model": AI_MODEL,
                "temperature": 0,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}],
            },
            timeout=AI_TIMEOUT,
        )
        if r.status_code >= 400:
            return None
        data = r.json()
        out = data["choices"][0]["message"]["content"] or ""
        out = out.strip()
        out = re.sub(r"^```[a-zA-Z]*\n?", "", out)
        out = re.sub(r"\n?```$", "", out).strip()
        return out or None
    except Exception:
        return None


def answer(question, context=""):
    return local_answer(question) or ai_answer(question, context)
