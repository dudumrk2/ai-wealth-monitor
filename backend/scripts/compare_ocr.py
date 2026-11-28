import os
import re
import sys
import time
import json
import base64
import argparse
from pathlib import Path
from dotenv import load_dotenv

# Reconfigure stdout/stderr to UTF-8 for Windows terminals
if sys.stdout:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr:
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# Add backend directory to sys.path so we can import project modules
BACKEND_DIR = Path(__file__).resolve().parent.parent
WORKSPACE_DIR = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))

import config
import report_utils

# Verified November 2026 API pricing per 1M tokens (USD).
# Note: gemini-3.8-flash intro rate ($0.75 / $3.75) applies through Dec 31, 2026,
# then moves to $1.50 / $7.50 starting Jan 1, 2027 (matching gemini-4-hydrogen).
PRICING: dict[str, dict[str, float]] = {
    "claude-sonnet-4-6": {"input_per_m": 3.00, "output_per_m": 15.00},
    "claude-sonnet-5-5": {"input_per_m": 2.00, "output_per_m": 10.00},
    "claude-haiku-5-5": {"input_per_m": 0.10, "output_per_m": 0.50},
    # gemini-3.7-flash is deprecated and auto-routed by Google API to gemini-3.8-flash rates
    "gemini-3.7-flash": {"input_per_m": 0.75, "output_per_m": 3.75},
    "gemini-3.8-flash": {"input_per_m": 0.75, "output_per_m": 3.75},
    "gemini-4-hydrogen": {"input_per_m": 1.50, "output_per_m": 7.50},
}


def _estimate_cost(model_id: str, input_tokens: int, output_tokens: int) -> float:
    rates = PRICING.get(model_id)
    if not rates:
        print(f"⚠️ [BENCHMARK] Model '{model_id}' not in PRICING table — using fallback vendor rates.")
        rates = (
            {"input_per_m": 2.00, "output_per_m": 10.00}
            if model_id.startswith("claude")
            else {"input_per_m": 1.50, "output_per_m": 7.50}
        )
    return (input_tokens / 1_000_000 * rates["input_per_m"]) + (
        output_tokens / 1_000_000 * rates["output_per_m"]
    )


def _safe_filename(model_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]+", "_", model_id)


def _mask_if_sensitive(field_key: str, val: object) -> str:
    s = str(val)
    if field_key == "policy_number" and s not in ("N/A", "None", "") and len(s) > 4:
        return f"***{s[-4:]}"
    return s


def parse_args():
    parser = argparse.ArgumentParser(
        description="A/B Benchmark: Claude Vision vs Gemini Vision OCR Extraction"
    )
    parser.add_argument("pdf_path", nargs="?", default="", help="Path to input PDF report")
    parser.add_argument(
        "--claude-model",
        default=getattr(config, "CLAUDE_MODEL_NAME", "claude-sonnet-5-5"),
        help="Anthropic model ID to benchmark",
    )
    parser.add_argument(
        "--gemini-models",
        default=getattr(config, "GEMINI_MODEL_NAME", "gemini-3.8-flash"),
        help="Comma-separated Gemini model IDs to benchmark (e.g. 'gemini-3.8-flash,gemini-4-hydrogen')",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass cached model responses and force fresh API calls",
    )
    parser.add_argument("--names", default="", help="Comma-separated PII names to redact")
    parser.add_argument("--ids", default="", help="Comma-separated PII ID numbers to redact")
    parser.add_argument("--emails", default="", help="Comma-separated PII emails to redact")
    return parser.parse_args()


