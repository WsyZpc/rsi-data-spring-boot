"""Adapters for the Phase 3 brief. Table arithmetic lives in the independent Skill."""
import json
import re
import os
import sys
from decimal import Decimal
from pathlib import Path
from zipfile import BadZipFile
from openpyxl.utils.exceptions import InvalidFileException
from pypdf.errors import PdfReadError
from tempfile import mkdtemp

from openpyxl import load_workbook
from pypdf import PdfReader
from skill_common import (ModelError, chat_json, cli, decision_record, issue, put_issues,
                          schema_spec, submission_root, task_workspace, update_metrics)

TASK = "engineers-estimate-check"
HOLD = "Provisional reconciliation. Withhold release to the surety broker."
MEMO = "Memo_to_Callaway_2026-10-31.docx"


def plan_sheets(path, requested):
    text = "\n".join(p.extract_text() or "" for p in PdfReader(path).pages)
    chunks = re.split(r"(?m)^SHEET (C-\d+) [—–-] ", text)
    sheets = {key: " ".join(value.split()) for key, value in zip(chunks[1::2], chunks[2::2])}
    selected = {key: value for key, value in sheets.items() if key in requested}
    details = {key: re.findall(r"(?m)^Detail [—–-] ([^\n]+)", value)
               for key, value in zip(chunks[1::2], chunks[2::2]) if key in selected}
    return selected, details


def workbook_rows(path, tab):
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        return list(book[tab].values)
    finally:
        book.close()


def resolve_estimate_sources(board, root):
    """Identify this estimate adapter's input roles among active workspace files."""
    context = "\n".join([
        board["instruction"],
        *(check.get("description", "") for check in board.get("required_checks", [])),
    ])
    wanted = set(re.findall(r"\bC-\d+\b", context, re.I))
    wanted = {sheet.upper() for sheet in wanted}
    if not wanted:
        raise ValueError("no requested C-series drawing sheets in instruction or checks")

    candidates = {role: [] for role in ("estimate", "hgl", "schedule", "plan")}
    unreadable = []
    for entry in board["file_index"]:
        if entry["status"] != "active":
            continue
        rel = entry["path"]
        path = (root / rel).resolve()
        if not path.is_relative_to(root):
            raise ValueError(f"source outside task directory: {rel}")
        if path.suffix.lower() not in {".xlsx", ".pdf"}:
            continue
        try:
            if path.suffix.lower() == ".xlsx":
                book = load_workbook(path, read_only=True, data_only=True)
                try:
                    for role, tab, columns in (
                        ("estimate", "Estimate", ("Item", "Description", "Quantity", "Unit", "Unit Price", "Extended Cost")),
                        ("hgl", "Pipe Schedule", ("Reach", "From Node", "To Node", "Length (LF)", "Diameter (in)")),
                    ):
                        if tab in book.sheetnames and any(
                            tuple(row[:len(columns)]) == columns
                            for row in book[tab].iter_rows(max_row=40, values_only=True)
                        ):
                            candidates[role].append((rel, f"verified {tab} header"))
                finally:
                    book.close()
            else:
                text = "\n".join(page.extract_text() or "" for page in PdfReader(path).pages)
                headings = set(re.findall(r"(?m)^SHEET (C-\d+) [—–-] ", text))
                if wanted <= headings:
                    candidates["plan"].append((rel, "verified sheets " + ", ".join(sorted(wanted))))
                if (re.search(r"(?im)^.*\bunit cost schedule\b.*$", text)
                        and re.search(r"(?m)^2\.\d+ .+? [A-Z]+ (?:\$[\d,.]+|Actual[^\n]*)$", text)):
                    candidates["schedule"].append((rel, "verified cost schedule title and Section 2 price rows"))
        except (OSError, ValueError, PdfReadError, BadZipFile, InvalidFileException) as exc:
            unreadable.append(f"{rel} ({type(exc).__name__})")

    bindings = {}
    for role, matches in candidates.items():
        # A title explicitly named by the task may distinguish two valid documents.
        named = [m for m in matches if Path(m[0]).stem.casefold() in context.casefold()]
        eligible = named or matches
        if len(eligible) != 1:
            paths = [m[0] for m in eligible]
            raise ValueError(f"{role}: expected one verified source, found {paths}; unreadable={unreadable}")
        rel, evidence = eligible[0]
        bindings[role] = {"path": rel, "evidence": evidence}
    board["source_bindings"] = bindings
    return {role: value["path"] for role, value in bindings.items()}, wanted


