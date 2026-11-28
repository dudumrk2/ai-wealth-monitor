"""Unit tests for flow_utils helpers."""
import json
from unittest.mock import MagicMock, patch
import pytest
import fitz

import flow_utils


# ── prepare_pdf_for_vision ────────────────────────────────────────────────────

def _make_unencrypted_pdf() -> bytes:
    doc = fitz.open()
    doc.new_page()
    data = doc.tobytes()
    doc.close()
    return data


def test_prepare_pdf_for_vision_extracts_pii_from_both_members():
    pdf_bytes = _make_unencrypted_pdf()
    f_profile = {
        "pii_data": {
            "member1": {"name": "Alice", "lastName": "Smith", "idNumber": "012345678", "email": "a@b.com"},
            "member2": {"name": "Bob", "lastName": "Jones", "idNumber": "987654321", "email": "b@b.com"},
        }
    }

    doc, targets, authenticated_id = flow_utils.prepare_pdf_for_vision(pdf_bytes, f_profile)
    doc.close()

    assert "Alice" in targets
    assert "Smith" in targets
    assert "012345678" in targets
    assert "Bob" in targets
    assert "987654321" in targets
    assert authenticated_id is None


def test_prepare_pdf_for_vision_strips_leading_zero_from_id():
    pdf_bytes = _make_unencrypted_pdf()
    f_profile = {
        "pii_data": {
            "member1": {"name": "Dan", "idNumber": "012345678"},
        }
    }

    _, targets, _ = flow_utils.prepare_pdf_for_vision(pdf_bytes, f_profile)

    assert "012345678" in targets
    assert "12345678" in targets


def test_prepare_pdf_for_vision_empty_profile_returns_empty_targets():
    pdf_bytes = _make_unencrypted_pdf()
    doc, targets, authenticated_id = flow_utils.prepare_pdf_for_vision(pdf_bytes, {})
    doc.close()

    assert targets == []
    assert authenticated_id is None


# ── call_claude_vision ────────────────────────────────────────────────────────

def test_call_claude_vision_raises_on_empty_images():
    with pytest.raises(ValueError, match="No images"):
        flow_utils.call_claude_vision("fake-key", [], "any prompt")


def test_call_claude_vision_strips_json_fence_and_parses(monkeypatch):
    fake_response = MagicMock()
    fake_response.content = [MagicMock(text='Here is the extracted data:\n```json\n{"key": "value"}\n```\nHope this helps!')]

    mock_client = MagicMock()
    mock_client.messages.create.return_value = fake_response
    monkeypatch.setattr(flow_utils, "Anthropic", lambda api_key: mock_client)

    result = flow_utils.call_claude_vision("fake-key", ["b64data"], "prompt")

    assert result == {"key": "value"}
    call_args = mock_client.messages.create.call_args[1]
    assert call_args["max_tokens"] == 16384
    assert call_args["timeout"] == 180.0


def test_call_claude_vision_raises_on_invalid_json(monkeypatch):
    fake_response = MagicMock()
    fake_response.stop_reason = "end_turn"
    fake_response.content = [MagicMock(text="This is not JSON at all")]

    mock_client = MagicMock()
    mock_client.messages.create.return_value = fake_response
    monkeypatch.setattr(flow_utils, "Anthropic", lambda api_key: mock_client)

    with pytest.raises(ValueError, match="Invalid JSON"):
        flow_utils.call_claude_vision("fake-key", ["b64data"], "prompt")


def test_call_claude_vision_skips_thinking_blocks(monkeypatch):
    from types import SimpleNamespace

    # Claude 5.5 returns a ThinkingBlock (without .text) before the TextBlock
    thinking_block = SimpleNamespace(type="thinking", thinking="Let me inspect the table...")
    text_block = SimpleNamespace(type="text", text='```json\n{"products": [{"balance": 1000}]}\n```')
    fake_response = SimpleNamespace(content=[thinking_block, text_block], stop_reason="end_turn")

    mock_client = MagicMock()
    mock_client.messages.create.return_value = fake_response
    monkeypatch.setattr(flow_utils, "Anthropic", lambda api_key: mock_client)

    result = flow_utils.call_claude_vision("fake-key", ["b64data"], "prompt")
    assert result == {"products": [{"balance": 1000}]}


def test_call_claude_vision_raises_on_max_tokens_truncation(monkeypatch):
    from types import SimpleNamespace

    fake_response = SimpleNamespace(
        content=[SimpleNamespace(type="text", text='{"products": [')],
        stop_reason="max_tokens",
    )
    mock_client = MagicMock()
    mock_client.messages.create.return_value = fake_response
    monkeypatch.setattr(flow_utils, "Anthropic", lambda api_key: mock_client)

    with pytest.raises(ValueError, match="truncated at max_tokens"):
        flow_utils.call_claude_vision("fake-key", ["b64data"], "prompt")


def test_extract_anthropic_text_edge_cases():
    from types import SimpleNamespace

    assert flow_utils.extract_anthropic_text(None) == ""
    assert flow_utils.extract_anthropic_text(SimpleNamespace(content=None)) == ""
    assert flow_utils.extract_anthropic_text(SimpleNamespace(content=[])) == ""

    # Thinking-only response returns empty string
    thinking_only = SimpleNamespace(content=[SimpleNamespace(type="thinking", thinking="hmm")])
    assert flow_utils.extract_anthropic_text(thinking_only) == ""

    # Multiple text blocks concatenated cleanly
    multi = SimpleNamespace(
        content=[
            SimpleNamespace(type="thinking", thinking="step 1"),
            SimpleNamespace(type="text", text="part A"),
            SimpleNamespace(type="text", text="part B"),
        ]
    )
    assert flow_utils.extract_anthropic_text(multi) == "part A\npart B"


