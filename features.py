from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional
import math

DHAKA_TZ = timezone(timedelta(hours=6))

def parse_ts(ts_str: str) -> datetime:
    return datetime.fromisoformat(ts_str)

def whole_mins_between(t_earlier: datetime, t_later: datetime) -> int:
    return int((t_later - t_earlier).total_seconds() // 60)

def in_window(t_past: datetime, t_curr: datetime, window_mins: int) -> bool:
    # [t - W, t] inclusive
    diff = (t_curr - t_past).total_seconds()
    return 0 <= diff <= window_mins * 60

def get_event_field(event: Dict[str, Any], path: str) -> Any:
    # path like "event.customer.segment" -> strip "event."
    parts = path.split(".")[1:]
    cur: Any = event
    for p in parts:
        if not isinstance(cur, dict) or p not in cur or cur[p] is None:
            return None
        cur = cur[p]
    return cur

def distinct_typed_count(values: List[Any]) -> int:
    # "(values of different types differ)" -> e.g. 1 vs "1" vs True
    seen = set()
    for v in values:
        if v is not None:
            seen.add((type(v), v))
    return len(seen)

def compute_builtin_fact(fact_name: str, event: Dict[str, Any], session: Any) -> Any:
    etype = event.get("type")
    money_out_types = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
    t_curr = parse_ts(event["ts"])

    if fact_name == "account.balance":
        if etype not in money_out_types:
            return None
        return session.balances.get(event["account_id"])

    if fact_name == "txn.hour":
        if etype not in money_out_types:
            return None
        return t_curr.astimezone(DHAKA_TZ).hour

    if fact_name == "txn.geo_is_home":
        if etype not in money_out_types or "geo" not in event or event["geo"] is None:
            return None
        return event["geo"] == event["customer"]["home_geo"]

    if fact_name == "txn.amount_pct_of_monthly_avg":
        if etype not in money_out_types:
            return None
        amt = event["amount"]
        avg = max(1, event["customer"]["avg_monthly_out"])
        return (amt * 100) // avg

    if etype != "TRANSFER":
        if fact_name.startswith("counterparty."):
            return None

    if fact_name == "counterparty.is_new":
        return event["counterparty"]["first_seen"] is None

    if fact_name == "counterparty.first_seen_days":
        fs = event["counterparty"]["first_seen"]
        if fs is None:
            return None
        fs_date = datetime.strptime(fs, "%Y-%m-%d").date()
        curr_date = t_curr.astimezone(DHAKA_TZ).date()
        return (curr_date - fs_date).days

    if fact_name == "counterparty.confirmed_fraud":
        cp_id = event["counterparty"]["account_id"]
        return cp_id in session.confirmed_fraud_payees

    if fact_name == "counterparty.mins_since_beneficiary_add":
        cust_id = event["customer"]["id"]
        cp_id = event["counterparty"]["account_id"]
        latest_ts = None
        for past in session.history:
            if (
                past["type"] == "BENEFICIARY_ADD"
                and past["customer"]["id"] == cust_id
                and past["beneficiary"]["account_id"] == cp_id
            ):
                latest_ts = parse_ts(past["ts"])
        if latest_ts is None:
            return None
        return whole_mins_between(latest_ts, t_curr)

    return None

def compute_feature(feat_name: str, event: Dict[str, Any], session: Any) -> Any:
    t_curr = parse_ts(event["ts"])
    history = session.history
    money_out_types = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}

    def get_key(ev: Dict[str, Any], key_path: str) -> Any:
        if key_path == "account_id":
            return ev.get("account_id")
        if key_path == "customer.id":
            return ev.get("customer", {}).get("id")
        if key_path == "card_id":
            return ev.get("card_id")
        if key_path == "device_id":
            return ev.get("device_id")
        if key_path == "counterparty.account_id":
            return ev.get("counterparty", {}).get("account_id")
        return None

    # Helper for dynamic {N}m features
    if feat_name.startswith("f.failed_logins_") and feat_name.endswith("m"):
        n_str = feat_name[len("f.failed_logins_"):-1]
        if n_str not in {"20", "30", "45", "60"}:
            return None
        W = int(n_str)
        ck = get_key(event, "customer.id")
        if ck is None:
            return None
        return sum(
            1 for p in history
            if p["type"] == "LOGIN"
            and get_key(p, "customer.id") == ck
            and p.get("success") is False
            and in_window(parse_ts(p["ts"]), t_curr, W)
        )

    if feat_name.startswith("f.out_count_") and feat_name.endswith("m"):
        n_str = feat_name[len("f.out_count_"):-1]
        if n_str not in {"10", "15", "20", "25", "30"}:
            return None
        W = int(n_str)
        ak = get_key(event, "account_id")
        if ak is None:
            return None
        return sum(
            1 for p in history
            if p["type"] in money_out_types
            and get_key(p, "account_id") == ak
            and in_window(parse_ts(p["ts"]), t_curr, W)
        )

    if feat_name.startswith("f.out_sum_") and feat_name.endswith("m"):
        n_str = feat_name[len("f.out_sum_"):-1]
        if n_str not in {"15", "30", "60", "90"}:
            return None
        W = int(n_str)
        ak = get_key(event, "account_id")
        if ak is None:
            return None
        return sum(
            p["amount"] for p in history
            if p["type"] in money_out_types
            and get_key(p, "account_id") == ak
            and isinstance(p.get("amount"), int)
            and in_window(parse_ts(p["ts"]), t_curr, W)
        )

    # Static features
    if feat_name == "f.agents_90m":
        ak = get_key(event, "account_id")
        if ak is None:
            return None
        pool = [
            p for p in history
            if p["type"] == "MFS_CASHOUT"
            and get_key(p, "account_id") == ak
            and in_window(parse_ts(p["ts"]), t_curr, 90)
        ]
        if event["type"] == "MFS_CASHOUT" and get_key(event, "account_id") == ak:
            pool.append(event)
        return distinct_typed_count([p.get("agent_id") for p in pool])

    if feat_name == "f.bills_20m":
        ak = get_key(event, "account_id")
        if ak is None:
            return None
        return sum(1 for p in history if p["type"] == "BILL_PAY" and get_key(p, "account_id") == ak and in_window(parse_ts(p["ts"]), t_curr, 20))

    if feat_name in {"f.card_30m", "f.card_cnt_5m", "f.card_count_10m", "f.card_txn_15m"}:
        w_map = {"f.card_30m": 30, "f.card_cnt_5m": 5, "f.card_count_10m": 10, "f.card_txn_15m": 15}
        W = w_map[feat_name]
        ck = get_key(event, "card_id")
        if ck is None:
            return None
        return sum(1 for p in history if p["type"] == "CARD_TXN" and get_key(p, "card_id") == ck and in_window(parse_ts(p["ts"]), t_curr, W))

    if feat_name == "f.card_max_120m":
        ck = get_key(event, "card_id")
        if ck is None:
            return None
        vals = [p["amount"] for p in history if p["type"] == "CARD_TXN" and get_key(p, "card_id") == ck and in_window(parse_ts(p["ts"]), t_curr, 120) and isinstance(p.get("amount"), int)]
        if event["type"] == "CARD_TXN" and get_key(event, "card_id") == ck and isinstance(event.get("amount"), int):
            vals.append(event["amount"])
        return max(vals) if vals else None

    if feat_name == "f.card_max_30m":
        ck = get_key(event, "card_id")
        if ck is None:
            return None
        vals = [p["amount"] for p in history if p["type"] == "CARD_TXN" and get_key(p, "card_id") == ck and in_window(parse_ts(p["ts"]), t_curr, 30) and isinstance(p.get("amount"), int)]
        return max(vals) if vals else None

    if feat_name == "f.cash_count_60m":
        ck = get_key(event, "customer.id")
        if ck is None:
            return None
        return sum(1 for p in history if p["type"] == "MFS_CASHOUT" and get_key(p, "customer.id") == ck and in_window(parse_ts(p["ts"]), t_curr, 60))

    if feat_name == "f.cash_max_45m":
        ak = get_key(event, "account_id")
        if ak is None:
            return None
        vals = [p["amount"] for p in history if p["type"] == "MFS_CASHOUT" and get_key(p, "account_id") == ak and in_window(parse_ts(p["ts"]), t_curr, 45) and isinstance(p.get("amount"), int)]
        return max(vals) if vals else None

    if feat_name == "f.cashouts_10m":
        ak = get_key(event, "account_id")
        if ak is None:
            return None
        return sum(1 for p in history if p["type"] == "MFS_CASHOUT" and get_key(p, "account_id") == ak and in_window(parse_ts(p["ts"]), t_curr, 10))

    if feat_name == "f.cp_senders_30m":
        cpk = get_key(event, "counterparty.account_id")
        if cpk is None:
            return None
        pool = [p for p in history if p["type"] == "TRANSFER" and get_key(p, "counterparty.account_id") == cpk and in_window(parse_ts(p["ts"]), t_curr, 30)]
        if event["type"] == "TRANSFER" and get_key(event, "counterparty.account_id") == cpk:
            pool.append(event)
        return distinct_typed_count([p.get("account_id") for p in pool])

    if feat_name == "f.cust_amt_60m":
        ck = get_key(event, "customer.id")
        if ck is None:
            return None
        return sum(p["amount"] for p in history if p["type"] in {"TRANSFER", "LOGIN"} and get_key(p, "customer.id") == ck and isinstance(p.get("amount"), int) and in_window(parse_ts(p["ts"]), t_curr, 60))

    if feat_name == "f.dev_big_60m":
        dk = get_key(event, "device_id")
        if dk is None:
            return None
        return sum(1 for p in history if p["type"] in {"TRANSFER", "MFS_CASHOUT"} and get_key(p, "device_id") == dk and isinstance(p.get("amount"), int) and p["amount"] >= 10000 and in_window(parse_ts(p["ts"]), t_curr, 60))

    if feat_name == "f.dev_fail_30m":
        dk = get_key(event, "device_id")
        if dk is None:
            return None
        return sum(1 for p in history if p["type"] == "LOGIN" and get_key(p, "device_id") == dk and p.get("success") is False and in_window(parse_ts(p["ts"]), t_curr, 30))

    if feat_name == "f.dev_people_60m":
        dk = get_key(event, "device_id")
        if dk is None:
            return None
        pool = [p for p in history if p["type"] in {"LOGIN", "TRANSFER"} and get_key(p, "device_id") == dk and in_window(parse_ts(p["ts"]), t_curr, 60)]
        return distinct_typed_count([get_key(p, "customer.id") for p in pool])

    if feat_name == "f.devices_60m":
        ck = get_key(event, "customer.id")
        if ck is None:
            return None
        pool = [p for p in history if p["type"] == "LOGIN" and get_key(p, "customer.id") == ck and in_window(parse_ts(p["ts"]), t_curr, 60)]
        return distinct_typed_count([p.get("device_id") for p in pool])

    if feat_name == "f.failed_25m":
        ck = get_key(event, "customer.id")
        if ck is None:
            return None
        return sum(1 for p in history if p["type"] == "LOGIN" and get_key(p, "customer.id") == ck and p.get("success") is False and in_window(parse_ts(p["ts"]), t_curr, 25))

    if feat_name == "f.last_memo":
        ak = get_key(event, "account_id")
        if ak is None:
            return None
        matches = [p for p in history if p["type"] == "TRANSFER" and get_key(p, "account_id") == ak]
        return matches[-1].get("memo") if matches else None

    if feat_name == "f.last_out_memo":
        ak = get_key(event, "account_id")
        if ak is None:
            return None
        matches = [p for p in history if p["type"] in {"TRANSFER", "MFS_CASHOUT"} and get_key(p, "account_id") == ak]
        return matches[-1].get("memo") if matches else None

    if feat_name == "f.last_reset_method":
        ck = get_key(event, "customer.id")
        if ck is None:
            return None
        matches = [p for p in history if p["type"] == "PASSWORD_RESET" and get_key(p, "customer.id") == ck]
        return matches[-1].get("method") if matches else None

    if feat_name == "f.mins_since_device_change":
        ck = get_key(event, "customer.id")
        if ck is None:
            return None
        matches = [p for p in history if p["type"] == "DEVICE_CHANGE" and get_key(p, "customer.id") == ck]
        return whole_mins_between(parse_ts(matches[-1]["ts"]), t_curr) if matches else None

    if feat_name == "f.mins_since_fail":
        ck = get_key(event, "customer.id")
        if ck is None:
            return None
        matches = [p for p in history if p["type"] == "LOGIN" and get_key(p, "customer.id") == ck and p.get("success") is False]
        return whole_mins_between(parse_ts(matches[-1]["ts"]), t_curr) if matches else None

    if feat_name == "f.mins_since_login":
        ck = get_key(event, "customer.id")
        if ck is None:
            return None
        matches = [p for p in history if p["type"] == "LOGIN" and get_key(p, "customer.id") == ck and p.get("success") is True]
        return whole_mins_between(parse_ts(matches[-1]["ts"]), t_curr) if matches else None

    if feat_name == "f.mins_since_out":
        ak = get_key(event, "account_id")
        if ak is None:
            return None
        matches = [p for p in history if p["type"] in money_out_types and get_key(p, "account_id") == ak]
        return whole_mins_between(parse_ts(matches[-1]["ts"]), t_curr) if matches else None

    if feat_name == "f.mins_since_reset":
        ck = get_key(event, "customer.id")
        if ck is None:
            return None
        matches = [p for p in history if p["type"] == "PASSWORD_RESET" and get_key(p, "customer.id") == ck]
        return whole_mins_between(parse_ts(matches[-1]["ts"]), t_curr) if matches else None

    if feat_name == "f.mins_since_sim_swap":
        ck = get_key(event, "customer.id")
        if ck is None:
            return None
        matches = [p for p in history if p["type"] == "SIM_SWAP" and get_key(p, "customer.id") == ck]
        return whole_mins_between(parse_ts(matches[-1]["ts"]), t_curr) if matches else None

    if feat_name == "f.new_device":
        ck = get_key(event, "customer.id")
        if ck is None:
            return None
        matches = [p for p in history if p["type"] == "DEVICE_CHANGE" and get_key(p, "customer.id") == ck]
        return matches[-1].get("new_device_id") if matches else None

    if feat_name == "f.out_cnt_60m":
        ak = get_key(event, "account_id")
        if ak is None:
            return None
        return sum(1 for p in history if p["type"] in money_out_types and get_key(p, "account_id") == ak and in_window(parse_ts(p["ts"]), t_curr, 60))

    if feat_name == "f.out_new_sum_90m":
        ak = get_key(event, "account_id")
        if ak is None:
            return None
        return sum(
            p["amount"] for p in history
            if p["type"] == "TRANSFER"
            and get_key(p, "account_id") == ak
            and p.get("counterparty", {}).get("first_seen") is None
            and isinstance(p.get("amount"), int)
            and in_window(parse_ts(p["ts"]), t_curr, 90)
        )

    if feat_name == "f.out_sum_30m_inc":
        ak = get_key(event, "account_id")
        if ak is None:
            return None
        total = sum(p["amount"] for p in history if p["type"] in money_out_types and get_key(p, "account_id") == ak and isinstance(p.get("amount"), int) and in_window(parse_ts(p["ts"]), t_curr, 30))
        if event["type"] in money_out_types and get_key(event, "account_id") == ak and isinstance(event.get("amount"), int):
            total += event["amount"]
        return total

    if feat_name == "f.payers_60m":
        cpk = get_key(event, "counterparty.account_id")
        if cpk is None:
            return None
        pool = [p for p in history if p["type"] == "TRANSFER" and get_key(p, "counterparty.account_id") == cpk and in_window(parse_ts(p["ts"]), t_curr, 60)]
        return distinct_typed_count([p.get("account_id") for p in pool])

    if feat_name == "f.senders_15m":
        cpk = get_key(event, "counterparty.account_id")
        if cpk is None:
            return None
        pool = [p for p in history if p["type"] == "TRANSFER" and get_key(p, "counterparty.account_id") == cpk and in_window(parse_ts(p["ts"]), t_curr, 15)]
        if event["type"] == "TRANSFER" and get_key(event, "counterparty.account_id") == cpk:
            pool.append(event)
        return distinct_typed_count([p.get("account_id") for p in pool])

    if feat_name == "f.senders_to_cp_60m":
        cpk = get_key(event, "counterparty.account_id")
        if cpk is None:
            return None
        pool = [p for p in history if p["type"] == "TRANSFER" and get_key(p, "counterparty.account_id") == cpk and in_window(parse_ts(p["ts"]), t_curr, 60)]
        if event["type"] == "TRANSFER" and get_key(event, "counterparty.account_id") == cpk:
            pool.append(event)
        return distinct_typed_count([p.get("account_id") for p in pool])

    if feat_name == "f.small_card_10m":
        ck = get_key(event, "card_id")
        if ck is None:
            return None
        return sum(1 for p in history if p["type"] == "CARD_TXN" and get_key(p, "card_id") == ck and isinstance(p.get("amount"), int) and p["amount"] <= 100 and in_window(parse_ts(p["ts"]), t_curr, 10))

    if feat_name == "f.tr_max_60m":
        ak = get_key(event, "account_id")
        if ak is None:
            return None
        vals = [p["amount"] for p in history if p["type"] == "TRANSFER" and get_key(p, "account_id") == ak and in_window(parse_ts(p["ts"]), t_curr, 60) and isinstance(p.get("amount"), int)]
        return max(vals) if vals else None

    return None