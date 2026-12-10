import asyncio
import json
import re
import sys
from pathlib import Path
import httpx


def _matches_expected(status: int, body: dict, exp_status: int, exp_body: dict) -> bool:
    if status != exp_status:
        return False
    for k, v in exp_body.items():
        if k == "explanation":
            continue
        if body.get(k) != v:
            return False
    return True


def _normalize_url(raw_url: str) -> str:
    s = raw_url.strip()
    # If markdown link like [url](url), grab the inner url
    m = re.match(r"^\[([^\]]+)\]\(([^)]+)\)$", s)
    if m:
        s = m.group(2).strip()
    s = s.strip("<>[]()\"'")
    s = s.rstrip("/")
    if not s.startswith("http://") and not s.startswith("https://"):
        s = "http://" + s
    return s


async def run_night0(json_path: str, base_url: str = "http://127.0.0.1:8000") -> None:
    target_url = _normalize_url(base_url)
    data = json.loads(Path(json_path).read_text(encoding="utf-8"))
    deliveries = data["deliveries"]
    print(f"Loaded night={data.get('night')} with {len(deliveries)} deliveries -> {target_url}")

    async with httpx.AsyncClient(timeout=20.0) as client:
        h = await client.get(f"{target_url}/health")
        print("GET /health:", h.status_code, h.json())

        i = 0
        passed = 0
        total = len(deliveries)

        while i < total:
            item = deliveries[i]
            if item.get("wave") == "ooo":
                block_id = item.get("block")
                batch = []
                while i < total and deliveries[i].get("wave") == "ooo" and deliveries[i].get("block") == block_id:
                    batch.append((i, deliveries[i]))
                    i += 1

                async def send_one(idx_and_item):
                    idx, d = idx_and_item
                    r = await client.post(f"{target_url}/decide", json=d["event"])
                    return idx, d, r.status_code, r.json()

                results = await asyncio.gather(*(send_one(x) for x in batch))
                for idx, d, status, body in results:
                    exp_status = d["status"]
                    exp_body = d["body"]
                    ok = _matches_expected(status, body, exp_status, exp_body)
                    if ok:
                        passed += 1
                    print(f"[#{idx+1} seq={d['event']['seq']} OOO] ok={ok} status={status} (exp {exp_status})")
                    if not ok:
                        print("  GOT:", body)
                        print("  EXP:", exp_body)
            else:
                d = item
                r = await client.post(f"{target_url}/decide", json=d["event"])
                status = r.status_code
                body = r.json()
                exp_status = d["status"]
                exp_body = d["body"]
                ok = _matches_expected(status, body, exp_status, exp_body)
                if ok:
                    passed += 1
                print(f"[#{i+1} seq={d['event']['seq']} SEQ] ok={ok} status={status} (exp {exp_status})")
                if not ok:
                    print("  GOT:", body)
                    print("  EXP:", exp_body)
                i += 1

        print(f"\nSummary: {passed}/{total} deliveries matched expected fields.")


if __name__ == "__main__":
    path_arg = sys.argv[1] if len(sys.argv) > 1 else "Night_Watch_Night_0.json"
    url_arg = sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:8000"
    asyncio.run(run_night0(path_arg, url_arg))