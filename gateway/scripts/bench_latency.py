#!/usr/bin/env python3
"""Latency benchmark for muse-gateway (OpenAI-compatible SSE streaming).

Measures time-to-first-token (TTFT), total duration until ``[DONE]``, and the
number of SSE data chunks per round, then summarizes min/median/p95/max and the
estimated gateway overhead (``TTFT - baseline_ms``).

The default ``--baseline`` (10500 ms) is an estimate of the pure Muse backend
think time (~10-13 s before the first token). Override it when measuring a
different backend or warm baseline.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import requests

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_BASE_URL = "http://127.0.0.1:18081/v1"
DEFAULT_MODEL = "muse"
DEFAULT_PROMPT = "Reply with exactly: ok"
DEFAULT_MAX_TOKENS = 16
DEFAULT_ROUNDS = 3
DEFAULT_BASELINE_MS = 10500.0
DEFAULT_TIMEOUT_S = 120.0
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_KEY_FILE = REPO_ROOT / "gateway-api-key.txt"


@dataclass
class RoundResult:
    round_idx: int
    ok: bool
    ttft_ms: Optional[float] = None
    total_ms: Optional[float] = None
    chunks: int = 0
    saw_done: bool = False
    error: Optional[str] = None


def load_api_key(key_file: Path) -> str:
    env_key = os.environ.get("MUSE_GATEWAY_KEY", "").strip()
    if env_key:
        return env_key
    if key_file.is_file():
        file_key = key_file.read_text(encoding="utf-8").strip()
        if file_key:
            return file_key
    raise RuntimeError(
        "API key not found. Set MUSE_GATEWAY_KEY or provide a non-empty key file "
        f"at {key_file}."
    )


def percentile(sorted_values: list[float], pct: float) -> float:
    """Linear-interpolated percentile for a non-empty sorted list."""
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return sorted_values[low]
    frac = rank - low
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * frac


def summarize(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)
    return {
        "min": ordered[0],
        "median": statistics.median(ordered),
        "p95": percentile(ordered, 95.0),
        "max": ordered[-1],
    }


def extract_has_token(event_obj: dict) -> bool:
    choices = event_obj.get("choices") or []
    for choice in choices:
        delta = choice.get("delta") or {}
        if delta.get("content"):
            return True
        if delta.get("reasoning_content"):
            return True
        if delta.get("tool_calls"):
            return True
    return False


def run_round(
    session: requests.Session,
    endpoint: str,
    api_key: str,
    model: str,
    prompt: str,
    max_tokens: int,
    timeout_s: float,
    round_idx: int,
) -> RoundResult:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }
    payload = {
        "model": model,
        "stream": True,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }

    t_start = time.perf_counter()
    ttft_ms: Optional[float] = None
    chunks = 0
    saw_done = False

    try:
        with session.post(
            endpoint,
            headers=headers,
            json=payload,
            stream=True,
            timeout=timeout_s,
        ) as resp:
            if resp.status_code != 200:
                body_preview = resp.text.strip().replace("\n", " ")[:160]
                return RoundResult(
                    round_idx=round_idx,
                    ok=False,
                    total_ms=(time.perf_counter() - t_start) * 1000.0,
                    error=f"HTTP {resp.status_code}: {body_preview or 'empty body'}",
                )

            for raw_line in resp.iter_lines(decode_unicode=True):
                if raw_line is None:
                    continue
                line = raw_line.strip()
                if not line or line.startswith(":"):
                    continue
                if not line.startswith("data:"):
                    continue

                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    saw_done = True
                    break

                chunks += 1
                now_ms = (time.perf_counter() - t_start) * 1000.0

                if ttft_ms is None:
                    try:
                        event_obj = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if extract_has_token(event_obj):
                        ttft_ms = now_ms

        total_ms = (time.perf_counter() - t_start) * 1000.0
        if ttft_ms is None:
            return RoundResult(
                round_idx=round_idx,
                ok=False,
                total_ms=total_ms,
                chunks=chunks,
                saw_done=saw_done,
                error="no token content received in SSE stream",
            )

        return RoundResult(
            round_idx=round_idx,
            ok=True,
            ttft_ms=ttft_ms,
            total_ms=total_ms,
            chunks=chunks,
            saw_done=saw_done,
        )
    except requests.RequestException as exc:
        return RoundResult(
            round_idx=round_idx,
            ok=False,
            total_ms=(time.perf_counter() - t_start) * 1000.0,
            chunks=chunks,
            saw_done=saw_done,
            error=f"{type(exc).__name__}: {exc}",
        )


def format_ms(value: Optional[float]) -> str:
    if value is None:
        return "-"
    return f"{value:.1f}"


def print_results(results: list[RoundResult], baseline_ms: float) -> None:
    print()
    print(f"{'Round':>5}  {'Status':<6}  {'TTFT (ms)':>10}  {'Total (ms)':>10}  {'Chunks':>6}  {'Overhead (ms)':>13}  Note")
    print("-" * 78)
    for r in results:
        status = "OK" if r.ok else "ERR"
        overhead = (r.ttft_ms - baseline_ms) if r.ttft_ms is not None else None
        note = "" if r.ok else (r.error or "unknown error")
        if r.ok and not r.saw_done:
            note = "stream ended without [DONE]"
        print(
            f"{r.round_idx:>5}  {status:<6}  {format_ms(r.ttft_ms):>10}  "
            f"{format_ms(r.total_ms):>10}  {r.chunks:>6}  "
            f"{format_ms(overhead):>13}  {note}"
        )

    ok_results = [r for r in results if r.ok and r.ttft_ms is not None and r.total_ms is not None]
    print()
    if not ok_results:
        print("Summary: 0 successful rounds; unable to compute latency statistics.")
        return

    ttft_stats = summarize([r.ttft_ms for r in ok_results])  # type: ignore[misc]
    total_stats = summarize([r.total_ms for r in ok_results])  # type: ignore[misc]
    overhead_stats = summarize([r.ttft_ms - baseline_ms for r in ok_results])  # type: ignore[misc]

    print(f"Summary ({len(ok_results)}/{len(results)} OK, baseline={baseline_ms:.1f} ms):")
    print(f"{'Metric':<20}  {'min':>10}  {'median':>10}  {'p95':>10}  {'max':>10}")
    print("-" * 68)
    for label, stats in (
        ("TTFT (ms)", ttft_stats),
        ("Total (ms)", total_stats),
        ("Overhead est. (ms)", overhead_stats),
    ):
        print(
            f"{label:<20}  {stats['min']:>10.1f}  {stats['median']:>10.1f}  "
            f"{stats['p95']:>10.1f}  {stats['max']:>10.1f}"
        )


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Benchmark SSE streaming latency and estimated gateway overhead for muse-gateway."
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=DEFAULT_ROUNDS,
        help=f"Number of sequential rounds to run (default: {DEFAULT_ROUNDS}).",
    )
    parser.add_argument(
        "--baseline",
        type=float,
        default=DEFAULT_BASELINE_MS,
        help=(
            "Estimated pure backend think time in ms used to compute "
            f"gateway overhead = TTFT - baseline (default: {DEFAULT_BASELINE_MS:.0f})."
        ),
    )
    parser.add_argument(
        "--url",
        default=DEFAULT_BASE_URL,
        help=f"Gateway OpenAI-compatible base URL (default: {DEFAULT_BASE_URL}).",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Model name sent in the request payload (default: {DEFAULT_MODEL}).",
    )
    parser.add_argument(
        "--prompt",
        default=DEFAULT_PROMPT,
        help=f"Fixed user prompt sent each round (default: {DEFAULT_PROMPT!r}).",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=DEFAULT_MAX_TOKENS,
        help=f"max_tokens sent in each request (default: {DEFAULT_MAX_TOKENS}).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"Per-request timeout in seconds (default: {DEFAULT_TIMEOUT_S:.0f}).",
    )
    parser.add_argument(
        "--key-file",
        type=Path,
        default=DEFAULT_KEY_FILE,
        help=f"Path to API key file if MUSE_GATEWAY_KEY is unset (default: {DEFAULT_KEY_FILE}).",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    if args.rounds < 1:
        print("Error: --rounds must be >= 1", file=sys.stderr)
        return 2

    try:
        api_key = load_api_key(args.key_file)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    endpoint = f"{args.url.rstrip('/')}/chat/completions"
    print(
        f"muse-gateway latency benchmark | rounds={args.rounds} | "
        f"baseline={args.baseline:.0f} ms | model={args.model} | url={endpoint}"
    )

    results: list[RoundResult] = []
    with requests.Session() as session:
        for idx in range(1, args.rounds + 1):
            result = run_round(
                session=session,
                endpoint=endpoint,
                api_key=api_key,
                model=args.model,
                prompt=args.prompt,
                max_tokens=args.max_tokens,
                timeout_s=args.timeout,
                round_idx=idx,
            )
            results.append(result)
            if result.ok:
                print(f"[{idx}/{args.rounds}] OK  TTFT={result.ttft_ms:.1f} ms  total={result.total_ms:.1f} ms  chunks={result.chunks}")
            else:
                print(f"[{idx}/{args.rounds}] ERR {result.error}")

    print_results(results, args.baseline)
    ok_count = sum(1 for r in results if r.ok)
    return 0 if ok_count >= 1 else 1


if __name__ == "__main__":
    raise SystemExit(main())