def source_tables(board):
    root = task_workspace(board)
    paths, requested = resolve_estimate_sources(board, root)
    estimate, hgl = paths["estimate"], paths["hgl"]
    schedule, plan = paths["schedule"], paths["plan"]
    sheets, details = plan_sheets(root / plan, requested)
    base, summary = [], {}
    for n, (item, description, qty, unit, rate, amount) in enumerate(workbook_rows(root/estimate, "Estimate"), 1):
        if re.fullmatch(r"2\.\d+", str(item)):
            base.append(dict(id=str(item), description=description, quantity=qty, unit=unit,
                             rate=rate, amount=amount, source=f"{estimate}#Estimate!A{n}:F{n}"))
        for label, pattern in (("section", r"Section 2 Subtotal"), ("construction", r"Construction Subtotal"),
                               ("allowance", r"Allowances \(Section 9\)")):
            if re.match(pattern, str(description), re.I) and amount is not None:
                if label in summary and summary[label][0] != amount:
                    raise ValueError("conflicting workbook subtotals: " + label)
                summary[label] = (amount, f"{estimate}#Estimate!F{n}")
    prices = []
    rounding = None
    for page, obj in enumerate(PdfReader(root/schedule).pages, 1):
        text = obj.extract_text() or ""
        for item, desc, unit, price in re.findall(
                r"(?m)^(2\.\d+) (.+?) ([A-Z]+) (\$[\d,.]+|Actual[^\n]*)$", text):
            actual = price.startswith("Actual")
            prices.append(dict(id=item, description=desc, unit=unit, actual=actual,
                               rate=None if actual else price[1:].replace(",", ""),
                               source=f"{schedule} p.{page} item {item}"))
        match = re.search(r"final bonded amount shall be rounded up to the next \$([\d,]+)", text, re.I)
        if match:
            rounding = (match[1].replace(",", ""), f"{schedule} p.{page} §12.02")
    if not rounding:
        raise ValueError("bond rounding clause unavailable")
    measures, groups, reaches = [], {}, set()
    for n, row in enumerate(workbook_rows(root/hgl, "Pipe Schedule"), 1):
        if not re.fullmatch(r"R\d+", str(row[0])):
            continue
        if row[0] in reaches:
            raise ValueError(f"duplicate pipe reach {row[0]}")
        reaches.add(row[0])
        groups.setdefault(str(row[4]), []).append((n, Decimal(str(row[3]))))
    for diameter, group in groups.items():
        cells = ",".join("D"+str(n) for n, _ in group)
        measures.append(dict(id="pipe_"+diameter, unit="LF", value=str(sum(v for _, v in group)),
                             round_up=True, source=f"C-8 / {hgl}#Pipe Schedule!{cells}"))
    # The structure schedule crosses a PDF page. Anchor each record on its station.
    structures = re.findall(r"\b(S-\d+) (.{1,120}?) (\d+\+\d+\.\d{2}) [\d,]+\.\d{2}", sheets["C-8"])
    for token in ("manhole", "curb inlet"):
        nodes = [k for k, desc, _ in structures if token in desc.lower()]
        if nodes and len(nodes) == len(set(nodes)):
            measures.append(dict(id="count_"+token.replace(" ", "_"), unit="EA", value=len(nodes),
                                 source=f"{plan} C-8 structure schedule: "+", ".join(nodes)))
    volume = re.search(r"Phase 3 detention allocation:\s*([\d.]+) acre-feet", sheets["C-9"], re.I)
    if volume:
        measures.append(dict(id="allocation_cy", unit="CY", value=str(Decimal(volume[1])*43560/27),
                             source=f"{plan} C-9 storage allocation {volume[1]} ac-ft × 43,560 / 27"))
    other = Decimal(str(summary["construction"][0])) - Decimal(str(summary["section"][0])) + Decimal(str(summary["allowance"][0]))
    rules = {}
    diameter_note = re.search(r"All manholes are ([\d.]+)-foot inside diameter", sheets["C-8"], re.I)
    for row in base:
        desc = row["description"].lower()
        pipe = re.match(r"(\d+)-inch rcp", desc)
        if pipe:
            measurement = "pipe_" + pipe[1]
            candidates = [p["id"] for p in prices if p["description"].lower().startswith(pipe[0])]
        elif desc.startswith("storm drain manhole") and diameter_note:
            inches = Decimal(diameter_note[1]) * 12
            measurement = "count_manhole"
            candidates = [p["id"] for p in prices
                          if p["description"].lower().startswith(f"storm drain manhole, {inches:f}-inch")]
        else:
            continue
        rules[row["id"]] = dict(measurement=measurement, price_ids=candidates, source=f"{plan} C-8")
    data = dict(base=base, prices=prices, measurements=measures, row_rules=rules, original_subtotal=summary["section"][0],
                other_sections_and_allowances=str(other), bond_increment=rounding[0],
                bond_sources=[ref for _, ref in summary.values()]+[rounding[1]], observations=[], decisions={})
    return data, sheets, plan, details


def prepare(board):
    board["max_retry"] = 1
    try:
        data, sheets, path, details = source_tables(board)
        board.update(reconciliation_input=data, estimate_sheets=sheets, estimate_plan=path, estimate_details=details)
    except (KeyError, OSError, ValueError) as exc:
        put_issues(board, "missing_evidence", "estimate_prepare", [issue("SOURCE_TABLE_MISSING",str(exc))])
    return board


