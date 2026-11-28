"""Locate threshold crossings and read signals at evidence-backed event times."""

import csv
import math
from bisect import bisect_left
from pathlib import Path

from skill_common import MAX_FILE_BYTES, cli, issue, put_issues, task_workspace, update_metrics

SKILL = "time_series_alignment"


def text(item, key):
    value = item.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be nonempty text")
    return value.strip()


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("expected a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("expected a finite number")
    return result


def read_csv(board, check):
    name = text(check, "csv_path")
    workspace = task_workspace(board)
    path = (workspace / name).resolve(strict=True)
    if (Path(name).anchor or not path.is_relative_to(workspace) or path.suffix.casefold() != ".csv"
            or not path.is_file() or path.stat().st_size > MAX_FILE_BYTES):
        raise ValueError("csv_path must name a bounded CSV in the task workspace")
    time_column, value_column = text(check, "time_column"), text(check, "value_column")
    with path.open(encoding="utf-8-sig", newline="") as stream:
        skipped = 0
        while True:
            position = stream.tell()
            line = stream.readline()
            if not line or (line.strip() and not line.lstrip().startswith("#")):
                stream.seek(position)
                break
            skipped += 1
        reader = csv.reader(stream, strict=True)
        header = next(reader, [])
        for column in (time_column, value_column):
            if header.count(column) != 1:
                raise ValueError(f"expected a unique CSV column: {column}")
        if time_column == value_column:
            raise ValueError("time_column and value_column must be distinct")
        i, j = header.index(time_column), header.index(value_column)
        points = []
        while True:
            start = skipped + reader.line_num + 1
            row = next(reader, None)
            if row is None:
                break
            if not row:
                continue
            if len(row) != len(header):
                raise ValueError(f"unexpected CSV field count at line {start}")
            end = skipped + reader.line_num
            anchor = f"L{start}" if start == end else f"L{start}-L{end}"
            points.append({"time": number(row[i]), "value": number(row[j]),
                           "source": f"{Path(name).as_posix()}:{anchor}"})
        return points


def samples(board, check):
    if "csv_path" in check:
        if "samples" in check:
            raise ValueError("supply one series source")
        points = read_csv(board, check)
    else:
        rows = check.get("samples")
        if not isinstance(rows, list) or any(not isinstance(p, dict) for p in rows):
            raise ValueError("samples must be a list of point objects")
        points = [{"time": number(p.get("time")), "value": number(p.get("value")), "source": text(p, "source")}
                  for p in rows]
    if not points or any(b["time"] <= a["time"] for a, b in zip(points, points[1:])):
        raise ValueError("the series must have strictly increasing times")
    return points


def check_gap(check, left, right):
    if "max_gap" in check:
        gap = number(check["max_gap"])
        if gap <= 0 or right["time"] - left["time"] > gap:
            raise ValueError("sample gap exceeds max_gap or max_gap is nonpositive")


def fraction_between(value, left, right):
    width = number(right - left)
    return number((value - left) / width)


def crossing(points, check):
    threshold = number(check.get("threshold"))
    direction = text(check, "direction")
    if direction not in {"rising", "falling"}:
        raise ValueError("direction must be rising or falling")
    if len(points) < 2:
        raise ValueError("at least two points are needed to locate a crossing")
    sign = 1 if direction == "rising" else -1
    if sign * (points[0]["value"] - threshold) >= 0:
        return {"status": "left_censored", "threshold": threshold, "direction": direction,
                "samples": points[:1]}
    for left, right in zip(points, points[1:]):
        check_gap(check, left, right)
        if sign * (right["value"] - threshold) >= 0:
            fraction = fraction_between(threshold, left["value"], right["value"])
            time = (1 - fraction) * left["time"] + fraction * right["time"]
            return {"status": "crossed", "threshold": threshold, "direction": direction, "time": number(time),
                    "samples": [left, right]}
    return {"status": "not_reached", "threshold": threshold, "direction": direction,
            "observed_interval": [points[0]["time"], points[-1]["time"]],
            "samples": [points[0], points[-1]]}


def at_time(points, check, results, unit):
    event = None
    if "time_from_check" in check:
        if "time" in check:
            raise ValueError("supply one alignment time source")
        key = text(check, "time_from_check")
        event = results.get(key, {})
        if event.get("status") != "crossed" or event.get("time_unit") != unit:
            raise ValueError("the referenced crossing is absent, unresolved or uses a different time unit")
        if text(check, "time_basis") != event.get("time_basis"):
            raise ValueError("alignment series and referenced crossing must use the same time basis")
        time = event["time"]
    else:
        time = number(check.get("time"))
    i = bisect_left([p["time"] for p in points], time)
    if i < len(points) and points[i]["time"] == time:
        used, value = [points[i]], points[i]["value"]
    elif 0 < i < len(points):
        left, right = points[i-1:i+1]
        check_gap(check, left, right)
        fraction = fraction_between(time, left["time"], right["time"])
        used, value = [left, right], (1 - fraction) * left["value"] + fraction * right["value"]
    else:
        raise ValueError("alignment time lies outside the recorded series")
    result = {"status": "aligned", "time": time, "value": number(value), "samples": used}
    if event is not None:
        result["time_source"] = check["time_from_check"]
    return result


def run(board):
    checks = board.get("time_series_checks")
    results, indexed, findings = [], {}, []
    if not isinstance(checks, list) or not checks:
        findings.append(issue("TIME_SERIES_INPUT_MISSING", "Provide a nonempty time_series_checks list."))
        checks = []
    for check in checks:
        check_id = None
        try:
            if not isinstance(check, dict):
                raise ValueError("each check must be an object")
            check_id = text(check, "id")
            if check_id in indexed:
                raise ValueError("check ID must be unique")
            operation = text(check, "operation")
            if operation not in {"crossing", "at_time"}:
                raise ValueError("operation must be crossing or at_time")
            unit, value_unit = text(check, "time_unit"), text(check, "value_unit")
            basis = text(check, "time_basis") if "time_basis" in check else None
            if "max_gap" in check and number(check["max_gap"]) <= 0:
                raise ValueError("max_gap must be positive")
            points = samples(board, check)
            row = crossing(points, check) if operation == "crossing" else at_time(points, check, indexed, unit)
            row.update(id=check_id, operation=operation, time_unit=unit, value_unit=value_unit)
            if basis is not None:
                row["time_basis"] = basis
            indexed[check_id] = row
            if row["status"] == "left_censored":
                findings.append(issue("TIME_SERIES_CROSSING_UNVERIFIED",
                                      "The first recorded sample meets the threshold, so the entry time is unverified.",
                                      check_id=check_id))
        except (OSError, UnicodeError, csv.Error, ValueError, OverflowError) as exc:
            row = {"id": check_id, "status": "unverified", "reason": str(exc)}
            if check_id and check_id not in indexed:
                indexed[check_id] = row
            findings.append(issue("TIME_SERIES_UNVERIFIED", str(exc), check_id=check_id))
        results.append(row)
    board["time_series_results"] = results
    put_issues(board, "missing_evidence", SKILL, findings)
    update_metrics(board, SKILL, status="unverified" if findings else "checked", checks=len(results))
    return board


if __name__ == "__main__":
    cli(run)
