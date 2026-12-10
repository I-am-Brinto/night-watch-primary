"""Full HTTP ASGI integration tests for the official Night 0 fixture."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.main import create_app

FIXTURE_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "Night_Watch_Night_0.json"


async def _post_event(
    client: httpx.AsyncClient,
    event: dict[str, Any],
    delay_s: float = 0.0,
) -> tuple[int, httpx.Response]:
    if delay_s > 0:
        await asyncio.sleep(delay_s)
    resp = await client.post("/decide", json=event)
    return event["seq"], resp


def _assert_delivery_matches(
    seq: int,
    expected: dict[str, Any],
    resp: httpx.Response,
) -> dict[str, Any]:
    assert resp.status_code == expected["status"], (
        f"seq={seq}: expected HTTP {expected['status']}, got {resp.status_code} ({resp.text})"
    )
    actual_body = resp.json()
    exp_body = expected["body"]

    # Every expected field must match exactly.
    for key in (
        "decision",
        "reason_codes",
        "matched_rules",
        "actions",
        "balance_after",
        "facts",
        "explanation",
    ):
        if key in exp_body:
            assert key in actual_body, f"seq={seq}: missing expected field {key!r}"
            assert actual_body[key] == exp_body[key], (
                f"seq={seq}: field {key!r} mismatch: "
                f"expected {exp_body[key]!r}, got {actual_body[key]!r}"
            )
        else:
            assert key not in actual_body, (
                f"seq={seq}: unexpected extra field {key!r}: {actual_body[key]!r}"
            )

    assert set(actual_body.keys()) == set(exp_body.keys()), (
        f"seq={seq}: response keys mismatch: "
        f"expected {sorted(exp_body.keys())}, got {sorted(actual_body.keys())}"
    )
    return actual_body


@pytest.mark.asyncio
async def test_night0_full_replay_idempotency_and_payload_mismatch() -> None:
    """Replay Night_Watch_Night_0.json over HTTP ASGI including ooo wave [4, 3],
    verify every field of every response, exact seq 6 fields, duplicate seq 6
    idempotency after seq 7, and 409 PAYLOAD_MISMATCH on modified seq 6.
    """
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    deliveries: list[dict[str, Any]] = fixture["deliveries"]
    waves: list[dict[str, Any]] = fixture["waves"]
    by_seq: dict[int, dict[str, Any]] = {d["event"]["seq"]: d for d in deliveries}

    app = create_app()
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        timeout=10.0,
    ) as client:
        # Health check
        health = await client.get("/health")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}

        actual_responses: dict[int, tuple[int, dict[str, Any]]] = {}

        idx = 0
        while idx < len(deliveries):
            delivery = deliveries[idx]
            if delivery.get("wave") == "ooo":
                block_id = delivery["block"]
                while (
                    idx < len(deliveries)
                    and deliveries[idx].get("wave") == "ooo"
                    and deliveries[idx].get("block") == block_id
                ):
                    idx += 1

                wave_order: list[int] = waves[block_id]["order"]
                assert wave_order == [4, 3]

                # Launch seq 4 first, then seq 3 after a 30ms stagger.
                tasks = [
                    asyncio.create_task(
                        _post_event(client, by_seq[seq]["event"], delay_s=i * 0.03)
                    )
                    for i, seq in enumerate(wave_order)
                ]
                results = await asyncio.gather(*tasks)
                for seq, resp in results:
                    body = _assert_delivery_matches(seq, by_seq[seq], resp)
                    actual_responses[seq] = (resp.status_code, body)
            else:
                seq, resp = await _post_event(client, delivery["event"])
                body = _assert_delivery_matches(seq, delivery, resp)
                actual_responses[seq] = (resp.status_code, body)
                idx += 1

        # Explicit verification of Night 0 seq 6 exact response contract.
        seq6_status, seq6_body = actual_responses[6]
        assert seq6_status == 200
        assert seq6_body["decision"] == "HOLD"
        assert seq6_body["reason_codes"] == ["ACCOUNT_TAKEOVER"]
        assert seq6_body["matched_rules"] == ["R-ATO-03"]
        assert seq6_body["actions"] == []
        assert seq6_body["balance_after"] == 65000
        assert seq6_body["facts"] == {
            "f.mins_since_sim_swap": 15,
            "counterparty.is_new": True,
            "f.out_count_10m": 0,
            "f.failed_logins_45m": 2,
        }
        assert list(seq6_body["facts"].keys()) == [
            "f.mins_since_sim_swap",
            "counterparty.is_new",
            "f.out_count_10m",
            "f.failed_logins_45m",
        ]
        assert isinstance(seq6_body["explanation"], str)
        assert seq6_body["explanation"] == by_seq[6]["body"]["explanation"]

        # Replaying exact duplicate seq 6 after seq 7 returns the EXACT cached response.
        dup_resp = await client.post("/decide", json=by_seq[6]["event"])
        assert dup_resp.status_code == seq6_status
        assert dup_resp.json() == seq6_body

        # Replaying seq 6 with a modified amount returns 409 PAYLOAD_MISMATCH.
        mutated_seq6 = copy.deepcopy(by_seq[6]["event"])
        mutated_seq6["amount"] = 15001
        mismatch_resp = await client.post("/decide", json=mutated_seq6)
        assert mismatch_resp.status_code == 409
        assert mismatch_resp.json() == {"error": "PAYLOAD_MISMATCH"}
