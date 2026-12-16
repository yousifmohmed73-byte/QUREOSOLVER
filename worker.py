
import os
import time
import sqlite3
import hashlib
import base64
import logging

import psycopg
from psycopg.rows import dict_row
from cryptography.fernet import Fernet

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
DATABASE_PATH = os.environ.get("DATABASE_PATH", "qureo.db")

SECRET_KEY = os.environ.get("SECRET_KEY")
if not SECRET_KEY:
    raise RuntimeError("يجب ضبط SECRET_KEY في إعدادات Worker")

ENCRYPTION_KEY = base64.urlsafe_b64encode(
    hashlib.sha256(
        (SECRET_KEY + "|QUREO-JOB-ENCRYPTION").encode()
    ).digest()
)
fernet = Fernet(ENCRYPTION_KEY)

POLL_SECONDS = 5

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)


def connect_db():
    if DATABASE_URL:
        return psycopg.connect(
            DATABASE_URL,
            row_factory=dict_row,
            connect_timeout=20
        )

    con = sqlite3.connect(DATABASE_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def execute(con, sql, params=()):
    if DATABASE_URL:
        sql = sql.replace("?", "%s")
    return con.execute(sql, params)


def decrypt_credentials(blob):
    raw = fernet.decrypt(blob.encode()).decode()
    student_id, student_password = raw.split("\n", 1)
    return student_id, student_password


def claim_job():
    con = connect_db()

    try:
        if DATABASE_URL:
            job = execute(con, """
                SELECT id, credential_blob, grade
                FROM jobs
                WHERE status='queued'
                  AND credential_blob IS NOT NULL
                ORDER BY created_at ASC
                LIMIT 1
                FOR UPDATE SKIP LOCKED
            """).fetchone()
        else:
            con.execute("BEGIN IMMEDIATE")
            job = execute(con, """
                SELECT id, credential_blob, grade
                FROM jobs
                WHERE status='queued'
                  AND credential_blob IS NOT NULL
                ORDER BY created_at ASC
                LIMIT 1
            """).fetchone()

        if not job:
            con.commit()
            return None

        changed = execute(con, """
            UPDATE jobs
            SET status='running',
                message='جاري تجهيز العملية.'
            WHERE id=? AND status='queued'
        """, (job["id"],))

        if changed.rowcount != 1:
            con.rollback()
            return None

        con.commit()

        return {
            "id": job["id"],
            "credential_blob": job["credential_blob"],
            "grade": job["grade"]
        }

    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def update_job_message(job_id, message):
    con = connect_db()
    try:
        execute(con, """
            UPDATE jobs
            SET message=?
            WHERE id=? AND status='running'
        """, (str(message)[:3000], job_id))
        con.commit()
    except Exception:
        con.rollback()
        logging.exception("Could not update job message %s", job_id)
    finally:
        con.close()


def complete_job(job_id, message):
    con = connect_db()
    try:
        execute(con, """
            UPDATE jobs
            SET status='completed',
                message=?,
                credential_blob=NULL
            WHERE id=? AND status='running'
        """, (str(message)[:3000], job_id))
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def fail_job_and_refund(job_id, reason="فشلت العملية. تمت إعادة الرصيد."):
    con = connect_db()

    try:
        if DATABASE_URL:
            job = execute(con, """
                SELECT user_id, charged_credits, refunded
                FROM jobs
                WHERE id=?
                FOR UPDATE
            """, (job_id,)).fetchone()
        else:
            con.execute("BEGIN IMMEDIATE")
            job = execute(con, """
                SELECT user_id, charged_credits, refunded
                FROM jobs
                WHERE id=?
            """, (job_id,)).fetchone()

        if not job:
            con.commit()
            return

        if not job["refunded"]:
            execute(con, """
                UPDATE users
                SET credits=credits+?
                WHERE id=?
            """, (job["charged_credits"], job["user_id"]))

        execute(con, """
            UPDATE jobs
            SET status='failed',
                message=?,
                refunded=1,
                credential_blob=NULL
            WHERE id=?
        """, (str(reason)[:3000], job_id))

        con.commit()

    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def normalize_grade(value):
    value = str(value or "").strip()

    if value in ("أولى ثانوي", "الصف الأول الثانوي", "1", "10"):
        return "1"

    if value in ("ثانية ثانوي", "الصف الثاني الثانوي", "2", "11"):
        return "2"

    return None


def process_job(job):
    job_id = job["id"]
    client = None

    try:
        student_id, student_password = decrypt_credentials(
            job["credential_blob"]
        )

        from qureo import QureoClient
        from solver import Solver
        from answer_engine import AnswerEngine

        grade = normalize_grade(job.get("grade"))

        if not grade:
            raise RuntimeError(
                "الصف الدراسي غير معروف. أعد إرسال الطلب واختر الصف."
            )

        logging.info(
            "Starting job %s | grade=%s",
            job_id,
            grade
        )

        update_job_message(
            job_id,
            "جاري تجهيز محرك QUREO..."
        )

        # QureoClient يقرأ إعدادات الاتصال من config.py
        client = QureoClient(job_id=job_id)

        def emit(stage, message="", percent=None, **kwargs):
            if message:
                logging.info(
                    "Job %s | %s | %s",
                    job_id,
                    stage,
                    message
                )
                update_job_message(job_id, message)

        update_job_message(
            job_id,
            "تم تجهيز المحرك. جاري بدء تسجيل الدخول..."
        )

        engine = AnswerEngine()

        solver = Solver(
            client=client,
            engine=engine,
            grade=grade,
            emit=emit
        )

        # تسجيل الدخول يتم داخل Solver.run مرة واحدة.
        stats = solver.run(
            student_code=student_id,
            password=student_password
        )

        if not isinstance(stats, dict):
            raise RuntimeError(
                "محرك الحل لم يرجع تقريرًا صالحًا."
            )

        message = (
            "اكتملت العملية.\n"
            "الصف: %s\n"
            "الكورسات: %s\n"
            "الفصول: %s\n"
            "الدروس: %s\n"
            "الأنشطة المكتملة: %s\n"
            "الأنشطة المحلولة: %s\n"
            "الأسئلة التي تمت معالجتها: %s\n"
            "الأسئلة التي تحتاج إجابة: %s\n"
            "الأخطاء: %s"
        ) % (
            stats.get("grade_label", grade),
            stats.get("courses_matched", 0),
            stats.get("chapters", 0),
            stats.get("lessons", 0),
            stats.get("activities_completed", 0),
            stats.get("activities_solved", 0),
            stats.get("questions_solved", 0),
            stats.get("needs_answer", 0),
            len(stats.get("errors", []))
        )

        complete_job(job_id, message)
        logging.info("Completed job %s", job_id)

    except Exception as exc:
        logging.exception("Job %s failed", job_id)

        try:
            fail_job_and_refund(
                job_id,
                "فشلت العملية: %s — تمت إعادة الرصيد." % str(exc)[:500]
            )
        except Exception:
            logging.exception(
                "Could not refund failed job %s",
                job_id
            )

    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def main():
    logging.info("QUREO Worker started")

    while True:
        try:
            job = claim_job()

            if job:
                process_job(job)
            else:
                time.sleep(POLL_SECONDS)

        except KeyboardInterrupt:
            logging.info("Worker stopped")
            break

        except Exception:
            logging.exception("Worker loop error")
            time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
