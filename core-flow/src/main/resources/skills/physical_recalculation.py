"""Check physical derivations against independently scoped operands."""
import hashlib
import json
import math
import re

from skill_common import (
    ANCHOR, PHYSICAL_OPERATIONS, cli, collect_evidence, issue, physical_bindings,
    put_issues, source_available, update_metrics,
)

SKILL = "physical_recalculation"
UNITS = {"mm": ("length", .001), "cm": ("length", .01), "m": ("length", 1),
         "km": ("length", 1000), "1": ("dimensionless", 1)}
NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"


class CheckError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def label_key(value):
    return tuple(re.findall(r"[^\W_]+", value.casefold())) if isinstance(value, str) else ()


def numeric(claim):
    value = claim.get("value")
    if type(value) not in (float, int) or not math.isfinite(value):
        raise CheckError("PHYSICAL_VALUE_REQUIRED", "a finite numeric claim value is required")
    return value


def scoped(claim, entity, regime, *, result=False):
    keys = (label_key(claim.get("target_entity")),)
    if result:
        keys += (label_key(claim.get("param")),)
    if label_key(entity) not in keys or claim.get("regime_or_version") != regime:
        raise CheckError("PHYSICAL_SCOPE_MISMATCH", "claim entity or applicability differs from the declared role")


def read_operand(claim, docs, entity, regime):
    if claim.get("calculation"):
        raise CheckError("PHYSICAL_DERIVATION_REQUIRED", "a derived operand requires its own physical check")
    if label_key(claim.get("source_entity")) != label_key(entity):
        raise CheckError("PHYSICAL_SOURCE_SCOPE_MISMATCH", "source entity requires a separately evidenced transformation")
    unit = claim.get("unit")
    ref = claim.get("provenance")
    if not source_available(ref, docs):
        raise CheckError("PHYSICAL_CITATION_UNAVAILABLE", "operand citation unavailable")
    path, _, anchor = ref.strip().replace(chr(92), "/").rpartition(":")
    span = ANCHOR.fullmatch(anchor.strip())
    if not span:
        raise CheckError("PHYSICAL_CITATION_UNAVAILABLE", "operand citation must specify a line range")
    low, high = int(span[1]), int(span[2] or span[1])
    passage = []
    for line in docs[path].splitlines():
        match = re.match(r"^L(\d+): (.*)", line)
        if match and low <= int(match[1]) <= high:
            passage.append(match[2])
    excerpt = "\n".join(passage)
    if not all(re.search(r"(?<!\w)" + re.escape(v) + r"(?!\w)", excerpt, re.I) for v in (entity, regime)):
        raise CheckError("PHYSICAL_CITATION_SCOPE_MISSING", "cited lines do not establish operand scope")
    param = claim.get("evidence_label") or claim.get("param")
    if not label_key(param):
        raise CheckError("PHYSICAL_BINDING_INVALID", "operand parameter name missing")
    suffix = r"(?:[ \t]+1)?" if unit == "1" else r"[ \t]*" + re.escape(unit)
    suffix += r"[ \t]*(?=$|[;,|\n]|\.(?!\d))"
    separation = r"(?:[ \t]*[:=|][ \t]*|[ \t]+)" if claim.get("evidence_label") else r"[ \t]*[:=|][ \t]*"
    pattern = r"(?<!\w)" + re.escape(param) + separation + r"(" + NUMBER + ")" + suffix
    values = {float(m) for m in re.findall(pattern, excerpt, re.I)}
    value = numeric(claim)
    if values != {value}:
        raise CheckError("PHYSICAL_CITATION_VALUE_MISSING", "citation does not uniquely bind the parameter to its value and unit")
    return value * UNITS[unit][1]


def expected_value(operation, values, result_unit):
    left, right = values
    if left <= 0:
        raise CheckError("PHYSICAL_OPERAND_OUT_OF_DOMAIN", "length must be positive")
    if operation == "length_ratio":
        if result_unit != "1":
            raise CheckError("PHYSICAL_RESULT_UNIT_INVALID", "length ratio requires a dimensionless result")
        return left / right
    if result_unit not in UNITS or UNITS[result_unit][0] != "length":
        raise CheckError("PHYSICAL_RESULT_UNIT_INVALID", "result must use a supported length unit")
    return left / (2 ** int(right)) / UNITS[result_unit][1]


