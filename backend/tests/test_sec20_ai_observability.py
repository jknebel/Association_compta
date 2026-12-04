"""SEC-20 tests for optional EU LangSmith tracing, PII/Base64 redaction, and zero-PII Cloud Run metrics."""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import List

_REAL_BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if _REAL_BACKEND_DIR not in sys.path:
    sys.path.append(_REAL_BACKEND_DIR)

import ai_observability as obs  # noqa: E402


def test_langsmith_disabled_by_default_and_without_api_key():
    env_empty: dict[str, str] = {}
    status = obs.configure_langsmith_safely(env_empty)
    assert status["enabled"] is False
    assert env_empty["LANGSMITH_TRACING"] == "false"
    assert env_empty["LANGCHAIN_TRACING_V2"] == "false"
    assert obs.build_langsmith_callbacks(env_empty) == []

    # Even with LANGSMITH_TRACING=true, missing API key keeps tracing safely disabled
    env_no_key = {"LANGSMITH_TRACING": "true"}
    status_no_key = obs.configure_langsmith_safely(env_no_key)
    assert status_no_key["enabled"] is False
    assert env_no_key["LANGSMITH_TRACING"] == "false"


def test_langsmith_enforces_eu_endpoint_by_default():
    env_dev = {
        "LANGSMITH_TRACING": "true",
        "LANGSMITH_API_KEY": "lsv2_test_dummy_key",
        "LANGSMITH_ENDPOINT": "https://api.smith.langchain.com",  # US default overridden
    }
    status = obs.configure_langsmith_safely(env_dev)
    assert status["enabled"] is True
    assert status["endpoint"] == obs.EU_LANGSMITH_ENDPOINT
    assert env_dev["LANGSMITH_ENDPOINT"] == obs.EU_LANGSMITH_ENDPOINT
    assert status["project"] == "assocompta-dev"
    assert status["redact_payloads"] is True


def test_sanitize_langsmith_payload_redacts_base64_iban_email_and_pdf_state():
    fake_b64 = "A" * 120
    raw_payload = {
        "pdf_base64": fake_b64,
        "messages": [
            f"data:image/jpeg;base64,{fake_b64}",
            "Remboursement à Vincent (quokka@tdgl.ch) sur CH93 0076 2011 6238 5295 7",
        ],
        "amount": 508.65,
    }
    cleaned = obs.sanitize_langsmith_payload(raw_payload)
    assert cleaned["pdf_base64"].startswith("[REDACTED_PDF_BASE64")
    assert fake_b64 not in json.dumps(cleaned)
    assert "[REDACTED_BASE64:image/jpeg" in cleaned["messages"][0]
    assert "quokka@tdgl.ch" not in cleaned["messages"][1]
    assert "[REDACTED_EMAIL]" in cleaned["messages"][1]
    assert "CH93" not in cleaned["messages"][1]
    assert "[REDACTED_IBAN]" in cleaned["messages"][1]
    assert cleaned["amount"] == 508.65


def test_emit_ai_metric_strips_freeform_pii_and_flags_slow_mobile_calls():
    captured: List[str] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(record.getMessage())

    handler = _ListHandler()
    obs.metrics_logger.addHandler(handler)
    try:
        rec_fast = obs.emit_ai_metric(
            endpoint="/analyze-receipt",
            duration_ms=1420.44,
            model="gemini-3.5-flash",
            extra={"has_amount": True, "leaked_name": "Vincent Ellenrieder"},
        )
        assert rec_fast["slow_mobile_warning"] is False
        assert rec_fast["has_amount"] is True
        assert "leaked_name" not in rec_fast

        rec_slow = obs.emit_ai_metric(
            endpoint="/analyze-receipt",
            duration_ms=7100.0,
            model="gemini-3.5-flash",
        )
        assert rec_slow["slow_mobile_warning"] is True

        assert len(captured) == 2
        parsed = json.loads(captured[0])
        assert parsed["event"] == "ai_call_metric"
        assert "Vincent" not in captured[0]
    finally:
        obs.metrics_logger.removeHandler(handler)


def test_extract_token_usage_supports_langchain_and_vertex_formats():
    msg1 = SimpleNamespace(usage_metadata={"input_tokens": 120, "output_tokens": 30, "total_tokens": 150})
    assert obs.extract_token_usage(msg1) == {"input_tokens": 120, "output_tokens": 30, "total_tokens": 150}

    msg2 = SimpleNamespace(
        response_metadata={"usage_metadata": {"prompt_token_count": 200, "candidates_token_count": 45}}
    )
    assert obs.extract_token_usage(msg2) == {"input_tokens": 200, "output_tokens": 45, "total_tokens": 245}

    assert obs.extract_token_usage(SimpleNamespace()) == {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
    }