def run_claude_ocr(redacted_images_b64: list[str], api_key: str, model_id: str) -> dict:
    from anthropic import Anthropic
    from flow_utils import extract_anthropic_text

    client = Anthropic(api_key=api_key)

    content_blocks = []
    for b64 in redacted_images_b64[:10]:
        content_blocks.append({
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": b64},
        })
    content_blocks.append({
        "type": "text",
        "text": "חלץ את כל המוצרים הפיננסיים מהדפים האלה. החזר JSON תקני בלבד.",
    })

    start_time = time.time()
    response = client.messages.create(
        model=model_id,
        max_tokens=16384,
        system=report_utils.EXTRACTION_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": content_blocks}],
        timeout=180.0,
    )
    duration = time.time() - start_time

    input_tokens = response.usage.input_tokens
    output_tokens = response.usage.output_tokens
    cost = _estimate_cost(model_id, input_tokens, output_tokens)

    raw_text = extract_anthropic_text(response)
    clean_text = raw_text.replace("```json", "").replace("```", "").strip()

    try:
        data = json.loads(clean_text)
    except Exception as e:
        data = {"error": f"JSON parse error: {e}", "raw": raw_text[:500]}

    return {
        "model": model_id,
        "duration_sec": round(duration, 2),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "estimated_cost_usd": round(cost, 5),
        "data": data,
        "raw_text": raw_text,
    }


def run_gemini_ocr(
    redacted_images_b64: list[str],
    api_key: str,
    model_id: str,
    max_retries: int = 3,
) -> dict:
    from google import genai
    from google.genai import types

    # Native 180s timeout (in ms) compatible with google-genai >= 3.x (httpx2) and 1.x
    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=180_000),
    )

    contents = []
    for b64 in redacted_images_b64[:10]:
        img_bytes = base64.b64decode(b64)
        contents.append(types.Part.from_bytes(data=img_bytes, mime_type="image/png"))

    contents.append("חלץ את כל המוצרים הפיננסיים מהדפים האלה. החזר JSON תקני בלבד.")

    last_err = None
    for attempt in range(1, max_retries + 1):
        try:
            print(f"🤖 Calling {model_id} with identical PNG images (Attempt {attempt}/{max_retries})...")
            start_time = time.time()
            response = client.models.generate_content(
                model=model_id,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=report_utils.EXTRACTION_SYSTEM_PROMPT,
                    response_mime_type="application/json",
                    temperature=0.0,
                ),
            )
            duration = time.time() - start_time

            usage = getattr(response, "usage_metadata", None)
            input_tokens = (getattr(usage, "prompt_token_count", 0) or 0) if usage else 0
            output_tokens = (getattr(usage, "candidates_token_count", 0) or 0) if usage else 0
            thoughts_tokens = (getattr(usage, "thoughts_token_count", 0) or 0) if usage else 0
            billed_output_tokens = output_tokens + thoughts_tokens

            cost = _estimate_cost(model_id, input_tokens, billed_output_tokens)

            raw_text = response.text.strip() if response.text else ""
            clean_text = raw_text.replace("```json", "").replace("```", "").strip()

            try:
                data = json.loads(clean_text)
            except Exception as e:
                data = {"error": f"JSON parse error: {e}", "raw": raw_text[:500]}

            return {
                "model": model_id,
                "duration_sec": round(duration, 2),
                "input_tokens": input_tokens,
                "output_tokens": billed_output_tokens,
                "estimated_cost_usd": round(cost, 5),
                "data": data,
                "raw_text": raw_text,
            }
        except Exception as e:
            last_err = e
            print(f"⚠️ {model_id} attempt {attempt} failed: {e}")
            if attempt < max_retries:
                time.sleep(2 * attempt)

    raise RuntimeError(f"{model_id} failed after {max_retries} attempts: {last_err}")