def residual(error, action, cid, role, binding, observed):
    detail = {"code": error.code, "action": action, "role": role, "claim_id": cid,
              "message": str(error)}
    operand = binding.get("claim_id")
    if isinstance(operand, str):
        detail["operand_claim_id"] = operand
    for field in ("param", "target_entity", "regime_or_version", "provenance"):
        value = binding.get(field) or observed.get(field)
        if isinstance(value, str) and value:
            detail[field] = value
    context = json.dumps([detail, binding, observed], sort_keys=True, ensure_ascii=False)
    detail["retry_signature"] = hashlib.sha256(context.encode("utf-8")).hexdigest()
    return detail


def evaluate(check, claims, docs, resolve):
    cid = check.get("claim_id")
    result = claims.get(cid, {})
    entity, regime = check.get("entity"), check.get("regime_or_version")
    operation = check.get("operation")
    roles = physical_bindings(check)
    problems, inputs, sources = [], [], []
    try:
        if not roles:
            raise CheckError("PHYSICAL_OPERATION_INVALID", "unsupported physical operation")
        if not result or not label_key(entity) or not isinstance(regime, str) or not regime.strip():
            raise CheckError("PHYSICAL_RESULT_BINDING_INVALID", "declare an existing result, entity and applicability")
        scoped(result, entity, regime, result=True)
    except CheckError as error:
        problems.append(residual(error, "repair_plan", cid, "result", check, result))

    for role, binding in roles.items():
        operand = binding.get("claim_id")
        claim = claims.get(operand, {}) if isinstance(operand, str) else {}
        expected_entity = binding.get("target_entity", entity)
        expected_regime = binding.get("regime_or_version", regime)
        action = "lookup_operand"
        try:
            if not claim or operand == cid:
                action = "repair_plan"
                raise CheckError("PHYSICAL_OPERAND_ID_INVALID", "role must identify an existing, distinct operand claim")
            if "operands" in check and not all(
                    label_key(binding.get(k)) for k in ("param", "target_entity", "regime_or_version")):
                raise CheckError("PHYSICAL_ROLE_SCOPE_REQUIRED", "declare the parameter, entity and applicability for this role")
            if "operand_claim_ids" in check and "operands" not in check and (
                    label_key(claim.get("target_entity")) != label_key(entity)
                    or claim.get("regime_or_version") != regime):
                raise CheckError("PHYSICAL_ROLE_SCOPE_REQUIRED", "legacy role references need independent scope declarations")
            scoped(claim, expected_entity, expected_regime)
            if "param" in binding and label_key(claim.get("param")) != label_key(binding["param"]):
                raise CheckError("PHYSICAL_PARAMETER_MISMATCH", "claim parameter differs from the declared role")
            unit = claim.get("unit")
            if unit not in UNITS or UNITS[unit][0] != PHYSICAL_OPERATIONS[operation][role]:
                raise CheckError("PHYSICAL_UNIT_MISMATCH", "operand unit has unsupported dimension")
            parent = resolve(operand)
            if parent is None:
                value, references = read_operand(claim, docs, expected_entity, expected_regime), [claim["provenance"]]
            else:
                if parent["status"] != "consistent":
                    action = "await_dependency"
                    raise CheckError("PHYSICAL_DEPENDENCY_UNVERIFIED", "operand derivation needs its own verified result")
                value, references = parent["expected_value"] * UNITS[unit][1], parent["sources"]
            if role == "level" and (not float(value).is_integer() or not 0 <= value <= 60):
                raise CheckError("PHYSICAL_OPERAND_OUT_OF_DOMAIN", "refinement level must be an integer from 0 to 60")
            if role != "level" and value <= 0:
                raise CheckError("PHYSICAL_OPERAND_OUT_OF_DOMAIN", "length must be positive")
            inputs.append(value)
            sources.extend(references)
        except CheckError as error:
            problems.append(residual(error, action, cid, role, binding, claim))

    if problems:
        return {"status": "unverified", "reason": problems[0]["message"], "residuals": problems}
    try:
        expected = expected_value(operation, inputs, result["unit"])
        if not math.isfinite(expected):
            raise CheckError("PHYSICAL_VALUE_REQUIRED", "non-finite derived value")
        observed = numeric(result)
    except (CheckError, ArithmeticError) as error:
        if not isinstance(error, CheckError):
            error = CheckError("PHYSICAL_VALUE_REQUIRED", str(error))
        return {"status": "unverified", "reason": str(error),
                "residuals": [residual(error, "revise_result", cid, "result", check, result)]}
    return {"status": "consistent" if math.isclose(expected, observed, rel_tol=1e-6, abs_tol=1e-12) else "mismatch",
            "expected_value": expected, "observed_value": observed, "unit": result["unit"],
            "operand_ids": [binding["claim_id"] for binding in roles.values()],
            "sources": list(dict.fromkeys(sources))}


