import asyncio
import copy
import json
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from compiler import collect_referenced_facts, compile_rule_text, eval_condition, resolve_fact_value
from features import DHAKA_TZ, parse_ts

app = FastAPI(title="Night Watch Rule Engine")

VALID_TYPES = {
    "SESSION_START",
    "SESSION_END",
    "RULES_UPDATE",
    "ANALYST_VERDICT",
    "BENEFICIARY_ADD",
    "BILL_PAY",
    "CARD_TXN",
    "DEVICE_CHANGE",
    "LOGIN",
    "MFS_CASHOUT",
    "PASSWORD_RESET",
    "REMITTANCE_IN",
    "SALARY_CREDIT",
    "SIM_SWAP",
    "TRANSFER",
}

MONEY_IN_TYPES = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT_TYPES = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
ALL_MONEY_TYPES = MONEY_IN_TYPES | MONEY_OUT_TYPES


class SessionState:
    def __init__(self, session_id: str, config: Dict[str, Any]):
        self.session_id = session_id
        self.config = config
        self.gap_timeout_ms = int(config.get("gap_timeout_ms", 1500))
        self.hold_capacity_per_hour = int(config.get("hold_capacity_per_hour", 5))
        self.balances: Dict[str, int] = {}
        self.account_to_customer: Dict[str, str] = {}
        for acc in config.get("accounts", []):
            self.balances[acc["account_id"]] = int(acc["balance"])
            self.account_to_customer[acc["account_id"]] = acc["customer_id"]

        self.frozen_accounts: set[str] = set()
        self.confirmed_fraud_payees: set[str] = set()
        self.holds_used_by_hour: Dict[str, int] = {}
        self.open_holds: Dict[int, Dict[str, Any]] = {}
        self.stored_decisions: Dict[int, Dict[str, Any]] = {}

        self.ruleset: Optional[Dict[str, Any]] = None
        self.compiled_rules: List[Dict[str, Any]] = []
        self.active_facts: set[str] = set()

        self.history: List[Dict[str, Any]] = []
        self.seq_responses: Dict[int, Tuple[int, Dict[str, Any]]] = {}
        self.seq_payloads: Dict[int, str] = {}
        self.skipped_seqs: set[int] = set()
        self.next_expected_seq: int = 1

        self.condition = asyncio.Condition()
        self.exec_lock = asyncio.Lock()


_SESSIONS: Dict[str, SessionState] = {}
_GLOBAL_LOCK = asyncio.Lock()


