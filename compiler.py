import hashlib
import json
import os
import re
import unicodedata
from typing import Any, Dict, List, Optional

from features import compute_builtin_fact, compute_feature, get_event_field

_RULE_CACHE: Dict[str, Dict[str, Any]] = {}

SYSTEM_PROMPT = """You are a deterministic fraud rule compiler for Byte City Bank's Night Watch engine.
Convert a single natural-English rule's `text` into a strict JSON object matching this schema:
{
  "when": <condition>,
  "then": {
    "decision": "APPROVE" | "HOLD" | "DECLINE",
    "reason": "ACCOUNT_TAKEOVER" | "MULE_ACTIVITY" | "SOCIAL_ENGINEERING_SCAM" | "CARD_TESTING" | "DORMANT_REACTIVATION" | "NONE",
    "freeze": true | false
  },
  "stop": true | false
}

Condition forms:
- {"fact": "<keyword>", "op": "eq"|"neq"|"gt"|"gte"|"lt"|"lte"|"in"|"not_in"|"contains_any"|"is_missing", "value": <value or null>}
- {"all": [<condition>, ...]}
- {"any": [<condition>, ...]}
- {"not": <condition>}

Key mappings (ALWAYS include every fact/feature that appears in the condition, even inside an `any` branch that may evaluate to false):
- "SIM was swapped X minutes ago or less" / "latest SIM swap was X minutes ago or less" -> {"fact": "f.mins_since_sim_swap", "op": "lte", "value": X}
- "transfer to a payee they have never paid before" / "never paid before" -> {"fact": "counterparty.is_new", "op": "eq", "value": true}
- "amount is X Taka or more" / "amount is at least X Taka" -> {"fact": "event.amount", "op": "gte", "value": X}
- "outgoing payments (transfers, MFS cash-outs, card payments or bill payments) ... in the W minutes before" -> {"fact": "f.out_count_<W>m", "op": "gte", "value": N}
- "failed to log in N or more times in the W minutes before" -> {"fact": "f.failed_logins_<W>m", "op": "gte", "value": N}

Other valid keywords:
- Event fields: event.amount, event.rail, event.memo, event.geo, event.device_id, event.success, event.entry_mode, event.biller_category, event.source, event.source_country, event.method, event.old_device_id, event.new_device_id, event.agent_id, event.card_id, event.customer.id, event.customer.segment, event.customer.age_band, event.customer.account_age_days, event.customer.last_active_days, event.customer.avg_monthly_out, event.customer.home_geo, event.counterparty.account_id, event.counterparty.bank, event.counterparty.name, event.counterparty.first_seen, event.beneficiary.account_id, event.beneficiary.bank, event.beneficiary.name, event.merchant.id, event.merchant.category, event.merchant.country
- Built-in facts: account.balance, txn.hour, txn.geo_is_home, txn.amount_pct_of_monthly_avg, counterparty.is_new, counterparty.first_seen_days, counterparty.confirmed_fraud, counterparty.mins_since_beneficiary_add
- Features: f.agents_90m, f.bills_20m, f.card_30m, f.card_cnt_5m, f.card_count_10m, f.card_max_120m, f.card_max_30m, f.card_txn_15m, f.cash_count_60m, f.cash_max_45m, f.cashouts_10m, f.cp_senders_30m, f.cust_amt_60m, f.dev_big_60m, f.dev_fail_30m, f.dev_people_60m, f.devices_60m, f.failed_25m, f.failed_logins_20m, f.failed_logins_30m, f.failed_logins_45m, f.failed_logins_60m, f.last_memo, f.last_out_memo, f.last_reset_method, f.mins_since_device_change, f.mins_since_fail, f.mins_since_login, f.mins_since_out, f.mins_since_reset, f.mins_since_sim_swap, f.new_device, f.out_cnt_60m, f.out_count_10m, f.out_count_15m, f.out_count_20m, f.out_count_25m, f.out_count_30m, f.out_new_sum_90m, f.out_sum_30m_inc, f.out_sum_15m, f.out_sum_30m, f.out_sum_60m, f.out_sum_90m, f.payers_60m, f.senders_15m, f.senders_to_cp_60m, f.small_card_10m, f.tr_max_60m

Return ONLY valid JSON without markdown code fences.
"""


