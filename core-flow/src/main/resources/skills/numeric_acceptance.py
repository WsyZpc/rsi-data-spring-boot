"""Compare predictions with evidence-backed limits and optional uncertainty."""

from decimal import Decimal, DecimalException, localcontext

from skill_common import cli, issue, put_issues, update_metrics

SKILL = "numeric_acceptance"


def label(item, key):
    value = item.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be nonempty text")
    return value.strip()


def decimal_number(value):
    if type(value) not in (str, int, float):
        raise ValueError("expected a finite decimal value")
    text = str(value).strip()
    if len(text) > 64:
        raise ValueError("numeric input exceeds supported precision")
    result = Decimal(text)
    if not result.is_finite() or abs(result.adjusted()) > 100:
        raise ValueError("numeric value must be finite and within the supported exponent range")
    return result


def quantity(check, field):
    item = check.get(field)
    if not isinstance(item, dict):
        raise ValueError(f"{field} must supply value, unit and source")
    return decimal_number(item.get("value")), label(item, "unit"), label(item, "source")


def evaluate(check):
    observed, unit, observed_source = quantity(check, "observed")
    prediction, prediction_unit, prediction_source = quantity(check, "prediction")
    if prediction_unit != unit:
        raise ValueError("observed and prediction units differ; convert explicitly")
    mode = label(check, "error_mode")
    if mode not in {"signed_difference", "signed_percent"}:
        raise ValueError("error_mode must be signed_difference or signed_percent")
    if mode == "signed_percent" and observed == 0:
        raise ValueError("percentage error is undefined for a zero observation")
    # Scale is positive, so the sign of the prediction bias is preserved.
    scale = abs(observed) / 100 if mode == "signed_percent" else Decimal(1)
    error_unit = "%" if mode == "signed_percent" else unit
    difference = prediction - observed
    limits = check.get("limits")
    if not isinstance(limits, dict) or label(limits, "unit") != error_unit:
        raise ValueError(f"limits must use the error unit {error_unit}")
    source = label(limits, "source")
    lower = decimal_number(limits["min_error"]) if limits.get("min_error") is not None else None
    upper = decimal_number(limits["max_error"]) if limits.get("max_error") is not None else None
    if lower is None and upper is None:
        raise ValueError("provide at least one signed error limit")
    if lower is not None and upper is not None and upper < lower:
        raise ValueError("max_error is below min_error")
    # Compare in the observation's unit before performing percentage division.
    margins = {}
    if lower is not None:
        margins["above_min"] = difference - lower * scale
    if upper is not None:
        margins["below_max"] = upper * scale - difference
    status = "within_limit" if all(m >= 0 for m in margins.values()) else "outside_limit"
    result = {
        "status": status, "observed": float(observed), "prediction": float(prediction),
        "signed_difference": float(difference), "value_unit": unit,
        "error": float(difference / scale), "error_mode": mode, "error_unit": error_unit,
        "limits": {"min_error": None if lower is None else float(lower),
                   "max_error": None if upper is None else float(upper), "unit": error_unit},
        "margin_to_limits": {name: float(value / scale) for name, value in margins.items()},
        "sources": {"observed": observed_source, "prediction": prediction_source, "limits": source},
    }
    if upper is not None:
        result["maximum_accepted_prediction"] = float(observed + upper * scale)
    if check.get("uncertainty") is not None:
        uncertainty, uncertainty_unit, uncertainty_source = quantity(check, "uncertainty")
        basis = check["uncertainty"].get("basis")
        if basis is None and (mode == "signed_difference" or unit != error_unit):
            basis = "value" if uncertainty_unit == unit else "error"
        if basis not in ("value", "error"):
            raise ValueError("uncertainty basis must be value or error when both units coincide")
        if uncertainty < 0 or uncertainty_unit != (unit if basis == "value" else error_unit):
            raise ValueError("uncertainty must be nonnegative and use the value or error unit")
        comparable = uncertainty if basis == "value" else uncertainty * scale
        magnitude = abs(difference)
        relation = "above" if magnitude > comparable else "below" if magnitude < comparable else "equal"
        result["uncertainty"] = {"value": float(uncertainty), "unit": uncertainty_unit, "basis": basis,
                                 "error_magnitude_vs_uncertainty": relation}
        result["sources"]["uncertainty"] = uncertainty_source
    return result


def run(board):
    checks = board.get("numeric_acceptance_checks")
    results, seen, findings = [], set(), []
    if not isinstance(checks, list) or not checks:
        findings.append(issue("NUMERIC_ACCEPTANCE_INPUT_MISSING", "Provide a nonempty numeric_acceptance_checks list."))
        checks = []
    with localcontext() as context:
        # Keep arithmetic exact over the supported input range before division.
        context.prec = 768
        for check in checks:
            check_id = None
            try:
                if not isinstance(check, dict):
                    raise ValueError("each check must be an object")
                check_id = label(check, "id")
                if check_id in seen:
                    raise ValueError("check ID must be unique")
                seen.add(check_id)
                row = evaluate(check)
            except (DecimalException, OverflowError, ValueError) as exc:
                row = {"status": "unverified", "reason": str(exc)}
                findings.append(issue("NUMERIC_ACCEPTANCE_UNVERIFIED", str(exc), check_id=check_id))
            results.append(dict(row, id=check_id))
    board["numeric_acceptance_results"] = results
    # An engineering result outside the limit is a valid completed evaluation.
    put_issues(board, "missing_evidence", SKILL, findings)
    update_metrics(board, SKILL, status="unverified" if findings else "checked", checks=len(results))
    return board


if __name__ == "__main__":
    cli(run)
