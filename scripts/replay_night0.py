#!/usr/bin/env python3
"""Replay Night_Watch_Night_0.json against local ASGI app or a live deployed URL.

Preserves actual delivery order, including concurrent out-of-order (ooo) waves
with realistic network stagger, and verifies every HTTP status and response field.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.main import create_app

DEFAULT_FIXTURE = ROOT / "tests" / "fixtures" / "Night_Watch_Night_0.json"


async def send_delivery(
    client: httpx.AsyncClient,
    delivery: dict[str, Any],
    delay_s: float = 0.0,
) -> tuple[int, int, dict[str, Any], float]:
    if delay_s > 0:
        await asyncio.sleep(delay_s)
    t0 = time.perf_counter()
    resp = await client.post("/decide", json=delivery["event"])
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return delivery["event"]["seq"], resp.status_code, resp.json(), elapsed_ms


def compare_response(seq: int, expected: dict[str, Any], actual_status: int, actual_body: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if actual_status != expected["status"]:
        errors.append(f"seq={seq}: status expected {expected['status']} got {actual_status}")
    exp_body = expected["body"]
    for key in ("decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts"):
        if key in exp_body:
            if actual_body.get(key) != exp_body[key]:
                errors.append(
                    f"seq={seq}: field '{key}' mismatch:\n  expected: {exp_body[key]!r}\n  actual:   {actual_body.get(key)!r}"
                )
        elif key in actual_body and actual_body[key] is not None:
            errors.append(f"seq={seq}: unexpected non-null field '{key}': {actual_body[key]!r}")
    if "explanation" in exp_body:
        if not isinstance(actual_body.get("explanation"), str) or not actual_body["explanation"].strip():
            errors.append(f"seq={seq}: missing/empty explanation")
    return errors


async def replay_night0(base_url: str | None = None, fixture_path: Path = DEFAULT_FIXTURE) -> int:
    data = json.loads(fixture_path.read_text(encoding="utf-8"))
    deliveries = data["deliveries"]
    waves = data.get("waves", [])
    by_seq = {d["event"]["seq"]: d for d in deliveries}

    if base_url:
        client_cm = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=10.0)
    else:
        transport = httpx.ASGITransport(app=create_app())
        client_cm = httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=10.0)

    all_errors: list[str] = []
    async with client_cm as client:
        # Check /health first
        h = await client.get("/health")
        if h.status_code != 200 or h.json() != {"status": "ok"}:
            print(f"[FAIL] GET /health -> {h.status_code} {h.text}")
            return 1
        print(f"[PASS] GET /health -> 200 {h.json()}")

        # Group deliveries into sequential steps and ooo blocks
        idx = 0
        while idx < len(deliveries):
            d = deliveries[idx]
            if d.get("wave") == "ooo":
                block_id = d["block"]
                block_items = []
                while idx < len(deliveries) and deliveries[idx].get("wave") == "ooo" and deliveries[idx].get("block") == block_id:
                    block_items.append(deliveries[idx])
                    idx += 1
                # Use official wave order if specified (e.g. [4, 3])
                wave_order = waves[block_id]["order"] if block_id < len(waves) else [x["event"]["seq"] for x in block_items]
                tasks = [
                    asyncio.create_task(send_delivery(client, by_seq[seq], delay_s=i * 0.03))
                    for i, seq in enumerate(wave_order)
                ]
                results = await asyncio.gather(*tasks)
                for seq, status, body, ms in results:
                    errs = compare_response(seq, by_seq[seq], status, body)
                    all_errors.extend(errs)
                    tag = "PASS" if not errs else "FAIL"
                    print(f"[{tag}] seq={seq} (ooo block={block_id}) -> {status} decision={body.get('decision')} ({ms:.1f} ms)")
            else:
                seq, status, body, ms = await send_delivery(client, d)
                errs = compare_response(seq, d, status, body)
                all_errors.extend(errs)
                tag = "PASS" if not errs else "FAIL"
                print(f"[{tag}] seq={seq} (seq) -> {status} decision={body.get('decision')} ({ms:.1f} ms)")
                idx += 1

    if all_errors:
        print("\nMISMATCHES:")
        for err in all_errors:
            print(" -", err)
        return 1

    print(f"\nALL {len(deliveries)} NIGHT 0 DELIVERIES PASSED EXACTLY!")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Replay Night_Watch_Night_0.json")
    parser.add_argument("--url", default=None, help="Base URL of live service (omit for local ASGI)")
    parser.add_argument("--fixture", default=str(DEFAULT_FIXTURE), help="Path to Night 0 JSON fixture")
    args = parser.parse_args()
    rc = asyncio.run(replay_night0(base_url=args.url, fixture_path=Path(args.fixture)))
    sys.exit(rc)


if __name__ == "__main__":
    main()
