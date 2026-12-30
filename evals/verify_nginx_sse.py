"""Verify end-to-end SSE delivery through Nginx (first event arrives strictly before response EOF)."""
from __future__ import annotations

import os
import sys
import time
import uuid

import httpx


def main() -> None:
    base_url = os.environ.get("NGINX_BASE_URL", "http://172.22.159.174:8080").rstrip("/")
    stream_url = f"{base_url}/api/v1/consultations/stream"
    req_id = str(uuid.uuid4())
    body = {
        "request_id": req_id,
        "turn": 1,
        "region": "TEST_A",
        "subject": "self",
        "question": "我在甲区租房，房东和我没有家庭关系，物业费我自己交，能按物业费提吗？",
        "facts": {},
        "asked_slots": [],
        "reply": None,
    }

    timings: list[tuple[str, str, float]] = []
    with httpx.Client(timeout=30.0) as client:
        spa = client.get(f"{base_url}/policies")
        has_root = 'id="root"' in spa.text
        print(f"SPA_DEEP_LINK status={spa.status_code} has_root={has_root}")
        assert spa.status_code == 200 and has_root

        t0 = time.perf_counter()
        with client.stream(
            "POST", stream_url, json=body, headers={"Accept": "text/event-stream"}
        ) as resp:
            headers_ms = round((time.perf_counter() - t0) * 1000, 2)
            ct = resp.headers.get("content-type", "")
            x_accel = resp.headers.get("x-accel-buffering", "")
            x_req = resp.headers.get("x-request-id", "")
            print(
                f"HTTP status={resp.status_code} ct={ct} x-accel={x_accel} "
                f"x-req={x_req} headers_ms={headers_ms}"
            )
            assert resp.status_code == 200
            assert "text/event-stream" in ct
            assert x_req == req_id

            buf = ""
            for chunk in resp.iter_text():
                buf += chunk
                while "\n\n" in buf:
                    frame, buf = buf.split("\n\n", 1)
                    ev = [ln[7:] for ln in frame.splitlines() if ln.startswith("event: ")]
                    eid = [ln[4:] for ln in frame.splitlines() if ln.startswith("id: ")]
                    if ev:
                        timings.append(
                            (
                                eid[0] if eid else "?",
                                ev[0],
                                round((time.perf_counter() - t0) * 1000, 2),
                            )
                        )
            eof_ms = round((time.perf_counter() - t0) * 1000, 2)

    for eid, ev, ms in timings:
        print(f"  frame id={eid} event={ev} t={ms}ms")
    first_ms = timings[0][2] if timings else eof_ms
    print(f"EOF t={eof_ms}ms | first_event_ms={first_ms} | first_before_eof={first_ms < eof_ms}")
    if not (timings and first_ms < eof_ms and timings[-1][1] == "done"):
        sys.exit(1)


if __name__ == "__main__":
    main()