def calculate(check, claims, docs):
    """Calculate one independent check, retaining the original helper contract."""
    row = evaluate(check, claims, docs, lambda _: None)
    if row["status"] == "unverified":
        raise ValueError(row["reason"])
    return row


def run(board):
    checks = board.get("physical_checks", [])
    if not isinstance(checks, list) or len(checks) > 64:
        board["physical_check_results"] = []
        put_issues(board, "entity_conflicts", SKILL, [])
        put_issues(board, "missing_evidence", SKILL, [
            issue("PHYSICAL_PLAN_INVALID", "physical_checks must be a list of at most 64 checks")])
        update_metrics(board, SKILL, status="invalid_plan", checks=0)
        return board
    evidence_board = dict(board, entity_review_extensions=True)
    docs = collect_evidence(evidence_board, authority_only=True)[0] if checks else {}
    claims = {c["claim_id"]: c for c in board["claims"] if isinstance(c, dict) and c.get("claim_id")}
    plans, duplicates = {}, set()
    for check in checks:
        cid = check.get("claim_id") if isinstance(check, dict) else None
        if isinstance(cid, str) and cid:
            if cid in plans:
                duplicates.add(cid)
            plans[cid] = check
    cache, visiting = {}, set()

    def resolve(cid):
        if cid not in plans:
            return None
        if cid in visiting:
            raise CheckError("PHYSICAL_DEPENDENCY_CYCLE", "operand dependency is cyclic")
        if cid in duplicates:
            raise CheckError("PHYSICAL_DUPLICATE_RESULT", "provide one physical check per result")
        if cid not in cache:
            visiting.add(cid)
            try:
                cache[cid] = evaluate(plans[cid], claims, docs, resolve)
            finally:
                visiting.remove(cid)
        return cache[cid]

    rows, conflicts, missing = [], [], []
    for check in checks:
        cid = check.get("claim_id") if isinstance(check, dict) else None
        try:
            if not isinstance(cid, str) or not cid:
                raise CheckError("PHYSICAL_RESULT_BINDING_INVALID", "physical check must identify a result claim")
            row = resolve(cid)
        except (CheckError, ArithmeticError, TypeError) as error:
            if not isinstance(error, CheckError):
                error = CheckError("PHYSICAL_BINDING_INVALID", str(error))
            detail = residual(error, "repair_plan", cid if isinstance(cid, str) else None, "result",
                              check if isinstance(check, dict) else {}, claims.get(cid, {}) if isinstance(cid, str) else {})
            row = {"status": "unverified", "reason": str(error), "residuals": [detail]}
        if row["status"] == "mismatch":
            error = CheckError("PHYSICAL_VALUE_MISMATCH", f"{cid}: expected {row['expected_value']} {row['unit']}")
            detail = residual(error, "revise_result", cid, "result", check, claims[cid])
            conflicts.append(dict(detail, blocking=True, retryable=True, expected_value=row["expected_value"]))
        for detail in row.get("residuals", []):
            pending = detail["action"] != "await_dependency"
            missing.append(dict(detail, blocking=True, retryable=pending and detail["claim_id"] in claims))
        rows.append(dict(row, claim_id=cid))
    board["physical_check_results"] = rows
    put_issues(board, "entity_conflicts", SKILL, conflicts)
    put_issues(board, "missing_evidence", SKILL, missing)
    update_metrics(board, SKILL, status="checked" if rows else "no_checks_requested", checks=len(rows))
    return board


if __name__ == "__main__":
    cli(run)