def _err(status: int, code: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": code})


def _valid_iso_ts(val: Any) -> bool:
    if not isinstance(val, str) or not val:
        return False
    try:
        datetime.fromisoformat(val)
        return True
    except ValueError:
        return False


def _is_pos_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val > 0


def _validate_event_shape(event: Dict[str, Any]) -> Optional[Tuple[int, str]]:
    for req in ("session_id", "seq", "type", "ts", "received_at"):
        if req not in event or event[req] is None:
            return (400, "MISSING_FIELD")

    if not isinstance(event["session_id"], str) or not event["session_id"]:
        return (400, "INVALID_FIELD")
    if isinstance(event["seq"], bool) or not isinstance(event["seq"], int) or event["seq"] < 1:
        return (400, "INVALID_FIELD")
    if not isinstance(event["type"], str):
        return (400, "INVALID_FIELD")
    if event["type"] not in VALID_TYPES:
        return (400, "UNKNOWN_TYPE")
    if not _valid_iso_ts(event["ts"]) or not _valid_iso_ts(event["received_at"]):
        return (400, "INVALID_FIELD")

    etype = event["type"]

    if etype == "SESSION_START":
        cfg = event.get("config")
        if not isinstance(cfg, dict):
            return (400, "MISSING_FIELD")
        for k in ("night_start", "night_end", "hold_capacity_per_hour", "gap_timeout_ms", "accounts", "rules"):
            if k not in cfg or cfg[k] is None:
                return (400, "MISSING_FIELD")
        if not isinstance(cfg["accounts"], list) or not isinstance(cfg["rules"], dict):
            return (400, "INVALID_FIELD")
        return None

    if etype == "RULES_UPDATE":
        if "rules" not in event or event["rules"] is None:
            return (400, "MISSING_FIELD")
        if not isinstance(event["rules"], dict):
            return (400, "INVALID_FIELD")
        return None

    if etype == "SESSION_END":
        return None

    if etype == "ANALYST_VERDICT":
        if "ref_seq" not in event or event["ref_seq"] is None or "verdict" not in event or event["verdict"] is None:
            return (400, "MISSING_FIELD")
        if isinstance(event["ref_seq"], bool) or not isinstance(event["ref_seq"], int):
            return (400, "INVALID_FIELD")
        if event["verdict"] not in {"FRAUD", "LEGIT"}:
            return (400, "INVALID_FIELD")
        return None

    cust = event.get("customer")
    if not isinstance(cust, dict):
        return (400, "MISSING_FIELD")
    for ck in ("id", "segment", "age_band", "account_age_days", "last_active_days", "avg_monthly_out", "home_geo"):
        if ck not in cust or cust[ck] is None:
            return (400, "MISSING_FIELD")

    if etype in ALL_MONEY_TYPES:
        if "account_id" not in event or event["account_id"] is None or "amount" not in event or event["amount"] is None:
            return (400, "MISSING_FIELD")
        if not isinstance(event["account_id"], str) or not _is_pos_int(event["amount"]):
            return (400, "INVALID_FIELD")

    if etype == "TRANSFER":
        for k in ("rail", "device_id", "geo", "counterparty"):
            if k not in event or event[k] is None:
                return (400, "MISSING_FIELD")
        if event["rail"] not in {"NPSB", "BEFTN", "RTGS", "INTERNAL"}:
            return (400, "INVALID_FIELD")
        cp = event.get("counterparty")
        if not isinstance(cp, dict):
            return (400, "MISSING_FIELD")
        for cpk in ("account_id", "bank", "name", "first_seen"):
            if cpk not in cp:
                return (400, "MISSING_FIELD")
        if not isinstance(cp["account_id"], str) or not isinstance(cp["bank"], str) or not isinstance(cp["name"], str):
            return (400, "INVALID_FIELD")
        if "memo" in event and event["memo"] is not None and not isinstance(event["memo"], str):
            return (400, "INVALID_FIELD")

    elif etype == "MFS_CASHOUT":
        for k in ("agent_id", "geo"):
            if k not in event or event[k] is None:
                return (400, "MISSING_FIELD")
        if not isinstance(event["agent_id"], str) or not isinstance(event["geo"], str):
            return (400, "INVALID_FIELD")
        if "memo" in event and event["memo"] is not None and not isinstance(event["memo"], str):
            return (400, "INVALID_FIELD")

    elif etype == "CARD_TXN":
        for k in ("card_id", "merchant", "entry_mode"):
            if k not in event or event[k] is None:
                return (400, "MISSING_FIELD")
        if event["entry_mode"] not in {"ONLINE", "POS"}:
            return (400, "INVALID_FIELD")
        m = event.get("merchant")
        if not isinstance(m, dict):
            return (400, "MISSING_FIELD")
        for mk in ("id", "category", "country"):
            if mk not in m or m[mk] is None:
                return (400, "MISSING_FIELD")

    elif etype == "BILL_PAY":
        if "biller_category" not in event or event["biller_category"] is None:
            return (400, "MISSING_FIELD")
        if not isinstance(event["biller_category"], str):
            return (400, "INVALID_FIELD")

    elif etype == "SALARY_CREDIT":
        if "source" not in event or event["source"] is None or not isinstance(event["source"], str):
            return (400, "MISSING_FIELD")

    elif etype == "REMITTANCE_IN":
        if "source_country" not in event or event["source_country"] is None or not isinstance(event["source_country"], str):
            return (400, "MISSING_FIELD")

    elif etype == "LOGIN":
        for k in ("device_id", "geo", "success"):
            if k not in event or event[k] is None:
                return (400, "MISSING_FIELD")
        if not isinstance(event["success"], bool):
            return (400, "INVALID_FIELD")

    elif etype == "DEVICE_CHANGE":
        for k in ("old_device_id", "new_device_id"):
            if k not in event or event[k] is None or not isinstance(event[k], str):
                return (400, "MISSING_FIELD")

    elif etype == "PASSWORD_RESET":
        for k in ("device_id", "method"):
            if k not in event or event[k] is None or not isinstance(event[k], str):
                return (400, "MISSING_FIELD")

    elif etype == "BENEFICIARY_ADD":
        b = event.get("beneficiary")
        if not isinstance(b, dict):
            return (400, "MISSING_FIELD")
        for bk in ("account_id", "bank", "name"):
            if bk not in b or b[bk] is None or not isinstance(b[bk], str):
                return (400, "MISSING_FIELD")

    return None


def _compile_ruleset(ruleset: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], set]:
    compiled_list: List[Dict[str, Any]] = []
    active_facts: set = set()
    rules = ruleset.get("rules", [])
    sorted_rules = sorted(rules, key=lambda r: (int(r.get("priority", 0)), str(r.get("id", ""))))
    for r in sorted_rules:
        enabled = bool(r.get("enabled", True))
        c_rule = compile_rule_text(r["text"])
        entry = {
            "id": r["id"],
            "priority": int(r.get("priority", 0)),
            "enabled": enabled,
            "when": c_rule["when"],
            "then": c_rule["then"],
            "stop": bool(c_rule.get("stop", False)),
        }
        compiled_list.append(entry)
        if enabled:
            collect_referenced_facts(entry["when"], active_facts)
    return compiled_list, active_facts


