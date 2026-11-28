"""Retrieve bounded, line-addressable evidence for the current repair targets."""
import json
from collections import defaultdict
from itertools import islice
from pathlib import Path

from skill_common import MAX_FILE_BYTES, _source_lines, cli, search_terms, task_workspace, update_metrics

SKILL = "targeted_evidence_lookup"
MAX_DOCUMENTS = 32
MAX_LINES = 6000
MAX_TARGETS = 12
SCOPE_TERMS = search_terms("actual effective local nominal applied region refinement transformation conversion levels")


def hit_order(hit):
    return -hit["score"], hit["path"], hit["start_line"]


def run(board):
    raw = board["retry_feedback"]
    feedback = json.loads(raw) if raw else {}
    claims = {c["claim_id"]: c for c in board["claims"] if isinstance(c, dict) and c.get("claim_id")}
    messages = defaultdict(list)
    for finding in feedback.get("findings", []):
        if finding.get("retryable") is True and finding.get("claim_id") in claims:
            messages[finding["claim_id"]].append(str(finding.get("message", "")))
    ids = list(dict.fromkeys(feedback.get("repair_claim_ids", list(messages))))
    requested = [cid for cid in ids if cid in claims]
    role_terms = defaultdict(list)
    role_sources = set()
    for residual in feedback.get("physical_residuals", []):
        if residual.get("action") != "lookup_operand":
            continue
        cid = residual["claim_id"]
        subject = " ".join(str(residual.get(k, "")) for k in ("param", "target_entity"))
        result = claims.get(cid, {})
        context = search_terms(str(residual.get("regime_or_version", "")) + " " +
                               str(result.get("target_entity", "")))
        role_terms[cid].append((residual["role"], search_terms(subject), context))
        role_sources.add(str(residual.get("provenance", "")).rpartition(":")[0])
    queries = {}
    for cid in requested[:MAX_TARGETS]:
        claim = claims[cid]
        subject = search_terms(" ".join(str(claim.get(k, "")) for k in ("param", "target_entity")))
        terms = search_terms(" ".join(messages[cid]) + " " + str(claim.get("regime_or_version", "")))
        queries[cid] = [("result", subject, terms), *role_terms[cid]]

    by_role = {cid: defaultdict(dict) for cid in queries}
    errors = []
    scanned = []
    if queries:
        root = task_workspace(board)
        active, excluded = set(), set()
        for entry in board["file_index"]:
            name = entry.get("path") if isinstance(entry, dict) else entry
            if isinstance(name, str):
                excluded_entry = isinstance(entry, dict) and entry.get("status") in {"archived", "superseded"}
                (excluded if excluded_entry else active).add(name)
        authority = {p for p in board["authority_docs"] if isinstance(p, str)}
        cited = role_sources | {str(claims[cid].get("provenance", "")).rpartition(":")[0] for cid in queries}
        subject_terms = set().union(*(s for options in queries.values() for _, s, _ in options))
        names = sorted((active | authority) - excluded, key=lambda name: (
            name not in cited, -len(search_terms(name) & subject_terms), name not in authority, name))
        for name in names[:MAX_DOCUMENTS]:
            try:
                path = (root / name).resolve(strict=True)
                if Path(name).anchor or not path.is_relative_to(root) or not path.is_file():
                    raise ValueError("path outside task or not a file")
                if path.stat().st_size > MAX_FILE_BYTES:
                    raise ValueError("file exceeds size budget")
                lines = [line[:1600] for line in islice(_source_lines(path), MAX_LINES)]
                scanned.append(name)
            except Exception as exc:
                errors.append({"path": name, "error": str(exc)})
                continue
            for index in range(0, len(lines), 2 if role_terms else 4):
                window = lines[index:index + 4]
                terms = search_terms(" ".join(window))
                for cid, options in queries.items():
                    for role, subject, context in options:
                        matched = terms & subject
                        if not matched:
                            continue
                        candidates = by_role[cid][role]
                        score = 3 * len(matched) + len(terms & context)
                        if role != "result":
                            score += 5 * len(terms & SCOPE_TERMS)
                        bucket = name if role != "result" else (name, index)
                        if bucket not in candidates or score > candidates[bucket]["score"]:
                            candidates[bucket] = {
                                "score": score, "path": name, "start_line": index + 1,
                                "end_line": index + len(window),
                                "excerpt": "\n".join(f"L{i}: {s}" for i, s in enumerate(window, index + 1)),
                            }
                            if role == "result" and len(candidates) > 3:
                                del candidates[max(candidates, key=lambda key: hit_order(candidates[key]))]
    ranked = {
        cid: {role: sorted(candidates.values(), key=hit_order)[:3]
              for role, candidates in roles.items()}
        for cid, roles in by_role.items()
    }
    hits = {
        cid: list({(hit["path"], hit["start_line"]): hit for snippets in roles.values()
                   for hit in snippets}.values())
        for cid, roles in ranked.items()
    }
    board["physical_operand_hits"] = {
        cid: {role: ranked[cid].get(role, []) for role, _, _ in role_terms[cid]}
        for cid in ranked if role_terms[cid]
    }
    board["targeted_evidence"] = hits
    update_metrics(board, SKILL, read_paths=scanned, read_errors=errors,
                   unsearched_targets=requested[MAX_TARGETS:], no_hits=[c for c in hits if not hits[c]],
                   candidate_documents=len(names) if queries else 0)
    return board


if __name__ == "__main__":
    cli(run)
