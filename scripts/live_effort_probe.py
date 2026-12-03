"""Live probe: does SERV accept `reasoning_effort` on a plain chat call, and what is its default?

Sends the same extraction request to gpt-6-luna with no effort and with each named effort, twice
each, and records status, output tokens and reasoning tokens. Needs SERV_API_KEY; costs cents.
Writes every response's usage (never the key) to results/smoke/.

    uv run python scripts/live_effort_probe.py
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx

from currant.config import serv_api_key
from currant.extract import SYSTEM_PROMPT
from currant.serv import SERV_BASE

PAGE = (
    "Page URL: https://example.test/limits\n\nPage text (data, between the markers):\n"
    "<<<BEGIN PAGE>>>\n# Rate limits\n\nEach API key may send 100 requests per minute. "
    "Previously the limit was 50 requests per minute; it was raised in March 2026. "
    "Free accounts get 10 evaluations, and the Pro plan costs $20 per month.\n<<<END PAGE>>>"
)
EFFORTS: tuple[str | None, ...] = (None, "minimal", "low", "medium", "high")


def main() -> int:
    key = serv_api_key()
    out = Path("results/smoke") / f"effort-probe-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    headers = {"Authorization": f"Bearer {key.reveal()}", "User-Agent": "currant-probe"}
    with httpx.Client(timeout=httpx.Timeout(180.0, connect=10.0)) as http, out.open("w") as log:
        for effort in EFFORTS:
            for attempt in (1, 2):
                body: dict[str, object] = {
                    "model": "gpt-6-luna",
                    "messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": PAGE},
                    ],
                    "max_completion_tokens": 16000,
                }
                if effort is not None:
                    body["reasoning_effort"] = effort
                try:
                    r = http.post(f"{SERV_BASE}/chat/completions", headers=headers, json=body)
                except httpx.RequestError as exc:
                    row = {"effort": effort, "attempt": attempt, "error": type(exc).__name__}
                else:
                    data = (
                        r.json()
                        if r.headers.get("content-type", "").startswith("application/json")
                        else {}
                    )
                    usage = data.get("usage") or {}
                    details = usage.get("completion_tokens_details") or {}
                    row = {
                        "effort": effort,
                        "attempt": attempt,
                        "status": r.status_code,
                        "completion_tokens": usage.get("completion_tokens"),
                        "reasoning_tokens": details.get("reasoning_tokens"),
                        "error": None if r.status_code == 200 else r.text[:200],
                    }
                log.write(json.dumps(row) + "\n")
                print(row, flush=True)
    print(f"logged to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
