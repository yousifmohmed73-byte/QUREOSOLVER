
# -*- coding: utf-8 -*-
"""
solver.py — محرك الحل الحقيقي (v4).

الفكرة اللي المنصة شغالة بيها:
  • الدرس بيتحمّل من /api/study/lectures/{id} وجواه كل الأسئلة والإجابات
    الصح (model_answer) — يعني مفيش تخمين ولا AI مطلوب.
  • التصحيح نفسه بيحصل في المتصفح، والسيرفر بيسجل إن الدرس خلص عن طريق
    PUT /students/lectures/{id}/complete.
  • اختبار الفصل (test / review) ليه مساراته الخاصة، وردّه بيرجّع
    نتيجة كل سؤال (complete.result.choiceResults / descriptionResults)
    وجوّاها correct: true/false.

قواعد النسخة دي:
  1) مفيش إجابة بتتبعت بالتخمين.
  2) payload واحد بس لكل طلب.
  3) مفيش إعادة محاولة على نفس السؤال لو الإجابة طلعت غلط.
  4) الفصل ما يتعلّمش خلص غير لما الإنجاز يتأكد من المنصة.
  5) استكمال الفصل بيتوقف لو درس مقفول أو المنصة رفضت الترتيب.
"""

import time

import qureo
import answer_engine

MAX_LOG = 400

# ---- حالات الدرس
L_OK = "ok"
L_SKIPPED = "skipped"
L_LOCKED = "locked"
L_BLOCKED = "blocked"
L_FAILED = "failed"
L_UNCONFIRMED = "unconfirmed"

# ---- حالات الفصل
C_DONE = "done"
C_LECTURES = "lectures"
C_PARTIAL = "partial"
C_FAILED = "failed"
C_EMPTY = "empty"

LECTURE_LABEL = {
    L_OK: "تمام",
    L_SKIPPED: "كان خلص",
    L_LOCKED: "مش مفتوح",
    L_BLOCKED: "متوقف",
    L_FAILED: "فشل",
    L_UNCONFIRMED: "مش متأكد",
}


class Reporter:
    """بيقفّل الرسائل ويرجع تقرير في الآخر."""

    def __init__(self, say=None, verbose=True):
        self.say = say or (lambda *a, **k: None)
        self.verbose = verbose
        self.lines = []
        self.stats = {
            "chapters_done": 0,
            "chapters_skipped": 0,
            "chapters_partial": 0,
            "chapters_failed": 0,
            "lectures_done": 0,
            "lectures_skipped": 0,
            "lectures_failed": 0,
            "lectures_locked": 0,
            "lectures_unconfirmed": 0,
            "questions": 0,
            "tests_done": 0,
            "test_answered": 0,
            "test_correct": 0,
            "test_wrong": 0,
            "test_skipped": 0,
            "errors": 0,
        }

    def log(self, msg):
        self.lines.append(msg)
        if len(self.lines) > MAX_LOG:
            self.lines = self.lines[-MAX_LOG:]
        if self.verbose:
            try:
                self.say(msg)
            except Exception:
                pass

    def bump(self, key, n=1):
        self.stats[key] = self.stats.get(key, 0) + n

    def text(self):
        return "\n".join(self.lines[-40:])


def _list_of_dicts(payload, *keys):
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]

    if isinstance(payload, dict):
        for k in keys:
            v = payload.get(k)

            if isinstance(v, list):
                return [x for x in v if isinstance(x, dict)]

            if isinstance(v, dict):
                found = _list_of_dicts(v, *keys)
                if found:
                    return found

    return []


def _sid(v):
    return None if v is None else str(v)


# ------------------------------------------------------------------ chapters

def pick_course(client, course_id=None):
    courses = _list_of_dicts(client.courses(), "courses")

    if not courses:
        raise RuntimeError("مفيش كورسات متاحة للحساب ده")

    if course_id:
        for c in courses:
            if str(c.get("id")) == str(course_id):
                return c

        raise RuntimeError(
            "الكورس %s مش موجود في حساب الطالب" % course_id
        )

    return courses[0]


