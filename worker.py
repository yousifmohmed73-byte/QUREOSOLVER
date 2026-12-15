
import os
import time
import sqlite3
import hashlib
import base64
import logging

import psycopg
from psycopg.rows import dict_row
from cryptography.fernet import Fernet

# =====================================
# الإعدادات
# =====================================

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


# =====================================
# اتصال قاعدة البيانات
# =====================================

def connect_db():
    if DATABASE_URL:
        return psycopg.connect(
            DATABASE_URL,
            row_factory=dict_row,
            connect_timeout=20
        )

    con = sqlite3.connect(
        DATABASE_PATH,
        timeout=30
    )
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def execute(con, sql, params=()):
    if DATABASE_URL:
        sql = sql.replace("?", "%s")

    return con.execute(sql, params)


# =====================================
# فك تشفير بيانات QUREO
# =====================================

def decrypt_credentials(blob):
    raw = fernet.decrypt(blob.encode()).decode()
    student_id, student_password = raw.split("\n", 1)
    return student_id, student_password


# =====================================
# سحب عملية واحدة من الانتظار
# =====================================

def claim_job():
    con = connect_db()

    try:
        if DATABASE_URL:
            # يمنع أكثر من Worker من أخذ نفس العملية
            job = execute(con, """
                SELECT id, credential_blob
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
                SELECT id, credential_blob
                FROM jobs
                WHERE status='queued'
                  AND credential_blob IS NOT NULL
                ORDER BY created_at ASC
                LIMIT 1
            """).fetchone()

        if not job:
            con.commit()
            return None

        execute(con, """
            UPDATE jobs
            SET status='running',
                message='جاري تنفيذ العملية.'
            WHERE id=? AND status='queued'
        """, (job["id"],))

        con.commit()

        return {
            "id": job["id"],
            "credential_blob": job["credential_blob"]
        }

    except Exception:
        con.rollback()
        raise

    finally:
        con.close()


# =====================================
# تحديث حالة العملية
# =====================================

def complete_job(job_id, message):
    con = connect_db()

    try:
        execute(con, """
            UPDATE jobs
            SET status='completed',
                message=?,
                credential_blob=NULL
            WHERE id=? AND status='running'
        """, (message, job_id))

        con.commit()

    except Exception:
        con.rollback()
        raise

    finally:
        con.close()


# =====================================
# الفشل وإرجاع النقاط
# =====================================

def fail_job_and_refund(job_id):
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
            """, (
                job["charged_credits"],
                job["user_id"]
            ))

        execute(con, """
            UPDATE jobs
            SET status='failed',
                message='فشلت العملية. تمت إعادة الرصيد.',
                refunded=1,
                credential_blob=NULL
            WHERE id=?
        """, (job_id,))

        con.commit()

    except Exception:
        con.rollback()
        raise

    finally:
        con.close()


# =====================================
# تشغيل محرك QUREO
# =====================================

def process_job(job):
    job_id = job["id"]

    try:
        student_id, student_password = decrypt_credentials(
            job["credential_blob"]
        )

        # استيراد المحرك عند الحاجة
        import qureo
        import solver

        logging.info("Starting job %s", job_id)

        proxy = os.environ.get("QUREO_PROXY")

        client = qureo.QureoClient(
            proxy=proxy,
            timeout=35
        )

        client.login(student_id, student_password)

        reporter = solver.solve_all_courses(client)

        message = "اكتملت العملية بنجاح."

        if hasattr(reporter, "stats"):
            message += " " + str(reporter.stats)

        complete_job(job_id, message)

        logging.info("Completed job %s", job_id)

    except Exception:
        logging.exception("Job %s failed", job_id)

        try:
            fail_job_and_refund(job_id)
        except Exception:
            logging.exception(
                "Could not refund failed job %s",
                job_id
            )


# =====================================
# الحلقة الرئيسية
# =====================================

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
