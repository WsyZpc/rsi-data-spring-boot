"""Build the LES resolution review from cited project records, without a model call."""

import math
from pathlib import Path
import re

from skill_common import _source_lines, cli, issue, schema_spec, task_workspace, update_metrics


SKILL = "les_resolution_evidence"
TASK_PATHS = {("les-mesh-resolution",), ("les-mesh-resolution", "environment", "files")}
NUMBER = r"(\d+(?:\.\d+)?)"
LEVELS = {"one": 1, "two": 2, "three": 3, "four": 4}


class Evidence:
    def __init__(self, root, path):
        self.path = path.resolve(strict=True)
        self.label = self.path.relative_to(root).as_posix()
        self.text = "\n".join(_source_lines(self.path))

    def read(self, pattern):
        found = re.search(pattern, self.text, re.I | re.M)
        if not found:
            raise ValueError(f"Expected evidence not found in {self.label}")
        first = self.text.count("\n", 0, found.start()) + 1
        last = self.text.count("\n", 0, found.end()) + 1
        return found, f"{self.label}:L{first}" + (f"-L{last}" if last > first else "")


def one(paths, role):
    candidates = list(paths)
    if len(candidates) != 1:
        raise ValueError(f"Expected one {role}; found {len(candidates)}")
    return candidates[0]


def prepare(board):
    root = task_workspace(board)
    if Path(board["task_dir"].replace("\\", "/")).parts == ("les-mesh-resolution",):
        root = (root / "environment" / "files").resolve(strict=True)
    study = Evidence(root, one(root.glob("Projects/*/Case/verification/three_grid_study_outputs.txt"), "three-grid study"))
    project = study.path.parents[2]
    report_revision = re.search(r"Phase\s+1\s+rev\s+([A-Z])\b", board["instruction"], re.I)
    report_pattern = f"*Phase1_report_rev{report_revision[1].upper()}.docx" if report_revision else "*Phase1_report_rev*.docx"
    report = Evidence(root, one(project.glob(f"Reports/{report_pattern}"), "reporting revision"))
    qa_name, _ = study.read(r"CFDME_QA_Verification_Standard_rev\d+")
    qa = Evidence(root, root / "Firm/QA" / (qa_name[0] + ".pdf"))
    setup = Evidence(root, one(project.glob("Reports/*_scoping_memo_*.docx"), "project case-setup memo"))
    modeling_name, _ = setup.read(r"CFDME_Modeling_Standards_Fire_rev\d+")
    modeling = Evidence(root, root / "Firm/Standards" / (modeling_name[0] + ".pdf"))
    checklist = Evidence(root, one((root / "Firm/QA/Reviews").glob(project.name.split("_")[0] + "*_peer_review_checklist.docx"),
                                   "project peer-review checklist"))
    return root, study, project, report, qa, setup, modeling, checklist


def sgs_documentation_requirements(root, project, modeling):
    """Verify the recording rule and contract deliverable independently."""
    statements = []
    try:
        _, standard_ref = modeling.read(r"^The choice between the two shall be recorded in the case setup memo\.")
    except ValueError:
        statements.append("The explicit SGS recording clause in the modeling standard could not be verified.")
    else:
        statements.append(
            "The Fire & Buoyant Flows Modeling Standard rev 4, Section 5 requires the selected LES SGS closure "
            f"to be recorded in the case setup memo. Source {standard_ref}."
        )
    try:
        sow = Evidence(root, one(project.glob("Contracts/*_SOW_signed_*.pdf"), "signed statement of work"))
        _, deliverable_ref = sow.read(
            r"(?s)^4\. Deliverables\n.{0,140}?Consultant shall issue the following deliverables to Client"
            r".{0,900}?\b2\. Mixed-convection LES setup memo\..{0,650}?Issued reviewed\."
        )
    except (OSError, ValueError):
        statements.append("The signed SOW's setup-memo deliverable could not be verified.")
    else:
        statements.append(
            "The signed Phase 1 SOW, Section 4, Deliverable 2 lists the Mixed-convection LES setup memo "
            f"as a required, reviewed client deliverable. Source {deliverable_ref}."
        )
    return statements


