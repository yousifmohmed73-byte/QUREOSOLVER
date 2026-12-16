
# -*- coding: utf-8 -*-
"""
Answer engine compatible with solver.py.

Provides:
- normalize_text
- AnswerEngine.questions_of
- AnswerEngine.solve
- AnswerEngine.build_payloads
- AnswerEngine.response_is_correct
- AnswerEngine.learn
"""

import re
from typing import Any

import answer_engine as answer_store


def normalize_text(value: Any) -> str:
    """Normalize text for matching questions and answers."""
    if value is None:
        return ""

    text = str(value).strip().lower()
    text = text.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
    text = text.replace("ى", "ي").replace("ة", "ه")
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"[؟?!.،,:;]+", "", text)
    return text.strip()


def _first(data: dict, keys: tuple):
    for key in keys:
        value = data.get(key)
        if value not in (None, "", [], {}):
            return value
    return None


def _walk_questions(node: Any):
    """Find question-like dictionaries in nested activity data."""
    if isinstance(node, dict):
        keys = {
            str(k).lower().replace("-", "_")
            for k in node.keys()
        }

        question_markers = {
            "question", "prompt", "question_text",
            "questiontext", "statement", "content"
        }

        if keys.intersection(question_markers):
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
            "text", "title", "label", "value",
            "content", "name", "answer"
        ))
        if value is not None:
            return str(value).strip()

    return ""


class AnswerEngine:
    """Question extraction, answer lookup and submission payload helpers."""

    def __init__(self):
        pass

    def questions_of(self, detail: dict) -> list[dict]:
        if not isinstance(detail, dict):
            return []

        found = []
        seen = set()

        for raw in _walk_questions(detail):
            prompt = _first(raw, (
                "prompt", "question", "question_text",
                "questionText", "text", "statement",
                "content", "title"
            ))

            if isinstance(prompt, dict):
                prompt = _first(prompt, (
                    "text", "content", "title", "value"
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
                "options", "choices", "answers",
                "alternatives", "responses"
            ))

            if not isinstance(options, list):
                options = []

            clean_options = []
            for option in options:
                text = _option_text(option)
                if text:
                    clean_options.append({
                        "text": text,
                        "raw": option
                    })

            question_id = _first(raw, (
                "id", "question_id", "questionId",
                "uuid", "key"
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

        context = ""
        options = question.get("options") or []

        if options:
            context = "الاختيارات:\n" + "\n".join(
                f"{i + 1}. {item['text']}"
                for i, item in enumerate(options)
            )

        result = answer_store.answer(prompt, context)

        if result is None:
            return None

        result = str(result).strip()
        if not result:
            return None

        # Match an AI/text answer to an existing option when possible.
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

        # Numeric answer may refer to an option number.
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
        answer: dict
    ) -> list[dict]:
        """Build common answer request formats from actual question data."""

        activity_id = activity.get("id")
        question_id = question.get("id")

        raw_answer = answer.get("option")
        answer_value = answer.get("value")
        answer_text = answer.get("text") or answer_value

        if isinstance(raw_answer, dict):
            option_id = _first(raw_answer, (
                "id", "option_id", "optionId", "value"
            ))
        else:
            option_id = raw_answer

        payloads = []

        def add(payload):
            if payload not in payloads:
                payloads.append(payload)

        # Common question/answer formats.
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
        """Return True/False only when the response clearly says so."""
        if isinstance(response, bool):
            return response

        if not isinstance(response, (dict, list)):
            return None

        true_keys = {
            "iscorrect", "correct", "is_correct",
            "success", "passed"
        }

        false_keys = {
            "incorrect", "isincorrect", "is_wrong",
            "wrong"
        }

        def inspect(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    normalized_key = (
                        str(key).lower().replace("-", "_")
                    )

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
        answer: dict,
        activity_id=None
    ):
        """Save an answer for future reuse."""
        prompt = str(question.get("prompt") or "").strip()
        value = answer.get("value") or answer.get("text")

        if not prompt or value is None:
            return False

        return answer_store.remember(prompt, value)
