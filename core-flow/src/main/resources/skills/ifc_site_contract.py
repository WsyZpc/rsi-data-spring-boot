"""Read site-layout evidence from the submitted IFC and check the declared contract."""

import json
import math


def properties(entity, name):
    props = {}
    for relation in entity.IsDefinedBy:
        if not relation.is_a("IfcRelDefinesByProperties"):
            continue
        group = relation.RelatingPropertyDefinition
        if not group.is_a("IfcPropertySet") or group.Name != name:
            continue
        for prop in group.HasProperties:
            if not prop.is_a("IfcPropertySingleValue") or prop.NominalValue is None:
                continue
            if prop.Name in props:
                raise ValueError(f"duplicate {name}.{prop.Name}")
            props[prop.Name] = prop.NominalValue.wrappedValue
    return props


def children(entity):
    return {child for relation in entity.IsDecomposedBy
            if relation.is_a("IfcRelAggregates") for child in relation.RelatedObjects}


def building_geometry(entity, settings):
    from ifcopenshell import geom
    from ifcopenshell.util import shape
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    representations = entity.Representation.Representations if entity.Representation else ()
    if not any(rep.RepresentationIdentifier == "Body" for rep in representations):
        raise ValueError("missing Body representation")
    if any(rep.RepresentationType == "BoundingBox" or rep.RepresentationIdentifier == "Box"
           for rep in representations):
        raise ValueError("contains a bounding-box representation")
    solid = geom.create_shape(settings, entity)
    mesh = solid.geometry
    vertices = shape.get_vertices(mesh)
    volume = shape.get_volume(mesh)
    if not len(vertices) or not math.isfinite(volume) or volume <= 0:
        raise ValueError("body has no positive solid volume")
    triangles = [Polygon(vertices[face, :2]) for face in shape.get_faces(mesh)]
    footprint = unary_union([polygon for polygon in triangles if polygon.area > 0])
    if footprint.geom_type != "Polygon" or not footprint.is_valid or footprint.interiors:
        raise ValueError("body must project to one valid footprint without holes")
    return footprint, float(vertices[:, 2].min()), float(vertices[:, 2].max())


def finite_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def read_networks(site, contract, building_ids, findings):
    pset = contract["network_pset"]
    payload = properties(site, pset).get(contract.get("network_property", "json"))
    if not isinstance(payload, str):
        raise ValueError(f"{pset} requires a JSON text property")
    body = json.loads(payload)
    if not isinstance(body, dict) or not isinstance(body.get("networks"), list) or not isinstance(body.get("graph"), dict):
        raise ValueError("expected networks array and graph object")
    graph = body["graph"]
    nodes, edges = graph.get("nodes"), graph.get("edges")
    if not isinstance(nodes, list) or not all(isinstance(node, str) and node for node in nodes):
        raise ValueError("expected graph.nodes as nonempty string IDs")
    if not isinstance(edges, list):
        raise ValueError("expected graph.edges array")
    node_ids = set(nodes)
    if len(node_ids) != len(nodes):
        findings.append("network graph has duplicate node IDs")
    for missing in sorted(building_ids - node_ids):
        findings.append(f"network graph is missing building node {missing}")

    networks = {}
    network_types = contract["network_types"]
    for index, network in enumerate(body["networks"]):
        if not isinstance(network, dict):
            raise ValueError(f"networks[{index}] must be an object")
        identity, kind, points = (network.get(key) for key in ("id", "type", "geom"))
        if not isinstance(identity, str) or not identity or identity in networks:
            raise ValueError(f"networks[{index}] requires a unique ID")
        if not isinstance(kind, str) or kind not in network_types:
            raise ValueError(f"{identity}: invalid network type")
        if not isinstance(points, list) or len(points) < 2 or not all(
            isinstance(point, list) and len(point) == 2 and all(finite_number(v) for v in point)
            for point in points
        ):
            raise ValueError(f"{identity}: expected a finite 2D polyline")
        if kind in contract.get("network_width_types", []) and (
            not finite_number(network.get("width_m")) or network["width_m"] <= 0
        ):
            findings.append(f"{identity}: missing positive width_m")
        if contract.get("phases") and (
            type(network.get("phase")) is not int or network["phase"] not in contract["phases"]
        ):
            findings.append(f"{identity}: invalid or missing phase")
        networks[identity] = kind

    edge_types = contract["edge_types"]
    via_types = contract.get("via_types", {})
    found_types = set()
    for index, edge in enumerate(edges):
        if not isinstance(edge, dict):
            raise ValueError(f"graph.edges[{index}] must be an object")
        left, right, kind, via = (edge.get(key) for key in ("u", "v", "type", "via"))
        if not all(isinstance(value, str) and value for value in (left, right, kind)):
            raise ValueError(f"graph.edges[{index}] requires u, v and type")
        if kind not in edge_types:
            findings.append(f"{left} -> {right}: unknown edge type {kind}")
        found_types.add(kind)
        if left not in node_ids or right not in node_ids or left == right:
            findings.append(f"{left} -> {right}: unresolved or duplicate endpoint")
        if kind in via_types and (not isinstance(via, str) or networks.get(via) != via_types[kind]):
            findings.append(f"{left} -> {right}: {kind} requires via referencing a {via_types[kind]} line")
    for kind in sorted(set(contract.get("required_edge_types", [])) - found_types):
        findings.append(f"network graph is missing edge type {kind}")
    return body