def sourced_inventory(board):
    """Seed individual dispositions from named details and measured pipe/structure families."""
    rows = {}
    plan = board["estimate_plan"]

    def add(sheet, subject, quote, **extra):
        row = decision_record(plan, sheet, subject, quote, f"{plan} {sheet}: {quote}")
        rows[row["id"]] = dict(row, sheet=sheet, **extra)

    for sheet, headings in board["estimate_details"].items():
        text = board["estimate_sheets"][sheet]
        for heading in headings:
            match = re.search(r"Detail\s+[—–-]\s+" + re.escape(heading) + r"(?=\s|$)", text)
            if not match:
                raise ModelError(f"cannot locate detail {heading} on {sheet}")
            # Include the first actual callout, bounded by the following bullet or detail.
            tail = text[match.end():]
            callout = re.match(r"\s+Detail Callouts:\s*[\x7f•]\s*[^\x7f•]{1,240}", tail)
            end = match.end() + (callout.end() if callout else 0)
            add(sheet, heading, text[match.start():end].strip(), details=[heading])

    for measure in board["reconciliation_input"]["measurements"]:
        key = measure["id"]
        if key.startswith("count_"):
            subject = key.removeprefix("count_").replace("_", " ")
            pattern = (r"\bS-\d+\s+(?:(?!\bS-\d+\b).){0,75}?\b" + re.escape(subject)
                       + r"\b(?:(?!\bS-\d+\b).){0,55}?\d+\+\d+\.\d{2}")
        elif key.startswith("pipe_"):
            diameter = key.removeprefix("pipe_")
            subject = f"{diameter}-inch RCP"
            pattern = r"\b" + re.escape(diameter) + r'[\s″"”]+RCP\s+from\s+S-\d+\s+to\s+S-\d+'
        else:
            continue
        sheet = next((s for s in board["estimate_sheets"]
                      if re.search(r"(?<![\w-])" + re.escape(s) + r"(?![\w-])", measure["source"])), None)
        if sheet is None:
            raise ModelError(f"no source sheet for measurement {key}")
        match = re.search(pattern, board["estimate_sheets"][sheet], re.I)
        if not match:
            raise ModelError(f"no drawing quote for measurement {key} on {sheet}")
        add(sheet, subject, match[0], measurement=key, measurement_source=measure["source"])
    return rows


def priced_measurement(board, rows, decisions, sheet, label, quote, price, measure, reason):
    plan = board["estimate_plan"]
    row = decision_record(plan, sheet, label, quote, f"{plan} {sheet}: {quote}")
    key = row["id"]
    rows[key] = dict(row, sheet=sheet, measurement=measure["id"])
    data = board["reconciliation_input"]
    data["measurements"] = [m for m in data["measurements"] if m["id"] != measure["id"]] + [measure]
    decisions[f"new:{key}"] = dict(observations=[key], mode="priced", price_id=price["id"],
                                  measurement=measure["id"], reason=reason)


def bind_manhole_depth(board, rows, decisions, prices, measures):
    plan = board["estimate_plan"]
    sheet = board["estimate_sheets"].get("C-8", "")
    manholes = next((d for d in decisions.values() if d.get("measurement") == "count_manhole"), None)
    surcharge = [price for price in prices.values() if price["unit"] == "VF"
                 and price["description"].casefold().startswith("storm drain manhole additional depth")]
    if not manholes or len(surcharge) != 1:
        return
    limit = re.search(r"depth\s*[≤<]\s*([\d.]+)\s*ft", prices[manholes["price_id"]]["description"], re.I)
    elevations = re.finditer(
        r"\b(S-\d+) (.{1,120}?) (\d+\+\d+\.\d{2}) ([\d,]+\.\d{2}) (?:[\d,]+\.\d{2}|—) ([\d,]+\.\d{2})",
        sheet,
    )
    nodes = {m[1]: m for m in elevations if "manhole" in m[2].casefold()}
    if not limit or len(nodes) != int(measures["count_manhole"]["value"]):
        return
    depths = []
    for node, match in nodes.items():
        rim = Decimal(match[4].replace(",", ""))
        invert_out = Decimal(match[5].replace(",", ""))
        excess = max(Decimal(0), rim - invert_out - Decimal(limit[1]))
        if excess:
            depths.append((node, match, excess))
    if depths:
        value = sum(excess for _, _, excess in depths)
        basis = ", ".join(f"{node} {m[4]}−{m[5]}−{limit[1]}={excess}" for node, m, excess in depths)
        quote = depths[0][1][0]
        priced_measurement(board, rows, decisions, "C-8", "Storm drain manhole additional depth", quote,
                           surcharge[0], dict(id="manhole_depth_excess", unit="VF", value=str(value),
                                              source=f"{plan} C-8 structure schedule, rim minus invert out above {limit[1]} ft: {basis}"),
                           "C-8: charge only the summed vertical feet above the selected manhole item's included depth.")


