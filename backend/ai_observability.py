"""Optional LangSmith EU tracing (dev/staging) with Base64/PII redaction + zero-PII Cloud Run metrics.

Design goals (nLPD Switzerland & SEC-18 compliant):
1. Disabled by default (`LANGSMITH_TRACING=false`) so production never sends bank statements,
   member names, or receipt photos to a third-party SaaS accidentally.
2. When explicitly enabled (`LANGSMITH_TRACING=true` + `LANGSMITH_API_KEY` set):
   - Enforces the European endpoint (`https://eu.api.smith.langchain.com`) unless
     `LANGSMITH_ALLOW_NON_EU=true` is explicitly set.
   - Attaches a LangSmith `Client` with `hide_inputs` / `hide_outputs` callbacks that strip
     `data:*;base64,...` blobs, `pdf_base64` fields, IBANs, and e-mail addresses unless
     `LANGSMITH_RAW_PAYLOADS=true` is explicitly opted into for local offline debugging.
3. Always emits lightweight, strictly PII-free JSON telemetry to `assocompta.metrics` (stdout)
   for Google Cloud Logging (latency, model, fallback Pro->Flash, token usage, mobile >6.5s warning).
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from typing import Any, Dict, List, Mapping, MutableMapping, Optional

EU_LANGSMITH_ENDPOINT = "https://eu.api.smith.langchain.com"
MOBILE_SLOW_THRESHOLD_MS = 6500  # Mobile PWA enforces an 8000ms hard timeout on /analyze-receipt

metrics_logger = logging.getLogger("assocompta.metrics")
if not metrics_logger.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("%(message)s"))
    metrics_logger.addHandler(_handler)
metrics_logger.setLevel(logging.INFO)
metrics_logger.propagate = False

_DATA_URI_B64_RE = re.compile(
    r"data:([a-zA-Z0-9.+/-]+);base64,[A-Za-z0-9+/=\s]{64,}",
    re.IGNORECASE,
)
_IBAN_RE = re.compile(
    r"\b[A-Z]{2}\d{2}(?:[\s-]?[A-Z0-9]{4}){3,7}(?:[\s-]?[A-Z0-9]{1,3})?\b"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

_BINARY_STATE_KEYS = frozenset({"pdf_base64", "base64Data", "base64_data"})


def _is_truthy(val: Optional[str]) -> bool:
    return isinstance(val, str) and val.strip().lower() in ("true", "1", "yes", "on")


def sanitize_langsmith_payload(payload: Any) -> Any:
    """Recursively strips base64 media, IBANs, and e-mails from LangSmith trace inputs/outputs."""
    if payload is None or isinstance(payload, (bool, int, float)):
        return payload

    if isinstance(payload, str):
        redacted = _DATA_URI_B64_RE.sub(
            lambda m: f"[REDACTED_BASE64:{m.group(1)} chars={len(m.group(0))}]",
            payload,
        )
        redacted = _IBAN_RE.sub("[REDACTED_IBAN]", redacted)
        redacted = _EMAIL_RE.sub("[REDACTED_EMAIL]", redacted)
        return redacted

    if isinstance(payload, Mapping):
        out: Dict[str, Any] = {}
        for k, v in payload.items():
            key_str = str(k)
            if key_str in _BINARY_STATE_KEYS and isinstance(v, str) and len(v) > 64:
                out[key_str] = f"[REDACTED_{key_str.upper()} chars={len(v)}]"
            else:
                out[key_str] = sanitize_langsmith_payload(v)
        return out

    if isinstance(payload, (list, tuple)):
        return [sanitize_langsmith_payload(item) for item in payload]

    return str(payload)


def configure_langsmith_safely(
    environ: Optional[MutableMapping[str, str]] = None,
) -> Dict[str, Any]:
    """Configures LangSmith environment variables safely at application startup."""
    env = os.environ if environ is None else environ
    raw_enabled = env.get("LANGSMITH_TRACING") or env.get("LANGCHAIN_TRACING_V2")
    api_key = (env.get("LANGSMITH_API_KEY") or env.get("LANGCHAIN_API_KEY") or "").strip()

    if not (_is_truthy(raw_enabled) and api_key):
        env["LANGSMITH_TRACING"] = "false"
        env["LANGCHAIN_TRACING_V2"] = "false"
        return {
            "enabled": False,
            "endpoint": None,
            "project": None,
            "redact_payloads": True,
        }

    allow_non_eu = _is_truthy(env.get("LANGSMITH_ALLOW_NON_EU"))
    configured_endpoint = (
        env.get("LANGSMITH_ENDPOINT") or env.get("LANGCHAIN_ENDPOINT") or ""
    ).strip()

    if not configured_endpoint or (not allow_non_eu and "eu.api.smith.langchain.com" not in configured_endpoint):
        effective_endpoint = EU_LANGSMITH_ENDPOINT
    else:
        effective_endpoint = configured_endpoint

    project = (
        env.get("LANGSMITH_PROJECT")
        or env.get("LANGCHAIN_PROJECT")
        or "assocompta-dev"
    ).strip()
    redact_payloads = not _is_truthy(env.get("LANGSMITH_RAW_PAYLOADS"))

    env["LANGSMITH_TRACING"] = "true"
    env["LANGCHAIN_TRACING_V2"] = "true"
    env["LANGSMITH_ENDPOINT"] = effective_endpoint
    env["LANGCHAIN_ENDPOINT"] = effective_endpoint
    env["LANGSMITH_PROJECT"] = project
    env["LANGCHAIN_PROJECT"] = project

    return {
        "enabled": True,
        "endpoint": effective_endpoint,
        "project": project,
        "redact_payloads": redact_payloads,
    }


def build_langsmith_callbacks(
    environ: Optional[Mapping[str, str]] = None,
) -> List[Any]:
    """Returns a PII/base64-redacting LangChainTracer callback list when LangSmith is active."""
    env = os.environ if environ is None else environ
    if not _is_truthy(env.get("LANGSMITH_TRACING")):
        return []

    api_key = (env.get("LANGSMITH_API_KEY") or env.get("LANGCHAIN_API_KEY") or "").strip()
    if not api_key:
        return []

    if _is_truthy(env.get("LANGSMITH_RAW_PAYLOADS")):
        return []

    try:
        from langsmith import Client as LangSmithClient
        from langchain_core.tracers.langchain import LangChainTracer

        endpoint = (env.get("LANGSMITH_ENDPOINT") or EU_LANGSMITH_ENDPOINT).strip()
        project = (env.get("LANGSMITH_PROJECT") or "assocompta-dev").strip()
        ls_client = LangSmithClient(
            api_url=endpoint,
            api_key=api_key,
            hide_inputs=sanitize_langsmith_payload,
            hide_outputs=sanitize_langsmith_payload,
        )
        return [LangChainTracer(project_name=project, client=ls_client)]
    except Exception:
        # Never fail a business request because optional tracing client initialization failed
        return []


def build_runnable_config(
    run_name: str,
    tags: Optional[list[str]] = None,
    metadata: Optional[Dict[str, Any]] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Builds a LangChain/LangGraph RunnableConfig attaching a PII-redacting tracer when enabled."""
    config: Dict[str, Any] = {"run_name": run_name}
    if tags:
        config["tags"] = list(tags)
    if metadata:
        config["metadata"] = dict(metadata)

    callbacks = build_langsmith_callbacks(environ)
    if callbacks:
        config["callbacks"] = callbacks
    return config


