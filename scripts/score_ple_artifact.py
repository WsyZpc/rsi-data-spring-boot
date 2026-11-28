"""Score one completed RSI delivery with the pinned PLE local artifact evaluator."""

import argparse
import hashlib
import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
import shutil
import subprocess
import sys
import tempfile
import zipfile


KIT_REVISION = "8320f0402fdca9f42476607f72bcfd5271cd50c9"
KIT_HASHES = {
    "eval/run.py": "623cd944339e0ec5cad7d3a9f9118f794e16bc7b07afea9e01941a58d86182f6",
    "eval/dev_set.yaml": "efac03413ffe2d7c4b1dc719305687b98004222f2523de85335e77cfff137885",
    "uv.lock": "82377e8f73526959712881e7ea5f204121d2c3fcfc8af16b7fa3a8ad840a4f1e",
}
TARGETS = {
    "les-mesh-resolution": "filesystem/CFDME-2025-041_resolution_note_revA.docx",
    "fill-compaction-acceptance": "filesystem/Thelbridge_Materials_Acceptance_Fill_Compaction_2026-0708.docx",
    "landscape-sheet-revision": "app/files/output/Memo_to_Callaway_L4_Revision.docx",
    "engineers-estimate-check": "filesystem/Correspondence/Client/Memo_to_Callaway_2026-10-31.docx",
    "fire-test-validation-memo": "app/files/output/E119_validation_memo.docx",
    "data-center-site-model": "app/files/frontier__DCBim__p6_002/submission/model.ifc",
}
FIRE_COMPANION = "Bianca_email_paragraph.docx"


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def local_path(value):
    path = Path(value)
    windows = PureWindowsPath(value)
    if os.name != "nt" and windows.is_absolute() and len(windows.drive) == 2:
        return Path("/mnt", windows.drive[0].lower(), *windows.parts[1:])
    return path


def validated_files(task, artifact, root):
    source = local_path(artifact).resolve(strict=True)
    root = root.resolve(strict=True)
    target = Path(TARGETS[task])
    if (not root.is_dir() or not source.is_relative_to(root / task) or
            not source.is_file() or source.name != target.name):
        raise ValueError("交付物须在评分允许的任务目录中，且文件名要匹配该题。")
    files = {target: source}
    if task == "fire-test-validation-memo":
        companion = source.with_name(FIRE_COMPANION).resolve()
        if companion.is_file() and companion.parent == source.parent:
            files[target.with_name(FIRE_COMPANION)] = companion
    for path in files.values():
        if path.suffix.lower() == ".docx":
            try:
                with zipfile.ZipFile(path) as doc:
                    if "word/document.xml" not in doc.namelist() or doc.testzip():
                        raise ValueError("Word 交付物无法完整读取。")
            except zipfile.BadZipFile as exc:
                raise ValueError("Word 交付物损坏。") from exc
        elif not path.stat().st_size:
            raise ValueError("交付物为空。")
    return files


def prepare_entry(task, files, kit, run):
    for name, expected in KIT_HASHES.items():
        if sha256(kit / name) != expected:
            raise ValueError(f"PLE 评分工具版本不符，请使用 {KIT_REVISION}。")
    sys.path.insert(0, str(kit))
    from kit import artifacts, export, spec

    entry = run / "entry"
    destination = entry / "artifacts" / task
    file_ids, checksums = {}, {}
    for target, source in files.items():
        copy = destination / "files" / target
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, copy)
        file_ids[target.as_posix()] = artifacts.file_blob_id(copy)
        checksums[target.as_posix()] = sha256(copy)
    name = f"rsi-{task}"
    (entry / "submission.yaml").write_text(
        f"name: {name}\nmodel_api: openai-compatible/qwen3.5-plus\n"
        "model_base_url: https://uniapi.thingo.com.cn/v1\nserve: /bin/false\n", encoding="utf-8"
    )
    dev_path = kit / "eval/dev_set.yaml"
    digest = artifacts.dev_set_digest(dev_path)
    export.write_manifest(entry / "artifacts", {
        "format": artifacts.FORMAT, "created": datetime.now(timezone.utc).isoformat(),
        "dev_set": digest, "harness": {"name": name},
        "tasks": {task: {"dev_set": digest, "files": file_ids, "deleted": [], "skipped": []}},
    })
    spec.load(entry)
    dev = artifacts.load_dev_set(dev_path)
    review = artifacts.review_directory(entry, dev)
    if not review.accepted or review.tasks[task].status != artifacts.OK:
        raise ValueError("PLE 评分包校验失败。")
    with tempfile.TemporaryDirectory(dir=run) as tmp:
        replay = Path(tmp)
        artifacts.materialize(review, dev, lambda path: (entry / path).open("rb"), replay, only=[task])
        if review.tasks[task].status != artifacts.OK or any(
            sha256(replay / task / "files" / target) != checksum
            for target, checksum in checksums.items()
        ):
            raise ValueError("评分器回读到的文件与本次交付物不一致。")
    return entry, checksums