def _execute_event(session: SessionState, event: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    etype = event["type"]
    seq = event["seq"]
    ack_body = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}

    if etype == "SESSION_START":
        ruleset = event["config"].get("rules")
        try:
            compiled, active_facts = _compile_ruleset(ruleset)
            session.ruleset = ruleset
            session.compiled_rules = compiled
            session.active_facts = active_facts
        except Exception as exc:
            print(f"[SESSION_START compile error] {exc}")
            session.ruleset = ruleset
            session.compiled_rules = []
            session.active_facts = set()
            return (422, {"error": "COMPILATION_FAILED"})
        return (200, ack_body)

    if etype == "RULES_UPDATE":
        ruleset = event["rules"]
        try:
            compiled, active_facts = _compile_ruleset(ruleset)
            session.ruleset = ruleset
            session.compiled_rules = compiled
            session.active_facts = active_facts
        except Exception as exc:
            print(f"[RULES_UPDATE compile error] {exc}")
            return (422, {"error": "COMPILATION_FAILED"})
        return (200, ack_body)

    if etype == "SESSION_END":
        return (200, ack_body)

    if etype == "ANALYST_VERDICT":
        ref_seq = event["ref_seq"]
        verdict = event["verdict"]
        ref_event = next((e for e in session.history if e["seq"] == ref_seq), None)
        hold_info = session.open_holds.get(ref_seq)
        if hold_info and hold_info["status"] == "OPEN":
            if verdict == "FRAUD":
                session.balances[hold_info["account_id"]] += hold_info["amount"]
                hold_info["status"] = "RELEASED"
            elif verdict == "LEGIT":
                hold_info["status"] = "CAPTURED"
                if hold_info.get("rail") == "INTERNAL" and hold_info.get("to_account_id"):
                    session.balances[hold_info["to_account_id"]] += hold_info["amount"]
        if verdict == "FRAUD" and ref_event and ref_event.get("type") == "TRANSFER":
            cp_acc = ref_event.get("counterparty", {}).get("account_id")
            if cp_acc:
                session.confirmed_fraud_payees.add(cp_acc)
        session.history.append(event)
        return (200, ack_body)

    if etype not in ALL_MONEY_TYPES:
        session.history.append(event)
        return (200, ack_body)

    acc_id = event["account_id"]
    amount = event["amount"]

    if etype in MONEY_IN_TYPES:
        session.balances[acc_id] += amount
        body = {
            "decision": "APPROVE",
            "reason_codes": ["NONE"],
            "matched_rules": [],
            "actions": [],
            "balance_after": session.balances[acc_id],
            "explanation": f"Credited {amount} Taka to {acc_id} via {etype}.",
        }
        session.stored_decisions[seq] = copy.deepcopy(body)
        session.history.append(event)
        return (200, body)

    if acc_id in session.frozen_accounts:
        body = {
            "decision": "DECLINE",
            "reason_codes": ["ACCOUNT_FROZEN"],
            "matched_rules": [],
            "actions": [],
            "balance_after": session.balances[acc_id],
            "facts": {},
            "explanation": f"Declined: account {acc_id} is frozen.",
        }
        session.stored_decisions[seq] = copy.deepcopy(body)
        session.history.append(event)
        return (200, body)

    if session.balances[acc_id] < amount:
        body = {
            "decision": "DECLINE",
            "reason_codes": ["INSUFFICIENT_FUNDS"],
            "matched_rules": [],
            "actions": [],
            "balance_after": session.balances[acc_id],
            "facts": {},
            "explanation": f"Declined: balance {session.balances[acc_id]} < amount {amount}.",
        }
        session.stored_decisions[seq] = copy.deepcopy(body)
        session.history.append(event)
        return (200, body)

    facts_out: Dict[str, Any] = {}
    for fname in sorted(session.active_facts):
        facts_out[fname] = resolve_fact_value(fname, event, session)

    matched_rules: List[str] = []
    matched_entries: List[Dict[str, Any]] = []

    for rule in session.compiled_rules:
        if not rule["enabled"]:
            continue
        if eval_condition(rule["when"], event, session):
            matched_rules.append(rule["id"])
            matched_entries.append(rule)
            if rule["stop"]:
                break

    if matched_entries:
        decisions = [m["then"]["decision"] for m in matched_entries]
        if "DECLINE" in decisions:
            decision = "DECLINE"
        elif "HOLD" in decisions:
            decision = "HOLD"
        else:
            decision = "APPROVE"

        reason_codes: List[str] = []
        for m in matched_entries:
            rc = m["then"].get("reason", "NONE")
            if rc not in reason_codes:
                reason_codes.append(rc)
        if not reason_codes:
            reason_codes = ["NONE"]
    else:
        default_cfg = (session.ruleset or {}).get("default", {"decision": "APPROVE", "reason": "NONE"})
        decision = default_cfg.get("decision", "APPROVE")
        reason_codes = [default_cfg.get("reason", "NONE")]

    hour_key = parse_ts(event["ts"]).astimezone(DHAKA_TZ).strftime("%Y-%m-%dT%H")
    if decision == "HOLD":
        used = session.holds_used_by_hour.get(hour_key, 0)
        if used >= session.hold_capacity_per_hour:
            decision = "APPROVE"
            reason_codes = ["HOLD_CAPACITY_EXCEEDED"]
        else:
            session.holds_used_by_hour[hour_key] = used + 1

    actions: List[Dict[str, Any]] = []
    if decision == "DECLINE":
        should_freeze = any(
            m["then"].get("decision") == "DECLINE" and bool(m["then"].get("freeze", False))
            for m in matched_entries
        )
        if should_freeze:
            session.frozen_accounts.add(acc_id)
            actions.append({"type": "FREEZE", "account_id": acc_id})

    if decision == "APPROVE":
        session.balances[acc_id] -= amount
        if etype == "TRANSFER" and event.get("rail") == "INTERNAL":
            to_acc = event.get("counterparty", {}).get("account_id")
            if to_acc in session.balances:
                session.balances[to_acc] += amount
    elif decision == "HOLD":
        session.balances[acc_id] -= amount
        session.open_holds[seq] = {
            "status": "OPEN",
            "account_id": acc_id,
            "amount": amount,
            "rail": event.get("rail"),
            "to_account_id": event.get("counterparty", {}).get("account_id") if etype == "TRANSFER" else None,
        }

    body = {
        "decision": decision,
        "reason_codes": reason_codes,
        "matched_rules": matched_rules,
        "actions": actions,
        "balance_after": session.balances[acc_id],
        "facts": facts_out,
        "explanation": f"Decision {decision} for {etype} seq={seq}; matched={matched_rules}.",
    }
    session.stored_decisions[seq] = copy.deepcopy(body)
    session.history.append(event)
    return (200, body)