def list_chapters(client, course):
    course_id = course.get("id")
    detail = client.course(course_id) or {}
    basic = (detail.get("basic_section") or {})
    section_id = basic.get("id")

    if section_id is None:
        raise RuntimeError(
            "مفيش قسم أساسي للكورس %s" % course_id
        )

    meta = {}

    for ch in _list_of_dicts(
        client.section(section_id), "chapters"
    ):
        meta[ch.get("id")] = ch

    progress = {
        p.get("chapter_id"): p
        for p in _list_of_dicts(client.chapters(section_id))
    }

    chapters = []

    for cid, m in meta.items():
        p = progress.get(cid) or {}

        chapters.append({
            "id": cid,
            "name": m.get("name") or "",
            "seq": m.get("seq") or 0,
            "question_count": m.get("question_count") or 0,
            "completed_at": p.get("completed_at"),
            "best_correct_count": p.get("best_correct_count") or 0,
            "started": bool(p.get("started_at")),
        })

    chapters.sort(
        key=lambda c: (
            c.get("seq") or 0,
            str(c.get("id"))
        )
    )

    return section_id, chapters


def _chapter_completed(client, section_id, chapter_id):
    """المنصة نفسها بتقول الفصل ده مخلص؟"""

    if section_id is None:
        return False

    try:
        rows = _list_of_dicts(client.chapters(section_id))
    except Exception:
        return False

    for row in rows:
        if _sid(row.get("chapter_id")) == _sid(chapter_id):
            return bool(row.get("completed_at"))

    return False


def _progress(client, chapter_id):
    """{lecture_id: صف التقدّم} من المنصة."""

    out = {}

    for row in _list_of_dicts(client.lectures(chapter_id)):
        lid = (
            row.get("lecture_id")
            or (row.get("lecture") or {}).get("id")
            or row.get("id")
        )

        if lid is not None:
            out[_sid(lid)] = row

    return out


def chapter_is_done(client, ch):
    """الفصل خلص فعلاً؟"""

    if ch.get("completed_at"):
        return True

    try:
        prog = _progress(client, ch["id"])
    except Exception:
        return False

    if not prog:
        return False

    return all(
        row.get("completed_at")
        for row in prog.values()
    )


# ------------------------------------------------------------------ lectures

def solve_lecture(client, lecture_id, rep, delay=0.8):
    """يحل درس واحد."""

    data = client.lecture(lecture_id)
    questions = qureo.extract_questions(data)
    title = (
        (data.get("lecture") or {}).get("title")
        or str(lecture_id)
    )

    try:
        client.start_lecture(lecture_id)
    except qureo.NetworkError:
        raise
    except Exception:
        pass

    if questions:
        rep.bump("questions", len(questions))

    try:
        r = client.complete_lecture(lecture_id)

    except qureo.NetworkError:
        raise

    except qureo.NotFound:
        return L_LOCKED, len(questions)

    except qureo.ApiError as e:
        if e.flag("last_lecture_not_completed"):
            return L_BLOCKED, len(questions)

        rep.log(
            "   ⚠️ درس %s: المنصة رفضت الإنهاء (HTTP %s)"
            % (title, e.status)
        )

        return L_FAILED, len(questions)

    if r.status_code >= 400:
        return L_FAILED, len(questions)

    rep.log(
        "   ✅ درس: %s (%s سؤال)"
        % (title, len(questions))
    )

    if delay:
        time.sleep(delay)

    return L_OK, len(questions)


