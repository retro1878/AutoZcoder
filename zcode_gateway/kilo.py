"""Kilo Free: anonymous OpenAI-compatible upstream, no account.

Kilo's gateway answers ``/api/gateway/v1/chat/completions`` without any
credential for the models its catalog marks ``isFree`` (14 on 2026-12-19,
``kilo-auto/free`` among them). The allowance is per network address: once it
is spent every free model answers 429 ``PROMOTION_MODEL_LIMIT_REACHED``, and a
model that is not free answers 401 ``PAID_MODEL_AUTH_REQUIRED``.

This is a pass-through on purpose. The ZCode pipeline builds an Anthropic
body, acquires a pooled account and stamps a fingerprint — none of which
applies here — so a ``kilo/`` model is served straight from this module and
never enters it. (Same prefix trick Polygate uses.)
"""
from __future__ import annotations

import json
import re
import time
from typing import Any

from .config import KiloConfig

PREFIX = "kilo/"
# A 429 without Retry-After: the allowance is gone for this address for a
# while, so one request after this pause finds out whether it lifted.
LIMIT_PAUSE_S = 30 * 60
# Safety classifiers and other non-chat entries are marked free but cannot
# hold a conversation.
_NOT_CHAT = re.compile(r"content-safety|guard|moderation", re.I)


class KiloLimit(Exception):
    """The address-wide free allowance is spent."""

    def __init__(self, retry_in_s: int):
        super().__init__("free allowance reached for this address")
        self.retry_in_s = retry_in_s


class Kilo:
    def __init__(self, cfg: KiloConfig | None = None) -> None:
        self.cfg = cfg or KiloConfig()
        self._models: list[dict] = []
        self._fetched_at = 0.0
        self._limited_until = 0.0

    # ---- addressing -------------------------------------------------------- #
    @property
    def enabled(self) -> bool:
        return bool(self.cfg.enabled)

    @property
    def base(self) -> str:
        return (self.cfg.base_url or KiloConfig().base_url).rstrip("/")

    @staticmethod
    def is_kilo(model: str | None) -> bool:
        return isinstance(model, str) and model.lower().startswith(PREFIX)

    def upstream_id(self, model: str) -> str:
        """`kilo/kilo-auto/free` -> `kilo-auto/free`."""
        return model[len(PREFIX):] if self.is_kilo(model) else model

    # ---- catalog ----------------------------------------------------------- #
    @property
    def stale(self) -> bool:
        return time.time() - self._fetched_at > self.cfg.catalog_ttl_s

    def catalogue(self) -> list[dict]:
        """Known free models in the shape of /v1/models. Empty until fetched."""
        # stored by upstream id; the client-facing id carries the prefix
        return [dict(m, id=PREFIX + m["id"]) for m in self._models]

    def knows(self, model: str) -> bool:
        upstream = self.upstream_id(model).lower()
        return any(m["id"].lower() == upstream for m in self._models)

    async def refresh_catalog(self, http) -> None:
        """GET /models and keep the free chat entries. http: httpx.AsyncClient."""
        if not self.stale and self._models:
            return
        r = await http.get(self.base + "/models", timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"kilo catalog HTTP {r.status_code}")
        data = r.json().get("data") or r.json().get("models") or []
        out = []
        for x in data:
            if not isinstance(x, dict) or x.get("isFree") is not True:
                continue
            mid = str(x.get("id") or "")
            if not mid or _NOT_CHAT.search(mid):
                continue
            top = x.get("top_provider") or {}
            out.append({
                "id": mid, "object": "model", "owned_by": "kilo",
                "is_free": True, "catalog_group": "kilo_free",
                "context_window": int(x.get("context_length") or 0),
                "max_output_tokens": int(top.get("max_completion_tokens") or 0),
                "reasoning": "reasoning" in (x.get("supported_parameters") or []),
            })
        self._models = out
        self._fetched_at = time.time()

    # ---- limits ------------------------------------------------------------ #
    def limited(self) -> int:
        """Seconds until the address allowance may have lifted; 0 if clear."""
        return max(0, int(self._limited_until - time.time() + .999))

    def note_limit(self) -> None:
        self._limited_until = time.time() + LIMIT_PAUSE_S

    def note_success(self) -> None:
        self._limited_until = 0.0

    # ---- request ----------------------------------------------------------- #
    def headers(self) -> dict[str, str]:
        # Kilo validates any Authorization header it sees (a placeholder is a
        # 401), so none is sent unless a real key is configured.
        h = {"content-type": "application/json", "accept": "application/json"}
        if self.cfg.api_key:
            h["authorization"] = "Bearer " + self.cfg.api_key
        return h

    @staticmethod
    def translate_error(status: int, body: Any) -> tuple[int, str, str]:
        """Map Kilo's answers onto (status, code, message) for openai_error."""
        err = (body or {}).get("error") if isinstance(body, dict) else None
        err = err if isinstance(err, dict) else {}
        code = str(err.get("code") or err.get("error_type") or "")
        message = str(err.get("message") or "")
        if status == 401 and "PAID_MODEL" in code.upper():
            # "not available to you", not a blocked exit: read as not found
            return 404, "model_not_available", message or "this Kilo model needs a paid key"
        if status == 429 and "PROMOTION_MODEL_LIMIT" in code.upper():
            return 429, "free_allowance_reached", (
                "Kilo's free allowance for this address is spent; "
                f"retry in {LIMIT_PAUSE_S // 60} minutes or route through another exit")
        return status, code.lower() or f"http_{status}", message or f"Kilo HTTP {status}"