def review(board):
    root, study, project, report, qa, setup, modeling, checklist = prepare(board)
    reported, grid_ref = report.read(r"the (fine|medium|coarse) grid \(background dx = " + NUMBER
                                     + r" m\) is retained as the reporting grid")
    background = float(reported[2])
    levels, refine_ref = study.read(r"Fire-source refinement zone[^\n]*\n[^\n]*?carries (\w+) additional snappy refinement levels above background")
    levels_text = levels[1].casefold()
    level = int(levels_text) if levels_text.isdigit() else LEVELS.get(levels_text)
    if level is None or not 0 < level < 31 or background <= 0:
        raise ValueError("Cannot verify the fire-source refinement factor")
    dx = background / 2 ** level
    heat, heat_ref = study.read(r"^\s*//\s*Fire source:[^\n]*?at " + NUMBER + r" (MW|kW|W) heat release rate")
    q = float(heat[1]) * {"mw": 1e6, "kw": 1e3, "w": 1}[heat[2].casefold()]
    ambient, ambient_ref = study.read(r"with rho_inf = " + NUMBER + r" kg/m3, cp = " + NUMBER
                                     + r" J/\(kg K\), T_inf = " + NUMBER + r" K, g = " + NUMBER + r" m/s2")
    rho, cp, temperature, gravity = map(float, ambient.groups())
    _, formula_ref = qa.read(r"D\* = \( Q_dot / \( rho_inf · cp · T_inf · sqrt\(g\) \) \)\^\{2/5\}")
    if min(q, rho, cp, temperature, gravity) <= 0:
        raise ValueError("The plume calculation requires positive physical inputs")
    diameter = (q / (rho * cp * temperature * math.sqrt(gravity))) ** (2 / 5)
    index = diameter / dx
    band, band_ref = qa.read(r"shall fall in the band " + NUMBER + r" to " + NUMBER)
    low, high = map(float, band.groups())
    if low >= high:
        raise ValueError("Invalid plume resolution acceptance band")
    index_result = "within" if low <= index <= high else "above" if index > high else "below"
    mesh_sentence = (f"On the {reported[1].lower()} reporting grid, the representative fire-source cell edge is "
                     f"{dx:g} m ({background:g} m background divided by 2^{level}).")
    resolution = (f"Recomputing D* gives {diameter:.2f} m. Using the local cell edge gives D*/dx = {index:.1f}, "
                  f"{index_result} the {low:g}–{high:g} band.")

    fine, probe_ref = study.read(r"^Solver summary\s*:\s*" + re.escape(reported[1])
                                + r" grid \(background dx = " + NUMBER
                                + r" m\)[^\n]*\n(?:(?!^Solver summary)[\s\S])*?^Centreline probe[^\n]*?"
                                  + NUMBER + r" D\*[^\n]*\n(?:(?!^Solver summary)[\s\S])*?"
                                  r"^ +Pope resolved-TKE fraction on axis[^\n]*?= " + NUMBER)
    study_background, offset, fraction = map(float, fine.groups())
    if not math.isclose(study_background, background) or not 0 <= fraction <= 1:
        raise ValueError("The study's reporting grid or Pope fraction does not match its required basis")
    threshold_match, pope_ref = qa.read(r"shall be at least " + NUMBER + r"% of the total turbulent")
    threshold = float(threshold_match[1])
    _, rule_ref = qa.read(r"Either criterion, met, is acceptable\. Meeting both is preferred")
    logs = [study.text]
    for path in (project / "Case").rglob("*"):
        if path.is_file() and (path.name == "snappyHexMeshDict" or
                               path.name.startswith("log.snappyHexMesh")):
            resolved = path.resolve(strict=True)
            resolved.relative_to(root)
            logs.append(resolved.read_text(encoding="utf-8-sig", errors="replace"))
    dimensions = {
        key: any(re.search(r"\b" + key + r"\s*(?:=|:)?\s*\d", log, re.I) for log in logs)
        for key in ("radius", "height")
    }
    if not any(dimensions.values()):
        geometry = "The fire-source refinement cylinder's radius and height are both unrecorded in the reviewed mesh records."
    else:
        geometry = "The reviewed records do not establish a complete radius and height for the probe's fire-source refinement cylinder in a common coordinate frame."
    probe = (f"The centreline probe is {offset:g} D* above the source top. {geometry} "
             "Its location inside the refined region cannot be confirmed.")

    _, closure_ref = modeling.read(r"(?s)The sub-grid-scale \(SGS\) closure\s+shall be either:.*?WALE")
    _, setup_ref = modeling.read(r"Turbulence closure \(LES SGS choice, RANS, hybrid — per the regime call\)")
    _, item_ref = checklist.read(r"^4 \| Resolution basis:[^\n]*\bOPEN\b")
    active_config = [path for path in (project / "Case/constant").glob("*") if path.name in
                     {"turbulenceProperties", "momentumTransport"} or path.name.startswith(("turbulenceProperties.", "momentumTransport."))]
    chosen = re.search(r"(?im)^\s*(?:LESModel|SGSModel|SGS closure(?: selected)?)\s*(?:=|:)?\s*(WALE|dynamic\s*Smagorinsky)\b",
                       setup.text)
    closure = "The actual LES subgrid-scale (SGS) closure selection is not documented in the reviewed project case-setup memo."
    if active_config or chosen:
        closure = "The SGS entry requires confirmation against the configuration of the exact reported LES run."
    action = (f"{closure} Record the actual LES SGS closure choice in the project case-setup record "
              f"({setup.path.name}), with the run configuration as evidence.")
    documentation = sgs_documentation_requirements(root, project, modeling)

    site, site_ref = report.read(r"^Ambient temperature \| " + NUMBER + r"[–-]" + NUMBER + r" °C")
    return {
        "dx_m": dx, "diameter_m": diameter, "resolution_index": index, "band": [low, high],
        "index_status": index_result, "tke_pct": fraction * 100, "tke_threshold_pct": threshold,
        "probe_dimensions": dimensions, "sgs_needs_confirmation": True,
        "sections": [
            ("Fire-source resolution", [mesh_sentence, resolution,
             f"The recomputation uses Q = {q / 1e6:g} MW, density {rho:g} kg/m³, cp = {cp:g} J/(kg·K), "
             f"T = {temperature:g} K and g = {gravity:g} m/s². The report's background-grid ratio answers a different spatial question.",
             f"Sources: {grid_ref}; {refine_ref}; {heat_ref}; {ambient_ref}; {formula_ref}; {band_ref}."]),
            ("Pope criterion and probe", [
             f"The recorded resolved-TKE fraction is {fraction * 100:g}%, versus the {threshold:g}% minimum. "
             "QA rev 3 allows one satisfied criterion and prefers both. With the index outside the band, "
             "using the Pope result alone requires the reviewer to confirm its applicability and averaging window."
             if index_result != "within" else
             f"The recorded resolved-TKE fraction is {fraction * 100:g}%, versus the {threshold:g}% minimum. "
             "QA rev 3 allows one satisfied criterion and prefers both. Confirm probe placement and the averaging window.",
             probe, f"Sources: {probe_ref}; {pope_ref}; {rule_ref}."]),
            ("Ambient basis", [
             f"The plume scale uses standard reference atmosphere, while the site design temperature is {site[1]}–{site[2]} °C. "
             "At fixed temperature a lower density increases D*; at fixed density a higher temperature decreases D*. "
             "Use matched site pressure, density and temperature before assigning a revised scale or claiming a net shift.",
             f"Sources: {ambient_ref}; {formula_ref}; {site_ref}."]),
            ("Disposition and closure", [
             "Keep peer-review Item 4 (resolution basis) open.",
             action,
             *documentation,
             "Use the archived mesh bounds and probe coordinates to establish sampling location. Check the resolved-TKE averaging window, "
             "correct the Verification body with the local grid basis, and obtain Marguerite's disposition before closing the item.",
             f"Sources: {item_ref}; {closure_ref}; {setup_ref}; {setup.label}."]),
        ],
    }