def print_comparison_summary(claude_res: dict, gemini_res: dict):
    c_model = claude_res.get("model", "Claude")
    g_model = gemini_res.get("model", "Gemini")

    print("\n" + "=" * 86)
    print(f" 🏆 A/B OCR BENCHMARK RESULTS: {c_model} vs {g_model}")
    print("=" * 86)

    c_data = claude_res.get("data", {})
    g_data = gemini_res.get("data", {})
    c_prods = c_data.get("products", []) if isinstance(c_data, dict) else []
    g_prods = g_data.get("products", []) if isinstance(g_data, dict) else []

    print(f"{'Metric':<28} | {c_model:<25} | {g_model:<25}")
    print("-" * 86)
    print(f"{'Duration (seconds)':<28} | {claude_res['duration_sec']:<25} | {gemini_res['duration_sec']:<25}")
    print(f"{'Input Tokens':<28} | {claude_res['input_tokens']:<25} | {gemini_res['input_tokens']:<25}")
    print(f"{'Output Tokens':<28} | {claude_res['output_tokens']:<25} | {gemini_res['output_tokens']:<25}")
    print(f"{'Estimated Cost ($)':<28} | ${claude_res['estimated_cost_usd']:<24} | ${gemini_res['estimated_cost_usd']:<24}")
    print(f"{'Products Extracted':<28} | {len(c_prods):<25} | {len(g_prods):<25}")
    print("-" * 86)

    print("\n📦 PRODUCTS COMPARISON:")
    max_len = max(len(c_prods), len(g_prods))
    fields = [
        ("Provider", "provider_name"),
        ("Type", "product_type"),
        ("Track Name", "track_name"),
        ("Policy #", "policy_number"),
        ("Balance (₪)", "balance"),
        ("Monthly Deposit (₪)", "monthly_deposit"),
        ("Fee Accum (%)", "management_fee_accumulation"),
        ("Fee Deposit (%)", "management_fee_deposit"),
        ("Yield 1Y (%)", "yield_1yr"),
        ("Yield 3Y Cum (%)", "yield_3yr_cumulative"),
        ("Yield 5Y Cum (%)", "yield_5yr_cumulative"),
    ]

    exact_matches = 0
    total_fields = 0
    for i in range(max_len):
        print(f"\n--- Product #{i + 1} ---")
        c_p = c_prods[i] if i < len(c_prods) else {}
        g_p = g_prods[i] if i < len(g_prods) else {}

        for label, key in fields:
            c_val = c_p.get(key, "N/A")
            g_val = g_p.get(key, "N/A")
            is_match = str(c_val) == str(g_val)
            total_fields += 1
            if is_match:
                exact_matches += 1
            match_flag = "✅" if is_match else "⚠️ DIFF"
            c_disp = _mask_if_sensitive(key, c_val)
            g_disp = _mask_if_sensitive(key, g_val)
            print(f"  {label:<22} | {c_model[:12]}: {c_disp:<18} | {g_model[:12]}: {g_disp:<18} | {match_flag}")

    if total_fields:
        pct = round(exact_matches / total_fields * 100, 1)
        print(f"\n📊 Field-level agreement: {exact_matches}/{total_fields} ({pct}%)")
    print("=" * 86)


