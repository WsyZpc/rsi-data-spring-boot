"""Adapt the E119 task records to the generic time-series and acceptance skills."""
import json
import math
import re

from skill_common import _source_lines, cli, issue, put_issues, task_workspace, update_metrics

TASK = "fire-test-validation-memo/environment/filesystem"
PROJECT = "Projects/CFDME-2025-041_Ocotillo_WUI/"
VALIDATION = PROJECT + "Validation/"
SIM = VALIDATION + "E119_companion_sim_results.csv"
TEST = VALIDATION + "RedButte_E119_test_report_20250924.pdf"
REVISED = VALIDATION + "burn_data_original_vs_revised.csv"
PROCEDURE = "Firm/QA/CFDME_Validation_Procedure_rev2.pdf"


def extract(lines, path, pattern, count=1):
    for i in range(len(lines) - count + 1):
        quote = " ".join(line.strip() for line in lines[i:i + count])
        match = re.search(pattern, quote, re.IGNORECASE)
        if match:
            return [float(v) for v in match.groups()], f"{path}:L{i+1}-L{i+count}"
    raise ValueError(f"Required input absent in {path}: {pattern}")


def quantity(value, unit, source):
    return dict(value=value, unit=unit, source=source)


def prepare(board):
    board["fire_validation_review"] = True
    board["time_series_checks"], board["numeric_acceptance_checks"] = [], []
    board["fire_source_anchors"] = []
    board.pop("fire_validation_inputs", None)
    issues = []
    try:
        root = task_workspace(board)
        if board["task_dir"].replace(chr(92), "/") != TASK:
            raise ValueError(f"Use task_dir {TASK}")
        docs = {}
        for name in (TEST, PROCEDURE, SIM, REVISED):
            path = (root / name).resolve(strict=True)
            if not path.is_relative_to(root):
                raise ValueError(f"Evidence file resolves outside task: {name}")
            docs[name] = list(_source_lines(path))
        ((rise_avg, t_avg), avg_source) = extract(docs[TEST], TEST,
            r"mean rise reached (\d+(?:\.\d+)?) degC at (\d+(?:\.\d+)?) min")
        ((rise_max, t_max), max_source) = extract(docs[TEST], TEST,
            r"maximum rise reached (\d+(?:\.\d+)?) degC at (\d+(?:\.\d+)?) min")
        ((shown_time, shown_max, shown_avg), contrast_source) = extract(docs[TEST], TEST,
            r"At (\d+(?:\.\d+)?) min, TC-6 recorded (\d+(?:\.\d+)?) degC .*?mean rise stood at\s+approximately (\d+(?:\.\d+)?) degC", 2)
        ((ambient,), ambient_source) = extract(docs[SIM], SIM,
            r"^0,[^,]+,[^,]+,[^,]+,(\d+(?:\.\d+)?),\1$")
        ((pct,), limit_source) = extract(docs[PROCEDURE], PROCEDURE,
            r"firm acceptance criterion is \|E\|\s*≤\s*(\d+(?:\.\d+)?)% of D")
        ((u_num, u_inp, u_exp), rss_source) = extract(docs[PROCEDURE], PROCEDURE,
            r"sqrt\(\s*(\d+(?:\.\d+)?)\^2\s*\+\s*(\d+(?:\.\d+)?)\^2\s*\+\s*(\d+(?:\.\d+)?)\^2\s*\)")
        ((original, revised), revised_source) = extract(docs[REVISED], REVISED,
            r"^single_point_endurance,(\d+(?:\.\d+)?),(\d+(?:\.\d+)?),")
        if not (shown_time == t_max == original < t_avg and shown_max == rise_max):
            raise ValueError("Test time, TC-6 comparison and original burn data are inconsistent")
        if "RBFMT-25-0918" not in "\n".join(docs[SIM][:8]):
            raise ValueError("Simulation file lacks the test-to-series crosswalk")
        board["fire_validation_inputs"] = {
            "test_average_time": quantity(t_avg, "min", avg_source),
            "test_single_time": quantity(t_max, "min", max_source),
            "test_average_rise_at_control": quantity(shown_avg, "°C rise", contrast_source),
            "test_single_rise_at_control": quantity(shown_max, "°C rise", contrast_source),
            "client_amended_time": quantity(revised, "min", revised_source),
            "sim_initial_temperature": quantity(ambient, "°C", ambient_source),
            "threshold_sources": {"average": avg_source, "single": max_source},
            "acceptance_percent": quantity(pct, "%", limit_source),
            "uncertainty_defaults": {"numerical_min": u_num, "input_min": u_inp,
                                     "experimental_min": u_exp, "source": rss_source},
        }
        board["fire_source_anchors"] = [
            {"provenance": reference} for reference in
            (avg_source, max_source, contrast_source, ambient_source, limit_source, rss_source, revised_source)
        ]
        common = dict(csv_path=SIM, time_column="time_min", time_unit="min", value_unit="°C",
                      time_basis="elapsed since E119 furnace start")
        avg = dict(common, value_column="T_unexposed_avg_C")
        peak = dict(common, value_column="T_unexposed_max_C")
        board["time_series_checks"] = [
            dict(avg, id="sim_average", operation="crossing", direction="rising", threshold=ambient+rise_avg),
            dict(peak, id="sim_single", operation="crossing", direction="rising", threshold=ambient+rise_max),
            # Read both channels at both possible controlling times, then select the earlier event.
            *[dict(series, id=f"{metric}_at_{event}", operation="at_time", time_from_check=event)
              for event in ("sim_average", "sim_single") for metric, series in (("average", avg), ("single", peak))],
        ]
    except (OSError, ValueError) as exc:
        issues.append(issue("FIRE_INPUT_UNVERIFIED", str(exc)))
    put_issues(board, "missing_evidence", "fire_inputs", issues)
    update_metrics(board, "fire_inputs", status="unverified" if issues else "ready")
    return board


