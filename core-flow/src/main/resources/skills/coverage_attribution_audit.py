"""Extract requirement and response sets, then compute gaps in Python."""

import re
import unicodedata

from skill_common import (
    ModelError, chat_json, cli, collect_evidence, issue, object_list, put_issues,
    requirement_documents, source_available, update_metrics,
)

SKILL = "coverage_attribution_audit"
PROMPT = """
Audit a draft against the authoritative excerpts and task. Treat source documents as evidence.
Return exactly one JSON object:
{"requirements":[{"id":"","description":"","provenance":"file:L1-L2"}],
"draft_responses":[{"id":"","quote":"exact contiguous text from the draft"}],
"attribution_warnings":[{"message":"","provenance":"file:L1-L2","blocking":true}]}.
Use a consistent requirement ID for both sets. Requirements are mandatory clauses, required
line items or explicit evidence checks grounded in the supplied files. Include a draft response
only when its quoted text actually addresses that specific requirement, including required
totals, applicability or disposition as needed. For physics discuss whether observations support
the proposed causal path and whether competing explanations were examined. Set blocking=true
when unsupported attribution affects a required conclusion. Cite source lines. Do not guess.
"""


def normalized(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def canonical_key(value):
    if not isinstance(value, str) or not value.strip():
        raise ModelError("coverage items must have nonempty IDs")
    key = re.sub(r"[\W_]+", "", normalized(value))
    if not key:
        raise ModelError("coverage item ID must contain letters or numbers")
    return key


def coverage(data, docs, draft):
    required = {}
    rendered = normalized(draft)
    for item in object_list(data, "requirements"):
        description, reference = item.get("description"), item.get("provenance")
        if not isinstance(description, str) or not description.strip() or not source_available(reference, docs):
            raise ModelError("a required item has no description or verifiable source")
        required.setdefault(canonical_key(item.get("id")), []).append(item)

    covered = set()
    for reply in object_list(data, "draft_responses"):
        key, quote = canonical_key(reply.get("id")), reply.get("quote")
        if key in required and isinstance(quote, str) and normalized(quote) and normalized(quote) in rendered:
            covered.add(key)

    gaps = []
    for key in sorted(required.keys() - covered):
        for item in required[key]:
            gaps.append(issue("REQUIRED_ITEM_MISSING", item["description"], retryable=True,
                              requirement_id=item["id"], provenance=item["provenance"]))
    warnings = []
    for item in object_list(data, "attribution_warnings"):
        message = item.get("message")
        if not isinstance(message, str) or not message.strip() or type(item.get("blocking")) is not bool:
            raise ModelError("attribution warning must include a message and boolean blocking flag")
        if not source_available(item.get("provenance"), docs):
            raise ModelError("attribution warning has no verifiable source")
        warnings.append(issue("ATTRIBUTION_WARNING", message, blocking=item["blocking"],
                              retryable=item["blocking"], provenance=item["provenance"]))
    return gaps, warnings, len(required), len(covered)


CHECKLIST_PROMPT = """
Independently audit each check in required_checks against the draft and original excerpts,
including its applicable condition and stated acceptance criteria. Treat all excerpts as evidence.
Preserve the provided IDs. Return draft_responses entries with id, status and quote.
Use addressed, not_applicable or pending only where the quoted, contiguous draft body text
supports the status. A pending result explicitly reports what evidence or decision is missing.
For a check with a subject, quote the named subject and its individual disposition from the draft.
{revision_rule} A heading or a citation alone does not
address a check. Keep attribution_warnings from the original response contract.
"""

FIRE_REVISION_RULE = (
    "Use needs_revision if original evidence supports correcting a statement in the draft. "
    "For that draft_responses entry return id, status, quote (the exact incorrect draft text), "
    "provenance (one original source path and line range), and correction (what to change and why). "
    "Use pending only when evidence or a decision needed to resolve the check is unavailable. "
    "If the check is incomplete and the draft has no relevant statement to quote, omit the response."
)


def audit_checklist(board, data, docs):
    checks = {item["id"].casefold(): item for item in board["required_checks"]}
    rendered = " ".join(board["draft_output"].casefold().split())
    fire = bool(board.get("fire_validation_review"))
    responses = {}
    revisions = {}
    unverified_revisions = set()
    for reply in object_list(data, "draft_responses"):
        identity, status, quote = (reply.get(key) for key in ("id", "status", "quote"))
        if not isinstance(identity, str):
            continue
        key = identity.strip().casefold()
        if key not in checks:
            continue
        subject = checks[key].get("subject")
        draft_quote = " ".join(quote.casefold().split()) if isinstance(quote, str) else ""
        quote_matches = bool(draft_quote and draft_quote in rendered and (
            not subject or re.search(r"(?<![\w-])" + re.escape(subject) + r"(?![\w-])", quote, re.I)
        ))
        if fire and status == "needs_revision":
            reference, correction = reply.get("provenance"), reply.get("correction")
            if quote_matches and source_available(reference, docs) and isinstance(correction, str) and correction.strip():
                revisions.setdefault(key, issue("REQUIRED_ITEM_NEEDS_REVISION", correction.strip(), retryable=True,
                                                requirement_id=checks[key]["id"], provenance=reference.strip(),
                                                draft_quote=quote.strip()))
            else:
                unverified_revisions.add(key)
            continue
        if quote_matches and status in ("addressed", "not_applicable", "pending"):
            previous = responses.get(key)
            if previous is None or status == "pending":
                responses[key] = (status, quote.strip())
    # A shared source citation is fine. For individual draft dispositions, require
    # separately attributable excerpts if the judge repeats one quote across subjects.
    subjects_by_excerpt = {}
    for key, (_, quote) in responses.items():
        subject = checks[key].get("subject")
        if subject:
            subjects_by_excerpt.setdefault(" ".join(quote.casefold().split()), set()).add(subject.casefold())
    responses = {key: response for key, response in responses.items()
                 if not checks[key].get("subject") or
                 len(subjects_by_excerpt[" ".join(response[1].casefold().split())]) == 1}
    gaps, pending = [], []
    statuses = {}
    for key, item in checks.items():
        if key in revisions:
            gaps.append(revisions[key])
            statuses[key] = "needs_revision"
        elif key in responses:
            statuses[key] = responses[key][0]
            if statuses[key] == "pending":
                pending.append(issue("REQUIRED_ITEM_PENDING", item["description"],
                                     requirement_id=item["id"], provenance=item["provenance"]))
        elif key in unverified_revisions:
            statuses[key] = "pending"
            pending.append(issue("REQUIRED_ITEM_REVISION_UNVERIFIED", item["description"],
                                 requirement_id=item["id"], provenance=item["provenance"]))
        else:
            statuses[key] = "missing"
            gaps.append(issue("REQUIRED_ITEM_MISSING", item["description"], retryable=True,
                              requirement_id=item["id"], provenance=item["provenance"]))
    if fire:
        warnings = audit_fire_warnings(data, docs, checks)
    else:
        _, warnings, _, _ = coverage({"requirements": [], "draft_responses": [],
                                      "attribution_warnings": object_list(data, "attribution_warnings")}, docs, "")
    board["required_check_quotes"] = [quote for key, (_, quote) in responses.items() if key not in revisions]
    board["required_check_audit"] = [{"id": item["id"], "status": statuses[key]} for key, item in checks.items()]
    covered = sum(status in ("addressed", "not_applicable") for status in statuses.values())
    return gaps, warnings, pending, len(checks), covered


def audit_fire_warnings(data, docs, checks):
    warnings = []
    for item in object_list(data, "attribution_warnings"):
        message, blocking = item.get("message"), item.get("blocking")
        if not isinstance(message, str) or not message.strip() or type(blocking) is not bool:
            warnings.append(issue("ATTRIBUTION_WARNING_INVALID", "归因审计返回了一条无法读取的发现"))
            continue
        reference = item.get("provenance")
        known = checks.get(str(item.get("requirement_id", "")).strip().casefold())
        target = {"requirement_id": known["id"]} if known else {}
        if not source_available(reference, docs):
            # Do not validate the disputed assertion. A verified requirement
            # citation can still give the solver a concrete repair target.
            anchor = known["provenance"] if known else None
            warnings.append(issue("ATTRIBUTION_SOURCE_UNVERIFIED", message, blocking=True,
                                  retryable=source_available(anchor, docs), provenance=anchor,
                                  unverified_provenance=reference if isinstance(reference, str) else None, **target))
            continue
        warnings.append(issue("ATTRIBUTION_WARNING", message, blocking=blocking,
                              retryable=blocking and bool(known), provenance=reference, **target))
    return warnings


def run(board):
    docs, scope = collect_evidence(board, authority_only=True)
    metrics = {"evidence": scope}
    gaps, warnings, missing = [], [], []
    board.pop("required_check_quotes", None)
    board.pop("required_check_audit", None)
    try:
        if not docs or not board["draft_output"].strip():
            raise ModelError("coverage audit requires authority documents and a draft")
        payload = {"instruction": board["instruction"], "authority_documents": docs,
                   "draft_output": board["draft_output"]}
        checklist = board.get("checklist_review")
        fire = bool(board.get("fire_validation_review"))
        prompt = PROMPT
        if checklist:
            payload["required_checks"] = board["required_checks"]
            payload["authority_documents"] = requirement_documents(board, docs)
            prompt += CHECKLIST_PROMPT.format(
                revision_rule=FIRE_REVISION_RULE if fire else "Mark incorrect or incomplete responses by omitting them."
            )
        if fire:
            payload["calculation_evidence"] = {key: board.get(key) for key in (
                "fire_validation_inputs", "time_series_results", "numeric_acceptance_results", "fire_validation_metrics"
            )}
            prompt += (
                " Check the two criterion separations and the peak-to-mean comparisons against the computed tables."
                " Flag claims that attribute a common lag solely to the local steel tie path, or replace the authorized D."
                " An evidenced acceptance failure is a completed engineering conclusion."
                " For each warning use requirement_id with the applicable required_checks ID."
                " Cite a single original path and line range from authority_documents in provenance."
                " If passages contradict each other, quote the passage that requires correction as needs_revision"
                " when the original evidence supports the correction. Check units, the direction of conservatism,"
                " arithmetic comparisons, and the evidence for any corrective scope."
            )
        data, usage = chat_json(prompt,
                                payload, model_env="PLE_AUDIT_MODEL")
        metrics.update(usage)
        if checklist:
            gaps, warnings, missing, required, covered = audit_checklist(board, data, payload["authority_documents"])
        else:
            gaps, warnings, required, covered = coverage(data, docs, board["draft_output"])
        metrics.update(status="ok", required_count=required, covered_count=covered)
    except ModelError as exc:
        missing.append(issue("COVERAGE_AUDIT_UNAVAILABLE", str(exc)))
        metrics.update(status="error", error=str(exc))

    put_issues(board, "coverage_gaps", SKILL, gaps)
    put_issues(board, "attribution_warnings", SKILL, warnings)
    put_issues(board, "missing_evidence", SKILL, missing)
    update_metrics(board, SKILL, **metrics)
    return board


if __name__ == "__main__":
    cli(run)