def _parse_outcome_and_stop(text: str) -> Dict[str, Any]:
    low = text.lower()
    if "decline it" in low or "decline" in low.split("then")[-1]:
        decision = "DECLINE"
    elif "hold it" in low or "hold" in low.split("then")[-1]:
        decision = "HOLD"
    else:
        decision = "APPROVE"

    if "account takeover" in low:
        reason = "ACCOUNT_TAKEOVER"
    elif "mule activity" in low:
        reason = "MULE_ACTIVITY"
    elif "social engineering scam" in low:
        reason = "SOCIAL_ENGINEERING_SCAM"
    elif "card testing" in low:
        reason = "CARD_TESTING"
    elif "dormant reactivation" in low:
        reason = "DORMANT_REACTIVATION"
    else:
        reason = "NONE"

    freeze = decision == "DECLINE" and "freeze the account" in low
    stop = "don't check any further rules" in low or "do not check any further rules" in low
    return {
        "then": {"decision": decision, "reason": reason, "freeze": freeze},
        "stop": stop,
    }


def _heuristic_compile(text: str) -> Optional[Dict[str, Any]]:
    outcome = _parse_outcome_and_stop(text)
    low = text.lower()
    clauses: List[Dict[str, Any]] = []

    m_sim = re.search(r"sim\s+(?:was\s+)?swapped\s+(\d+)\s+minutes?\s+ago\s+or\s+less", low)
    if m_sim:
        clauses.append({"fact": "f.mins_since_sim_swap", "op": "lte", "value": int(m_sim.group(1))})

    if "transfer to a payee" in low and ("never paid before" in low or "first_seen is null" in low):
        clauses.append({"fact": "counterparty.is_new", "op": "eq", "value": True})

    m_fail = re.search(r"failed to log in\s+(\d+)\s+or more times in the\s+(\d+)\s+minutes before", low)
    if m_fail:
        cnt, win = int(m_fail.group(1)), int(m_fail.group(2))
        clauses.append({"fact": f"f.failed_logins_{win}m", "op": "gte", "value": cnt})

    any_clauses: List[Dict[str, Any]] = []
    m_amt = re.search(r"amount\s+(?:is\s+)?(?:at least\s+|(\d+)\s+taka\s+or\s+more)", low)
    if m_amt:
        num_str = m_amt.group(1)
        if not num_str:
            m_amt2 = re.search(r"at least\s+(\d+)\s+taka", low)
            num_str = m_amt2.group(1) if m_amt2 else None
        if num_str:
            any_clauses.append({"fact": "event.amount", "op": "gte", "value": int(num_str)})

    m_out = re.search(r"(?:at least|already sent|already made)\s+(\d+)\s+or more outgoing payments.*?in the\s+(\d+)\s+minutes before", low)
    if m_out:
        cnt, win = int(m_out.group(1)), int(m_out.group(2))
        any_clauses.append({"fact": f"f.out_count_{win}m", "op": "gte", "value": cnt})

    if any_clauses:
        clauses.append({"any": any_clauses})

    if not clauses:
        return None

    when = clauses[0] if len(clauses) == 1 else {"all": clauses}
    return {"when": when, **outcome}


def _call_gemini(text: str) -> Dict[str, Any]:
    from google import genai
    from google.genai import types

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY not set")
    client = genai.Client(api_key=api_key)
    resp = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=f"Compile this rule text:\n{text}",
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            response_mime_type="application/json",
            temperature=0.0,
        ),
    )
    raw = (resp.text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.DOTALL).strip()
    return json.loads(raw)


def _call_openai(text: str) -> Dict[str, Any]:
    import urllib.request

    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY not set")
    payload = {
        "model": "gpt-4o-mini",
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"Compile this rule text:\n{text}"},
        ],
    }
    req = urllib.request.Request(
        "[https://api.openai.com/v1/chat/completions](https://api.openai.com/v1/chat/completions)",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=6) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return json.loads(data["choices"][0]["message"]["content"])