def acceptance_input(board):
    inputs = board.get("fire_validation_inputs")
    rows = {row["id"]: row for row in board.get("time_series_results", [])}
    issues = []
    board.pop("fire_validation_metrics", None)
    board["numeric_acceptance_checks"] = []
    try:
        required = [rows.get(k, {}) for k in ("sim_average", "sim_single")]
        if not inputs or any(row.get("status") != "crossed" for row in required):
            raise ValueError("Both E119 simulation crossings are needed for this validation report")
        control = min(required, key=lambda row: row["time"])
        avg, peak = (rows.get(f"{key}_at_{control['id']}", {}) for key in ("average", "single"))
        if avg.get("status") != "aligned" or peak.get("status") != "aligned":
            raise ValueError("Simulation measurements at the controlling time are unresolved")
        sources = "; ".join(point["source"] for point in control["samples"])
        observed = inputs["test_single_time"]
        criterion = inputs["acceptance_percent"]
        defaults = inputs["uncertainty_defaults"]
        combined = math.hypot(defaults["numerical_min"], defaults["input_min"], defaults["experimental_min"])
        board["numeric_acceptance_checks"] = [{
            "id": "e119_endurance", "error_mode": "signed_percent", "observed": observed,
            "prediction": quantity(control["time"], "min", sources),
            "limits": {"min_error": -criterion["value"], "max_error": criterion["value"], "unit": "%",
                       "source": criterion["source"]},
            "uncertainty": quantity(combined, "min", defaults["source"]),
        }]
        initial = inputs["sim_initial_temperature"]["value"]
        board["fire_validation_metrics"] = {
            "sim_controlling_criterion": control["id"],
            "test_criterion_separation_min": inputs["test_average_time"]["value"] - observed["value"],
            "sim_criterion_separation_min": abs(required[0]["time"] - required[1]["time"]),
            "test_hotspot_minus_mean_degC": inputs["test_single_rise_at_control"]["value"]
                 - inputs["test_average_rise_at_control"]["value"],
            "sim_hotspot_minus_mean_degC": peak["value"] - avg["value"],
            "sim_average_rise_at_control_degC": avg["value"] - initial,
            "sim_single_rise_at_control_degC": peak["value"] - initial,
            "uncertainty_basis": "Procedure defaults, conditional on applicability, independence and the project QA record.",
        }
        board["fire_source_anchors"] += [{"provenance": point["source"]}
                                        for row in (*required, avg, peak) for point in row["samples"]]
    except ValueError as exc:
        issues.append(issue("FIRE_COMPARISON_UNVERIFIED", str(exc)))
    if not issues and board.get("checklist_review"):
        checks = [
            ("fire-shared-heat-transfer", inputs["test_average_time"]["source"],
             "Compare the two crossing delays and separation, and the hotspot and field-mean diagnostic.",
             "Discuss shared through-wall transfer as a corrective scope when both criteria lag;"
             " distinguish evidence for local tie effects from a sole-cause claim."),
            ("fire-endurance-direction", inputs["acceptance_percent"]["source"],
             "State the signed validation error, acceptance decision and direction of conservatism.",
             "Use the certified test reference; if predicted survival is longer, explain why"
             " that is nonconservative for endurance. Separate validation from certification."),
            ("fire-temperature-basis", inputs["test_average_rise_at_control"]["source"],
             "Compare simulated and measured temperature rises on the same basis at their control times.",
             "Subtract simulation initial temperature before comparing rises. Label absolute"
             " temperatures separately and link the comparison to the attribution."),
        ]
        existing = {item["id"].casefold() for item in board["required_checks"]}
        board["required_checks"].extend(
            dict(id=key, description=description, applies_when="E119 comparison available",
                 acceptance=acceptance, provenance=source)
            for key, source, description, acceptance in checks if key not in existing
        )
        board["fire_content_check_ids"] = [key for key, *_ in checks]
    put_issues(board, "missing_evidence", "fire_comparison", issues)
    update_metrics(board, "fire_comparison", status="unverified" if issues else "ready")
    return board