@app.get("/health")
async def health() -> Dict[str, str]:
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request) -> JSONResponse:
    try:
        raw_body = await request.body()
        event = json.loads(raw_body.decode("utf-8"))
    except Exception:
        return _err(400, "MALFORMED_JSON")

    if not isinstance(event, dict):
        return _err(400, "MALFORMED_JSON")

    shape_err = _validate_event_shape(event)
    if shape_err:
        return _err(shape_err[0], shape_err[1])

    sid = event["session_id"]
    seq = event["seq"]
    etype = event["type"]
    canonical_payload = json.dumps(event, sort_keys=True, ensure_ascii=False)

    async with _GLOBAL_LOCK:
        if etype == "SESSION_START":
            if sid in _SESSIONS:
                existing = _SESSIONS[sid]
                if seq in existing.seq_payloads:
                    if existing.seq_payloads[seq] == canonical_payload:
                        st, bd = existing.seq_responses[seq]
                        return JSONResponse(status_code=st, content=bd)
                    return _err(409, "PAYLOAD_MISMATCH")
            session = SessionState(sid, event["config"])
            _SESSIONS[sid] = session
        else:
            session = _SESSIONS.get(sid)
            if session is None:
                return _err(400, "UNKNOWN_SESSION")

    if etype in ALL_MONEY_TYPES:
        if event["account_id"] not in session.balances:
            return _err(400, "UNKNOWN_ACCOUNT")
        if etype == "TRANSFER" and event.get("rail") == "INTERNAL":
            cp_acc = event.get("counterparty", {}).get("account_id")
            if cp_acc not in session.balances:
                return _err(400, "UNKNOWN_ACCOUNT")

    async with session.condition:
        if seq in session.seq_payloads:
            if session.seq_payloads[seq] == canonical_payload:
                st, bd = session.seq_responses[seq]
                return JSONResponse(status_code=st, content=bd)
            return _err(409, "PAYLOAD_MISMATCH")

        if seq < session.next_expected_seq or seq in session.skipped_seqs:
            return _err(409, "STALE_SEQ")

        timeout_sec = session.gap_timeout_ms / 1000.0
        while seq > session.next_expected_seq:
            try:
                await asyncio.wait_for(session.condition.wait(), timeout=timeout_sec)
            except asyncio.TimeoutError:
                if seq > session.next_expected_seq:
                    for missed in range(session.next_expected_seq, seq):
                        session.skipped_seqs.add(missed)
                    session.next_expected_seq = seq
                    session.condition.notify_all()
                break

        if seq < session.next_expected_seq or seq in session.skipped_seqs:
            return _err(409, "STALE_SEQ")

        async with session.exec_lock:
            status_code, resp_body = _execute_event(session, event)
            session.seq_payloads[seq] = canonical_payload
            session.seq_responses[seq] = (status_code, resp_body)
            session.next_expected_seq = seq + 1
            session.condition.notify_all()

        return JSONResponse(status_code=status_code, content=resp_body)