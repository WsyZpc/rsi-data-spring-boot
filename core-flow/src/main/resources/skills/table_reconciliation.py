"""Reconcile sourced ledger rows against a price schedule; all arithmetic is decimal."""
from collections import Counter
from decimal import Decimal, InvalidOperation, ROUND_CEILING

from skill_common import cli, issue, put_issues, update_metrics

SKILL = "table_reconciliation"


def number(value):
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("invalid number") from exc
    if not result.is_finite() or result < 0:
        raise ValueError("a finite nonnegative number is required")
    return result


def index(rows, label):
    if not isinstance(rows, list):
        raise ValueError(f"{label} must be a list")
    result = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip():
            raise ValueError(f"missing {label} ID")
        key = row["id"]
        if key in result:
            raise ValueError(f"duplicate {label} ID {key}")
        if not row.get("source"):
            raise ValueError(f"{key} lacks a source")
        result[key] = row
    return result


def apply(key, old, decision, prices, observations, measures):
    if not isinstance(decision, dict):
        raise ValueError("missing mapping decision")
    note = decision.get("reason")
    if not isinstance(note, str) or not note.strip():
        raise ValueError("missing mapping rationale")
    ids = decision.get("observations")
    if not isinstance(ids, list) or any(not isinstance(i, str) or i not in observations for i in ids):
        raise ValueError("unknown observation")
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate observation")
    old_amount = number(old["amount"]) if old else Decimal(0)
    mode = decision.get("mode")
    price_id = decision.get("price_id")
    refs = [old["source"]] if old else []
    refs.extend(observations[i]["source"] for i in ids)
    refs.extend(view["source"] for i in ids for view in observations[i].get("other_views", []))
    if not old and not ids:
        raise ValueError("new item lacks plan evidence")
    qty = number(old["quantity"]) if old else None
    rate = number(old["rate"]) if old else None
    unit = old["unit"] if old else None
    if mode == "unmatched":
        if price_id or decision.get("measurement"):
            raise ValueError("unmatched items must carry the existing amount")
        amount = old_amount
    elif mode == "priced":
        if price_id not in prices:
            raise ValueError("missing price schedule item")
        p = prices[price_id]
        if old and p["unit"] != unit:
            raise ValueError("changed unit requires an explicit conversion")
        unit = p["unit"]
        refs.append(p["source"])
        measure_id = decision.get("measurement")
        if old and price_id != old["id"] and not ids:
            raise ValueError("changed item requires plan evidence")
        if measure_id:
            if measure_id not in measures or measures[measure_id]["unit"] != unit:
                raise ValueError("unknown measurement or incompatible unit")
            m = measures[measure_id]
            qty = number(m["value"])
            if m.get("round_up"):
                qty = qty.to_integral_value(rounding=ROUND_CEILING)
            refs.append(m["source"])
        if qty is None:
            raise ValueError("new priced item requires a measurement")
        if p.get("actual"):
            if not old:
                raise ValueError("Actual requires a carried amount")
            amount = old_amount
        else:
            rate = number(p["rate"])
            amount = (qty * rate).quantize(Decimal("0.01"))
    else:
        raise ValueError("expected priced or unmatched")
    return dict(id=key, description=(old or observations[ids[0]])["description"],
                old_quantity=str(old["quantity"]) if old else "", old_rate=str(old["rate"]) if old else "",
                quantity=str(qty) if qty is not None else "", rate=str(rate) if rate is not None else "",
                unit=unit, price_id=price_id, mode=mode, reason=note, sources=list(dict.fromkeys(refs)),
                old_amount=str(old_amount), amount=str(amount), delta=str(amount-old_amount))


def reconcile(data):
    base = index(data["base"], "base")
    prices = index(data["prices"], "price")
    obs = index(data["observations"], "observation")
    measures = index(data["measurements"], "measurement")
    if not base or not prices or not obs:
        raise ValueError(f"missing reconciliation inputs: base={len(base)}, prices={len(prices)}, observations={len(obs)}")
    decisions = data["decisions"]
    if not isinstance(decisions, dict):
        raise ValueError("decisions must be keyed by row ID")
    if sum(number(row["amount"]) for row in base.values()) != number(data["original_subtotal"]):
        raise ValueError("base rows do not tie to the original subtotal")
    rows, errors = [], {}
    owners = Counter()
    uses = Counter()
    for item in decisions.values():
        if isinstance(item, dict) and isinstance(item.get("observations"), list):
            owners.update(i for i in item["observations"] if isinstance(i, str))
            if isinstance(item.get("measurement"), str):
                uses[item["measurement"]] += 1
    for key in dict.fromkeys([*base, *decisions]):
        d = decisions.get(key)
        try:
            if key not in base and (not key.startswith("new:") or key[4:] not in obs
                                    or key[4:] not in (d or {}).get("observations", [])):
                raise ValueError("new row must be keyed by its plan observation")
            row = apply(key, base.get(key), d, prices, obs, measures)
            rule = data.get("row_rules", {}).get(key)
            if rule and (d.get("measurement") != rule["measurement"] or d.get("price_id") not in rule["price_ids"]):
                raise ValueError(f"source rule at {rule['source']} requires {rule['measurement']} and a matching schedule item {rule['price_ids']}")
            if any(owners[i] > 1 for i in d["observations"]):
                raise ValueError("plan observation assigned to multiple ledger rows")
            if uses[d.get("measurement")] > 1:
                raise ValueError("measurement counted on multiple ledger rows")
            rows.append(row)
        except (ValueError, KeyError, TypeError, AttributeError, InvalidOperation) as exc:
            errors[key] = str(exc)
    for key in obs:
        if not owners[key]:
            errors["new:" + key] = "plan observation has no disposition"
    result = {"rows": rows, "errors": errors, "subtotal": None, "bond": None}
    if not errors:
        subtotal = sum(number(row["amount"]) for row in rows)
        increment = number(data["bond_increment"])
        if not increment:
            raise ValueError("bond increment must be positive")
        unrounded = number(data["other_sections_and_allowances"]) + subtotal
        bond = (unrounded/increment).to_integral_value(rounding=ROUND_CEILING) * increment
        result.update(subtotal=str(subtotal), unrounded=str(unrounded), bond=str(bond))
    return result


def run(board):
    try:
        result = reconcile(board["reconciliation_input"])
        findings = [issue("TABLE_ROW_CONFLICT", message, retryable=True, row_id=key)
                    for key, message in result["errors"].items()]
    except (KeyError, ValueError, TypeError, InvalidOperation) as exc:
        result = {"rows": [], "errors": {}, "subtotal": None, "bond": None}
        findings = [issue("TABLE_INPUT_INVALID", str(exc))]
    board["reconciliation_result"] = result
    put_issues(board, "entity_conflicts", SKILL, findings)
    update_metrics(board, SKILL, verified_rows=len(result["rows"]), findings=len(findings))
    return board


if __name__ == "__main__":
    cli(run)
