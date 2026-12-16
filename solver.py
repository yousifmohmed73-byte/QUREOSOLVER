"""محرك الحل: ينسّق الدخول → تحديد الصف → الكورسات → الفصول → الدروس → الأنشطة → الأسئلة.

قاعدة أساسية: لا نخمّن الصف. لو الإشارات غير مؤكدة نتوقف برسالة واضحة
(بدلًا من حل صف غلط). كل خطوة تبعت حدث تقدم حقيقي للواجهة.
"""
from __future__ import annotations

import re
import time
from typing import Callable

from answer_engine import AnswerEngine, normalize_text
from config import GRADE_MAP_FILE, load_json
from qureo import (
    Blocked, EmbedNotFound, LoginFailed, NotConfigured, QureoClient, QureoError,
    SessionExpired, ShapeError, _flatten_text, _pick,
)

STAGES = {
    "login": "جاري تسجيل الدخول",
    "profile": "جاري قراءة بيانات الحساب",
    "grade": "جاري تحديد الصف",
    "courses": "جاري قراءة الكورسات",
    "solving": "جاري حل الفصول والدروس",
    "questions": "جاري معالجة الأسئلة",
    "done": "اكتملت العملية",
    "error": "حدث خطأ",
}

GRADE_LABELS = {"1": "أولى ثانوي", "2": "ثانية ثانوي"}

GRADE_PATTERNS = {
    "1": [
        r"أول[ىي]\s*ثانو", r"الاول\s*الثانوي", r"الصف\s*الاول\s*الثانوي",
        r"first\s*(secondary|year)", r"grade\s*10\b", r"\bg10\b", r"10th\s*grade",
        r"year\s*10\b", r"sec\s*1\b", r"secondary\s*1\b",
    ],
    "2": [
        r"ثاني[هة]?\s*ثانو", r"الصف\s*الثاني\s*الثانوي",
        r"second\s*(secondary|year)", r"grade\s*11\b", r"\bg11\b", r"11th\s*grade",
        r"year\s*11\b", r"sec\s*2\b", r"secondary\s*2\b",
    ],
}

NUMERIC_GRADE_MAP = {
    "10": "1", "1": "1", "9": "1",
    "11": "2", "2": "2", "12": "2",
}


class GradeUndetermined(QureoError):
    kind = "grade_undetermined"


class SolverStopped(QureoError):
    kind = "stopped"


def _norm_grade_value(v) -> str | None:
    if v is None or isinstance(v, bool):
        return None
    s = str(v).strip()
    if not s:
        return None
    if s in NUMERIC_GRADE_MAP:
        return NUMERIC_GRADE_MAP[s]
    low = normalize_text(s)
    for g, patterns in GRADE_PATTERNS.items():
        if any(re.search(p, low, re.IGNORECASE) for p in patterns):
            return g
    return None


class GradeResolver:
    """يحدد صف الكورس من بيانات حقيقية فقط، بترتيب ثقة تنازلي."""

    def __init__(self, grade_map: dict | None = None):
        gm = grade_map or load_json(GRADE_MAP_FILE, {}) or {}
        self.map_by_id: dict[str, str] = {
            str(k): str(v) for k, v in (gm.get("by_id") or {}).items()
        }
        self.map_by_title: dict[str, str] = {
            normalize_text(k): str(v)
            for k, v in (gm.get("by_title") or {}).items()
        }

    def from_course(self, course: dict) -> tuple[str | None, str]:
        cid = str(course.get("id") or "")
        if cid and cid in self.map_by_id:
            return self.map_by_id[cid], "grade_map:id"

        title = normalize_text(course.get("title", ""))
        if title and title in self.map_by_title:
            return self.map_by_title[title], "grade_map:title"

        raw = course.get("raw") or {}

        for key in (
            "grade", "grade_id", "gradeId", "grade_name", "gradeName",
            "level", "level_id", "levelId", "year", "year_id",
            "class", "class_id",
        ):
            if isinstance(raw, dict) and key in raw:
                g = _norm_grade_value(raw.get(key))
                if g:
                    return g, f"field:{key}"

        text = _flatten_text(raw)
        low = normalize_text(text)

        for g, patterns in GRADE_PATTERNS.items():
            if any(re.search(p, low, re.IGNORECASE) for p in patterns):
                return g, "text_match"

        return None, ""

    def from_detail(self, detail: dict) -> tuple[str | None, str]:
        if not isinstance(detail, dict):
            return None, ""

        for key in (
            "grade", "grade_id", "gradeId", "grade_name",
            "gradeName", "level", "level_id",
        ):
            if key in detail:
                g = _norm_grade_value(detail.get(key))
                if g:
                    return g, f"detail:{key}"

        low = normalize_text(_flatten_text(detail))

        for g, patterns in GRADE_PATTERNS.items():
            if any(re.search(p, low, re.IGNORECASE) for p in patterns):
                return g, "detail:text_match"

        return None, ""