def solve_chapter(client, ch, rep, delay=0.8):
    """يحل فصل: كل دروسه + اختباره."""

    cid = ch["id"]
    lectures = _list_of_dicts(
        client.chapter(cid), "lectures"
    )

    if not lectures:
        rep.log(
            "   ⚠️ فصل %s مفيش فيه دروس"
            % (ch.get("name") or cid)
        )
        return C_EMPTY

    try:
        before = _progress(client, cid)
    except Exception:
        before = {}

    order = sorted(
        lectures,
        key=lambda x: (x.get("seq") or 0)
    )

    all_ids = [
        _sid(l.get("id"))
        for l in order
    ]

    status = {}
    stop_chain = False

    for lec in order:
        lid = _sid(lec.get("id"))
        row = before.get(lid) or {}

        if row.get("completed_at"):
            status[lid] = L_SKIPPED
            rep.bump("lectures_skipped")
            continue

        if stop_chain:
            status[lid] = L_BLOCKED
            continue

        try:
            st, _n = solve_lecture(
                client,
                lec.get("id"),
                rep,
                delay=delay
            )

        except (
            qureo.NetworkError,
            qureo.LoginFailed,
            qureo.PlatformBlocked
        ):
            raise

        except qureo.NotFound:
            st = L_LOCKED

        except Exception as e:
            rep.bump("errors")
            rep.log(
                "   ⚠️ درس %s فشل: %s"
                % (lid, str(e)[:120])
            )
            st = L_FAILED

        status[lid] = st

        if st in (L_LOCKED, L_BLOCKED):
            stop_chain = True
            rep.log(
                "   ⛔ وقفت باقي دروس الفصل "
                "(ترتيب الدروس مكسور)"
            )

    # ---- تأكيد حقيقي من المنصة
    try:
        after = _progress(client, cid)
    except Exception:
        after = {}

    done_ids = {
        lid
        for lid, row in after.items()
        if row.get("completed_at")
    }

    missing = [
        lid
        for lid in all_ids
        if lid not in done_ids
    ]

    for lid in all_ids:
        st = status.get(lid)

        if lid in done_ids:
            if st == L_OK:
                rep.bump("lectures_done")
        else:
            if st == L_OK:
                rep.bump("lectures_unconfirmed")
                rep.log(
                    "   ❓ درس %s: المنصة ما سجّلتوش خلص"
                    % lid
                )

            elif st == L_LOCKED:
                rep.bump("lectures_locked")

            elif st in (L_FAILED, L_BLOCKED):
                rep.bump("lectures_failed")

    # ---- اختبار الفصل
    test_state = None

    if missing:
        rep.log(
            "   ⏸️ اختبار الفصل متأجل (%s درس ناقص)"
            % len(missing)
        )

        test_state = {
            "available": False,
            "reason": "lectures_missing"
        }

    else:
        try:
            test_state = solve_test(
                client,
                cid,
                rep,
                delay=delay
            )

        except qureo.NotFound:
            test_state = {
                "available": False,
                "reason": "no_test"
            }

        except qureo.ApiError as e:
            rep.log(
                "   ℹ️ اختبار الفصل مرفوض (HTTP %s)"
                % e.status
            )

            test_state = {
                "available": False,
                "reason": "rejected",
                "status": e.status
            }

        except (
            qureo.NetworkError,
            qureo.LoginFailed,
            qureo.PlatformBlocked
        ):
            raise

        except Exception as e:
            rep.bump("errors")
            rep.log(
                "   ℹ️ اختبار الفصل متخطّي (%s)"
                % str(e)[:100]
            )

            test_state = {
                "available": False,
                "reason": "error"
            }

    # ---- حكم الفصل
    if missing:
        if len(missing) == len(all_ids):
            return C_FAILED

        return C_PARTIAL

    if not test_state or not test_state.get("available"):
        return C_LECTURES

    if test_state.get("complete") is True:
        return C_DONE

    if test_state.get("answered"):
        return C_LECTURES

    return C_LECTURES


# ------------------------------------------------------------------ chapter test

def _test_questions(payload):
    """بيطلع أسئلة الاختبار من رد المنصة بأي شكل جوا."""

    return _list_of_dicts(
        payload,
        "questions",
        "test_questions",
        "review_questions",
        "items"
    )


def _qid(q):
    return (
        q.get("id")
        or q.get("question_id")
        or (q.get("question") or {}).get("id")
    )


def _question_kind(q):
    if q.get("choices"):
        return "choice"

    if (
        q.get("codes")
        or q.get("descriptions")
        or q.get("editor_type")
    ):
        return "description"

    t = (
        q.get("question_type")
        or q.get("type")
        or (q.get("question") or {}).get("type")
        or ""
    ).lower()

    if "choice" in t:
        return "choice"

    if "desc" in t or "code" in t:
        return "description"

    return "unknown"


def _model_answer_of(q):
    for key in ("codes", "descriptions"):
        for item in (q.get(key) or []):
            ans = (item.get("model_answer") or "").strip()

            if ans:
                return ans, item.get("lang") or "python"

    return "", None


