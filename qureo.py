"""QUREO — ملف الاتصال (HTTP client) وملف الدخول.

مبادئ التصميم:
1. العميل يجرّب مسارات API المرشحة ويحفظ المسار الذي نجح.
2. يمكن حفظ استجابات المنصة لتحليل بنيتها.
3. استخراج الكورسات والفصول والدروس والأنشطة يعتمد على مرادفات مرنة.
4. عند فشل قراءة البيانات يعرض تشخيصًا للمسارات التي جُرّبت.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

import requests

from config import (
    LOGIN_ROUTES_FILE, ROUTES_FILE, SAMPLES_DIR, SESSION_FILE, load_json,
    load_settings, save_json,
)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ar-EG,ar;q=0.9,en-US;q=0.8,en;q=0.7",
    "X-Requested-With": "XMLHttpRequest",
    "Origin": "",
    "Referer": "",
}


# --------------------------------------------------------------------------
# الاستثناءات
# --------------------------------------------------------------------------
class QureoError(Exception):
    """خطأ عام في التعامل مع المنصة."""
    kind = "error"

    def __init__(
        self,
        message: str,
        *,
        detail: str | None = None,
        status: int | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.detail = detail
        self.status = status


class NotConfigured(QureoError):
    kind = "not_configured"


class LoginFailed(QureoError):
    kind = "login_failed"


class SessionExpired(QureoError):
    kind = "session_expired"


class Blocked(QureoError):
    kind = "blocked"


class ShapeError(QureoError):
    kind = "shape_error"


class NetworkError(QureoError):
    kind = "network"


class EmbedNotFound(QureoError):
    kind = "not_found"


# --------------------------------------------------------------------------
# مسارات المنصة المرشحة
# --------------------------------------------------------------------------
LOGIN_PATHS = [
    "/api/login", "/api/auth/login", "/api/v1/login",
    "/api/v1/auth/login", "/api/student/login",
    "/api/students/login", "/api/signin", "/api/auth/signin",
    "/api/authenticate", "/api/token", "/auth/login",
    "/login", "/signin",
]

SESSION_PROBE_PATHS = [
    "/api/me", "/api/user", "/api/profile", "/api/v1/me",
    "/api/auth/me", "/api/student/me", "/api/students/me",
    "/api/current-user", "/api/account", "/api/dashboard",
    "/api/home", "/dashboard", "/home",
]

COURSE_PATHS = [
    "/api/courses", "/api/v1/courses", "/api/course",
    "/api/student/courses", "/api/students/courses",
    "/api/me/courses", "/api/my/courses",
    "/api/curriculum", "/api/curricula",
    "/api/enrollments", "/api/student/enrollments",
    "/api/learning/courses", "/api/lms/courses",
]

COURSE_DETAIL_PATHS = [
    "/api/courses/{id}",
    "/api/v1/courses/{id}",
    "/api/course/{id}",
    "/api/student/courses/{id}",
    "/api/courses/{id}/content",
    "/api/courses/{id}/chapters",
    "/api/course/{id}/chapters",
]

CHAPTER_DETAIL_PATHS = [
    "/api/chapters/{id}",
    "/api/chapter/{id}",
    "/api/v1/chapters/{id}",
    "/api/chapters/{id}/lessons",
    "/api/chapter/{id}/lessons",
    "/api/lessons?chapter_id={id}",
    "/api/chapters/{id}/activities",
]

LESSON_DETAIL_PATHS = [
    "/api/lessons/{id}",
    "/api/lesson/{id}",
    "/api/v1/lessons/{id}",
    "/api/lessons/{id}/activities",
    "/api/lesson/{id}/activities",
    "/api/activities?lesson_id={id}",
    "/api/lessons/{id}/exercises",
]

ACTIVITY_DETAIL_PATHS = [
    "/api/activities/{id}",
    "/api/activity/{id}",
    "/api/exercises/{id}",
    "/api/exercise/{id}",
    "/api/questions?activity_id={id}",
]

SUBMIT_PATHS = [
    "/api/answers",
    "/api/answer",
    "/api/exercises/{id}/submit",
    "/api/exercise/{id}/submit",
    "/api/activities/{id}/submit",
    "/api/activity/{id}/submit",
    "/api/questions/{id}/answer",
    "/api/submit",
    "/api/lessons/{id}/submit",
]


# --------------------------------------------------------------------------
# أسماء الحقول المحتملة
# --------------------------------------------------------------------------
TITLE_KEYS = [
    "title", "name", "label", "display_name", "displayName",
    "course_name", "courseName", "chapter_name", "chapterName",
    "lesson_name", "lessonName", "activity_name", "activityName",
    "subject", "topic", "heading", "text",
]

ID_KEYS = [
    "id", "_id", "uuid", "pk", "key", "slug", "code",
    "course_id", "courseId", "chapter_id", "chapterId",
    "lesson_id", "lessonId", "activity_id", "activityId",
    "exercise_id", "exerciseId",
]

CHILD_HINTS = {
    "course": [
        "chapters", "sections", "units", "curriculum",
        "modules", "lessons", "activities",
    ],
    "chapter": [
        "lessons", "activities", "exercises",
        "items", "children", "steps",
    ],
    "lesson": [
        "activities", "exercises", "questions",
        "tasks", "steps", "blocks",
    ],
    "activity": ["questions", "items", "tasks", "steps"],
    "question": ["choices", "options", "answers", "blocks"],
}

STATUS_KEYS = [
    "status", "state", "completed", "is_completed",
    "isCompleted", "done", "finished", "passed",
    "is_passed", "isPassed", "progress_status",
    "progressStatus",
]

PROGRESS_KEYS = [
    "progress", "percent", "percentage",
    "completion", "score", "percentage_completed",
]


# --------------------------------------------------------------------------
# أدوات استخراج البيانات
# --------------------------------------------------------------------------
def _pick(d: dict, keys: Iterable[str]) -> Any:
    for key in keys:
        if key in d and d[key] not in (None, "", [], {}):
            return d[key]

    normalized = {
        re.sub(r"[_\-]", "", str(key)).lower(): value
        for key, value in d.items()
    }

    for key in keys:
        normalized_key = re.sub(r"[_\-]", "", key).lower()
        if normalized_key in normalized:
            value = normalized[normalized_key]
            if value not in (None, "", [], {}):
                return value

    return None


def _as_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (str, int, float)):
        return str(value)
    return ""


def _walk(obj: Any, path: str = "$") -> Iterable[tuple[str, Any]]:
    """يمشي على كل العقد داخل استجابة JSON."""
    yield path, obj

    if isinstance(obj, dict):
        for key, value in obj.items():
            yield from _walk(value, f"{path}.{key}")

    elif isinstance(obj, list):
        for index, value in enumerate(obj[:200]):
            yield from _walk(value, f"{path}[{index}]")


def _looks_like_entity(d: Any, kind: str, path: str) -> int:
    """يحسب مدى احتمال أن القاموس يمثل كورسًا أو فصلًا أو غيره."""
    if not isinstance(d, dict):
        return -1

    score = 0

    title = _pick(d, TITLE_KEYS)
    ident = _pick(d, ID_KEYS)

    if title:
        score += 2

    if ident is not None:
        score += 2

    low_path = path.lower()

    if kind in low_path:
        score += 4

    if any(
        hint.lower() in low_path
        for hint in CHILD_HINTS.get(kind, [])
    ):
        score += 2

    child_hints = [
        hint.lower()
        for hint in CHILD_HINTS.get(kind, [])
    ]

    for key in d:
        if str(key).lower() in child_hints:
            score += 3

    if isinstance(
        _pick(d, ["questions", "question", "prompt", "body"]),
        (dict, list),
    ):
        score += 1

    return score


def extract_entities(
    payload: Any,
    kind: str,
    *,
    min_score: int = 3,
) -> list[dict]:
    """يستخرج أفضل قائمة كيانات من استجابة المنصة."""
    best: tuple[int, list[dict], str] = (0, [], "")

    for path, node in _walk(payload):
        if not isinstance(node, list) or not node:
            continue

        dicts = [
            item for item in node
            if isinstance(item, dict)
        ]

        if not dicts:
            continue

        scores = [
            _looks_like_entity(item, kind, path)
            for item in dicts
        ]

        good = [
            item
            for item, score in zip(dicts, scores)
            if score >= min_score
        ]

        if not good:
            continue

        total = (
            sum(score for score in scores if score >= min_score)
            + len(good) * 2
        )

        if total > best[0]:
            best = (total, good, path)

    return best[1]


def normalize_entity(d: dict) -> dict:
    """يحوّل العنصر إلى شكل موحد مع الحفاظ على بياناته الأصلية."""
    ident = _pick(d, ID_KEYS)
    title = _pick(d, TITLE_KEYS)
    status = _pick(d, STATUS_KEYS)
    progress = _pick(d, PROGRESS_KEYS)

    return {
        "id": _as_str(ident),
        "title": (
            _as_str(title)
            or (
                f"#{_as_str(ident)}"
                if ident is not None
                else "بدون عنوان"
            )
        ),
        "status": status,
        "progress": progress,
        "raw": d,
    }


def _flatten_text(d: Any) -> str:
    """يجمع النصوص الموجودة داخل العنصر."""
    parts: list[str] = []

    for _, node in _walk(d):
        if isinstance(node, (str, int, float)) and not isinstance(node, bool):
            parts.append(str(node))

    return " | ".join(parts)


# --------------------------------------------------------------------------
# عميل QUREO
# --------------------------------------------------------------------------
class QureoClient:

    def __init__(
        self,
        base_url: str | None = None,
        settings: dict | None = None,
        *,
        job_id: str | None = None,
        save_samples: bool | None = None,
    ):
        self.settings = settings or load_settings()

        base = (
            base_url
            or self.settings.get("base_url")
            or ""
        ).strip()

        if not base:
            raise NotConfigured(
                "رابط منصة QUREO غير مضبوط. افتح لوحة التحكم "
                "ثم إعدادات الاتصال واكتب رابط المنصة."
            )

        if not base.startswith("http"):
            base = "https://" + base

        self.base_url = base.rstrip("/")
        self.timeout = int(self.settings.get("timeout", 30))
        self.max_retries = int(self.settings.get("max_retries", 3))
        self.delay = float(
            self.settings.get("delay_between_requests", 0.6)
        )

        self.save_samples = (
            bool(self.settings.get("save_samples", True))
            if save_samples is None
            else save_samples
        )

        self.job_id = job_id or uuid.uuid4().hex[:8]

        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)
        self.session.headers["Origin"] = self.base_url
        self.session.headers["Referer"] = self.base_url + "/"

        self.login_routes: list[dict] = (
            load_json(LOGIN_ROUTES_FILE, []) or []
        )

        self.routes: dict[str, list[str]] = (
            load_json(ROUTES_FILE, {}) or {}
        )

        # جلسة محفوظة من استيراد HAR.
        self.saved_session: dict = (
            load_json(SESSION_FILE, {}) or {}
        )

        for key, value in (
            self.saved_session.get("headers") or {}
        ).items():
            try:
                self.session.headers[str(key)] = str(value)
            except Exception:
                pass

        for cookie in self.saved_session.get("cookies") or []:
            try:
                if cookie.get("name"):
                    self.session.cookies.set(
                        str(cookie["name"]),
                        str(cookie.get("value") or ""),
                    )
            except Exception:
                pass

        for route in self.settings.get("login_routes") or []:
            if route not in self.login_routes:
                self.login_routes.append(route)

        self.last_error: str | None = None
        self._req_count = 0

        # تشخيص آمن للمسارات دون حفظ محتوى ردود المنصة.
        self.last_path_diagnostics: list[dict[str, Any]] = []

    # ----------------------------------------------------------------------
    # HTTP
    # ----------------------------------------------------------------------
    def _url(self, path: str) -> str:
        if path.startswith("http"):
            return path

        return self.base_url + (
            path if path.startswith("/") else "/" + path
        )

    def _save_sample(
        self,
        name: str,
        status: int,
        body: Any,
        url: str,
    ) -> None:
        if not self.save_samples:
            return

        try:
            safe = re.sub(
                r"[^A-Za-z0-9_.-]+",
                "_",
                name,
            )[:80]

            suffix = uuid.uuid4().hex[:6]

            output = (
                SAMPLES_DIR
                / f"{self.job_id}__{safe}__{suffix}.json"
            )

            output.write_text(
                json.dumps(
                    {
                        "url": url,
                        "status": status,
                        "saved_at": time.strftime(
                            "%Y-%m-%d %H:%M:%S"
                        ),
                        "body": body,
                    },
                    ensure_ascii=False,
                    indent=2,
                )[:2_000_000],
                "utf-8",
            )

        except Exception:
            pass

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        data: Any = None,
        params: Any = None,
        expect: str = "json",
        allow_redirects: bool = True,
        sample_name: str | None = None,
    ) -> tuple[int, Any]:

        url = self._url(path)
        last_exc: Exception | None = None

        for attempt in range(1, self.max_retries + 1):
            try:
                if self.delay:
                    time.sleep(
                        self.delay
                        if attempt == 1
                        else self.delay * attempt
                    )

                self._req_count += 1

                response = self.session.request(
                    method.upper(),
                    url,
                    json=json_body,
                    data=data,
                    params=params,
                    timeout=self.timeout,
                    allow_redirects=allow_redirects,
                )

                status = response.status_code

                if (
                    status in (429, 403)
                    or (
                        status == 503
                        and "cloudflare" in response.text.lower()
                    )
                ):
                    self._save_sample(
                        sample_name or path,
                        status,
                        response.text[:4000],
                        url,
                    )

                    if self._looks_blocked(response):
                        raise Blocked(
                            "المنصة رافضة الطلبات من هذا الاتصال.",
                            status=status,
                            detail=response.text[:500],
                        )

                if status >= 500 and attempt < self.max_retries:
                    last_exc = NetworkError(
                        f"الخادم رجّع {status}",
                        status=status,
                    )
                    time.sleep(1.5 * attempt)
                    continue

                content_type = (
                    response.headers.get("Content-Type") or ""
                ).lower()

                if "json" in content_type:
                    try:
                        body = response.json()
                    except ValueError:
                        body = response.text
                else:
                    body = response.text

                self._save_sample(
                    sample_name or f"{method}_{path}",
                    status,
                    body,
                    url,
                )

                return status, body

            except (requests.ConnectionError, requests.Timeout) as exc:
                last_exc = NetworkError(
                    f"فشل الاتصال بالمنصة: {exc.__class__.__name__}"
                )

                if attempt < self.max_retries:
                    time.sleep(1.5 * attempt)
                    continue

                raise last_exc

        raise last_exc or NetworkError(
            "فشل الطلب بدون سبب معروف"
        )

    @staticmethod
    def _looks_blocked(response: requests.Response) -> bool:
        low = (response.text or "")[:5000].lower()

        markers = [
            "cloudflare",
            "captcha",
            "just a moment",
            "access denied",
            "too many requests",
            "rate limit",
        ]

        if any(marker in low for marker in markers):
            return True

        content_type = (
            response.headers.get("Content-Type") or ""
        ).lower()

        return (
            response.status_code in (429, 403)
            and "json" not in content_type
        )

    # ----------------------------------------------------------------------
    # تسجيل الدخول
    # ----------------------------------------------------------------------
    def _login_candidates(self) -> list[dict]:
        """يرتب مسارات الدخول المحتملة."""
        if self.login_routes:
            return list(self.login_routes)

        field_sets = [
            {"code": "{code}", "password": "{pass}"},
            {"student_code": "{code}", "password": "{pass}"},
            {"studentCode": "{code}", "password": "{pass}"},
            {"username": "{code}", "password": "{pass}"},
            {"login": "{code}", "password": "{pass}"},
            {"email": "{code}", "password": "{pass}"},
            {"code": "{code}", "pass": "{pass}"},
        ]

        output: list[dict] = []

        for path in LOGIN_PATHS:
            for fields in field_sets:
                output.append(
                    {
                        "method": "POST",
                        "path": path,
                        "fields": fields,
                        "encode": "json",
                    }
                )

        for path in ("/login", "/signin", "/api/login"):
            for fields in field_sets[:3]:
                output.append(
                    {
                        "method": "POST",
                        "path": path,
                        "fields": fields,
                        "encode": "form",
                    }
                )

        return output

    def _probe_session(
        self,
        limit: int | None = None,
    ) -> dict | None:
        """يتحقق من صلاحية الجلسة الحالية."""

        remembered = self._remembered("courses", "")

        base = (
            SESSION_PROBE_PATHS[:limit]
            if limit
            else list(SESSION_PROBE_PATHS)
        )

        paths = remembered + [
            path for path in base
            if path not in remembered
        ]

        for path in paths:
            try:
                status, body = self.request(
                    "GET",
                    path,
                    sample_name=f"probe_{path}",
                )
            except QureoError:
                continue

            if status != 200:
                continue

            if isinstance(body, dict):
                body_text = json.dumps(
                    body,
                    ensure_ascii=False,
                ).lower()

                if (
                    any(
                        key in body_text
                        for key in (
                            "login",
                            "invalid",
                            "unauthor",
                            "denied",
                        )
                    )
                    and not any(
                        key in body_text
                        for key in ("name", "student", "user")
                    )
                ):
                    continue

                if extract_entities(body, "course"):
                    return {
                        "path": path,
                        "profile": body,
                        "evidence": "courses",
                    }

                if _pick(
                    body,
                    [
                        "id",
                        "user",
                        "student",
                        "username",
                        "email",
                        "name",
                    ],
                ):
                    return {
                        "path": path,
                        "profile": body,
                        "evidence": "profile",
                    }

            elif isinstance(body, str) and len(body) > 200:
                low = body.lower()

                if not any(
                    marker in low
                    for marker in (
                        'type="password"',
                        "sign in",
                        "تسجيل الدخول",
                        "login form",
                    )
                ):
                    return {
                        "path": path,
                        "profile": {"html": True},
                        "evidence": "app-page",
                    }

        return None

    def login(
        self,
        student_code: str,
        password: str,
    ) -> dict:
        """يسجل الدخول ويرجع بيانات الحساب."""

        if not student_code or not password:
            raise LoginFailed(
                "لازم تكتب كود الطالب وكلمة المرور."
            )

        candidates = self._login_candidates()
        tried: list[str] = []

        # محاولة استخدام جلسة محفوظة.
        if (
            self.saved_session
            and self.settings.get("prefer_saved_session", True)
        ):
            probe = self._probe_session()

            if probe:
                profile = (
                    probe["profile"]
                    if isinstance(probe.get("profile"), dict)
                    else {}
                )

                return {
                    "ok": True,
                    "route": {
                        "method": "SESSION",
                        "path": probe["path"],
                    },
                    "session_probe": probe["path"],
                    "profile": profile,
                    "user": self.extract_profile_info(profile),
                    "reused_session": True,
                }

        for candidate in candidates[:40]:
            path = candidate["path"]
            encode = candidate.get("encode", "json")

            body_obj = {
                key: (
                    student_code
                    if value == "{code}"
                    else password
                )
                for key, value in candidate["fields"].items()
            }

            tried.append(
                f"{candidate['method']} {path} "
                f"[{','.join(body_obj)}]"
            )

            try:
                if encode == "form":
                    status, body = self.request(
                        "POST",
                        path,
                        data=body_obj,
                        sample_name=f"login_form_{path}",
                    )
                else:
                    status, body = self.request(
                        "POST",
                        path,
                        json_body=body_obj,
                        sample_name=f"login_json_{path}",
                    )

            except Blocked:
                raise

            except QureoError as exc:
                self.last_error = str(exc)
                continue

            if status >= 400:
                continue

            token = _pick(
                body,
                [
                    "token",
                    "access_token",
                    "accessToken",
                    "jwt",
                    "auth_token",
                    "authToken",
                ],
            )

            if isinstance(token, str) and token.strip():
                self.session.headers["Authorization"] = (
                    f"Bearer {token.strip()}"
                )

            probe = self._probe_session(limit=5)

            if (
                not probe
                and isinstance(token, str)
                and isinstance(body, dict)
            ):
                if _pick(
                    body,
                    ["user", "student", "profile", "account", "data"],
                ):
                    probe = {
                        "path": path,
                        "profile": body,
                        "evidence": "login_response",
                    }

            if probe:
                self.login_routes = [candidate]
                save_json(
                    LOGIN_ROUTES_FILE,
                    self.login_routes,
                )

                profile = (
                    probe["profile"]
                    if isinstance(probe.get("profile"), dict)
                    else {}
                )

                return {
                    "ok": True,
                    "route": candidate,
                    "session_probe": probe["path"],
                    "profile": profile,
                    "user": self.extract_profile_info(profile),
                }

        raise LoginFailed(
            "تسجيل الدخول فشل: كود الطالب أو كلمة المرور غير صحيحة، "
            "أو مسار الدخول مختلف عن المعروف.",
            detail="; ".join(tried[-12:]),
        )

    @staticmethod
    def extract_profile_info(profile: dict) -> dict:
        info = {
            "name": "",
            "grade": "",
            "id": "",
        }

        if not isinstance(profile, dict):
            return info

        for _, node in _walk(profile):
            if not isinstance(node, dict):
                continue

            if not info["name"]:
                value = _pick(
                    node,
                    [
                        "full_name",
                        "fullName",
                        "student_name",
                        "studentName",
                        "display_name",
                        "displayName",
                        "name",
                        "username",
                    ],
                )

                if isinstance(value, (str, int, float)):
                    info["name"] = str(value)

            if not info["grade"]:
                value = _pick(
                    node,
                    [
                        "grade",
                        "grade_name",
                        "gradeName",
                        "grade_id",
                        "gradeId",
                        "class",
                        "class_name",
                        "level",
                        "year",
                    ],
                )

                if isinstance(value, (str, int, float)):
                    info["grade"] = str(value)

            if not info["id"]:
                value = _pick(
                    node,
                    [
                        "student_id",
                        "studentId",
                        "student_code",
                        "studentCode",
                        "id",
                    ],
                )

                if isinstance(value, (str, int, float)):
                    if str(value) != "":
                        info["id"] = str(value)

        return info

    # ----------------------------------------------------------------------
    # التشخيص واستكشاف المسارات
    # ----------------------------------------------------------------------
    @staticmethod
    def _diagnostic_shape(body: Any) -> str:
        """يصف شكل الرد فقط دون عرض محتواه."""

        if isinstance(body, dict):
            keys = [
                str(key)[:40]
                for key in list(body.keys())[:20]
            ]

            return "dict keys=" + ",".join(keys)

        if isinstance(body, list):
            return f"list length={len(body)}"

        if isinstance(body, str):
            return f"text length={len(body)}"

        return type(body).__name__

    def _diagnostic_summary(self) -> str:
        """ملخص المسارات المجربة دون محتوى الاستجابات."""

        if not self.last_path_diagnostics:
            return "لم تُسجّل محاولات لمسارات تفاصيل الكورس."

        return " | ".join(
            f"{item.get('path')} => {item.get('result')}"
            for item in self.last_path_diagnostics[-12:]
        )

    def _try_paths(
        self,
        paths: list[str],
        *,
        sample_tag: str,
    ) -> tuple[Any, str] | tuple[None, str]:

        self.last_path_diagnostics = []
        seen: set[str] = set()

        for path in paths:
            if not path or path in seen:
                continue

            seen.add(path)

            try:
                status, body = self.request(
                    "GET",
                    path,
                    sample_name=f"{sample_tag}_{path}",
                )

            except Blocked as exc:
                self.last_path_diagnostics.append(
                    {
                        "path": path,
                        "result": (
                            f"blocked status={exc.status or 'unknown'}"
                        ),
                    }
                )
                raise

            except QureoError as exc:
                self.last_path_diagnostics.append(
                    {
                        "path": path,
                        "result": (
                            f"error={exc.__class__.__name__} "
                            f"status={exc.status or 'unknown'}"
                        ),
                    }
                )
                continue

            self.last_path_diagnostics.append(
                {
                    "path": path,
                    "result": (
                        f"HTTP {status}; "
                        f"{self._diagnostic_shape(body)}"
                    ),
                }
            )

            if status == 200 and isinstance(body, (dict, list)):
                return body, path

            if status in (401, 403):
                raise SessionExpired(
                    "الجلسة انتهت أو لا تسمح بقراءة الكورس. "
                    "سجّل الدخول مرة أخرى.",
                    status=status,
                    detail=self._diagnostic_summary(),
                )

        return None, ""

    def get_dashboard(self) -> tuple[Any, str]:
        remembered = self._remembered("courses", "")

        paths = remembered + [
            path
            for path in (
                COURSE_PATHS
                + [
                    "/api/dashboard",
                    "/dashboard",
                    "/api/home",
                ]
            )
            if path not in remembered
        ]

        body, path = self._try_paths(
            paths,
            sample_tag="dash",
        )

        return body, path

    def get_courses(self) -> list[dict]:
        body, path = self.get_dashboard()

        if body is None:
            raise ShapeError(
                "لم أستطع قراءة بيانات المنصة بعد الدخول "
                "(لا توجد استجابة JSON من أي مسار معروف)."
            )

        courses = extract_entities(body, "course")

        if not courses:
            raise ShapeError(
                "الاستجابة وصلت لكن لم أجد فيها قائمة كورسات. "
                "شكل البيانات مختلف عن المعروف."
            )

        self._remember("courses", path)

        return [
            normalize_entity(course) | {"source_path": path}
            for course in courses
        ]

    # ----------------------------------------------------------------------
    # حفظ واسترجاع المسارات
    # ----------------------------------------------------------------------
    def _remember(
        self,
        key: str,
        path: str,
        id_value: str | None = None,
    ) -> None:
        """يحفظ المسار الناجح كقالب قابل لإعادة الاستخدام."""

        if not path:
            return

        template = path

        if id_value and str(id_value) in template:
            template = template.replace(
                str(id_value),
                "{id}",
            )

        items = self.routes.setdefault(key, [])

        if template not in items:
            items.insert(0, template)
            save_json(ROUTES_FILE, self.routes)

    def _remembered(
        self,
        key: str,
        id_value: str,
    ) -> list[str]:
        """يرجع المسارات المحفوظة المناسبة للمعرف الحالي."""

        output = []

        for template in self.routes.get(key, []):
            if "{id}" in template:
                if id_value:
                    output.append(
                        template.format(id=id_value)
                    )
            else:
                if (
                    not id_value
                    or str(id_value) in template
                ):
                    output.append(template)

        return output

    # ----------------------------------------------------------------------
    # قراءة الكورسات والفصول
    # ----------------------------------------------------------------------
    def get_course_detail(
        self,
        course: dict,
    ) -> tuple[dict, str]:

        course = course if isinstance(course, dict) else {}

        title = str(
            course.get("title") or "بدون عنوان"
        )

        course_id = str(
            course.get("id") or ""
        ).strip()

        raw = (
            course.get("raw")
            if isinstance(course.get("raw"), dict)
            else {}
        )

        # قد تكون الفصول موجودة داخل بيانات الكورس نفسها.
        if extract_entities(raw, "chapter"):
            return raw, "embedded"

        if not course_id:
            raise EmbedNotFound(
                f"لا يمكن قراءة تفاصيل الكورس «{title}»: "
                "المنصة لم تُرجع معرفًا للكورس.",
                detail=(
                    "معرف الكورس فارغ؛ يلزم فحص حقول "
                    "استجابة قائمة الكورسات."
                ),
            )

        paths = self._remembered(
            "course_detail",
            course_id,
        )

        paths += [
            path.format(id=course_id)
            for path in COURSE_DETAIL_PATHS
            if "{id}" in path
        ]

        body, path = self._try_paths(
            paths,
            sample_tag=f"course_{course_id}",
        )

        if body is None:
            raise EmbedNotFound(
                f"فشل قراءة تفاصيل الكورس «{title}». "
                "لم يُرجع أي مسار مجرّب بيانات JSON صالحة.",
                detail=self._diagnostic_summary(),
            )

        self._remember(
            "course_detail",
            path,
            course_id,
        )

        return body, path

    def get_chapters(self, course: dict) -> list[dict]:
        body, source_path = self.get_course_detail(course)

        chapters = extract_entities(
            body,
            "chapter",
        )

        if not chapters:
            if isinstance(body, dict):
                shape = "مفاتيح الرد: " + ", ".join(
                    str(key)[:40]
                    for key in list(body.keys())[:20]
                )

            elif isinstance(body, list):
                shape = (
                    f"الرد قائمة وعدد عناصرها {len(body)}"
                )

            else:
                shape = (
                    f"نوع الرد: {type(body).__name__}"
                )

            raise EmbedNotFound(
                f"تمت قراءة الكورس «{course.get('title', 'بدون عنوان')}» "
                f"من المسار {source_path} لكن لم أتعرف على قائمة الفصول.",
                detail=shape,
            )

        return [
            normalize_entity(chapter)
            for chapter in chapters
        ]

    # ----------------------------------------------------------------------
    # قراءة الدروس
    # ----------------------------------------------------------------------
    def get_lessons(self, chapter: dict) -> list[dict]:

        embedded = extract_entities(
            chapter.get("raw", {}),
            "lesson",
        )

        if embedded:
            return [
                normalize_entity(item)
                for item in embedded
            ]

        chapter_id = chapter.get("id", "")

        paths = self._remembered(
            "chapter_detail",
            chapter_id,
        )

        paths += [
            path.format(id=chapter_id)
            for path in CHAPTER_DETAIL_PATHS
            if chapter_id
        ]

        body, path = self._try_paths(
            paths,
            sample_tag=f"chapter_{chapter_id}",
        )

        if body is None:
            raise EmbedNotFound(
                f"فشل قراءة دروس الفصل: {chapter.get('title', '')}",
                detail=self._diagnostic_summary(),
            )

        self._remember(
            "chapter_detail",
            path,
            chapter_id,
        )

        lessons = extract_entities(
            body,
            "lesson",
        )

        if not lessons:
            raise EmbedNotFound(
                f"الفصل «{chapter.get('title', '')}» لا يحتوي دروسًا."
            )

        return [
            normalize_entity(item)
            for item in lessons
        ]

    # ----------------------------------------------------------------------
    # قراءة الأنشطة
    # ----------------------------------------------------------------------
    def get_activities(self, lesson: dict) -> list[dict]:

        embedded = extract_entities(
            lesson.get("raw", {}),
            "activity",
        )

        if embedded:
            return [
                normalize_entity(item)
                for item in embedded
            ]

        lesson_id = lesson.get("id", "")

        paths = self._remembered(
            "lesson_detail",
            lesson_id,
        )

        paths += [
            path.format(id=lesson_id)
            for path in LESSON_DETAIL_PATHS
            if lesson_id
        ]

        body, path = self._try_paths(
            paths,
            sample_tag=f"lesson_{lesson_id}",
        )

        if body is None:
            raise EmbedNotFound(
                f"فشل قراءة أنشطة الدرس: {lesson.get('title', '')}",
                detail=self._diagnostic_summary(),
            )

        self._remember(
            "lesson_detail",
            path,
            lesson_id,
        )

        activities = extract_entities(
            body,
            "activity",
        )

        if not activities:
            activities = extract_entities(
                body,
                "question",
            )

        if not activities:
            raise EmbedNotFound(
                f"الدرس «{lesson.get('title', '')}» لا يحتوي أنشطة."
            )

        return [
            normalize_entity(item)
            for item in activities
        ]

    # ----------------------------------------------------------------------
    # تفاصيل النشاط
    # ----------------------------------------------------------------------
    def get_activity_detail(self, activity: dict) -> dict:

        embedded = extract_entities(
            activity.get("raw", {}),
            "question",
        )

        if embedded:
            return activity["raw"]

        activity_id = activity.get("id", "")

        paths = self._remembered(
            "activity_detail",
            activity_id,
        )

        paths += [
            path.format(id=activity_id)
            for path in ACTIVITY_DETAIL_PATHS
            if activity_id
        ]

        body, path = self._try_paths(
            paths,
            sample_tag=f"act_{activity_id}",
        )

        if body is None:
            return activity.get("raw", {})

        self._remember(
            "activity_detail",
            path,
            activity_id,
        )

        return body

    # ----------------------------------------------------------------------
    # تسليم الإجابات
    # ----------------------------------------------------------------------
    def submit_answer(
        self,
        activity: dict,
        payload: dict,
    ) -> tuple[bool, Any]:

        activity_id = activity.get("id", "")

        paths = self._remembered(
            "submit",
            activity_id,
        )

        # اشتقاق مسارات التسليم من مسار تفاصيل النشاط المحفوظ.
        for detail in self._remembered(
            "activity_detail",
            activity_id,
        ):
            for suffix in (
                "/submit",
                "/answer",
                "/submit-answer",
            ):
                candidate = (
                    detail.rstrip("/") + suffix
                )

                if candidate not in paths:
                    paths.append(candidate)

        paths += [
            path.format(id=activity_id)
            for path in SUBMIT_PATHS
            if activity_id
        ]

        for path in paths:
            for method in ("POST", "PUT", "PATCH"):
                try:
                    status, body = self.request(
                        method,
                        path,
                        json_body=payload,
                        sample_name=(
                            f"submit_{activity_id}_{path}"
                        ),
                    )

                except Blocked:
                    raise

                except QureoError:
                    continue

                if 200 <= status < 300:
                    self._remember(
                        "submit",
                        path,
                        activity_id,
                    )

                    return True, body

                if status in (401, 403):
                    raise SessionExpired(
                        "الجلسة انتهت أثناء التسليم.",
                        status=status,
                    )

        return False, None

    # ----------------------------------------------------------------------
    # إغلاق الاتصال
    # ----------------------------------------------------------------------
    def close(self) -> None:
        try:
            self.session.close()
        except Exception:
            pass