def extract_token_usage(response: Any) -> Dict[str, int]:
    """Extracts input/output/total token counts from a LangChain AIMessage or structured output."""
    input_tokens = 0
    output_tokens = 0
    total_tokens = 0

    usage = getattr(response, "usage_metadata", None)
    if isinstance(usage, Mapping):
        input_tokens = int(usage.get("input_tokens") or 0)
        output_tokens = int(usage.get("output_tokens") or 0)
        total_tokens = int(usage.get("total_tokens") or (input_tokens + output_tokens))
        return {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
        }

    resp_meta = getattr(response, "response_metadata", None)
    if isinstance(resp_meta, Mapping):
        token_usage = resp_meta.get("usage_metadata") or resp_meta.get("token_usage") or {}
        if isinstance(token_usage, Mapping):
            input_tokens = int(
                token_usage.get("prompt_token_count")
                or token_usage.get("input_tokens")
                or 0
            )
            output_tokens = int(
                token_usage.get("candidates_token_count")
                or token_usage.get("output_tokens")
                or 0
            )
            total_tokens = int(
                token_usage.get("total_token_count")
                or token_usage.get("total_tokens")
                or (input_tokens + output_tokens)
            )

    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
    }


def emit_ai_metric(
    *,
    endpoint: str,
    duration_ms: float,
    model: str,
    status: str = "ok",
    fallback_used: bool = False,
    input_tokens: int = 0,
    output_tokens: int = 0,
    extra: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Emits a strictly PII-free JSON telemetry record for Cloud Run / Google Cloud Logging."""
    rounded_ms = round(max(0.0, float(duration_ms)), 1)
    record: Dict[str, Any] = {
        "event": "ai_call_metric",
        "endpoint": str(endpoint),
        "status": str(status),
        "model": str(model),
        "duration_ms": rounded_ms,
        "fallback_used": bool(fallback_used),
        "input_tokens": int(input_tokens),
        "output_tokens": int(output_tokens),
    }
    if endpoint == "/analyze-receipt":
        record["slow_mobile_warning"] = rounded_ms >= MOBILE_SLOW_THRESHOLD_MS

    if extra:
        # Whitelist strictly numeric/boolean technical counters — never free-form strings/PII
        for k, v in extra.items():
            if isinstance(v, (bool, int, float)):
                record[str(k)] = v

    serialized = json.dumps(record, ensure_ascii=False, sort_keys=True)
    metrics_logger.info(serialized)
    return record