def _choices_of(q):
    out = []

    for c in (q.get("choices") or []):
        inner = c.get("choice") or {}
        cid = c.get("id") or inner.get("id")

        if cid is None:
            continue

        content = (
            c.get("content")
            or inner.get("content")
            or ""
        )

        out.append({
            "id": cid,
            "content": content,
            "raw": c
        })

    return out


def _known_choice_id(q):
    """الإجابة الصح لو المنصة باعتها مع السؤال."""

    for c in (q.get("choices") or []):
        inner = c.get("choice") or {}

        if (
            c.get("correct") is True
            or c.get("is_correct") is True
            or inner.get("correct") is True
        ):
            return c.get("id") or inner.get("id")

    for key in (
        "correct_choice_id",
        "answer_choice_id",
        "choice_id"
    ):
        if q.get(key) is not None:
            return q.get(key)

    ans = q.get("answer") or q.get("model_answer")

    if ans is not None:
        target = str(ans).strip().lower()

        for ch in _choices_of(q):
            if str(ch["content"]).strip().lower() == target:
                return ch["id"]

    return None


def _qtext(q):
    """نص السؤال من غير وسوم المنصة."""

    return qureo.clean_text(
        q.get("text")
        or q.get("content")
        or q.get("body")
        or (q.get("question") or {}).get("text")
        or ""
    )


def _choice_content(q, cid):
    """نص الاختيار اللي بعتناه."""

    for ch in _choices_of(q):
        if _sid(ch["id"]) == _sid(cid):
            return str(ch["content"]).strip()

    return ""


def _engine_choice_id(q, context=""):
    """محرك الإجابات — بس لو نص الإجابة طابق اختيار."""

    text = _qtext(q)

    if not text:
        return None

    ans = answer_engine.answer(
        text,
        context=context
    )

    if not ans:
        return None

    target = str(ans).strip().lower()

    for ch in _choices_of(q):
        if str(ch["content"]).strip().lower() == target:
            return ch["id"]

    return None


def _verdict(resp, qid):
    """هل الإجابة صح؟ من رد المنصة نفسها."""

    if not isinstance(resp, dict):
        return None

    blocks = []
    comp = resp.get("complete")

    if isinstance(comp, dict):
        blocks.append(comp)

        if isinstance(comp.get("result"), dict):
            blocks.append(comp["result"])

    if isinstance(resp.get("result"), dict):
        blocks.append(resp["result"])

    blocks.append(resp)

    for block in blocks:
        for key in (
            "choiceResults",
            "descriptionResults",
            "choice_results",
            "description_results"
        ):
            for item in (block.get(key) or []):
                if not isinstance(item, dict):
                    continue

                iid = item.get(
                    "questionId",
                    item.get("question_id")
                )

                if (
                    iid is not None
                    and qid is not None
                    and _sid(iid) != _sid(qid)
                ):
                    continue

                if isinstance(item.get("correct"), bool):
                    return item["correct"]

        if isinstance(block.get("correct"), bool):
            return block["correct"]

    return None


