
# -*- coding: utf-8 -*-
"""
Answer engine compatible with solver.py.
Keeps the original AI configuration and answers.json storage.
"""

import hashlib
import json
import os
import re
import threading
from typing import Any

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


# ---------------------------------------------------------
# Environment settings
# ---------------------------------------------------------

def _env_paths():
    paths = []
    for name in ENV_FILES:
        path = os.path.join(HERE, name)
        if os.path.exists(path):
            paths.append(path)
    return paths


def _stamp(paths):
    result = []
    for path in paths:
        try:
            stat = os.stat(path)
            result.append((path, stat.st_mtime_ns, stat.st_size))
        except OSError:
            result.append((path, None, None))
    return tuple(result)


def load_env(force=False):
    loaded = {}

    for path in _env_paths():
        try:
            with open(path, encoding="utf-8", errors="ignore") as file:
                for line in file:
                    line = line.strip()

                    if not line or line.startswith("#") or "=" not in line:
                        continue

                    if line.startswith("export "):
                        line = line[7:].strip()

                    key, value = line.split("=", 1)
                    key = key.strip()
                    value = value.strip().strip('"').strip("'")

                    if not key:
                        continue

                    if force or not os.environ.get(key):
                        os.environ[key] = value

                    loaded[key] = value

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
    except (TypeError, ValueError):
        AI_TIMEOUT = 90

    return bool(AI_BASE and AI_KEY)


def reload_env(force=True):
    load_env(force=force)
    _env_state["stamp"] = _stamp(_env_paths())
    return _apply_env()


def _maybe_reload():
    paths = _env_paths()
    stamp = _stamp(paths)

    if stamp != _env_state["stamp"] or (not AI_KEY and paths):
        _env_state["stamp"] = stamp
        load_env()
        _apply_env()

    return ai_available()


def env_keys():
    return list(_env_state.get("loaded") or [])


load_env()
_apply_env()
_env_state["stamp"] = _stamp(_env_paths())


# ---------------------------------------------------------
# Local answers storage
# ---------------------------------------------------------

def _norm(text):
    text = (text or "").strip().lower()
    return re.sub(r"\s+", " ", text)


def _hash(text):
    return hashlib.sha1(
        _norm(text).encode("utf-8")
    ).hexdigest()[:16]


_answers_lock = threading.Lock()


def load_answers():
    try:
        with open(ANSWERS_PATH, encoding="utf-8") as file:
            return json.load(file) or {}
    except Exception:
        return {}


def save_answers(data):
    temp_path = ANSWERS_PATH + ".tmp"

    with open(temp_path, "w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)

    os.replace(temp_path, ANSWERS_PATH)


def remember(question, answer):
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


# ---------------------------------------------------------
# AI answer provider
# ---------------------------------------------------------

def ai_available():
    return bool(AI_BASE and AI_KEY)


def status():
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
        "أنت مساعد تعليمي. أجب عن السؤال بدقة، "
        "وأرجع الإجابة النهائية بوضوح."
    )

    user = question

    if context:
        user = "السياق:\n%s\n\nالسؤال:\n%s" % (context, question)

    try:
        response = requests.post(
            AI_BASE + "/chat/completions",
            headers={
                "Authorization": "Bearer " + AI_KEY,
                "Content-Type": "application/json",
            },
            json={
                "model": AI_MODEL,
                "temperature": 0,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            },
            timeout=AI_TIMEOUT,
        )

        if response.status_code >= 400:
            return None

        data = response.json()
        result = data["choices"][0]["message"]["content"] or ""
        result = result.strip()
        result = re.sub(r"^```[a-zA-Z]*\n?", "", result)
        result = re.sub(r"\n?```$", "", result).strip()

        return result or None

    except Exception:
        return None


def answer(question, context=""):
    return local_answer(question) or ai_answer(question, context)


# ---------------------------------------------------------
# Solver compatibility helpers
# ---------------------------------------------------------

def normalize_text(value: Any) -> str:
    if value is None:
        return ""

    text = str(value).strip().lower()
    text = text.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
    text = text.replace("ى", "ي").replace("ة", "ه")
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"[؟?!.،,:;]+", "", text)

    return text.strip()


def _first(data: dict, keys: tuple):
    if not isinstance(data, dict):
        return None

    for key in keys:
        value = data.get(key)

        if value not in (None, "", [], {}):
            return value

    return None


def _walk_questions(node: Any):
    if isinstance(node, dict):
        keys = {
            str(key).lower().replace("-", "_")
            for key in node.keys()
        }

        markers = {
            "question",
            "prompt",
            "question_text",
            "questiontext",
            "statement",
            "content",
        }

        if keys.intersection(markers):
            yield node

        for value in node.values():
            yield from _walk_questions(value)

    elif isinstance(node, list):
        for item in node:
            yield from _walk_questions(item)


def _option_text(option: Any) -> str:
    if isinstance(option, str):
        return option.strip()

    if isinstance(option, dict):
        value = _first(option, (
            "text",
            "title",
            "label",
            "value",
            "content",
            "name",
            "answer",
        ))

        if value is not None:
            return str(value).strip()

    return ""