def bind_outfall_and_ramp(board, rows, decisions, base, prices):
    plan = board["estimate_plan"]
    sheet = board["estimate_sheets"].get("C-9", "")
    outfall = re.search(r'(?P<diameter>\d+)[″"] RCP from outlet structure to existing shared outfall (?:pipe )?stub'
                        r'.*?invert at basin outlet elev\. (?P<start>[\d,]+\.\d+)′, '
                        r'invert at existing stub (?P<end>[\d,]+\.\d+)′', sheet)
    slope = re.search(r'(?P<diameter>\d+)[″"] RCP downstream of headwall, invert at headwall face '
                      r'(?P<start>[\d,]+\.\d+)′, sloped at (?P<grade>[\d.]+)% to shared outfall (?:pipe )?stub', sheet)
    if outfall and slope and (outfall["diameter"], outfall["start"]) == (slope["diameter"], slope["start"]):
        diameter = outfall["diameter"]
        pattern = rf"^{diameter}-inch RCP\b"
        candidates = [p for p in prices.values() if p["unit"] == "LF" and re.search(pattern, p["description"], re.I)]
        already_carried = any(re.search(pattern, row["description"], re.I) for row in base.values()) or any(
            row["id"] == f"pipe_{diameter}" for row in board["reconciliation_input"]["measurements"]
        )
        drop = Decimal(outfall["start"].replace(",", "")) - Decimal(outfall["end"].replace(",", ""))
        grade = Decimal(slope["grade"])
        if len(candidates) == 1 and not already_carried and drop > 0 and grade > 0:
            length = drop / (grade / 100)
            priced_measurement(board, rows, decisions, "C-9", f"{diameter}-inch RCP basin outfall", outfall[0],
                               candidates[0], dict(id="basin_outfall_length", unit="LF", value=format(length, "f"), round_up=True,
                                                   source=f"{plan} C-9: {outfall[0]}; {slope[0]}; {drop} ft / {grade}%"),
                               "C-9: derive the omitted outfall reach length from invert fall divided by plan grade.")

    plan_ramp = re.search(r"Detail [—–-] Access Ramp Detail Callouts:\s*[\x7f•]\s*[^\x7f•]+[\x7f•]\s*"
                          r"Surface: 6[″\"] aggregate base course over compacted subgrade\.", sheet)
    alternatives = [p for p in prices.values() if re.search(r"access ramp|aggregate base", p["description"], re.I)]
    if plan_ramp and len(alternatives) == 1 and re.search(r"\bAC over\b", alternatives[0]["description"], re.I):
        ramp = next((row for row in rows.values() if row["sheet"] == "C-9"
                     and row["description"].casefold() == "access ramp"), None)
        if ramp:
            price = alternatives[0]
            ramp.update(quote=plan_ramp[0], source=f"{plan} C-9: {plan_ramp[0]}")
            decisions[f"new:{ramp['id']}"] = dict(
                observations=[ramp["id"]], mode="unmatched", price_id=None, measurement=None,
                reason="The basin maintenance access ramp has no matching item in the published schedule. "
                       "C-9 calls for aggregate base over compacted subgrade. "
                       f"Schedule item {price['id']} requires {price['description']}; no amount is added. "
                       f"Schedule source: {price['source']}.",
            )


def attach_ramp_plan_view(board, rows, decisions):
    plan = board["estimate_sheets"].get("C-6", "")
    match = re.search(r"Access ramp from [^.]+? Pkwy\. terminus at [\d.]+% grade to basin bottom for maintenance vehicles\.",
                      plan, re.I)
    if not match:
        return
    for key, row in rows.items():
        decision = decisions.get(f"new:{key}")
        if row["sheet"] != "C-9" or row["description"].casefold() != "access ramp" or not decision:
            continue
        view = dict(sheet="C-6", source=f"{board['estimate_plan']} C-6: {match[0]}")
        views = row.setdefault("other_views", [])
        if view not in views:
            views.append(view)
        plan_basis = f"The basin maintenance access ramp is shown on Sheet C-6 ({match[0]}) "
        if not decision["reason"].startswith(plan_basis):
            decision["reason"] = plan_basis + decision["reason"]
        return


def bind_estimate_evidence(board):
    data = board.get("reconciliation_input")
    if not data or not board.get("estimate_sheets"):
        return board
    try:
        rows = sourced_inventory(board)
    except ModelError as exc:
        put_issues(board, "missing_evidence", "estimate_bind_evidence", [issue("INVENTORY_UNVERIFIED", str(exc))])
        return board
    base = {row["id"]: row for row in data["base"]}
    prices = {row["id"]: row for row in data["prices"]}
    # The storage allocation is not a priced excavation takeoff. Derived measurements
    # are recomputed from the source when inventory is resumed.
    data["measurements"] = [m for m in data["measurements"]
                           if m["id"] not in {"allocation_cy", "manhole_depth_excess", "basin_outfall_length"}]
    measures = {row["id"]: row for row in data["measurements"]}
    known = {row["measurement"]: row for row in rows.values() if row.get("measurement")}
    decisions = {}
    for key, rule in data.get("row_rules", {}).items():
        mid = rule["measurement"]
        candidates = [prices[pid] for pid in rule["price_ids"] if pid in prices
                      and prices[pid]["unit"] == base[key]["unit"]]
        if len(candidates) == 1 and mid in known and mid in measures:
            decisions[key] = dict(observations=[known[mid]["id"]], mode="priced", price_id=candidates[0]["id"],
                                  measurement=mid, reason=f"{rule['source']}: measured quantity and matching published unit rate.")

    inlet = next((row for row in base.values() if "standard curb inlet" in row["description"].casefold()), None)
    inlet_type = re.search(r"Curb inlets are (Type [A-Z])\b", board["estimate_sheets"].get("C-8", ""))
    if inlet and inlet_type and "count_curb_inlet" in known and inlet_type[1].casefold() not in inlet["description"].casefold():
        if not any(inlet_type[1].casefold() in price["description"].casefold() for price in prices.values()):
            decisions[inlet["id"]] = dict(
                observations=[known["count_curb_inlet"]["id"]], mode="unmatched", price_id=None, measurement=None,
                reason=f"C-8 specifies {inlet_type[1]} curb inlets. The published schedule has no matching type; "
                       "retain the amount already carried.",
            )

    bind_manhole_depth(board, rows, decisions, prices, measures)
    bind_outfall_and_ramp(board, rows, decisions, base, prices)
    attach_ramp_plan_view(board, rows, decisions)
    data["observations"] = list(rows.values())
    for key in board.get("estimate_bound_decisions", {}):
        data["decisions"].pop(key, None)
    data["decisions"].update(decisions)
    board["estimate_bound_decisions"] = decisions
    put_issues(board, "missing_evidence", "estimate_bind_evidence", [])
    update_metrics(board, "estimate_bind_evidence", observations=len(rows), bound_rows=sorted(decisions))
    return board


