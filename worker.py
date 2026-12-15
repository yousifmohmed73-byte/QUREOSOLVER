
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
            "grade": job["grade"] if "grade" in job.keys() else None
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


def process_job(job):
    job_id = job["id"]
    grade = job.get("grade")

    try:
        student_id, student_password = decrypt_credentials(
            job["credential_blob"]
        )

        import qureo
        import solver

        logging.info(
            "Starting job %s | grade=%s",
            job_id,
            grade or "not-selected"
        )

        update_job_message(job_id, "جاري الاتصال بمنصة كيرو...")

        proxy = os.environ.get("QUREO_PROXY")

        client = qureo.QureoClient(
            proxy=proxy,
            timeout=35
        )

        client.login(student_id, student_password)

        update_job_message(job_id, "تم تسجيل الدخول. جاري تحديد الكورسات...")

        def report(message):
            logging.info("Job %s: %s", job_id, message)
            update_job_message(job_id, message)

        # هذه الدالة ستُضاف في تحديث solver.py التالي.
        reporter = solver.solve_all_courses(
            client,
            say=report,
            grade=grade
        )

        if reporter is None:
            raise RuntimeError("محرك الحل لم يرجع تقريرًا.")

        stats = getattr(reporter, "stats", {}) or {}
        lines = getattr(reporter, "lines", []) or []

        if not stats and lines:
            last = str(lines[-1])
            if "مفيش كورسات" in last or "لم يتم العثور" in last:
                raise RuntimeError(last)

        message = (
            "اكتملت محاولة التنفيذ.\n"
            "الفصول المكتملة: %s\n"
            "الدروس المكتملة: %s\n"
            "الأسئلة: %s\n"
            "الأخطاء: %s"
        ) % (
            stats.get("chapters_done", 0),
            stats.get("lectures_done", 0),
            stats.get("questions", 0),
            stats.get("errors", 0)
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
            logging.exception("Could not refund failed job %s", job_id)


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