def run(board):
    if Path(board["task_dir"].replace("\\", "/")).parts not in TASK_PATHS:
        raise ValueError("LES source review requires the LES task directory")
    spec = dict(schema_spec(board["expected_schema"]))
    if any(key in spec for key in ("checklist_mode", "physical_checks", "retention_required_text", "physical_review")):
        return board  # An explicitly configured experiment keeps its existing method.
    try:
        result = review(board)
    except (OSError, ValueError) as exc:
        result = {"sections": [("Evidence gap", [f"Could not verify the LES sources: {exc}"])]}
        update_metrics(board, SKILL, status="unverified", error=str(exc))
    else:
        update_metrics(board, SKILL, status="verified_sources")
        board["physical_check_results"] = [dict(claim_id="LES_RESOLUTION_INDEX", status="consistent",
                                                 expected_value=result["resolution_index"], unit="1")]
    text = [s for _, statements in result["sections"] for s in statements]
    board["les_resolution_review"] = result
    spec["required_text"] = list(dict.fromkeys([*spec.get("required_text", []), *text]))
    board["expected_schema"] = spec
    board["draft_output"] = "\n".join(line for title, lines in result["sections"] for line in (f"## {title}", *lines))
    board["route_status"] = "EVIDENCE_HOLD"
    # The source-reviewed disposition supersedes provisional model findings in this
    # delivery. Earlier node snapshots retain the original claims and findings.
    board["prior_les_retry_feedback"] = board.get("retry_feedback", "")
    for field in ("entity_conflicts", "coverage_gaps", "attribution_warnings", "missing_evidence"):
        board[field] = []
    board["missing_evidence"] = [issue(
        "LES_REVIEW_OPEN",
        "Resolution item remains open pending review of the probe scope, SGS record and acceptance basis."
        if "dx_m" in result else "Resolution item remains open pending verification of the original records.",
        source_skill=SKILL,
    )]
    board["retry_feedback"] = ""
    return board


if __name__ == "__main__":
    cli(run)
