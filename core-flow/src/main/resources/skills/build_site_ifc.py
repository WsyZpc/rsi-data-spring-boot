"""Build a candidate IFC from a task's source template and a configured site layout."""

import json
import math
from pathlib import Path
import tempfile

from skill_common import cli, issue, put_issues, schema_spec, submission_root, task_workspace, update_metrics


SKILL = "build_site_ifc"


def source_file(workspace, relative_path):
    path = (workspace / relative_path).resolve(strict=True)
    if not path.is_relative_to(workspace) or not path.is_file():
        raise ValueError(f"材料必须位于任务目录内：{relative_path}")
    return path


def export_model(template, target, data, layout, contract):
    import ifcopenshell
    from ifcopenshell import guid
    from shapely.geometry import Polygon, box

    model = ifcopenshell.open(str(template))
    if model.schema != contract["schema"] or model.by_type("IfcBuilding"):
        raise ValueError("需要与交付契约相符的空场地 IFC 模板")
    project, = model.by_type("IfcProject")
    site, = model.by_type("IfcSite")
    context, = project.RepresentationContexts
    program = {row["id"]: row for row in data["program"]}
    parcel = Polygon(data["site"]["parcel"])
    footprints = {}
    used_program = set()

    def aggregate(parent, children):
        model.create_entity("IfcRelAggregates", GlobalId=guid.new(), RelatingObject=parent, RelatedObjects=children)

    def set_properties(entity, name, values):
        props = [model.create_entity("IfcPropertySingleValue", Name=key,
                                    NominalValue=model.create_entity(value_type, value))
                 for key, (value_type, value) in values.items()]
        pset = model.create_entity("IfcPropertySet", GlobalId=guid.new(), Name=name, HasProperties=props)
        model.create_entity("IfcRelDefinesByProperties", GlobalId=guid.new(), RelatedObjects=[entity],
                            RelatingPropertyDefinition=pset)

    buildings = []
    for entry in layout["buildings"]:
        name = entry["id"]
        row = program[entry["program_id"]]
        x1, y1, x2, y2 = map(float, entry["bounds"])
        base = float(entry["base_z"])
        height = float(entry["height"])
        if (name in footprints or not all(map(math.isfinite, (x1, y1, x2, y2, base, height)))
                or x1 >= x2 or y1 >= y2 or height <= 0):
            raise ValueError(f"建筑标识、范围或高度无效：{name}")
        footprint = box(x1, y1, x2, y2)
        if not parcel.covers(footprint) or any(footprint.intersection(other).area for other in footprints.values()):
            raise ValueError(f"建筑越出地块或与其他建筑重叠：{name}")
        footprints[name] = footprint
        used_program.add(row["id"])

        coordinates = [(x1, y1), (x2, y1), (x2, y2), (x1, y2), (x1, y1)]
        points = model.create_entity("IfcCartesianPointList2D", coordinates)
        curve = model.create_entity("IfcIndexedPolyCurve", Points=points)
        profile = model.create_entity("IfcArbitraryClosedProfileDef", ProfileType="AREA", OuterCurve=curve)
        position = model.create_entity("IfcAxis2Placement3D", Location=model.create_entity("IfcCartesianPoint", (0., 0., base)))
        solid = model.create_entity("IfcExtrudedAreaSolid", SweptArea=profile, Position=position,
                                    ExtrudedDirection=model.create_entity("IfcDirection", (0., 0., 1.)), Depth=height)
        shape = model.create_entity("IfcShapeRepresentation", ContextOfItems=context, RepresentationIdentifier="Body",
                                    RepresentationType="SweptSolid", Items=[solid])
        representation = model.create_entity("IfcProductDefinitionShape", Representations=[shape])
        building = model.create_entity("IfcBuilding", GlobalId=guid.new(), Name=name, Representation=representation)
        buildings.append(building)

        props = {"LayoutId": ("IfcText", name), "LayoutType": ("IfcText", row["type"]),
                 "Phase": ("IfcInteger", row["phase"]), "HeightM": ("IfcReal", base + height)}
        if row["type"] in contract["storeyed_types"]:
            floors = max(1, math.ceil(row["min_gfa_m2"] / footprint.area))
            storeys = [model.create_entity("IfcBuildingStorey", GlobalId=guid.new(), Name=f"{name}_S{index + 1}",
                                           CompositionType="ELEMENT", Elevation=base + index * height / floors)
                       for index in range(floors)]
            aggregate(building, storeys)
            props[contract["floor_area_property"]] = ("IfcReal", footprint.area * floors)
        set_properties(building, contract["layout_pset"], props)

    if used_program != program.keys():
        raise ValueError("布置方案缺少题库中的建筑类型")
    aggregate(site, buildings)
    edges = layout["edges"]
    nodes = list(dict.fromkeys([*footprints, *(edge[side] for edge in edges for side in ("u", "v"))]))
    networks_json = json.dumps({"networks": layout["networks"], "graph": {"nodes": nodes, "edges": edges}},
                               ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    existing = [rel.RelatingPropertyDefinition for rel in site.IsDefinedBy if rel.is_a("IfcRelDefinesByProperties")
                and rel.RelatingPropertyDefinition.Name == contract["network_pset"]]
    if existing:
        pset, = existing
        field, = [prop for prop in pset.HasProperties if prop.Name == "json"]
        field.NominalValue = model.create_entity("IfcText", networks_json)
    else:
        set_properties(site, contract["network_pset"], {"json": ("IfcText", networks_json)})
    model.write(str(target))


def run(board):
    board["max_retry"] = 0
    try:
        spec = schema_spec(board["expected_schema"])
        layout, contract = spec["site_layout"], spec["ifc_contract"]
        workspace = task_workspace(board)
        data = json.loads(source_file(workspace, "agent_view.json").read_text(encoding="utf-8-sig"))
        if layout["instance"] != data["id"]:
            raise ValueError("题库实例与人工布置方案不匹配")
        template = source_file(workspace, "submission/model.ifc")
        task = board["task_dir"].replace("\\", "/").split("/", 1)[0]
        root = submission_root()
        output_dir = (root / task).resolve()
        if output_dir.parent != root:
            raise ValueError("无效的任务交付目录")
        output_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="ifc-", dir=output_dir) as staging:
            stage = Path(staging)
            export_model(template, stage / "model.ifc", data, layout, contract)
            # Rename the completed IFC into a unique run directory before publishing its path.
            run_dir = output_dir / f"run-{stage.name}"
            run_dir.mkdir()
            try:
                (stage / "model.ifc").replace(run_dir / "model.ifc")
            except OSError:
                run_dir.rmdir()
                raise
        board.update(artifact_path=str(run_dir / "model.ifc"), generated_artifact=True)
        update_metrics(board, SKILL, status="ok", buildings=len(layout["buildings"]), networks=len(layout["networks"]))
    except ModuleNotFoundError as exc:
        board["generation_error"] = f"缺少 IFC 生成依赖 {exc.name}，请安装到 Java 调用的 Python 环境。"
    except (OSError, RuntimeError, TypeError, ValueError, KeyError) as exc:
        board["generation_error"] = f"IFC 生成失败（{type(exc).__name__}）{exc}"
    if board.get("generation_error"):
        put_issues(board, "missing_evidence", SKILL, [issue("IFC_GENERATION_FAILED", board["generation_error"])])
        update_metrics(board, SKILL, status="failed")
    return board


if __name__ == "__main__":
    cli(run)