def compile_rule_text(text: str) -> Dict[str, Any]:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Empty rule text")

    cache_key = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if cache_key in _RULE_CACHE:
        return _RULE_CACHE[cache_key]

    compiled: Optional[Dict[str, Any]] = None
    errors: List[str] = []

    if os.environ.get("GEMINI_API_KEY"):
        try:
            compiled = _call_gemini(text)
        except Exception as e:
            errors.append(f"Gemini: {e}")

    if compiled is None and os.environ.get("OPENAI_API_KEY"):
        try:
            compiled = _call_openai(text)
        except Exception as e:
            errors.append(f"OpenAI: {e}")

    if compiled is None:
        compiled = _heuristic_compile(text)

    if compiled is None:
        raise RuntimeError("Rule compilation failed: " + " | ".join(errors or ["No parser matched"]))

    if not isinstance(compiled, dict) or "when" not in compiled or "then" not in compiled:
        raise ValueError("Invalid compiled rule structure")

    then_block = compiled["then"]
    if "freeze" not in then_block:
        then_block["freeze"] = False
    if "stop" not in compiled:
        compiled["stop"] = False

    _RULE_CACHE[cache_key] = compiled
    return compiled


def collect_referenced_facts(cond: Any, out: set) -> None:
    if not isinstance(cond, dict):
        return
    if "fact" in cond:
        fact = cond["fact"]
        if isinstance(fact, str) and not fact.startswith("event.") and fact != "__missing__":
            out.add(fact)
        return
    if "all" in cond and isinstance(cond["all"], list):
        for child in cond["all"]:
            collect_referenced_facts(child, out)
    elif "any" in cond and isinstance(cond["any"], list):
        for child in cond["any"]:
            collect_referenced_facts(child, out)
    elif "not" in cond:
        collect_referenced_facts(cond["not"], out)


def resolve_fact_value(fact_name: str, event: Dict[str, Any], session: Any) -> Any:
    if fact_name == "__missing__":
        return None
    if fact_name.startswith("event."):
        return get_event_field(event, fact_name)
    if fact_name.startswith("f."):
        return compute_feature(fact_name, event, session)
    return compute_builtin_fact(fact_name, event, session)


def _is_int_strict(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def eval_condition(cond: Any, event: Dict[str, Any], session: Any) -> bool:
    if not isinstance(cond, dict):
        return False

    if "all" in cond and isinstance(cond["all"], list):
        return all(eval_condition(c, event, session) for c in cond["all"])

    if "any" in cond and isinstance(cond["any"], list):
        return any(eval_condition(c, event, session) for c in cond["any"])

    if "not" in cond:
        return not eval_condition(cond["not"], event, session)

    fact_name = cond.get("fact")
    op = cond.get("op")
    target = cond.get("value")

    if not isinstance(fact_name, str) or not isinstance(op, str):
        return False

    val = resolve_fact_value(fact_name, event, session)

    if op == "is_missing":
        return val is None

    if val is None:
        return False

    if op == "eq":
        if isinstance(val, bool) or _is_int_strict(val):
            if type(val) is not type(target):
                return False
            return val == target
        if isinstance(val, str) and isinstance(target, str):
            return val == target
        return False

    if op == "neq":
        if isinstance(val, bool) or _is_int_strict(val):
            if type(val) is not type(target):
                return False
            return val != target
        if isinstance(val, str) and isinstance(target, str):
            return val != target
        return False

    if op in {"gt", "gte", "lt", "lte"}:
        if not _is_int_strict(val) or not _is_int_strict(target):
            return False
        if op == "gt":
            return val > target
        if op == "gte":
            return val >= target
        if op == "lt":
            return val < target
        if op == "lte":
            return val <= target

    if op == "in":
        if not isinstance(target, list) or not target:
            return False
        for item in target:
            if isinstance(val, bool) or _is_int_strict(val):
                if type(val) is type(item) and val == item:
                    return True
            elif isinstance(val, str) and isinstance(item, str):
                if val == item:
                    return True
        return False

    if op == "not_in":
        if not isinstance(target, list):
            return False
        if not target:
            return True
        for item in target:
            if isinstance(val, bool) or _is_int_strict(val):
                if type(val) is type(item) and val == item:
                    return False
            elif isinstance(val, str) and isinstance(item, str):
                if val == item:
                    return False
        return True

    if op == "contains_any":
        if not isinstance(val, str) or not isinstance(target, list) or not target:
            return False
        lhs = unicodedata.normalize("NFC", val).lower()
        for sub in target:
            if isinstance(sub, str):
                rhs = unicodedata.normalize("NFC", sub).lower()
                if rhs in lhs:
                    return True
        return False

    return False