def add_inventory_row(board, row, accepted, known, seen):
    key, sheet = row.get("id"), row.get("sheet")
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", key):
        raise ModelError("invalid observation ID")
    if key in seen:
        raise ModelError(f"{key}: duplicate observation ID in model reply")
    seen.add(key)
    quote = " ".join(row["quote"].split()) if isinstance(row.get("quote"), str) else ""
    if (not isinstance(sheet, str) or sheet not in board["estimate_sheets"]
            or len(quote) < 8 or quote not in board["estimate_sheets"][sheet]):
        raise ModelError(f"{key}: plan quote is absent from the cited sheet")
    subject = row.get("subject")
    if not isinstance(subject, str) or not subject.strip() or subject.casefold() not in quote.casefold():
        raise ModelError(f"{key}: supply a single object label copied from the quote")
    if row.get("details"):
        raise ModelError(f"{key}: named details already have separate IDs; use same_as for another view")
    reference = f"{board['estimate_plan']} {sheet}: {quote}"
    same_as = row.get("same_as")
    if same_as is not None:
        if not isinstance(same_as, str) or same_as not in known or key in accepted:
            raise ModelError(f"{key}: same_as must identify one supplied object and use a distinct view ID")
        view = dict(sheet=sheet, source=reference)
        views = accepted[same_as].setdefault("other_views", [])
        if view not in views:
            views.append(view)
        return
    candidate = dict(id=key, description=subject.strip(), sheet=sheet, quote=quote, source=reference)
    if key in accepted:
        if any(accepted[key].get(field) != value for field, value in candidate.items()):
            raise ModelError(f"{key}: ID conflicts with an already verified observation")
        return
    if any(r["sheet"] == sheet and r["description"].casefold() == subject.strip().casefold()
           for r in accepted.values()):
        raise ModelError(f"{key}: duplicate object label on {sheet}")
    accepted[key] = candidate


def inventory_rows(board, reply, sourced):
    accepted = {key: dict(row, other_views=list(row.get("other_views", []))) for key, row in sourced.items()}
    seen, verified, failures = set(), set(), []
    observations = reply.get("observations")
    if not isinstance(observations, list):
        raise ModelError("model output field observations must be an array")
    for row in observations:
        if not isinstance(row, dict):
            failures.append((None, "observation must be an object"))
            continue
        try:
            add_inventory_row(board, row, accepted, sourced, seen)
        except ModelError as exc:
            key = row.get("id")
            failures.append((key if isinstance(key, str) else None, str(exc)))
        else:
            verified.add(row["id"])
    covered = {row["sheet"] for row in accepted.values()}
    covered.update(view["sheet"] for row in accepted.values() for view in row.get("other_views", []))
    uncovered = sorted(set(board["estimate_sheets"]) - covered)
    missing = ["missing inventory evidence on sheets: " + ", ".join(uncovered)] if uncovered else []
    return accepted, verified, failures, missing


def inventory(board):
    if "estimate_sheets" not in board:
        return board
    prompt = (
        "The supplied known_objects are already in the ledger. Inventory remaining distinct Section 2 objects. "
        "One independently measured, priced or individually flagged object per observation. Group identical "
        "units with the same basis. Include unpriced plan-only objects; pricing is decided later. "
        "Do not repeat known objects. Use same_as only for a corroborating view of exactly one known object. "
        'Return {"observations":[{"id":"unique_id","subject":"object name copied from quote",'
        '"description":"one object","sheet":"sheet id","quote":"verbatim excerpt","same_as":null}]}. '
        "Cover all supplied sheets together with known_objects. Different objects may cite the same passage."
    )
    inputs = {"instruction": board["instruction"], "sheets": board["estimate_sheets"],
              "detail_headings": board["estimate_details"]}
    failures = []
    unresolved_rows = {}
    unresolved = []
    metrics = {}
    ledger = board["reconciliation_input"]
    findings = []
    try:
        sourced = {row["id"]: row for row in ledger["observations"]} or sourced_inventory(board)
    except ModelError as exc:
        put_issues(board, "missing_evidence", "estimate_inventory", [issue("INVENTORY_UNVERIFIED", str(exc))])
        update_metrics(board, "estimate_inventory", status="error", attempts=0, validation_errors=[str(exc)])
        return board
    accepted = sourced
    for attempt in range(2):
        inputs["known_objects"] = list(accepted.values())
        try:
            reply, metrics = chat_json(prompt, inputs, list_field="observations",
                                       timeout_seconds=40 if attempt else None)
            accepted, verified, rejected, uncovered = inventory_rows(board, reply, accepted)
        except ModelError as exc:
            message = str(exc)
            failures.append(message)
            unresolved = [*unresolved_rows.values(), message]
            if not message.startswith(("MODEL_JSON_NOT_OBJECT:", "MODEL_INVALID_JSON:")):
                break
        else:
            for key in verified:
                unresolved_rows.pop(key, None)
            unresolved_rows.update(rejected)
            unresolved = [*unresolved_rows.values(), *uncovered]
            failures.extend([*(message for _, message in rejected), *uncovered])
            if not unresolved:
                break
        if attempt == 0:
            inputs["validation_error"] = "\n".join(unresolved)
            prompt += " Keep verified objects. Correct only rejected or missing records, using exact source text."
    ledger["observations"] = list(accepted.values())
    if unresolved:
        findings = [issue("INVENTORY_PARTIAL" if accepted else "INVENTORY_UNVERIFIED", message)
                    for message in dict.fromkeys(unresolved)]
    put_issues(board, "missing_evidence", "estimate_inventory", findings)
    update_metrics(board, "estimate_inventory", attempts=attempt + 1, validation_errors=failures,
                   sourced_objects=len(sourced),
                   status=("partial" if accepted else "error") if findings else "ok", **metrics,
                   observed_count=len(board["reconciliation_input"]["observations"]))
    return board