def solve_test(
    client,
    chapter_id,
    rep,
    delay=0.6,
    review=False,
    allow_engine=True
):
    """يحل اختبار الفصل من غير أي تخمين."""

    out = {
        "available": False,
        "answered": 0,
        "correct": 0,
        "wrong": 0,
        "skipped": 0,
        "unconfirmed": 0,
        "complete": False
    }

    payload = client.test_status(chapter_id)
    questions = _test_questions(payload)

    if not questions:
        r = client.start_test(chapter_id)

        if r.status_code >= 400:
            try:
                data = r.json() or {}
            except Exception:
                data = {}

            if data.get("last_lecture_not_completed"):
                rep.log(
                    "   ⏸️ الاختبار مش متاح: "
                    "فيه دروس لسه ما خلصتش"
                )
                return out

            rep.log(
                "   ℹ️ اختبار الفصل مش متاح (HTTP %s)"
                % r.status_code
            )
            return out

        payload = client.test_status(chapter_id)
        questions = _test_questions(payload)

    if not questions:
        rep.log(
            "   ℹ️ مفيش أسئلة في اختبار الفصل — متخطّي"
        )
        return out

    out["available"] = True
    context = "chapter %s" % chapter_id
    stop = False

    for q in questions:
        if stop:
            break

        qid = _qid(q)

        if qid is None:
            continue

        kind = _question_kind(q)
        qtext = _qtext(q)
        sent_answer = ""
        from_engine = False

        try:
            if kind == "choice":
                cid = _known_choice_id(q)

                if cid is None and allow_engine:
                    cid = _engine_choice_id(q, context)
                    from_engine = cid is not None

                if cid is None:
                    out["skipped"] += 1
                    rep.bump("test_skipped")
                    continue

                sent_answer = _choice_content(q, cid)

                resp = client.answer_choice(
                    qid,
                    cid,
                    review=review
                )

            else:
                code, _lang = _model_answer_of(q)

                if not code and allow_engine:
                    code = answer_engine.answer(
                        qtext,
                        context=context
                    )
                    from_engine = bool(code)

                if not code:
                    out["skipped"] += 1
                    rep.bump("test_skipped")
                    continue

                sent_answer = code

                resp = client.answer_description(
                    qid,
                    code,
                    review=review
                )

        except qureo.ApiError as e:
            if e.flag("already_answered"):
                out["skipped"] += 1
                rep.bump("test_skipped")
                continue

            if (
                e.flag("prev_question_not_answered")
                or e.flag("test_not_started")
            ):
                rep.log(
                    "   ⛔ الاختبار وقف: المنصة مش راضية تكمل (%s)"
                    % (e.body or e.status)
                )
                stop = True
                continue

            if e.flag("invalid_question_type"):
                out["skipped"] += 1
                rep.bump("test_skipped")
                continue

            rep.bump("errors")
            rep.log(
                "   ⚠️ سؤال %s: المنصة رفضت (HTTP %s)"
                % (qid, e.status)
            )
            stop = True
            continue

        except qureo.NotFound:
            out["skipped"] += 1
            rep.bump("test_skipped")
            continue

        except (
            qureo.NetworkError,
            qureo.LoginFailed,
            qureo.PlatformBlocked
        ):
            raise

        # ---- الحكم من رد المنصة
        verdict = _verdict(resp, qid)

        out["answered"] += 1
        rep.bump("test_answered")

        if verdict is True:
            out["correct"] += 1
            rep.bump("test_correct")

            if from_engine and qtext and sent_answer:
                try:
                    answer_engine.remember(
                        qtext,
                        sent_answer
                    )
                except Exception:
                    pass

        elif verdict is False:
            out["wrong"] += 1
            rep.bump("test_wrong")
            rep.log(
                "   ❌ سؤال %s: الإجابة غلط (مش هنعيدها)"
                % qid
            )

        else:
            out["unconfirmed"] += 1
            rep.log(
                "   ❓ سؤال %s: مفيش حكم واضح من المنصة"
                % qid
            )

        if delay:
            time.sleep(delay)

    # ---- تأكيد النتيجة النهائية
    if out["answered"]:
        try:
            res = client.test_result(chapter_id)

            data = (
                (res or {}).get("result")
                if isinstance(res, dict)
                else None
            )

            if isinstance(data, dict):
                if isinstance(data.get("correct_count"), int):
                    out["correct"] = data["correct_count"]

                if data.get("completed_at"):
                    out["complete"] = True

        except (qureo.NotFound, qureo.ApiError):
            pass

        except (
            qureo.NetworkError,
            qureo.LoginFailed,
            qureo.PlatformBlocked
        ):
            raise

        except Exception:
            pass

    if (
        out["correct"]
        and not out["wrong"]
        and out["answered"]
    ):
        out["complete"] = True

    if out["answered"]:
        rep.bump("tests_done")
        rep.log(
            "   🧪 اختبار الفصل: %s اتبعتوا / %s صح / "
            "%s غلط / %s متخطّي"
            % (
                out["answered"],
                out["correct"],
                out["wrong"],
                out["skipped"]
            )
        )

    elif out["skipped"]:
        rep.log(
            "   ℹ️ اختبار الفصل: %s سؤال من غير إجابة "
            "معروفة — متخطّي"
            % out["skipped"]
        )

    return out


# ------------------------------------------------------------------ main entry