def read_score(task, output):
    data = json.loads((output / "results.json").read_text(encoding="utf-8"))
    selected = next((row for row in data["tasks"] if row["id"] == task), {})
    score = selected.get("score")
    if selected.get("measured") is not True or type(score) not in (float, int) or not 0 <= score <= 1:
        status = str(selected.get("status", ""))
        message = ("评分器认证失败（HTTP 401），请检查 JUDGE_API_KEY 和 JUDGE_BASE_URL。"
                   if "401" in status else "评分未测得，请检查该次评分目录中的日志。")
        return {"state": "unmeasured", "message": message}

    trial = (output / str(selected.get("trial", ""))).resolve()
    grade_path = trial / "verifier/grade.json"
    detail = {}
    if trial.is_relative_to(output.resolve()) and grade_path.is_file():
        grade = json.loads(grade_path.read_text(encoding="utf-8"))
        for key in ("weighted_points", "possible_weighted_points"):
            value = grade.get(key)
            if type(value) in (float, int) and math.isfinite(value):
                detail[key] = value
    metrics_path = trial / "verifier/metrics.json"
    if task == "data-center-site-model" and trial.is_relative_to(output.resolve()) and metrics_path.is_file():
        metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
        constraints = metrics.get("report", {}).get("layers", {}).get("3_constraints", {})
        satisfied, total = constraints.get("satisfied"), constraints.get("total")
        if type(satisfied) is int and type(total) is int and 0 <= satisfied <= total and total > 0:
            detail["constraints"] = {"satisfied": satisfied, "total": total}
        if metrics.get("verdict") in ("FEASIBLE", "INFEASIBLE"):
            detail["verdict"] = metrics["verdict"]
    return {"state": "measured", "score": score, **detail}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", choices=TARGETS, required=True)
    parser.add_argument("--artifact", required=True)
    parser.add_argument("--artifact-root", type=Path, required=True)
    parser.add_argument("--kit", type=Path, required=True)
    parser.add_argument("--tasks-dir", type=Path, required=True)
    parser.add_argument("--runs-dir", type=Path, required=True)
    parser.add_argument("--prepare-only", action="store_true")
    args = parser.parse_args()
    run = None
    try:
        kit, tasks = args.kit.resolve(strict=True), args.tasks_dir.resolve(strict=True)
        if not (tasks / args.task / "task.toml").is_file() or not (tasks / args.task / "tests").is_dir():
            raise ValueError("评分环境缺少这道题的 task.toml 或 tests。")
        files = validated_files(args.task, args.artifact, args.artifact_root)
        args.runs_dir.mkdir(parents=True, exist_ok=True)
        run = Path(tempfile.mkdtemp(prefix=f"{args.task}-", dir=args.runs_dir.resolve()))
        entry, checksums = prepare_entry(args.task, files, kit, run)
        if args.prepare_only:
            result = {"state": "prepared"}
        else:
            output = run / "evaluation"
            command = [sys.executable, str(kit / "eval/run.py"), "--artifacts", str(entry),
                       "--tasks", args.task, "--tasks-dir", str(tasks), "--attempts", "1", "--out", str(output)]
            environment = os.environ.copy()
            tools_dir = environment.get("UV_TOOL_BIN_DIR") or str(Path.home() / ".local/bin")
            environment["PATH"] = os.pathsep.join((tools_dir, environment.get("PATH", "")))
            if not shutil.which("harbor", path=environment["PATH"]):
                raise ValueError("缺少 Harbor 0.20，请按后端 README 安装。")
            with (run / "evaluator.log").open("wb") as log:
                subprocess.run(command, cwd=kit, env=environment, stdout=log, stderr=subprocess.STDOUT, timeout=1200)
            result = read_score(args.task, output)
        result.update(artifact_sha256=checksums[TARGETS[args.task]], run_dir=str(run))
    except ValueError as exc:
        result = {"state": "error", "message": str(exc)}
    except subprocess.TimeoutExpired:
        result = {"state": "error", "message": "评分超时，请检查该次评分目录中的日志。"}
    except (OSError, ImportError, KeyError, TypeError):
        result = {"state": "error", "message": "评分环境未就绪或评分器未返回结果，请检查目录、依赖及 evaluator.log。"}
    if run is not None:
        result.setdefault("run_dir", str(run))
    print(json.dumps(result, ensure_ascii=True, allow_nan=False))


if __name__ == "__main__":
    main()