def canonical_observation(key, observations):
    # The model sometimes copies the hash of a known object with its own obs_ prefix.
    if key not in observations and re.fullmatch(r"obs_[0-9a-f]{20}", key):
        candidate = "obj_" + key[4:]
        if candidate in observations:
            return candidate
    return key


def bind_included_and_unpriced(board, base, prices, observations, proposals, protected):
    """Bind only scope dispositions supported by the estimate, drawings and schedule."""
    schedule = "\n".join(row["description"] for row in prices.values())
    for key, row in base.items():
        if (key not in prices and key not in protected and re.search(r"^Field connections\b.*\ballowance\b", row["description"], re.I)
                and not re.search(r"\b(?:field connections?|outfall (?:connections?|tie[- ]?ins?))\b", schedule, re.I)):
            proposals[key] = dict(mode="unmatched", observations=[],
                                  reason="No published rate matches the field-connection allowance. Retain the carried amount.")

    distinct_grouted_apron = False
    for oid, row in observations.items():
        sheet, quote = row["sheet"], row.get("quote", "")
        if not quote or quote not in board["estimate_sheets"].get(sheet, ""):
            continue
        if sheet == "C-8" and quote.startswith("Bedding:") and not re.search(r"\bbedding\b", schedule, re.I):
            # Use a verified in-trench RCP row as the sole ledger owner of this shared specification.
            owners = [key for key in sorted(protected) if key in base
                      and re.search(r"RCP.*in trench, complete in place", base[key]["description"], re.I)
                      and protected[key].get("price_id") in prices]
            if owners and not any(oid in d.get("observations", []) for d in protected.values()):
                owner = owners[0]
                decision = protected[owner]
                protected[owner] = dict(decision, observations=[*decision["observations"], oid],
                                        reason=decision["reason"] + " C-8 bedding is part of the complete in-trench RCP"
                                        " scope. The schedule has no separate bedding rate.")
        if sheet != "C-9" or f"new:{oid}" in protected:
            continue
        reason = None
        if quote.startswith("Weir surface:") and "articulated concrete block" in quote.casefold():
            if not re.search(r"articulated concrete blocks?|\bACB\b", schedule, re.I):
                reason = "The C-9 weir surface uses articulated concrete block with no matching published Section 2 rate."
        elif quote.startswith("Downstream apron:"):
            stone = re.search(r"grouted rip-rap,\s*D50\s*=\s*(\d+)", quote, re.I)
            grouted = [p for p in prices.values() if re.search(r"\bgrouted rip-?rap\b", p["description"], re.I)]
            sizes = [re.search(r"D50\s*=\s*(\d+)", p["description"], re.I) for p in grouted]
            if stone and sizes and all(size and size[1] != stone[1] for size in sizes):
                reason = (f"The C-9 apron requires {stone[1]}-inch D50 grouted riprap. Published grouted riprap items "
                          f"{', '.join(p['id'] for p in grouted)} specify a different size. No matching item is priced.")
                distinct_grouted_apron = True
        if reason and not any(oid in d.get("observations", []) for d in protected.values()):
            proposals[f"new:{oid}"] = dict(mode="unmatched", observations=[oid], reason=reason)
    if distinct_grouted_apron:
        for key, row in base.items():
            decision = proposals.get(key)
            if (key not in protected and decision and decision.get("price_id") == key
                    and not decision.get("measurement") and re.match(r"^Riprap,.*filter fabric", row["description"], re.I)):
                proposals[key] = dict(decision, reason="Retain the carried riprap quantity. The separate C-9 grouted apron"
                                      " and weir surface are identified individually without an applicable published rate.")


