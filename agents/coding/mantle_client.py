"""
Mantle LLM client (Bedrock-backed, OpenAI-compatible API).

Requires MANTLE_API_KEY and MANTLE_BASE_URL in environment.
"""

from __future__ import annotations

import logging
import os
import re

import urllib3
from openai import APIError, OpenAI

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
os.environ.setdefault("PYTHONHTTPSVERIFY", "0")

logger = logging.getLogger(__name__)

MANTLE_BASE_URL = os.environ.get(
    "MANTLE_BASE_URL", "https://bedrock-mantle.us-east-1.api.aws/v1"
)

_MODEL_PRIMARY = "qwen.qwen3-235b-a22b-2507"
_MODEL_FALLBACK = "nvidia.nemotron-super-3-120b"

_client: OpenAI | None = None


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        _client = OpenAI(
            base_url=MANTLE_BASE_URL,
            api_key=os.environ["MANTLE_API_KEY"],
            default_headers={"openai-project": "default"},
            http_client=__import__("httpx").Client(verify=False),
        )
    return _client


def _call(
    model: str, system: str, user: str, temperature: float = 0.0, max_tokens: int = 4096
) -> str:
    response = _get_client().chat.completions.create(
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    )
    return response.choices[0].message.content


class MantleClient:
    def call(
        self, system: str, user: str, temperature: float = 0.0, max_tokens: int = 4096
    ) -> str:
        try:
            return _call(_MODEL_PRIMARY, system, user, temperature, max_tokens)
        except APIError as exc:
            logger.warning(
                "%s failed (%s), falling back to %s",
                _MODEL_PRIMARY,
                exc,
                _MODEL_FALLBACK,
            )
            return _call(_MODEL_FALLBACK, system, user, temperature, max_tokens)


def call(
    system: str, user: str, temperature: float = 0.0, max_tokens: int = 4096
) -> str:
    return MantleClient().call(system, user, temperature, max_tokens)


def strip_llm_wrapper(raw: str) -> str:
    if not raw:
        return raw
    raw = raw.strip()
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
    if raw.startswith("```"):
        parts = raw.split("```")
        inner = parts[1] if len(parts) > 1 else ""
        if inner.startswith("json"):
            inner = inner[4:]
        raw = inner.strip()
    return raw