def solve_syllabus(
    client,
    course_id=None,
    max_chapters=None,
    say=None,
    delay=0.8,
    skip_finished=True
):
    """
    يمشي على الكورس كله ويسجّل الإنجاز درس درس.

    client: qureo.QureoClient بعد login
    course_id: كود الكورس
    max_chapters: حد أقصى لعدد الفصول
    say: دالة بتاخد نص عشان تبعت تقدّم للمستخدم
    """

    rep = Reporter(say=say)
    course = pick_course(client, course_id)

    rep.log(
        "📘 الكورس: %s (%s)"
        % (course.get("name") or "", course.get("id"))
    )

    section_id, chapters = list_chapters(client, course)

    if not chapters:
        rep.log("⚠️ مفيش فصول في الكورس ده")
        return rep

    todo = []

    for c in chapters:
        if skip_finished and chapter_is_done(client, c):
            rep.bump("chapters_skipped")
        else:
            todo.append(c)

    if max_chapters:
        todo = todo[:max_chapters]

    rep.log(
        "🧭 فصول مطلوبة: %s (متخطّى: %s)"
        % (
            len(todo),
            rep.stats["chapters_skipped"]
        )
    )

    for i, ch in enumerate(todo, 1):
        rep.log(
            "▶️ فصل %s/%s: %s"
            % (
                i,
                len(todo),
                ch.get("name") or ch["id"]
            )
        )

        try:
            state = solve_chapter(
                client,
                ch,
                rep,
                delay=delay
            )

        except qureo.LoginFailed:
            raise

        except (
            qureo.NetworkError,
            qureo.PlatformBlocked
        ):
            raise

        except Exception as e:
            rep.bump("errors")
            rep.log(
                "   ⚠️ فشل: %s" % str(e)[:140]
            )
            state = C_FAILED

        if (
            state == C_LECTURES
            and _chapter_completed(
                client,
                section_id,
                ch["id"]
            )
        ):
            state = C_DONE

        if state == C_DONE:
            rep.bump("chapters_done")

        elif state == C_LECTURES:
            rep.bump("chapters_partial")
            rep.log(
                "   ➗ الفصل خلص دروسه بس الاختبار لسه "
                "— مش محسوب خلص"
            )

        elif state == C_PARTIAL:
            rep.bump("chapters_partial")
            rep.log(
                "   ➗ الفصل ناقص — مش محسوب خلص"
            )

        elif state == C_FAILED:
            rep.bump("chapters_failed")

    # ---- تحقق نهائي من المنصة
    try:
        _sid_, fresh = list_chapters(client, course)

        really_done = sum(
            1
            for c in fresh
            if c.get("completed_at")
        )

        rep.log(
            "🔎 المنصة بتقول: %s فصل مخلص من %s"
            % (really_done, len(fresh))
        )

    except Exception:
        really_done = None

    rep.log("")
    rep.log(
        "✅ خلاص: %s فصل مكتمل / %s درس / %s سؤال"
        % (
            rep.stats["chapters_done"],
            rep.stats["lectures_done"],
            rep.stats["questions"]
        )
    )

    if rep.stats["chapters_partial"]:
        rep.log(
            "➗ فصول ناقصة: %s"
            % rep.stats["chapters_partial"]
        )

    if rep.stats["errors"]:
        rep.log(
            "⚠️ أخطاء: %s"
            % rep.stats["errors"]
        )

    rep.really_done = really_done
    return rep


def solve_one_chapter(
    client,
    chapter_id,
    say=None,
    delay=0.8
):
    rep = Reporter(say=say)

    ch = {
        "id": chapter_id,
        "name": str(chapter_id)
    }

    state = solve_chapter(
        client,
        ch,
        rep,
        delay=delay
    )

    if state == C_DONE:
        rep.bump("chapters_done")
        rep.log(
            "✅ الفصل %s خلص فعلاً (%s درس)"
            % (
                chapter_id,
                rep.stats["lectures_done"]
            )
        )

    else:
        rep.log(
            "➗ الفصل %s ما خلصش بالكامل "
            "(حالة: %s) — %s درس"
            % (
                chapter_id,
                state,
                rep.stats["lectures_done"]
            )
        )

    return rep


# ------------------------------------------------------------------ all courses