def check_mapping(board, proposals, protected):
    from table_reconciliation import apply, index

    data = board["reconciliation_input"]
    base = index(data["base"], "base")
    prices = index(data["prices"], "price")
    observations = index(data["observations"], "observation")
    measures = index(data["measurements"], "measurement")
    accepted = dict(protected)
    candidates = {}
    rejected = {}
    aliases = {}
    for key, decision in proposals.items():
        canonical = "new:" + canonical_observation(key[4:], observations) if key.startswith("new:") else key
        if not isinstance(decision, dict):
            rejected[key] = "decision must be an object"
            continue
        ids = decision.get("observations")
        if isinstance(ids, list) and all(isinstance(oid, str) for oid in ids):
            original = ids
            ids = [canonical_observation(oid, observations) for oid in ids]
            decision = dict(decision, observations=ids)
            aliases.update((before, after) for before, after in zip(original, ids) if before != after)
        if canonical not in candidates or canonical == key:
            candidates[canonical] = decision

    bind_included_and_unpriced(board, base, prices, observations, candidates, accepted)
    owned = {oid for decision in accepted.values() for oid in decision.get("observations", [])}
    used = {decision.get("measurement") for decision in accepted.values() if decision.get("measurement")}
    for key in sorted(candidates, key=lambda key: (key not in base, key)):
        if key in accepted:
            continue
        decision = candidates[key]
        ids = decision.get("observations")
        try:
            if key not in base and (not key.startswith("new:") or key[4:] not in observations
                                    or not isinstance(ids, list) or key[4:] not in ids):
                raise ValueError("new row must be keyed by its plan observation")
            if isinstance(ids, list) and ids and all(isinstance(oid, str) and oid in owned for oid in ids):
                if key.startswith("new:") and decision.get("mode") == "priced" and not decision.get("measurement"):
                    # The proposal would create a second charge for already-disposed evidence.
                    raise ValueError("duplicate new price for observations already assigned to other rows")
            apply(key, base.get(key), decision, prices, observations, measures)
            if any(oid in owned for oid in ids):
                raise ValueError("plan observation belongs to another accepted row")
            measurement = decision.get("measurement")
            if measurement in used:
                raise ValueError("measurement belongs to another accepted row")
            rule = data.get("row_rules", {}).get(key)
            if rule and (measurement != rule["measurement"] or decision.get("price_id") not in rule["price_ids"]):
                raise ValueError(f"incompatible with checked drawing and price rule from {rule['source']}")
        except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError) as exc:
            rejected[key] = str(exc)
            continue
        accepted[key] = decision
        owned.update(ids)
        if measurement:
            used.add(measurement)
    return accepted, rejected, aliases


def mapping(board):
    from table_reconciliation import reconcile

    data = board.get("reconciliation_input", {})
    if not data.get("observations"):
        return board
    known = {row["id"]: row for row in data["observations"]}
    bound = board.get("estimate_bound_decisions", {})
    attach_ramp_plan_view(board, known, bound)
    attach_ramp_plan_view(board, known, data["decisions"])
    previous = board.get("reconciliation_result", {})
    verified = {row["id"] for row in previous.get("rows", [])}
    locked = {key: decision for key, decision in data["decisions"].items()
              if isinstance(decision, dict) and (key in verified or key in bound)}
    try:
        accepted, rejected, aliases = check_mapping(board, data["decisions"], locked)
        errors = reconcile(dict(data, decisions=accepted))["errors"]
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        put_issues(board, "missing_evidence", "estimate_mapping", [issue("MAPPING_INPUT_INVALID", str(exc))])
        update_metrics(board, "estimate_mapping", status="invalid_input", model_called=False)
        return board
    data["decisions"] = accepted
    if not errors:
        update_metrics(board, "estimate_mapping", status="verified_without_model", rejected_decisions=rejected,
                       canonical_observation_ids=aliases, model_called=False)
        put_issues(board, "missing_evidence", "estimate_mapping", [])
        return board

    format_feedback = [
        item["message"] for item in board.get("missing_evidence", [])
        if isinstance(item, dict) and item.get("source_skill") == "estimate_mapping"
        and item.get("code") == "MAPPING_FORMAT_INVALID"
    ]
    expected_shape = 'Return {"decisions": {...}} with decisions keyed by base row ID or new:<observation id>.'
    metrics = {}
    try:
        reply, metrics = chat_json(
            "Reconcile the supplied source tables. Return decisions as an object keyed by original base id "
            "or new:<observation id> for omitted items. Each decision is {observations:[observation ids],"
            "mode:'priced'|'unmatched',price_id:string|null,measurement:string|null,reason:string}. "
            "Every base row must be accounted for and every plan observation assigned exactly once. Where a plan "
            "feature is included in an existing assembly, explain that disposition. Compare material, geometry and "
            "unit before selecting a published price. Use unmatched only when no applicable schedule item exists. "
            "Use an applicable supplied measurement by its ID; where no plan dimension exists retain the carried "
            "quantity. Detention storage capacity is not an excavation takeoff. "
            "Include drawing sheet and basis for each decision. Do not infer equivalence from similar names. "
            "Locked rows already own their listed observations and measurements. Do not reuse these in changes. "
            "Copy observation IDs exactly. For a feature included in an existing assembly, reference it on the "
            "existing row only and do not add a duplicate priced row. A new price needs an independent measurement "
            "and compatible schedule rate. When a carried line has no applicable rate, use unmatched with no price_id. "
            "When repairing, return only changes for unresolved rows, including an unlocked new row if needed; "
            "accepted rows are immutable. If a required value cannot be derived from the supplied measurements "
            "or the decision cannot be supported, omit that decision to request review.",
            dict(instruction=board["instruction"], sources=data, drawings=board["estimate_sheets"],
                 format_feedback=format_feedback, rejected_decisions=rejected,
                 unresolved={key: value for key, value in errors.items() if key not in bound},
                 locked_rows=list(accepted), required_checks=board.get("required_checks", [])))
        changes = reply.get("decisions")
        if not isinstance(changes,dict):
            received = type(changes).__name__ if "decisions" in reply else "missing"
            raise ModelError(f"MODEL_DECISIONS_NOT_OBJECT: decisions is {received}")
        next_decisions, next_rejected, next_aliases = check_mapping(board, changes, accepted)
        data["decisions"] = next_decisions
        final_errors = reconcile(data)["errors"]
        update_metrics(board, "estimate_mapping", status="partial" if final_errors else "verified",
                       model_called=True, rejected_decisions={**rejected, **next_rejected},
                       canonical_observation_ids={**aliases, **next_aliases}, **metrics)
        put_issues(board,"missing_evidence","estimate_mapping",[])
    except ModelError as exc:
        message = str(exc)
        if message.startswith(("MODEL_DECISIONS_NOT_OBJECT:", "MODEL_INVALID_JSON:", "MODEL_JSON_NOT_OBJECT:")):
            finding = issue("MAPPING_FORMAT_INVALID", f"{message}. {expected_shape}", retryable=True)
            update_metrics(board, "estimate_mapping", status="invalid_format", **metrics)
        else:
            finding = issue("MAPPING_UNAVAILABLE", message)
        put_issues(board, "missing_evidence", "estimate_mapping", [finding])
    return board


