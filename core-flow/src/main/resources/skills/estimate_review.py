"""Adapters for the Phase 3 brief. Table arithmetic lives in the independent Skill."""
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
from skill_common import (ModelError, chat_json, cli, decision_record, issue, object_list, put_issues,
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


def inventory_rows(board, reply, sourced):
    result = {key: dict(row) for key, row in sourced.items()}
    seen = set(result)
    for row in object_list(reply, "observations"):
        key, sheet = row.get("id"), row.get("sheet")
        quote = " ".join(str(row.get("quote","")).split())
        if (not isinstance(key,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", key) or key in seen
            or not isinstance(row.get("description"), str) or not row["description"].strip()
            or not isinstance(sheet, str) or sheet not in board["estimate_sheets"] or len(quote)<8 or quote not in board["estimate_sheets"][sheet]):
            raise ModelError(f"non-unique observation or unverified plan quote: {key}")
        seen.add(key)
        if row.get("details"):
            raise ModelError(f"{key}: named details already have separate IDs; use same_as for another view")
        subject = row.get("subject")
        if not isinstance(subject, str) or not subject.strip() or subject.casefold() not in quote.casefold():
            raise ModelError(f"{key}: supply a single object label copied from the quote")
        ref = f"{board['estimate_plan']} {sheet}: {quote}"
        same = row.get("same_as")
        if same is not None:
            if not isinstance(same, str) or same not in sourced:
                raise ModelError(f"{key}: same_as must identify one supplied object")
            result[same].setdefault("other_views", []).append(dict(sheet=sheet, source=ref))
        else:
            if any(r["sheet"] == sheet and r["description"].casefold() == subject.strip().casefold()
                   for r in result.values()):
                raise ModelError(f"{key}: duplicate object label on {sheet}")
            result[key] = dict(id=key, description=subject.strip(), sheet=sheet, quote=quote, source=ref)
    covered = {r["sheet"] for r in result.values()}
    covered.update(view["sheet"] for r in result.values() for view in r.get("other_views", []))
    if covered != set(board["estimate_sheets"]):
        raise ModelError("inventory does not cover all requested drawings")
    return list(result.values())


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
    metrics = {}
    board["reconciliation_input"]["observations"] = []
    findings = []
    try:
        sourced = sourced_inventory(board)
    except ModelError as exc:
        put_issues(board, "missing_evidence", "estimate_inventory", [issue("INVENTORY_UNVERIFIED", str(exc))])
        update_metrics(board, "estimate_inventory", status="error", attempts=0, validation_errors=[str(exc)])
        return board
    inputs["known_objects"] = list(sourced.values())
    for attempt in range(2):
        try:
            reply, metrics = chat_json(prompt, inputs, list_field="observations",
                                       timeout_seconds=40 if attempt else None)
        except ModelError as exc:
            message = str(exc)
            failures.append(message)
            if not message.startswith(("MODEL_JSON_NOT_OBJECT:", "MODEL_INVALID_JSON:")):
                break
        else:
            try:
                rows = inventory_rows(board, reply, sourced)
            except ModelError as exc:
                failures.append(str(exc))
            else:
                board["reconciliation_input"]["observations"] = rows
                break
        if attempt == 0:
            inputs["validation_error"] = failures[-1]
            prompt += " Return a corrected complete inventory. Address validation_error using the source text."
    if not board["reconciliation_input"]["observations"]:
        findings.append(issue("INVENTORY_UNVERIFIED", failures[-1]))
    put_issues(board, "missing_evidence", "estimate_inventory", findings)
    update_metrics(board, "estimate_inventory", attempts=attempt + 1, validation_errors=failures,
                   sourced_objects=len(sourced),
                   status="error" if findings else "ok", **metrics,
                   observed_count=len(board["reconciliation_input"]["observations"]))
    return board


def mapping(board):
    data = board.get("reconciliation_input", {})
    if not data.get("observations"):
        return board
    errors = board.get("reconciliation_result", {}).get("errors", {})
    locked = {k:v for k,v in data["decisions"].items() if k not in errors}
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
            "quantity. Include drawing sheet and basis for each decision. Do not infer equivalence from similar names. "
            "When repairing, return only changes for unresolved rows, including an unlocked new row if needed; "
            "accepted rows are immutable. If a required value cannot be derived from the supplied measurements "
            "or the decision cannot be supported, omit that decision to request review.",
            dict(instruction=board["instruction"], sources=data, drawings=board["estimate_sheets"],
                 format_feedback=format_feedback,
                 unresolved=errors, locked_rows=list(locked), required_checks=board.get("required_checks",[])))
        changes = reply.get("decisions")
        if not isinstance(changes,dict):
            received = type(changes).__name__ if "decisions" in reply else "missing"
            raise ModelError(f"MODEL_DECISIONS_NOT_OBJECT: decisions is {received}")
        if errors:
            for key in errors:
                data["decisions"].pop(key,None)
        data["decisions"].update({k:v for k,v in changes.items() if k not in locked})
        update_metrics(board,"estimate_mapping",**metrics)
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
    cli({"prepare":prepare,"inventory":inventory,"mapping":mapping,"export":export,"verify":verify}[sys.argv[1]])