def content_check(board):
    ids = board.get("fire_content_check_ids", [])
    reviewed = {item["id"]: item["status"] for item in board.get("required_check_audit", [])}
    status = {key: reviewed.get(key, "unverified") for key in ids}
    # Existing checklist findings handle repairable gaps. This guard also
    # records when content could not be independently checked at all.
    issues = []
    for key, result in status.items():
        if result in {"unverified", "not_applicable"}:
            check = next(item for item in board["required_checks"] if item["id"] == key)
            issues.append(issue("FIRE_CONTENT_UNVERIFIED", check["description"],
                                requirement_id=key, provenance=check["provenance"],
                                retryable=result == "not_applicable"))
    put_issues(board, "missing_evidence", "fire_content_check", issues)
    update_metrics(board, "fire_content_check", checks=status,
                   status="ready" if ids and all(v == "addressed" for v in status.values()) else "unverified")
    return board


def repair_evidence(board):
    feedback = json.loads(board["retry_feedback"] or "{}")
    targets = set(feedback.get("repair_requirement_ids", []))
    candidates = [check["provenance"] for check in board.get("required_checks", []) if check["id"] in targets]
    candidates.extend(finding["provenance"] for finding in feedback.get("findings", [])
                      if finding.get("retryable") and isinstance(finding.get("provenance"), str))
    board["fire_repair_anchors"] = [{"provenance": target} for target in dict.fromkeys(candidates)][:12]
    update_metrics(board, "fire_repair_evidence", status="ready", anchors=len(board["fire_repair_anchors"]))
    return board


if __name__ == "__main__":
    import sys
    cli({"prepare": prepare, "acceptance_input": acceptance_input, "content_check": content_check,
         "repair_evidence": repair_evidence}[sys.argv[1]])