# ── call_gemini_json ──────────────────────────────────────────────────────────

def test_call_gemini_json_returns_parsed_json_on_first_attempt(monkeypatch):
    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = MagicMock(text='{"result": true}')
    monkeypatch.setattr(flow_utils.genai, "Client", lambda api_key: mock_client)
    monkeypatch.setattr(flow_utils.time, "sleep", MagicMock())

    result = flow_utils.call_gemini_json("key", "sys", "user", max_retries=3)

    assert result == {"result": True}
    assert mock_client.models.generate_content.call_count == 1


def test_call_gemini_json_retries_on_transient_error_and_succeeds(monkeypatch):
    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = [
        RuntimeError("transient error"),
        MagicMock(text='{"ok": 1}'),
    ]
    monkeypatch.setattr(flow_utils.genai, "Client", lambda api_key: mock_client)
    monkeypatch.setattr(flow_utils.time, "sleep", MagicMock())

    result = flow_utils.call_gemini_json("key", "sys", "user", max_retries=3, retry_delay=0.0)

    assert result == {"ok": 1}
    assert mock_client.models.generate_content.call_count == 2


def test_call_gemini_json_raises_runtime_error_after_max_retries(monkeypatch):
    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = RuntimeError("always fails")
    monkeypatch.setattr(flow_utils.genai, "Client", lambda api_key: mock_client)
    monkeypatch.setattr(flow_utils.time, "sleep", MagicMock())

    with pytest.raises(RuntimeError):
        flow_utils.call_gemini_json("key", "sys", "user", max_retries=2, retry_delay=0.0)

    assert mock_client.models.generate_content.call_count == 2


@pytest.mark.asyncio
async def test_stocks_flow_save_funds_to_db_calculates_total_return(monkeypatch):
    """Verify StocksFlow.save_funds_to_db properly calculates total_return_pct and saves snapshots."""
    from document_flows import StocksFlow
    import db_manager

    monkeypatch.setattr(db_manager, "get_processed_portfolio", lambda uid: {"stocks": []})
    monkeypatch.setattr(db_manager, "save_processed_portfolio", MagicMock())
    monkeypatch.setattr(db_manager, "clear_cache_for_uid", MagicMock())
    monkeypatch.setattr(db_manager, "get_fx_rate", lambda: {"rate": 3.70})
    monkeypatch.setattr(db_manager, "update_family_holding", MagicMock())

    mock_update_summary = MagicMock()
    monkeypatch.setattr(db_manager, "update_portfolio_summary", mock_update_summary)

    mock_save_snapshot = MagicMock()
    monkeypatch.setattr(db_manager, "save_portfolio_snapshot", mock_save_snapshot)

    flow = StocksFlow()
    stocks_data = [
        {
            "symbol": "AAPL",
            "name": "Apple Inc.",
            "currency": "USD",
            "totalValueOriginal": 1000.0,
            "dailyPnlOriginal": 50.0,
            "totalPnlOriginal": 200.0,
            "lastPrice": 150.0,
            "qty": 10.0,
            "avgCostPrice": 130.0,
        }
    ]

    await flow.save_funds_to_db("test_user", stocks_data)

    # total_value = 1000 * 3.70 = 3700.0
    # total_daily_pnl = 50 * 3.70 = 185.0
    # total_pnl = 200 * 3.70 = 740.0
    # total_invested = 3700 - 740 = 2960.0
    # daily_base = 3700 - 185 = 3515.0
    # daily_return_pct = 185 / 3515 * 100 = 5.263%
    # total_return_pct = 740 / 2960 * 100 = 25.0%
    assert mock_update_summary.call_count == 1
    call_args = mock_update_summary.call_args[0]
    assert call_args[0] == "test_user"
    assert call_args[1] == 3700.0
    assert abs(call_args[2] - (185.0 / 3515.0 * 100)) < 0.001
    assert abs(call_args[3] - 25.0) < 0.001

    assert mock_save_snapshot.call_count == 1
    assert mock_save_snapshot.call_args[0] == ("test_user", 3700.0)


@pytest.mark.asyncio
async def test_stocks_flow_save_funds_to_db_zero_invested(monkeypatch):
    """Verify StocksFlow.save_funds_to_db safely handles zero invested/value without errors."""
    from document_flows import StocksFlow
    import db_manager

    monkeypatch.setattr(db_manager, "get_processed_portfolio", lambda uid: {"stocks": []})
    monkeypatch.setattr(db_manager, "save_processed_portfolio", MagicMock())
    monkeypatch.setattr(db_manager, "clear_cache_for_uid", MagicMock())
    monkeypatch.setattr(db_manager, "get_fx_rate", lambda: {"rate": 3.70})
    monkeypatch.setattr(db_manager, "update_family_holding", MagicMock())

    mock_update_summary = MagicMock()
    monkeypatch.setattr(db_manager, "update_portfolio_summary", mock_update_summary)

    mock_save_snapshot = MagicMock()
    monkeypatch.setattr(db_manager, "save_portfolio_snapshot", mock_save_snapshot)

    flow = StocksFlow()
    await flow.save_funds_to_db("test_user", [])

    assert mock_update_summary.call_count == 1
    call_args = mock_update_summary.call_args[0]
    assert call_args == ("test_user", 0.0, 0.0, 0.0)
    # snapshot should not be saved if total_value == 0
    assert mock_save_snapshot.call_count == 0