class Solver:
    def __init__(
        self,
        client: QureoClient,
        engine: AnswerEngine,
        grade: str,
        emit: Callable[..., None],
        should_stop: Callable[[], bool] | None = None,
        *,
        max_activities: int = 3000,
        max_seconds: int = 2700,
    ):
        self.client = client
        self.engine = engine
        self.grade = str(grade)
        self.emit = emit
        self.should_stop = should_stop or (lambda: False)
        self.max_activities = max_activities
        self.max_seconds = max_seconds
        self.resolver = GradeResolver()

        self.stats = {
            "grade": self.grade,
            "grade_label": GRADE_LABELS.get(self.grade, self.grade),
            "courses_total": 0,
            "courses_matched": 0,
            "courses_solved": 0,
            "chapters": 0,
            "lessons": 0,
            "activities_total": 0,
            "activities_completed": 0,
            "activities_solved": 0,
            "activities_skipped": 0,
            "activities_failed": 0,
            "questions_total": 0,
            "questions_solved": 0,
            "needs_answer": 0,
            "errors": [],
        }

        self._started = 0.0

    # ------------------------------------------------------------------
    def _check_stop(self) -> None:
        if self.should_stop():
            raise SolverStopped("تم إيقاف العملية بناءً على طلبك.")

        if self._started and time.time() - self._started > self.max_seconds:
            raise SolverStopped("توقف تلقائي: تجاوزت العملية الحد الزمني المسموح.")

        if self.stats["activities_total"] >= self.max_activities:
            raise SolverStopped("توقف تلقائي: تجاوز عدد الأنشطة الحد المسموح.")

    def _pct(self, base: int, span: int, done: int, total: int) -> int:
        if total <= 0:
            return base
        return min(base + int(span * done / total), base + span)

    # ------------------------------------------------------------------
    def run(self, student_code: str, password: str) -> dict:
        self._started = time.time()

        # 1) الدخول
        self.emit("login", "جاري تسجيل الدخول بحساب الطالب...", 5)
        account = self.client.login(student_code, password)

        # 2) بيانات الحساب
        self.emit("profile", "جاري قراءة بيانات الحساب...", 10)
        user = account.get("user") or {}

        if user.get("name"):
            self.emit("profile", f"تم الدخول: {user['name']}", 12)
        else:
            self.emit("profile", "تم الدخول بنجاح.", 12)

        # 3) الكورسات
        self.emit("courses", "جاري قراءة الكورسات المتاحة...", 15)

        try:
            courses = self.client.get_courses()
        except ShapeError:
            raise

        self.stats["courses_total"] = len(courses)

        self.emit(
            "courses",
            f"تم العثور على {len(courses)} كورس في الحساب.",
            20,
            payload={
                "courses": [
                    {"id": c["id"], "title": c["title"]}
                    for c in courses[:50]
                ]
            },
        )

        # 4) تحديد الصف من بيانات حقيقية
        self.emit(
            "grade",
            f"جاري تحديد الصف: {GRADE_LABELS.get(self.grade, self.grade)}",
            22,
        )

        matched = []
        undetermined = []
        evidence = []

        for c in courses:
            g, how = self.resolver.from_course(c)

            if not g:
                try:
                    detail, _ = self.client.get_course_detail(c)
                    g, how = self.resolver.from_detail(
                        detail if isinstance(detail, dict) else {}
                    )
                except QureoError:
                    g, how = None, ""

            if g == self.grade:
                matched.append(c)
                evidence.append({
                    "course": c["title"],
                    "how": how,
                })

            elif g is None:
                undetermined.append(c["title"])

            else:
                evidence.append({
                    "course": c["title"],
                    "how": how,
                    "grade": g,
                })

        if not matched:
            if undetermined and len(undetermined) == len(courses):
                raise GradeUndetermined(
                    "تعذّر تحديد الصف بشكل مؤكد: لا يوجد في بيانات أي كورس "
                    "إشارة واضحة للصف (grade/level/year) ولا مطابقة في الاسم. "
                    "تم إيقاف العملية بدل حل صف خاطئ. "
                    "أضف الكورس في data/grade_map.json "
                    "(by_id أو by_title) ثم أعد المحاولة."
                )

            raise GradeUndetermined(
                f"لا توجد كورسات مرتبطة بـ"
                f"{GRADE_LABELS.get(self.grade, self.grade)} في هذا الحساب."
            )

        self.stats["courses_matched"] = len(matched)

        self.emit(
            "grade",
            f"تم تحديد {len(matched)} كورس للصف المطلوب.",
            25,
            payload={"evidence": evidence[:20]},
        )

        # 5) الحل
        total_courses = len(matched)

        for idx, course in enumerate(matched, start=1):
            self._solve_course(course, idx, total_courses)

        # 6) النهاية
        solved = self.stats["activities_solved"]

        if solved == 0:
            reason = "لم يتم حل أي نشاط فعليًا"

            if self.stats["needs_answer"]:
                reason += (
                    f" — {self.stats['needs_answer']} سؤال يحتاج إجابة "
                    "في البنك (data/answers.json)"
                )

            raise QureoError(f"فشلت العملية: {reason}.")

        if self.stats["courses_solved"] == 0:
            raise QureoError("فشلت العملية: لم يكتمل أي كورس بالكامل.")

        return self.stats

    # ------------------------------------------------------------------
    def _solve_course(self, course: dict, idx: int, total_courses: int) -> None:
        self._check_stop()

        title = course["title"]
        name = f"الكورس: {title}"

        self.emit(
            "solving",
            f"[{idx}/{total_courses}] بدء {name}",
            payload={"course_id": course["id"]},
        )

        course_failed = False
        course_progress = 0

        try:
            chapters = self.client.get_chapters(course)

        except QureoError as exc:
            course_failed = True

            # التعديل: الاحتفاظ بالتفاصيل التشخيصية للخطأ
            error_detail = getattr(exc, "detail", None) or ""

            self.stats["errors"].append({
                "course": title,
                "error": str(exc),
                "detail": error_detail,
            })

            message = f"تعذّر قراءة فصول {name}: {exc}"

            if error_detail:
                message += f" — التفاصيل: {error_detail}"

            self.emit(
                "solving",
                message,
                level="warn",
                payload={
                    "course": title,
                    "error": str(exc),
                    "detail": error_detail,
                },
            )
            return

        self.stats["chapters"] += len(chapters)

        for ch_i, chapter in enumerate(chapters, start=1):
            self._check_stop()

            pct = self._pct(
                25,
                60,
                course_progress + ch_i - 1,
                max(len(chapters) * total_courses, 1),
            )

            self.emit(
                "solving",
                f"{name} — فصل {ch_i}/{len(chapters)}: {chapter['title']}",
                pct,
            )

            try:
                lessons = self.client.get_lessons(chapter)

            except QureoError as exc:
                self.stats["errors"].append({
                    "course": title,
                    "chapter": chapter["title"],
                    "error": str(exc),
                })

                self.emit(
                    "solving",
                    f"تعذّر قراءة دروس «{chapter['title']}»: {exc}",
                    level="warn",
                )
                continue

            self.stats["lessons"] += len(lessons)

            for lesson in lessons:
                self._check_stop()

                try:
                    activities = self.client.get_activities(lesson)

                except QureoError as exc:
                    self.stats["errors"].append({
                        "course": title,
                        "chapter": chapter["title"],
                        "lesson": lesson["title"],
                        "error": str(exc),
                    })

                    self.emit(
                        "solving",
                        f"تعذّر قراءة أنشطة «{lesson['title']}»: {exc}",
                        level="warn",
                    )
                    continue

                for activity in activities:
                    self._check_stop()
                    self._solve_activity(
                        course,
                        chapter,
                        lesson,
                        activity,
                    )

        if not course_failed:
            self.stats["courses_solved"] += 1
            self.emit("solving", f"انتهى {name}.", 88)

        self.emit(
            "solving",
            f"{name}: أنشطة محلولة "
            f"{self.stats['activities_solved']} حتى الآن.",
            89,
        )

    # ------------------------------------------------------------------
    def _solve_activity(self, course, chapter, lesson, activity) -> None:
        self.stats["activities_total"] += 1

        title = activity.get("title") or "نشاط"

        base = {
            "course": course["title"],
            "chapter": chapter["title"],
            "lesson": lesson["title"],
            "activity": activity["id"],
            "title": title,
        }

        status = activity.get("status")

        if status in (
            True, 1, "completed", "complete", "done", "finished", "passed", True
        ):
            self.stats["activities_completed"] += 1
            self.stats["activities_skipped"] += 1

            self.emit(
                "solving",
                f"تخطي «{title}» — مكتمل بالفعل.",
                level="debug",
            )

            self._item(base, "already_completed", "مكتمل من قبل")
            return

        try:
            detail = self.client.get_activity_detail(activity)

        except QureoError as exc:
            self.stats["activities_failed"] += 1
            self.stats["errors"].append({
                **base,
                "error": str(exc),
            })

            self._item(
                base,
                "failed",
                f"تعذّر قراءة النشاط: {exc}",
            )
            return

        questions = self.engine.questions_of(
            detail if isinstance(detail, dict) else {}
        )

        if not questions:
            self.stats["activities_skipped"] += 1
            self._item(
                base,
                "skipped",
                "لا يوجد سؤال قابل للأتمتة في هذا النشاط",
            )
            return

        self.stats["questions_total"] += len(questions)

        answers: list[tuple[dict, dict]] = []

        for q in questions:
            ans = self.engine.solve(
                q,
                activity_id=activity["id"],
            )

            if ans is None:
                self.stats["needs_answer"] += 1
                self.stats["activities_skipped"] += 1

                self._item(
                    base,
                    "needs_answer",
                    f"سؤال بدون إجابة موثوقة: {q['prompt'][:120]}",
                )
                return

            answers.append((q, ans))

        self.emit(
            "questions",
            f"حل «{title}» — {len(answers)} سؤال",
            payload={"lesson": lesson["title"]},
        )

        ok_any = False
        verified: bool | None = None

        for q, ans in answers:
            payloads = self.engine.build_payloads(
                activity,
                q,
                ans,
            )

            sent = False

            for payload in payloads:
                try:
                    ok, body = self.client.submit_answer(
                        activity,
                        payload,
                    )

                except SessionExpired:
                    raise

                except QureoError as exc:
                    self.stats["errors"].append({
                        **base,
                        "error": str(exc),
                    })
                    continue

                if ok:
                    sent = True
                    correct = self.engine.response_is_correct(body)

                    if correct is None:
                        verified = None if verified is None else verified
                    else:
                        verified = (
                            bool(correct)
                            if verified is None
                            else (verified and bool(correct))
                        )

                    if correct is not False:
                        self.engine.learn(
                            q,
                            ans,
                            activity_id=activity["id"],
                        )

                    self.stats["questions_solved"] += 1
                    break

            if not sent:
                self.stats["activities_failed"] += 1

                self._item(
                    base,
                    "failed",
                    "فشل تسليم الإجابة (كل أشكال الطلب رجعت رفض)",
                )
                return

            ok_any = True

        if not ok_any:
            self.stats["activities_failed"] += 1
            self._item(base, "failed", "لم يُرسل أي إجابة")
            return

        if verified is False:
            self.stats["activities_failed"] += 1
            self._item(
                base,
                "wrong",
                "المنصة رجّعت أن الإجابة غير صحيحة",
            )
            return

        self.stats["activities_solved"] += 1

        self._item(
            base,
            "solved" if verified else "submitted_unverified",
            (
                "تم الحل والتحقق"
                if verified
                else "تم التسليم (التحقق غير متاح من رد المنصة)"
            ),
        )

    def _item(self, base: dict, status: str, detail: str) -> None:
        self.emit(
            "solving",
            "",
            None,
            level="item",
            payload={
                **base,
                "status": status,
                "detail": detail,
            },
        )