def repair_route(board):
    status = board["route_status"]
    if status not in ("EVIDENCE_HOLD", "RETRY_CONFLICT"):
        return board
    errors = board.get("reconciliation_result", {}).get("errors", {})
    bound = board.get("estimate_bound_decisions", {})
    rows = sorted(errors.keys() - bound.keys())
    invalid_format = any(f.get("code") == "MAPPING_FORMAT_INVALID" for f in board["missing_evidence"]
                         if isinstance(f, dict))
    if not board.get("reconciliation_input", {}).get("observations") or not (rows or invalid_format):
        return board
    if status == "EVIDENCE_HOLD" and board["retry_count"] < board["max_retry"]:
        feedback = json.loads(board["retry_feedback"] or "{}")
        feedback.update(reason="ESTIMATE_LOCAL_MAPPING_REPAIR", repair_row_ids=rows)
        board.update(route_status="RETRY_CONFLICT", retry_count=board["retry_count"] + 1,
                     retry_feedback=json.dumps(feedback, ensure_ascii=False))
    update_metrics(board, "estimate_route", repair_row_ids=rows, status=board["route_status"])
    return board


def export(board):
    from docx import Document
    result = board["reconciliation_result"]
    held = board["route_status"] != "PASS"
    if held:
        board["route_status"] = "EVIDENCE_HOLD"
    folder = submission_root()/TASK
    folder.mkdir(parents=True,exist_ok=True)
    path = Path(mkdtemp(dir=folder,prefix="run-"))/"filesystem/Correspondence/Client"/MEMO
    path.parent.mkdir(parents=True)
    doc = Document()
    doc.add_heading("Phase 3 estimate reconciliation",0)
    doc.add_paragraph("To: Callaway Land Partners\nDate: 10/31/2026\nSubject: Section 2 storm drain and detention")
    required = ["Callaway", "10/31/2026"]
    if held:
        doc.add_paragraph(HOLD)
        for f in board["entity_conflicts"] + board["missing_evidence"]:
            doc.add_paragraph(f"{f.get('row_id','')}: {f['message']}")
    if result.get("subtotal") is not None:
        for label, key in (("Section 2 subtotal","subtotal"),("Revised rounded bond","bond")):
            if held:
                label = f"Provisional {label}"
            message = f"{label}: ${Decimal(result[key]):,.2f}"
            required.append(message)
            doc.add_paragraph(message)
        doc.add_paragraph("Bond basis: " + "; ".join(board["reconciliation_input"]["bond_sources"]))
    t = doc.add_table(rows=0,cols=5)
    t.style="Table Grid"
    def add(values):
        for cell,value in zip(t.add_row().cells,values):
            cell.text=str(value)
    add(["Estimate → schedule", "Quantity (old → new)", "Unit price (old → new)", "Amount (old → new)", "Evidence and disposition"])
    for r in result["rows"]:
        add([r["id"]+" → "+(r.get("price_id") or "unmatched"),r["old_quantity"]+" → "+r["quantity"]+" "+(r.get("unit") or ""),
             r["old_rate"]+" → "+r["rate"],r["old_amount"]+" → "+r["amount"],
             r["description"]+"\n"+r["reason"]+"\n"+"\n".join(r["sources"])])
    unmatched = [r for r in result["rows"] if r["id"].startswith("new:") and r["mode"] == "unmatched"]
    if unmatched:
        doc.add_heading("Plan items without a matching schedule line", level=1)
        for row in unmatched:
            message = f"{row['description']}: {row['reason']}"
            required.append(message)
            doc.add_paragraph(message)
    doc.add_paragraph("Signature: ________________________")
    doc.save(path)
    spec = schema_spec(board["expected_schema"])
    board["expected_schema"] = dict(spec,format="docx",required_text=[*spec.get("required_text",[]),*required],hold_statement=HOLD)
    board["artifact_path"] = str(path)
    return board


def verify(board):
    from roundtrip_schema_guard import run
    os.environ.setdefault("PLE_ARTIFACT_ROOT", str(submission_root() / TASK))
    return run(board)


if __name__ == "__main__":
    cli({"prepare": prepare, "bind_evidence": bind_estimate_evidence, "inventory": inventory,
         "mapping": mapping, "route": repair_route, "export": export, "verify": verify}[sys.argv[1]])