def inspect(model, contract, counts):
    from ifcopenshell import geom, validate
    from shapely.errors import GEOSException

    findings = []
    if model.schema != contract["schema"]:
        return [f"expected {contract['schema']}, got {model.schema}"]
    logger = validate.json_logger()
    validate.validate(model, logger)
    counts["schema_issue_count"] = len(logger.statements)
    for item in logger.statements:
        instance = item.get("instance")
        prefix = f"#{instance.id()} {instance.is_a()}" if hasattr(instance, "id") else "IFC"
        attribute = item.get("attribute")
        message = " ".join(item["message"].split())
        if len(message) > 500 and " Value: " in message:
            message = "invalid attribute value: " + message.rsplit(" Value: ", 1)[1]
        message = message[:500]
        findings.append(f"{prefix} {attribute or ''}: {message}")

    projects, sites = model.by_type("IfcProject"), model.by_type("IfcSite")
    if len(projects) != 1 or len(sites) != 1:
        return [*findings, "expected one IfcProject and one IfcSite"]
    project, site = projects[0], sites[0]
    if site not in children(project):
        findings.append("IfcSite must aggregate under the IfcProject")
    if contract.get("length_unit") == "metre":
        units = project.UnitsInContext.Units if project.UnitsInContext else ()
        length_units = [unit for unit in units if getattr(unit, "UnitType", None) == "LENGTHUNIT"]
        if len(length_units) != 1 or not (
            length_units[0].is_a("IfcSIUnit") and length_units[0].Name == "METRE"
            and length_units[0].Prefix is None
        ):
            findings.append("expected one unprefixed SI METRE length unit")

    settings = geom.settings()
    settings.set("use-world-coords", True)
    building_ids = set()
    extracted = []
    site_children = children(site)
    identity_key, type_key, phase_key = contract["layout_fields"]
    for building in model.by_type("IfcBuilding"):
        label = building.Name or f"#{building.id()}"
        try:
            props = properties(building, contract["layout_pset"])
            identity, kind, phase = (props.get(key) for key in contract["layout_fields"])
            if not isinstance(identity, str) or not identity or identity in building_ids:
                findings.append(f"{label}: missing or duplicate {identity_key}")
            else:
                building_ids.add(identity)
            if not isinstance(kind, str) or not kind:
                findings.append(f"{label}: missing {type_key}")
            if type(phase) is not int or phase not in contract["phases"]:
                findings.append(f"{label}: invalid {phase_key}")
            if building not in site_children:
                findings.append(f"{label}: building must aggregate under the site")
            footprint, bottom, top = building_geometry(building, settings)
            elevations = [s.Elevation for s in children(building) if s.is_a("IfcBuildingStorey")]
            if kind in contract.get("storeyed_types", []):
                if (not elevations or not all(finite_number(z) and bottom - 1e-6 <= z <= top + 1e-6
                                              for z in elevations)
                        or len(set(elevations)) != len(elevations) or 0.0 not in elevations):
                    findings.append(f"{label}: requires unique in-solid storey elevations, including 0")
                area = props.get(contract["floor_area_property"])
                measured = footprint.area * len(elevations)
                if not finite_number(area) or abs(area - measured) > measured * 0.01:
                    findings.append(f"{label}: declared gross floor area differs from footprint × storeys")
            extracted.append(dict(id=identity, type=kind, phase=phase,
                                  footprint=list(footprint.exterior.coords), area_m2=footprint.area,
                                  bottom_m=bottom, top_m=top, storey_elevations=elevations))
        except (AttributeError, GEOSException, RuntimeError, TypeError, ValueError) as exc:
            findings.append(f"{label}: {exc}")
    counts["buildings_extracted"] = len(extracted)
    try:
        networks = read_networks(site, contract, building_ids, findings)
    except (TypeError, ValueError) as exc:
        findings.append(f"site networks: {exc}")
    else:
        counts["network_count"] = len(networks["networks"])
        counts["graph_edge_count"] = len(networks["graph"]["edges"])
        if not findings:
            counts["extracted_layout"] = dict(buildings=extracted, **networks)
    return findings
