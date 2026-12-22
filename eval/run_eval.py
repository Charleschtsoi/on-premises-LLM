#!/usr/bin/env python3
"""
Local, zero-external-API evaluation & latency benchmark tool for the on-premises LLM stack.

Evaluates three dimensions against the OpenAI-compatible gateway:
  1. Quality & RAG grounding (deterministic checks on eval/cases.jsonl)
  2. Local RAG embedding quality (cosine similarity of related vs. unrelated pairs)
  3. Concurrent streaming performance (TTFT, end-to-end latency, throughput)

Uses Python 3 standard library only — no external packages or cloud APIs required.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import math
import os
import re
import ssl
import statistics
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def load_dotenv(env_path: Path) -> None:
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def make_ssl_context(insecure: bool) -> ssl.SSLContext | None:
    if insecure:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return None


def http_json(
    url: str,
    api_key: str,
    payload: dict[str, Any],
    ssl_ctx: ssl.SSLContext | None,
    timeout: float = 120.0,
) -> tuple[dict[str, Any], float]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, context=ssl_ctx, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
    elapsed = time.perf_counter() - t0
    return json.loads(raw), elapsed


def stream_chat(
    url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, str]],
    max_tokens: int,
    ssl_ctx: ssl.SSLContext | None,
    timeout: float = 120.0,
) -> dict[str, Any]:
    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.0,
        "max_tokens": max_tokens,
        "stream": True,
    }
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    t0 = time.perf_counter()
    ttft: float | None = None
    chunks: list[str] = []
    chunk_count = 0

    with urllib.request.urlopen(req, context=ssl_ctx, timeout=timeout) as resp:
        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                continue
            choices = obj.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            content = delta.get("content")
            if content:
                if ttft is None:
                    ttft = time.perf_counter() - t0
                chunks.append(content)
                chunk_count += 1

    total = time.perf_counter() - t0
    text = "".join(chunks).strip()
    return {
        "text": text,
        "ttft_s": ttft if ttft is not None else total,
        "total_s": total,
        "stream_chunks": chunk_count,
    }


def grade_case(text: str, checks: dict[str, Any]) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    lower = text.lower()

    for needle in checks.get("contains", []):
        if str(needle).lower() not in lower:
            reasons.append(f"missing required text: {needle!r}")

    if "contains_any" in checks:
        options = [str(x) for x in checks["contains_any"]]
        if not any(opt.lower() in lower for opt in options):
            reasons.append(f"none of {options!r} found")

    for forbidden in checks.get("not_contains", []):
        if str(forbidden).lower() in lower:
            reasons.append(f"found forbidden text: {forbidden!r}")

    if "regex" in checks:
        if not re.search(checks["regex"], text, flags=re.MULTILINE):
            reasons.append(f"regex did not match: {checks['regex']!r}")

    if checks.get("json_valid"):
        cleaned = text.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", cleaned).strip()
        try:
            parsed = json.loads(cleaned)
            for k in checks.get("json_keys", []):
                if not isinstance(parsed, dict) or k not in parsed:
                    reasons.append(f"missing JSON key: {k!r}")
        except json.JSONDecodeError as exc:
            reasons.append(f"invalid JSON: {exc}")

    return len(reasons) == 0, reasons


def cosine_similarity(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = (len(s) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return s[int(k)]
    return s[f] + (s[c] - s[f]) * (k - f)


def run_quality_suite(
    chat_url: str,
    api_key: str,
    model: str,
    cases_path: Path,
    ssl_ctx: ssl.SSLContext | None,
) -> dict[str, Any]:
    cases = [
        json.loads(line)
        for line in cases_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    results = []
    passed = 0

    for case in cases:
        messages = []
        if case.get("system"):
            messages.append({"role": "system", "content": case["system"]})
        messages.append({"role": "user", "content": case["prompt"]})

        try:
            res = stream_chat(
                chat_url, api_key, model, messages, max_tokens=160, ssl_ctx=ssl_ctx
            )
            ok, reasons = grade_case(res["text"], case.get("checks", {}))
            if ok:
                passed += 1
            results.append(
                {
                    "id": case["id"],
                    "category": case.get("category", "general"),
                    "passed": ok,
                    "reasons": reasons,
                    "ttft_s": round(res["ttft_s"], 3),
                    "total_s": round(res["total_s"], 3),
                    "output_chars": len(res["text"]),
                }
            )
        except Exception as exc:  # noqa: BLE001
            results.append(
                {
                    "id": case["id"],
                    "category": case.get("category", "general"),
                    "passed": False,
                    "reasons": [f"request error: {exc}"],
                    "ttft_s": None,
                    "total_s": None,
                    "output_chars": 0,
                }
            )

    return {
        "total": len(cases),
        "passed": passed,
        "pass_rate": round(passed / len(cases), 3) if cases else 0.0,
        "cases": results,
    }


def run_embedding_check(
    embed_url: str,
    api_key: str,
    embed_model: str,
    ssl_ctx: ssl.SSLContext | None,
) -> dict[str, Any]:
    texts = [
        "Quarterly server maintenance happens on Sunday at 02:00 HKT.",
        "When is the scheduled Sunday server maintenance window?",
        "How to bake sourdough bread with whole wheat flour.",
    ]
    data, elapsed = http_json(
        embed_url,
        api_key,
        {"model": embed_model, "input": texts},
        ssl_ctx=ssl_ctx,
    )
    vectors = [item["embedding"] for item in data["data"]]
    sim_related = cosine_similarity(vectors[0], vectors[1])
    sim_unrelated = cosine_similarity(vectors[0], vectors[2])
    return {
        "passed": sim_related > sim_unrelated and len(vectors[0]) > 0,
        "dimensions": len(vectors[0]),
        "related_cosine": round(sim_related, 4),
        "unrelated_cosine": round(sim_unrelated, 4),
        "latency_s": round(elapsed, 3),
    }


def run_concurrency_benchmark(
    chat_url: str,
    api_key: str,
    model: str,
    concurrency: int,
    total_requests: int,
    ssl_ctx: ssl.SSLContext | None,
) -> dict[str, Any]:
    prompt_messages = [
        {
            "role": "user",
            "content": "List 3 short benefits of keeping an LLM on-premises. One short line each.",
        }
    ]

    def one_call(_idx: int) -> dict[str, Any]:
        try:
            res = stream_chat(
                chat_url,
                api_key,
                model,
                prompt_messages,
                max_tokens=80,
                ssl_ctx=ssl_ctx,
            )
            return {"ok": True, **res}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    wall_start = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        outcomes = list(pool.map(one_call, range(total_requests)))
    wall_s = time.perf_counter() - wall_start

    ok_runs = [o for o in outcomes if o.get("ok")]
    ttfts = [o["ttft_s"] for o in ok_runs]
    totals = [o["total_s"] for o in ok_runs]
    chunks = sum(o["stream_chunks"] for o in ok_runs)

    return {
        "concurrency": concurrency,
        "requests": total_requests,
        "succeeded": len(ok_runs),
        "failed": total_requests - len(ok_runs),
        "wall_s": round(wall_s, 3),
        "ttft_p50_s": round(percentile(ttfts, 50), 3) if ttfts else None,
        "ttft_p95_s": round(percentile(ttfts, 95), 3) if ttfts else None,
        "e2e_p50_s": round(percentile(totals, 50), 3) if totals else None,
        "e2e_p95_s": round(percentile(totals, 95), 3) if totals else None,
        "avg_chunks_per_s": round(chunks / wall_s, 2) if wall_s > 0 else 0.0,
        "errors": [o["error"] for o in outcomes if not o.get("ok")][:3],
    }


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    load_dotenv(repo_root / ".env")

    https_port = os.environ.get("HTTPS_PORT", "443")
    public_host = os.environ.get("PUBLIC_HOST", "localhost")
    default_base = (
        f"https://{public_host}/v1"
        if https_port == "443"
        else f"https://{public_host}:{https_port}/v1"
    )

    parser = argparse.ArgumentParser(
        description="Evaluate local LLM quality, RAG grounding, embeddings, and concurrent latency."
    )
    parser.add_argument("--base-url", default=default_base, help="OpenAI-compatible base URL")
    parser.add_argument("--model", default="local-chat", help="Chat model alias on gateway")
    parser.add_argument("--embed-model", default="local-embed", help="Embedding model alias on gateway")
    parser.add_argument("--cases", default=str(repo_root / "eval" / "cases.jsonl"), help="Path to JSONL eval cases")
    parser.add_argument("--concurrency", type=int, default=3, help="Concurrent requests for latency benchmark")
    parser.add_argument("--requests", type=int, default=6, help="Total requests for latency benchmark")
    parser.add_argument("--insecure", action="store_true", help="Skip TLS cert verification (for Caddy tls internal)")
    parser.add_argument("--output", default="", help="Optional path to save JSON report (metadata only)")
    args = parser.parse_args()

    api_key = os.environ.get("EVAL_API_KEY") or os.environ.get("LITELLM_MASTER_KEY")
    if not api_key:
        print("ERROR: Set EVAL_API_KEY or LITELLM_MASTER_KEY (e.g. in .env).", file=sys.stderr)
        return 2

    ssl_ctx = make_ssl_context(args.insecure)
    base = args.base_url.rstrip("/")
    chat_url = f"{base}/chat/completions"
    embed_url = f"{base}/embeddings"

    print(f"Target gateway : {base}")
    print(f"Chat model     : {args.model}")
    print(f"Embed model    : {args.embed_model}")
    print()

    print("[1/3] Running quality & RAG grounding suite...")
    quality = run_quality_suite(chat_url, api_key, args.model, Path(args.cases), ssl_ctx)
    for c in quality["cases"]:
        status = "PASS" if c["passed"] else "FAIL"
        detail = f"ttft={c['ttft_s']}s total={c['total_s']}s"
        if c["reasons"]:
            detail += f" | {'; '.join(c['reasons'])}"
        print(f"  [{status}] {c['id']} ({c['category']}) — {detail}")
    print(f"  => Quality score: {quality['passed']}/{quality['total']} ({quality['pass_rate'] * 100:.0f}%)\n")

    print("[2/3] Running local RAG embedding similarity check...")
    try:
        embed = run_embedding_check(embed_url, api_key, args.embed_model, ssl_ctx)
        status = "PASS" if embed["passed"] else "FAIL"
        print(
            f"  [{status}] dims={embed['dimensions']} "
            f"related_cos={embed['related_cosine']} > unrelated_cos={embed['unrelated_cosine']} "
            f"({embed['latency_s']}s)\n"
        )
    except Exception as exc:  # noqa: BLE001
        embed = {"passed": False, "error": str(exc)}
        print(f"  [FAIL] embedding check error: {exc}\n")

    print(f"[3/3] Running concurrency benchmark ({args.requests} requests @ concurrency={args.concurrency})...")
    bench = run_concurrency_benchmark(
        chat_url, api_key, args.model, args.concurrency, args.requests, ssl_ctx
    )
    print(
        f"  Succeeded: {bench['succeeded']}/{bench['requests']} | "
        f"TTFT p50={bench['ttft_p50_s']}s p95={bench['ttft_p95_s']}s | "
        f"E2E p50={bench['e2e_p50_s']}s p95={bench['e2e_p95_s']}s | "
        f"Throughput={bench['avg_chunks_per_s']} chunks/s"
    )
    if bench["errors"]:
        print(f"  Errors: {bench['errors']}")

    report = {
        "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "gateway": base,
        "chat_model": args.model,
        "embed_model": args.embed_model,
        "quality": quality,
        "embeddings": embed,
        "concurrency_benchmark": bench,
    }

    reports_dir = repo_root / "eval" / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    out_path = Path(args.output) if args.output else reports_dir / "latest.json"
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"\nSaved metadata-only report to: {out_path}")

    all_ok = (
        quality["passed"] == quality["total"]
        and bool(embed.get("passed"))
        and bench["failed"] == 0
    )
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
