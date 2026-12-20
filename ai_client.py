import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import requests
from dotenv import load_dotenv

load_dotenv(override=True)

logger = logging.getLogger("resumefit")

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DECISION_MODEL = "gemini-decision-1"

# Free-tier aware fallback chains:
# - High-volume tasks (analyze, compare, cover letter): 1,000 RPD across Flash-Lite + 14.4K RPD Gemma overflow
# - Final resume tailor: tries flagship 20-RPD models first, then silently steps down to Flash-Lite & Gemma
DEFAULT_CHAINS: Dict[str, List[str]] = {
    "analyze": [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemma-4-31b-it",
        "gemma-4-26b-a4b-it",
    ],
    "tailor": [
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemma-4-31b-it",
    ],
    "cover_letter": [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemma-4-31b-it",
    ],
}

TEXT_TIMEOUT = (15, 110)
DECISION_TIMEOUT = (10, 25)


def get_api_key() -> str:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise ValueError(
            "Server configuration error: GEMINI_API_KEY is not set. "
            "Please add your Gemini API key to .env or Render Environment Variables."
        )
    return api_key


def get_model_chain(task: str = "analyze") -> List[str]:
    base_chain = list(DEFAULT_CHAINS.get(task, DEFAULT_CHAINS["analyze"]))
    env_override = os.environ.get("GEMINI_MODEL", "").strip()

    # Keep Flash-Lite primary for analyze/cover_letter unless user explicitly sets a Flash-Lite override
    if env_override:
        if task == "tailor" or "lite" in env_override.lower():
            if env_override in base_chain:
                base_chain.remove(env_override)
            base_chain.insert(0, env_override)

    # Deduplicate while preserving order
    seen = set()
    ordered: List[str] = []
    for m in base_chain:
        if m and m not in seen:
            seen.add(m)
            ordered.append(m)
    return ordered


def _parse_json_lenient(raw_text: str) -> Dict[str, Any]:
    cleaned = raw_text.strip()
    # Strip Gemma/thought channel blocks if any appear
    cleaned = re.sub(r"<\|channel>thought.*?<\|/channel>", "", cleaned, flags=re.DOTALL | re.IGNORECASE)
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    cleaned = cleaned.strip()

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            return json.loads(cleaned[start : end + 1])
        raise


def _build_generate_payload(
    model: str,
    system_prompt: str,
    user_prompt: str,
    thinking_level: str,
) -> Dict[str, Any]:
    is_gemma = model.lower().startswith("gemma-")
    is_gemini_3_or_4 = model.lower().startswith(("gemini-3", "gemini-4"))

    gen_config: Dict[str, Any] = {}

    if not is_gemma:
        gen_config["responseMimeType"] = "application/json"

    if is_gemini_3_or_4:
        # Omit temperature/topP/topK on Gemini 3.5+ / 4 to avoid deprecated parameter issues
        gen_config["thinkingConfig"] = {"thinkingLevel": thinking_level}
    elif not is_gemma:
        gen_config["temperature"] = 0.2

    payload: Dict[str, Any] = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
    }
    if gen_config:
        payload["generationConfig"] = gen_config
    return payload


def call_text_model_json(
    system_prompt: str,
    user_prompt: str,
    task: str = "analyze",
    thinking_level: str = "minimal",
) -> Tuple[Dict[str, Any], str]:
    """
    Calls Gemini/Gemma text models across the free-tier fallback chain.
    Returns (parsed_json_dict, model_used).
    """
    api_key = get_api_key()
    models = get_model_chain(task)
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }

    last_error: Optional[Exception] = None

    for model in models:
        url = f"{GEMINI_BASE_URL}/models/{model}:generateContent"
        payload = _build_generate_payload(model, system_prompt, user_prompt, thinking_level)

        # Keep Gemma prompts compact enough for the 16K TPM free-tier ceiling
        if model.lower().startswith("gemma-") and len(user_prompt) > 14000:
            trimmed_prompt = user_prompt[:14000] + "\n[Truncated for model token limit]"
            payload["contents"] = [{"role": "user", "parts": [{"text": trimmed_prompt}]}]

        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=TEXT_TIMEOUT)

            if resp.status_code in (401, 403):
                raise ValueError("Gemini API authentication failed. Please verify GEMINI_API_KEY.")

            if resp.status_code in (404, 429, 500, 502, 503, 504):
                logger.warning(
                    "Model %s returned HTTP %d for task=%s; trying next fallback.",
                    model,
                    resp.status_code,
                    task,
                )
                last_error = RuntimeError(f"Model {model} unavailable (HTTP {resp.status_code})")
                time.sleep(0.5)
                continue

            if resp.status_code == 400:
                logger.warning("Model %s rejected request (HTTP 400); trying next fallback.", model)
                last_error = RuntimeError(f"Model {model} returned HTTP 400")
                continue

            resp.raise_for_status()
            data = resp.json()
            candidates = data.get("candidates") or []
            if not candidates:
                last_error = RuntimeError(f"Model {model} returned no candidates.")
                continue

            parts = candidates[0].get("content", {}).get("parts") or []
            text_chunks = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text")]
            raw_text = "\n".join(text_chunks).strip()
            if not raw_text:
                last_error = RuntimeError(f"Model {model} returned empty text.")
                continue

            parsed = _parse_json_lenient(raw_text)
            logger.info("Task=%s served by %s", task, model)
            return parsed, model

        except ValueError:
            raise
        except Exception as exc:
            last_error = exc
            logger.warning("Model %s failed (%s); trying next fallback.", model, type(exc).__name__)
            time.sleep(0.5)

    raise RuntimeError(
        f"All configured AI models were temporarily busy or timed out. Please try again shortly. ({last_error})"
    )


def call_decisions_api(
    input_text: str,
    questions: Dict[str, Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """
    Calls POST /v1beta/decisions with gemini-decision-1 (200 RPM / 10K RPD free tier, 0 output tokens).
    Returns the 'answers' dict on success, or None on failure so callers fall back cleanly.
    """
    try:
        api_key = get_api_key()
    except ValueError:
        return None

    url = f"{GEMINI_BASE_URL}/decisions"
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }
    payload = {
        "model": DECISION_MODEL,
        "input": input_text[:45000],
        "questions": questions,
    }

    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=DECISION_TIMEOUT)
        if resp.status_code != 200:
            logger.warning("Decisions API returned HTTP %d; falling back to text-model rubrics.", resp.status_code)
            return None
        data = resp.json()
        answers = data.get("answers")
        if isinstance(answers, dict) and answers:
            logger.info("Decisions API (%s) evaluated %d rubric questions.", DECISION_MODEL, len(answers))
            return answers
        return None
    except Exception as exc:
        logger.warning("Decisions API failed (%s); falling back to text-model rubrics.", type(exc).__name__)
        return None