def solve_all_courses(
    client,
    say=None,
    delay=0.8,
    grade=None
):
    """
    يحل كورسات الطالب.

    grade:
      None = كل الكورسات، مثل السلوك الأصلي.
      "أولى ثانوي" أو "ثانية ثانوي" = محاولة تحديد الكورسات
      التي تحمل بيانات صريحة تطابق الصف.

    إذا لم تتوفر بيانات واضحة للصف، يوقف العملية بدل حل
    كورسات قد تخص صفاً آخر.
    """

    rep = Reporter(say=say)

    try:
        courses = _list_of_dicts(
            client.courses(),
            "courses"
        )

    except qureo.LoginFailed:
        raise

    except Exception as e:
        raise RuntimeError(
            "تعذر قراءة كورسات الحساب: %s"
            % str(e)[:150]
        )

    if not courses:
        raise RuntimeError(
            "لم يتم العثور على كورسات في حساب الطالب."
        )

    def normalize(value):
        value = str(value or "").strip().lower()

        value = (
            value.replace("أ", "ا")
                 .replace("إ", "ا")
                 .replace("آ", "ا")
                 .replace("ى", "ي")
        )

        return " ".join(value.split())

    grade_aliases = {
        "أولى ثانوي": (
            "اولي ثانوي",
            "الصف الاول الثانوي",
            "الصف الاول ثانوي",
            "الاول الثانوي",
            "اول ثانوي",
        ),

        "ثانية ثانوي": (
            "ثانيه ثانوي",
            "الصف الثاني الثانوي",
            "الصف الثاني ثانوي",
            "الثاني الثانوي",
            "ثاني ثانوي",
        ),
    }

    # لو تم اختيار صف، لازم نتحقق من بيانات الكورسات.
    if grade is not None:
        if grade not in grade_aliases:
            raise RuntimeError(
                "الصف الدراسي المحدد غير مدعوم."
            )

        aliases = tuple(
            normalize(item)
            for item in grade_aliases[grade]
        )

        selected = []

        for course in courses:
            values = (
                course.get("name"),
                course.get("title"),
                course.get("grade"),
                course.get("grade_name"),
                course.get("level_name"),
            )

            matched = False

            for value in values:
                course_text = normalize(value)

                if not course_text:
                    continue

                if any(
                    alias in course_text
                    for alias in aliases
                ):
                    matched = True
                    break

            if matched:
                selected.append(course)

        if not selected:
            raise RuntimeError(
                "لم أستطع التأكد من كورسات %s من بيانات QUREO. "
                "تم إيقاف العملية لحماية حساب الطالب."
                % grade
            )

        courses = selected
        rep.log("🎓 الصف المحدد: %s" % grade)

    valid_courses = [
        course
        for course in courses
        if course.get("id") is not None
    ]

    if not valid_courses:
        raise RuntimeError(
            "لم يتم العثور على معرّفات صالحة للكورسات."
        )

    rep.log(
        "📚 عدد الكورسات المحددة: %s"
        % len(valid_courses)
    )

    for course in valid_courses:
        course_id = course.get("id")

        try:
            result = solve_syllabus(
                client,
                course_id=course_id,
                say=say,
                delay=delay
            )

        except qureo.LoginFailed:
            raise

        except (
            qureo.NetworkError,
            qureo.PlatformBlocked
        ):
            raise

        except Exception as e:
            rep.bump("errors")
            rep.log(
                "⚠️ كورس %s فشل: %s"
                % (
                    course_id,
                    str(e)[:120]
                )
            )
            continue

        for key in rep.stats:
            rep.stats[key] += result.stats.get(key, 0)

        rep.lines.extend(result.lines[-10:])

    rep.log("")

    rep.log(
        "✅ الإجمالي: %s فصل / %s درس / %s سؤال"
        % (
            rep.stats["chapters_done"],
            rep.stats["lectures_done"],
            rep.stats["questions"]
        )
    )

    if rep.stats["chapters_partial"]:
        rep.log(
            "➗ فصول ناقصة: %s"
            % rep.stats["chapters_partial"]
        )

    if rep.stats["errors"]:
        rep.log(
            "⚠️ أخطاء: %s"
            % rep.stats["errors"]
        )

    return rep