def main():
    # Load environment files (first benchmark_config.env if exists, then .env)
    benchmark_env_path = BACKEND_DIR / "benchmark_config.env"
    if benchmark_env_path.exists():
        load_dotenv(benchmark_env_path, override=True)
    load_dotenv(BACKEND_DIR / ".env")

    args = parse_args()

    raw_pdf_path = args.pdf_path or os.environ.get("PDF_FILE_PATH", "")
    if not raw_pdf_path:
        print("❌ Error: No PDF path provided via CLI or PDF_FILE_PATH in benchmark_config.env.")
        print("Usage: python backend/scripts/compare_ocr.py <path_to_pdf> [--claude-model MODEL] [--gemini-models MODEL1,MODEL2]")
        sys.exit(1)

    pdf_path = Path(raw_pdf_path)
    if not pdf_path.is_absolute():
        if (WORKSPACE_DIR / pdf_path).exists():
            pdf_path = (WORKSPACE_DIR / pdf_path).resolve()
        else:
            pdf_path = (BACKEND_DIR / pdf_path).resolve()

    if not pdf_path.exists():
        print(f"❌ Error: File not found at '{pdf_path}'")
        sys.exit(1)

    claude_key = os.environ.get("ANTHROPIC_API_KEY")
    gemini_key = os.environ.get("GEMINI_API_KEY")

    if not claude_key or not gemini_key:
        print("⚠️ Warning: Missing API keys in environment.")
        if not claude_key:
            print("  - ANTHROPIC_API_KEY is missing")
        if not gemini_key:
            print("  - GEMINI_API_KEY is missing")
        sys.exit(1)

    # Build PII target list from CLI args or ENV
    names_str = args.names or os.environ.get("PII_NAMES", "")
    ids_str = args.ids or os.environ.get("PII_IDS", "")
    emails_str = args.emails or os.environ.get("PII_EMAILS", "")

    pii_targets = []
    id_list = []
    if names_str:
        pii_targets.extend([n.strip() for n in names_str.split(",") if len(n.strip()) > 1])
    if ids_str:
        for i_str in ids_str.split(","):
            clean_id = i_str.strip()
            if len(clean_id) > 1:
                id_list.append(clean_id)
                pii_targets.append(clean_id)
                if clean_id.startswith("0"):
                    pii_targets.append(clean_id[1:])
    if emails_str:
        pii_targets.extend([e.strip() for e in emails_str.split(",") if len(e.strip()) > 1])

    print(f"\n📄 Loading PDF: {pdf_path.name}")
    import fitz

    doc = fitz.open(pdf_path)

    if doc.is_encrypted:
        print("🔒 PDF is password-protected. Attempting to unlock with ID numbers...")
        authenticated = False
        for raw_id in id_list:
            candidates = [raw_id]
            if raw_id.startswith("0"):
                candidates.append(raw_id[1:])
            for cand in candidates:
                if doc.authenticate(cand):
                    authenticated = True
                    print(f"✅ Successfully unlocked PDF with ID password ({len(cand)} digits).")
                    break
            if authenticated:
                break
        if not authenticated:
            print("❌ Error: Could not unlock encrypted PDF with the provided ID numbers.")
            sys.exit(1)

    print(f"📑 Total pages: {len(doc)}")
    print(f"🔒 Redacting PII ({len(pii_targets)} target strings) and rendering to PNG images...")
    doc_bytes = doc.tobytes()
    render_doc = fitz.open(stream=doc_bytes, filetype="pdf")
    redacted_images_b64 = report_utils._redact_and_render_pdf(render_doc, pii_targets)
    print(f"✅ Prepared {len(redacted_images_b64)} redacted pages.")

    claude_model = args.claude_model.strip()
    gemini_models = [m.strip() for m in args.gemini_models.split(",") if m.strip()]

    # Model-keyed cache file so switching models never silently reuses stale model output
    claude_cache_file = (
        BACKEND_DIR / "scripts" / f".cache_{_safe_filename(claude_model)}_{pdf_path.stem}.json"
    )
    if claude_cache_file.exists() and not args.no_cache:
        print(f"\n🚀 [Claude] Loading cached extraction for {claude_model}...")
        with open(claude_cache_file, "r", encoding="utf-8") as f:
            claude_res = json.load(f)
        print(f"✅ Loaded {claude_model} cache ({claude_res['duration_sec']}s, Est. Cost: ${claude_res['estimated_cost_usd']})")
    else:
        print(f"\n🚀 [Claude] Running extraction with {claude_model}...")
        claude_res = run_claude_ocr(redacted_images_b64, claude_key, claude_model)
        print(f"✅ {claude_model} completed in {claude_res['duration_sec']}s (Est. Cost: ${claude_res['estimated_cost_usd']})")
        with open(claude_cache_file, "w", encoding="utf-8") as f:
            json.dump(claude_res, f, ensure_ascii=False, indent=2)

    gemini_results = {}
    for g_model in gemini_models:
        print(f"\n🚀 [Gemini] Running extraction with {g_model} (Identical PNG images)...")
        g_res = run_gemini_ocr(redacted_images_b64, gemini_key, g_model)
        print(f"✅ {g_model} completed in {g_res['duration_sec']}s (Est. Cost: ${g_res['estimated_cost_usd']})")
        print_comparison_summary(claude_res, g_res)
        gemini_results[g_model] = g_res

    out_file = BACKEND_DIR / "scripts" / f"ocr_benchmark_{pdf_path.stem}.json"
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump({"claude": claude_res, "gemini": gemini_results}, f, ensure_ascii=False, indent=2)
    print(f"💾 Full results saved to: {out_file}\n")


if __name__ == "__main__":
    main()
