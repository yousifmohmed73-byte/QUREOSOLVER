"""إعدادات المشروع QUREO SOLVER.

كل المسارات والإعدادات القابلة للتغيير في مكان واحد.
الإعدادات القابلة للتعديل من الواجهة تُحفظ في data/settings.json
(رابط المنصة، المهلة، عدد المحاولات، الحفظ في samples ... إلخ).
"""
from __future__ import annotations

import json
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("QUREO_DATA_DIR", str(BASE_DIR / "data")))
SAMPLES_DIR = Path(os.getenv("QUREO_SAMPLES_DIR", str(BASE_DIR / "samples")))
LOGS_DIR = Path(os.getenv("QUREO_LOGS_DIR", str(BASE_DIR / "logs")))

for _p in (DATA_DIR, SAMPLES_DIR, LOGS_DIR):
    _p.mkdir(parents=True, exist_ok=True)

SETTINGS_FILE = DATA_DIR / "settings.json"
ANSWERS_FILE = DATA_DIR / "answers.json"
GRADE_MAP_FILE = DATA_DIR / "grade_map.json"
ROUTES_FILE = DATA_DIR / "routes.json"
LOGIN_ROUTES_FILE = DATA_DIR / "login_routes.json"
SESSION_FILE = DATA_DIR / "session.json"

DEFAULT_SETTINGS = {
    "base_url": os.getenv("QUREO_BASE_URL", "").rstrip("/"),
    "timeout": 30,
    "max_retries": 3,
    "delay_between_requests": 0.6,
    "save_samples": True,
    "login_routes": [],
    "prefer_saved_session": True,
    "browser_mode": os.getenv("QUREO_BROWSER_MODE", "1") == "1",
    "browser_headless": os.getenv("QUREO_BROWSER_HEADLESS", "0") == "1",
}

COST_PER_JOB = int(os.getenv("COST_PER_JOB", "3"))
REFUND_ON_FAIL = os.getenv("REFUND_ON_FAIL", "1") == "1"
MAX_ACTIVE_JOBS_PER_USER = int(os.getenv("MAX_ACTIVE_JOBS_PER_USER", "2"))
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "2"))

SECRET_KEY = os.getenv("SECRET_KEY", "qureo-solver-dev-secret-change-me")


def load_settings() -> dict:
    data = dict(DEFAULT_SETTINGS)

    if SETTINGS_FILE.exists():
        try:
            saved = json.loads(SETTINGS_FILE.read_text("utf-8"))
            if isinstance(saved, dict):
                data.update(saved)
        except Exception:
            pass

    if not data.get("base_url"):
        data["base_url"] = os.getenv("QUREO_BASE_URL", "").rstrip("/")

    return data


def save_settings(patch: dict) -> dict:
    data = load_settings()

    for k, v in (patch or {}).items():
        if k in DEFAULT_SETTINGS:
            data[k] = v

    SETTINGS_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        "utf-8",
    )

    return data


def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text("utf-8"))
        except Exception:
            return default

    return default


def save_json(path: Path, data) -> None:
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        "utf-8",
    )
