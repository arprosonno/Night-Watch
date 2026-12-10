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

Always include every fact/feature keyword that applies to any clause in the rule (including inside `any` or `all` groups).
Return ONLY valid JSON without markdown code fences.
"""


def _parse_outcome_and_stop(text: str) -> Dict[str, Any]:
    low = text.lower()
    tail = low.split("then")[-1] if "then" in low else low
    if "decline it" in low or "decline" in tail:
        decision = "DECLINE"
    elif "hold it" in low or "hold" in tail:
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
    low = re.sub(r"\s+", " ", text.lower())
    clauses: List[Dict[str, Any]] = []

    m_sim = re.search(r"sim\s+(?:was\s+)?swapped\s+(\d+)\s+minutes?\s+ago\s+or\s+less", low)
    if not m_sim:
        m_sim = re.search(r"latest\s+sim\s+swap\s+was\s+(\d+)\s+minutes?\s+ago\s+or\s+less", low)
    if m_sim:
        clauses.append({"fact": "f.mins_since_sim_swap", "op": "lte", "value": int(m_sim.group(1))})

    if "never paid before" in low:
        clauses.append({"fact": "counterparty.is_new", "op": "eq", "value": True})

    m_fail = re.search(
        r"failed to log in\s+(?:at least\s+)?(\d+)(?:\s+or more)?\s+times?\s+in\s+the\s+(\d+)\s+minutes?\s+before",
        low,
    )
    if m_fail:
        cnt, win = int(m_fail.group(1)), int(m_fail.group(2))
        clauses.append({"fact": f"f.failed_logins_{win}m", "op": "gte", "value": cnt})

    any_clauses: List[Dict[str, Any]] = []
    m_amt = re.search(r"(?:amount is\s+)?(?:at least\s+)?(\d+)\s+taka(?:\s+or\s+more)?", low)
    if m_amt:
        any_clauses.append({"fact": "event.amount", "op": "gte", "value": int(m_amt.group(1))})

    m_out = re.search(
        r"(?:at least\s+)?(\d+)(?:\s+or more)?\s+outgoing payments?.*?in\s+the\s+(\d+)\s+minutes?\s+before",
        low,
    )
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


def compile_rule_text(text: str) -> Dict[str, Any]:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Empty rule text")

    cache_key = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if cache_key in _RULE_CACHE:
        return _RULE_CACHE[cache_key]

    compiled: Optional[Dict[str, Any]] = _heuristic_compile(text)

    if compiled is None and os.environ.get("GEMINI_API_KEY"):
        compiled = _call_gemini(text)

    if compiled is None:
        raise RuntimeError("Rule compilation failed")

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