# ---------------------------------------------------------
# AnswerEngine class
# ---------------------------------------------------------

class AnswerEngine:

    def __init__(self):
        pass

    def questions_of(self, detail: dict) -> list:
        if not isinstance(detail, dict):
            return []

        found = []
        seen = set()

        for raw in _walk_questions(detail):
            prompt = _first(raw, (
                "prompt",
                "question",
                "question_text",
                "questionText",
                "text",
                "statement",
                "content",
                "title",
            ))

            if isinstance(prompt, dict):
                prompt = _first(prompt, (
                    "text",
                    "content",
                    "title",
                    "value",
                ))

            if not isinstance(prompt, (str, int, float)):
                continue

            prompt = str(prompt).strip()

            if not prompt:
                continue

            normalized = normalize_text(prompt)

            if not normalized or normalized in seen:
                continue

            seen.add(normalized)

            options = _first(raw, (
                "options",
                "choices",
                "answers",
                "alternatives",
                "responses",
            ))

            if not isinstance(options, list):
                options = []

            clean_options = []

            for option in options:
                option_text = _option_text(option)

                if option_text:
                    clean_options.append({
                        "text": option_text,
                        "raw": option,
                    })

            question_id = _first(raw, (
                "id",
                "question_id",
                "questionId",
                "uuid",
                "key",
            ))

            found.append({
                "id": str(question_id) if question_id is not None else "",
                "prompt": prompt,
                "options": clean_options,
                "raw": raw,
            })

        return found

    def solve(self, question: dict, activity_id=None):
        if not isinstance(question, dict):
            return None

        prompt = str(question.get("prompt") or "").strip()

        if not prompt:
            return None

        options = question.get("options") or []
        context = ""

        if options:
            context = "الاختيارات:\n" + "\n".join(
                "%s. %s" % (index + 1, item["text"])
                for index, item in enumerate(options)
            )

        # Use the functions defined in this same module.
        result = answer(prompt, context)

        if result is None:
            return None

        result = str(result).strip()

        if not result:
            return None

        normalized_result = normalize_text(result)

        for index, option in enumerate(options):
            option_text = option.get("text", "")
            normalized_option = normalize_text(option_text)

            if (
                normalized_result == normalized_option
                or normalized_option in normalized_result
                or normalized_result in normalized_option
            ):
                return {
                    "value": option_text,
                    "text": option_text,
                    "option": option.get("raw"),
                    "index": index,
                }

        if result.isdigit() and options:
            number = int(result)

            if 1 <= number <= len(options):
                option = options[number - 1]

                return {
                    "value": option["text"],
                    "text": option["text"],
                    "option": option.get("raw"),
                    "index": number - 1,
                }

        return {
            "value": result,
            "text": result,
        }

    def build_payloads(
        self,
        activity: dict,
        question: dict,
        answer_data: dict
    ) -> list:

        activity_id = activity.get("id")
        question_id = question.get("id")

        raw_answer = answer_data.get("option")
        answer_value = answer_data.get("value")
        answer_text = answer_data.get("text") or answer_value

        if isinstance(raw_answer, dict):
            option_id = _first(raw_answer, (
                "id",
                "option_id",
                "optionId",
                "value",
            ))
        else:
            option_id = raw_answer

        payloads = []

        def add(payload):
            if payload not in payloads:
                payloads.append(payload)

        if question_id:
            add({
                "question_id": question_id,
                "answer": answer_value,
            })

            add({
                "questionId": question_id,
                "answer": answer_value,
            })

            add({
                "question_id": question_id,
                "answer_text": answer_text,
            })

        if activity_id and question_id:
            add({
                "activity_id": activity_id,
                "question_id": question_id,
                "answer": answer_value,
            })

        if option_id is not None:
            if question_id:
                add({
                    "question_id": question_id,
                    "answer_id": option_id,
                })

                add({
                    "questionId": question_id,
                    "selectedOptionId": option_id,
                })

            add({
                "answer_id": option_id,
            })

        add({"answer": answer_value})
        add({"answer": answer_text})
        add({"value": answer_value})
        add({"response": answer_value})

        return payloads

    def response_is_correct(self, response: Any):
        if isinstance(response, bool):
            return response

        if not isinstance(response, (dict, list)):
            return None

        true_keys = {
            "iscorrect",
            "correct",
            "is_correct",
            "success",
            "passed",
        }

        false_keys = {
            "incorrect",
            "isincorrect",
            "is_wrong",
            "wrong",
        }

        def inspect(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    normalized_key = str(key).lower().replace("-", "_")

                    if normalized_key in true_keys:
                        if value is True:
                            return True
                        if value is False:
                            return False

                    if normalized_key in false_keys and value is True:
                        return False

                    result = inspect(value)

                    if result is not None:
                        return result

            elif isinstance(node, list):
                for item in node:
                    result = inspect(item)

                    if result is not None:
                        return result

            return None

        return inspect(response)

    def learn(
        self,
        question: dict,
        answer_data: dict,
        activity_id=None
    ):
        prompt = str(question.get("prompt") or "").strip()
        value = answer_data.get("value") or answer_data.get("text")

        if not prompt or value is None:
            return False

        return remember(prompt, value)
