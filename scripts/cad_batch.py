"""Generate a small editable CAD plan from explicit wall and opening data.

The demo is synthetic. This script does not interpret scans or infer dimensions.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import time
from collections import Counter
from pathlib import Path

import ezdxf
from ezdxf import units
from shapely import STRtree
from shapely.geometry import LineString, MultiPolygon, Point, Polygon
from shapely.ops import polygonize_full, unary_union

EPS = 0.01  # millimetres; detection only, never silently snap source geometry
EXACT = 1e-7
EVIDENCE = {"source", "estimated", "demo"}


def load_local_helper(name):
    # Load the packaged sibling even if a host embeds this script by absolute path.
    from importlib.util import module_from_spec, spec_from_file_location
    spec = spec_from_file_location(name,Path(__file__).resolve().with_name(name+".py"))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_annotation_helpers():
    return load_local_helper("cad_annotations")


cad_notes = load_annotation_helpers()
corners = load_local_helper("cad_corners")
spans = load_local_helper("cad_spans")
splices = load_local_helper("cad_splices")


def point(value, label):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError(f"{label}: expected a two-coordinate point")
    p = tuple(float(x) for x in value)
    if not all(math.isfinite(x) for x in p):
        raise ValueError(f"{label}: coordinates must be finite")
    return p


def positive(value, label):
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{label}: expected a positive finite number")
    return value


def require_evidence(item):
    if item.get("evidence") not in EVIDENCE:
        raise ValueError(f"{item.get('id', item.get('text', '?'))}: missing evidence category")


def topology_axes(walls, ids, index):
    """Node oblique T intersections in a calculation copy only at floating point resolution."""
    from shapely.geometry import box
    splits, events = {}, []
    for i, wid in enumerate(ids):
        branch = walls[wid]
        for endpoint in ("a", "b"):
            xy = branch[endpoint]
            x,y = xy
            pt = Point(xy)
            for j in index.query(box(x-EXACT,y-EXACT,x+EXACT,y+EXACT)):
                if i==j:
                    continue
                host = walls[ids[j]]
                line = host["axis"]
                if host["a"][0]==host["b"][0] or host["a"][1]==host["b"][1]:
                    continue
                # Preserve exact T nodes too. A later roundoff node on the same
                # oblique host must not move the intervening line away from them.
                distance = line.distance(pt)
                # Only machine precision discrepancies at oblique T joints.
                limit = min(EXACT, 8 * math.ulp(max(1.0, *(abs(v) for v in line.bounds))))
                s = line.project(pt)
                if distance<=limit and limit<s<line.length-limit:
                    splits.setdefault(ids[j],set()).add((s, xy))
                    if line.intersects(pt):
                        continue
                    events.append({"branch":wid,"endpoint":"start" if endpoint=="a" else "end",
                                   "host":ids[j],"point_mm":xy,"difference_mm":distance,"limit_mm":limit})
    lines = []
    for wid in ids:
        w = walls[wid]
        if wid in splits:
            lines.append(LineString([w["a"],*(xy for s,xy in sorted(splits[wid])),w["b"]]))
        else:
            lines.append(w["axis"])
    return unary_union(lines), events


def column_specs(data):
    """Source-specified, axis-aligned rectangular columns only. No missing posts inferred."""
    from shapely.geometry import box
    specs = data.get("columns", [])
    if not isinstance(specs, list):
        raise ValueError("columns must be a list")
    out = {}
    wall_ids = {str(w["id"]) for w in data["walls"]}
    fields = {"id", "center", "size", "walls", "evidence", "ref"}
    for spec in specs:
        if not isinstance(spec,dict) or not fields<=set(spec)<=fields|{"controls"}:
            raise ValueError("Column requires id, center, size, walls, evidence, ref; only controls optional")
        cid = spec["id"]
        if (not isinstance(cid,str) or not cid or cid.strip()!=cid or len(cid.encode("utf8"))>240
                or not cid.isprintable() or cid in out or cid in wall_ids):
            raise ValueError(f"Invalid or duplicate column id: {cid!r}")
        require_evidence(spec)
        if data["purpose"]=="field_review" and spec["evidence"]=="demo":
            raise ValueError(f"{cid}: demo column cannot verify field-review data")
        if not isinstance(spec["ref"],str) or not spec["ref"].strip():
            raise ValueError(f"{cid}: missing column source reference")
        links = spec["walls"]
        if (not isinstance(links,list) or not all(isinstance(k,str) and k in wall_ids for k in links)
                or len(links)!=len(set(links))):
            raise ValueError(f"{cid}: declare every attached wall once, [] for a freestanding column")
        if any(not isinstance(spec[key],(list,tuple)) or len(spec[key])!=2
               or any(type(z) not in (float,int) or not math.isfinite(z) for z in spec[key])
               for key in ("center","size")):
            raise ValueError(f"{cid}: center and size must be finite XY pairs")
        x,y = spec["center"]
        width,depth = spec["size"]
        if min(width,depth)<=0:
            raise ValueError(f"{cid}: expected positive column size")
        if not isinstance(spec.get("controls",[]),list):
            raise ValueError(f"{cid}: controls must be a list")
        for rule in spec.get("controls",[]):
            if (not isinstance(rule,dict) or set(rule)!={"coord","feature","value_mm","tolerance_mm","ref"}
                    or rule["coord"] not in ("x","y") or rule["feature"] not in ("axis","min_face","max_face")
                    or not isinstance(rule["ref"],str) or not rule["ref"].strip()
                    or any(type(rule[k]) not in (int,float) or not math.isfinite(rule[k])
                           for k in ("value_mm","tolerance_mm")) or rule["tolerance_mm"]<0):
                raise ValueError(f"{cid}: invalid column control")
        footprint = box(x-width/2,y-depth/2,x+width/2,y+depth/2)
        if not footprint.is_valid or not footprint.area:
            raise ValueError(f"{cid}: degenerate column")
        out[cid] = {"spec":spec, "solid":footprint}
    ids = list(out)
    tree = STRtree([out[k]["solid"] for k in ids])
    for i,k in enumerate(ids):
        for j in tree.query(out[k]["solid"],predicate="intersects"):
            if i<j:
                raise ValueError(f"{k}/{ids[j]}: overlapping or touching columns need review")
    return out


def read_columns(doc):
    from shapely.geometry import box
    result = {}
    for e in doc.modelspace().query('*[layer=="A-COLS"]i'):
        if (e.dxftype()!="LWPOLYLINE" or not e.closed or e.has_arc or e.has_width
                or e.dxf.elevation or e.dxf.thickness or tuple(e.dxf.extrusion)!=(0,0,1)):
            raise ValueError(f"A-COLS {e.dxf.handle}: expected flat, closed, straight zero-width outline")
        if not e.has_xdata("WB_COLUMN"):
            raise ValueError(f"A-COLS {e.dxf.handle}: unidentified column")
        tags = e.get_xdata("WB_COLUMN")
        if len(tags)!=1 or tags[0].code!=1000 or not tags[0].value or tags[0].value in result:
            raise ValueError(f"A-COLS {e.dxf.handle}: ambiguous column identity")
        shape = Polygon(e.get_points("xy"))
        if not shape.is_valid or not shape.area or not shape.equals(box(*shape.bounds)):
            raise ValueError(f"A-COLS {e.dxf.handle}: expected an axis-aligned rectangle")
        result[tags[0].value] = shape
    return result


def contact_faces(target, observed, host, planned, material, lim):
    """Resolve each planned jamb-like wall end separately on the four column faces."""
    rows = []
    for axis,ref in enumerate(("min_x","min_y","max_x","max_y")):
        i = axis%2
        sign = -1 if axis<2 else 1
        fixed = target.bounds[axis]
        def xy(v,t):
            return (v,t) if i==0 else (t,v)
        start,end = target.bounds[1-i],target.bounds[3-i]
        edge = LineString([xy(fixed,start),xy(fixed,end)])
        pieces = edge.intersection(host).intersection(planned.boundary)
        for part in line_pieces(pieces):
            if part.length<=lim:
                continue
            lo,hi = part.bounds[1-i],part.bounds[3-i]
            t = (lo+hi)/2
            measured = observed.bounds[axis]
            row = {"side":ref,"interval_mm":[lo,hi],"sample_station_mm":t,"column_face_mm":measured,
                   "wall_edge_mm":None,"signed_clearance_mm":None,"contact_mm":0.0,"status":"missing"}
            rows.append(row)
            a,b = max(lo,observed.bounds[1-i]),min(hi,observed.bounds[3-i])
            if b-a<=lim or not a<t<b:
                continue
            actual_edge = LineString([xy(measured,a),xy(measured,b)])
            row["contact_mm"] = actual_edge.intersection(material.boundary).length
            origin = (target.bounds[i]+target.bounds[i+2])/2
            end_v = min(origin,material.bounds[i])-1 if sign<0 else max(origin,material.bounds[i+2])+1
            ray = LineString([xy(origin,t),xy(end_v,t)])
            hits = [q for q in line_pieces(material.intersection(ray)) if q.intersects(host)]
            if not hits:
                continue
            wall_edge = max(q.bounds[i+2] for q in hits) if sign<0 else min(q.bounds[i] for q in hits)
            distance = sign*(wall_edge-measured)
            state = ("gap" if distance>lim else "overlap" if distance<-lim else
                     "partial" if row["contact_mm"]+lim<part.length else "touching")
            row.update(wall_edge_mm=wall_edge,signed_clearance_mm=distance,status=state)
    return rows


def column_review(model, material, observed):
    """Compare faces, wall contact lengths and the actual post-cut wall/column interface."""
    declared = model["columns"]
    issues, rows = [], []
    if not declared and not observed:
        return rows, issues
    for cid in sorted(set(declared)-set(observed)):
        issues.append(f"{cid}: missing column in drawing")
    for cid in sorted(set(observed)-set(declared)):
        issues.append(f"{cid}: unexpected column in drawing")
    names = list(model["walls"])
    tree = STRtree([model["walls"][key]["solid"] for key in names])
    for cid,col in observed.items():
        if cid not in declared:
            continue
        src = declared[cid]["spec"]
        target = declared[cid]["solid"]
        lim = numeric_limit(target)
        x0,y0,x1,y1 = col.bounds
        center = [(x0+x1)/2,(y0+y1)/2]
        row = {"id":cid,"ref":src["ref"],"bounds_mm":list(col.bounds),"center_mm":center,
               "size_mm":[x1-x0,y1-y0],"controls":[],"joints":[],"evidence":src["evidence"]}
        rows.append(row)
        if any(abs(a-b)>lim for a,b in zip(col.bounds,target.bounds)):
            issues.append(f"{cid}: column envelope differs from the source")
        overlap = material.intersection(col).area
        row["wall_overlap_mm2"] = overlap
        if overlap>lim*col.length:
            issues.append(f"{cid}: overlapping wall and column material ({overlap:g} mm2)")
        for rule in src.get("controls",[]):
            i = "xy".index(rule["coord"])
            measured = {"min_face":col.bounds[i],"max_face":col.bounds[i+2],"axis":center[i]}[rule["feature"]]
            delta = measured-rule["value_mm"]
            row["controls"].append({**rule,"measured_mm":measured,"delta_mm":delta})
            if abs(delta)>rule["tolerance_mm"]+lim:
                issues.append(f"{cid}: {rule['ref']} deviates {delta:+.9g} mm")
        touched = {names[j] for j in tree.query(col,predicate="intersects")}
        for wid in sorted(touched.union(src["walls"])):
            host = model["walls"][wid]["solid"]
            face = col.boundary.intersection(host)
            common = face.intersection(material.boundary).length
            # The clipped wall itself must be present at each declared connection.
            patch = material.intersection(host)
            gap = col.distance(patch) if not patch.is_empty else None
            axis = model["walls"][wid]["axis"]
            joint = {"wall":wid,"declared":wid in src["walls"],"clear_gap_mm":gap,
                     "contact_mm":common,"center_to_axis_mm":axis.distance(Point(center))}
            p0,p1 = axis.coords
            if p0[0]==p1[0] or p0[1]==p1[1]:
                i = 0 if p0[0]==p1[0] else 1
                w = model["walls"][wid]["width"]
                planes = [p0[i]-w/2,p0[i]+w/2]
                joint.update(coord="xy"[i], signed_axis_offset_mm=center[i]-p0[i], wall_faces_mm=planes,
                             face_offsets_mm=[col.bounds[i]-planes[0],col.bounds[i+2]-planes[1]])
            faces = contact_faces(target,col,host,model["wall_after"],material,lim)
            joint["interfaces"] = faces
            if faces:
                measured = [r["signed_clearance_mm"] for r in faces if r["signed_clearance_mm"] is not None]
                joint["clear_gap_mm"] = max(0.0,max(measured)) if measured else None
                joint["penetration_mm"] = max(0.0,-min(measured)) if measured else None
            row["joints"].append(joint)
            if wid not in src["walls"]:
                issues.append(f"{cid}/{wid}: undeclared wall contact")
            elif faces:
                for item in faces:
                    if item["status"]!="touching":
                        issues.append(f"{cid}/{wid} {item['side']}: {item['status']}, "
                                      f"signed clearance={item['signed_clearance_mm']} mm")
            elif gap is None or gap>lim or common<=lim:
                issues.append(f"{cid}/{wid}: missing wall contact or point contact only, gap={gap} mm")
    return rows,issues


def draw_columns(doc, msp, model):
    if not model["columns"]:
        return
    doc.layers.new("A-COLS",dxfattribs={"color":3})
    doc.appids.new("WB_COLUMN")
    for cid,col in model["columns"].items():
        shape = col["solid"]
        entity = msp.add_lwpolyline(list(shape.exterior.coords)[:-1],close=True,dxfattribs={"layer":"A-COLS"})
        entity.set_xdata("WB_COLUMN",[(1000,cid)])
        if col["spec"]["evidence"]=="estimated":
            msp.add_text(f"{cid} EST VERIFY",dxfattribs={
                "insert":tuple(col["spec"]["center"]),"height":100,"layer":"A-NOTE"})


def prepare(data):
    if data.get("units") != "mm" or data.get("purpose") not in {"demo", "field_review"}:
        raise ValueError("Specify units=mm and purpose=demo or field_review")
    if data["purpose"] == "field_review":
        for group in ("walls", "openings", "room_labels"):
            if any(item.get("evidence") == "demo" for item in data.get(group, [])):
                raise ValueError("Demo geometry cannot be presented as field-review data")
    raw_walls = data.get("walls")
    if not isinstance(raw_walls, list) or not raw_walls:
        raise ValueError("At least one wall is required")
    walls = {}
    for raw in raw_walls:
        require_evidence(raw)
        ident = str(raw["id"])
        if ident in walls:
            raise ValueError(f"Duplicate wall id: {ident}")
        a, b = point(raw["start"], ident), point(raw["end"], ident)
        line = LineString([a, b])
        if line.length <= EPS:
            raise ValueError(f"{ident}: wall is too short")
        alignment = raw.get("alignment")
        if alignment not in {"orthogonal", "as_drawn"}:
            raise ValueError(f"{ident}: specify orthogonal or as_drawn")
        if alignment == "orthogonal" and abs(a[0]-b[0]) > EXACT and abs(a[1]-b[1]) > EXACT:
            raise ValueError(f"{ident}: non-orthogonal wall; do not silently rotate it")
        width = positive(raw["thickness"], ident)
        if line.length <= width:
            raise ValueError(f"{ident}: wall is not longer than its thickness")
        walls[ident] = {"axis": line, "a": a, "b": b, "width": width, "evidence": raw["evidence"]}

    ids = list(walls)
    axis_tree = STRtree([walls[name]["axis"] for name in ids])
    for i, name in enumerate(ids):
        for j in axis_tree.query(walls[name]["axis"], predicate="intersects"):
            j = int(j)
            if j <= i:
                continue
            other = ids[j]
            overlap = walls[name]["axis"].intersection(walls[other]["axis"])
            if overlap.length > EPS:
                raise ValueError(f"{name}/{other}: overlapping wall axes require review")
    for wall in walls.values():
        wall["solid"] = wall["axis"].buffer(wall["width"]/2, cap_style="square", join_style="mitre")
    columns = column_specs(data)
    corner_model = corners.prepare(data,walls,columns)
    solid_tree = STRtree([walls[name]["solid"] for name in ids])

    axes, numeric_nodes = topology_axes(walls, ids, axis_tree)
    faces, cuts, dangles, invalid = polygonize_full(axes)
    face_list = list(faces.geoms)
    face_tree = STRtree(face_list)
    expected = data.get("expected_spaces")
    source, samples = seed_points(data)
    if source != "labels_only" and expected is None:
        expected = len(samples)
    if expected is not None and len(faces.geoms) != int(expected):
        raise ValueError(f"Expected {expected} enclosed centerline spaces, found {len(faces.geoms)}")
    if expected is not None and (not cuts.is_empty or not dangles.is_empty or not invalid.is_empty):
        raise ValueError("Unclosed or dangling centerline segments require review")

    before = unary_union([w["solid"] for w in walls.values()])
    if not before.is_valid:
        raise ValueError("Wall union is invalid")
    cuts_list, openings = [], []
    opening_ids = set()
    for raw in data.get("openings", []):
        require_evidence(raw)
        ident = str(raw["id"])
        if ident in opening_ids:
            raise ValueError(f"Duplicate opening id: {ident}")
        if any(not isinstance(tag,str) or not tag.strip() or not tag.isprintable() or len(tag.encode("utf8"))>240
               for tag in (ident,raw["wall"])):
            raise ValueError(f"{ident}: opening and host need printable short IDs")
        opening_ids.add(ident)
        host = walls.get(raw["wall"])
        if host is None:
            raise ValueError(f"{ident}: host wall does not exist")
        kind = raw.get("kind")
        if kind not in {"door", "window"}:
            raise ValueError(f"{ident}: kind must be door or window")
        width = positive(raw["width"], ident)
        center = point(raw["center"], ident)
        axis = host["axis"]
        projected = axis.project(Point(center))
        if axis.distance(Point(center)) > EXACT:
            raise ValueError(f"{ident}: center is off the host axis")
        if projected-width/2 <= EPS or projected+width/2 >= axis.length-EPS:
            raise ValueError(f"{ident}: opening reaches a wall end")
        tx = (host["b"][0]-host["a"][0])/axis.length
        ty = (host["b"][1]-host["a"][1])/axis.length
        nx, ny = -ty, tx
        sx, sy = center[0]-tx*width/2, center[1]-ty*width/2
        ex, ey = center[0]+tx*width/2, center[1]+ty*width/2
        depth = host["width"]/2 + 2.0
        cutter = Polygon([(sx+nx*depth, sy+ny*depth), (ex+nx*depth, ey+ny*depth),
                          (ex-nx*depth, ey-ny*depth), (sx-nx*depth, sy-ny*depth)])
        for corner_id,region in corner_model["protected"]:
            if region.intersects(cutter):
                raise ValueError(f"{ident}: opening intersects corner control {corner_id}")
        candidates = [ids[int(j)] for j in solid_tree.query(cutter, predicate="intersects")]
        others = unary_union([walls[key]["solid"] for key in candidates if key != raw["wall"]])
        if not others.is_empty and cutter.intersection(others).area > EPS:
            raise ValueError(f"{ident}: opening also cuts another wall; review the junction")
        if any(cutter.intersection(c).area > EPS for c in cuts_list):
            raise ValueError(f"{ident}: openings overlap")
        if kind == "door" and raw.get("swing") not in {"left", "right"}:
            raise ValueError(f"{ident}: door swing must be explicit")
        cuts_list.append(cutter)
        openings.append({"id": ident, "kind": kind, "wall": raw["wall"], "width": width,
                         "center": center, "start": (sx, sy), "tangent": (tx, ty), "normal": (nx, ny),
                         "swing": raw.get("swing"), "evidence": raw["evidence"],
                         "host_width": host["width"]})
    after = before.difference(unary_union(cuts_list)) if cuts_list else before
    if columns:
        column_mass = unary_union([col["solid"] for col in columns.values()])
        for op,cutter in zip(openings,cuts_list):
            if column_mass.intersection(cutter.intersection(before)).area>0:
                raise ValueError(f"{op['id']}: column occupies a door or window opening")
        after = after.difference(column_mass)
        before = before.union(column_mass)
        if after.is_empty or not before.is_valid:
            raise ValueError("No usable wall material or invalid column join")
    if not after.is_valid:
        raise ValueError("Wall geometry after openings is invalid")
    for o in openings:
        x, y = o["center"]; nx, ny = o["normal"]; depth = o["host_width"]/2 + 1
        probe = LineString([(x-nx*depth, y-ny*depth), (x+nx*depth, y+ny*depth)])
        if probe.intersection(after).length > EPS:
            raise ValueError(f"{o['id']}: material remains across the opening")
    flow_links = []
    for o in openings:
        if o["kind"] != "door":
            continue
        x, y = o["center"]; nx, ny = o["normal"]
        offset = o["host_width"]/2 + 1.0
        sides = []
        for sign in (-1, 1):
            pt = Point(x+sign*nx*offset, y+sign*ny*offset)
            match = [int(i)+1 for i in face_tree.query(pt, predicate="within")]
            sides.append(match[0] if len(match) == 1 else "outside_or_unresolved")
        flow_links.append({"door": o["id"], "candidate_sides": sides})
    # An exterior entrance is a source assertion, not inferred from geometry alone.
    # Walkability here only means a chain of modeled door gaps between centerline faces.
    access = None
    if "outside_access_doors" in data:
        entry_ids = data["outside_access_doors"]
        if not isinstance(entry_ids, list) or not entry_ids:
            raise ValueError("outside_access_doors must be a nonempty list when supplied")
        by_id = {link["door"]: link["candidate_sides"] for link in flow_links}
        if len(set(entry_ids)) != len(entry_ids) or any(x not in by_id for x in entry_ids):
            raise ValueError("outside_access_doors contains an unknown or duplicate door")
        adjacency = {i+1: set() for i in range(len(face_list))}
        for sides in by_id.values():
            if all(isinstance(x, int) for x in sides) and sides[0] != sides[1]:
                adjacency[sides[0]].add(sides[1])
                adjacency[sides[1]].add(sides[0])
        roots = set()
        for ident in entry_ids:
            sides = by_id[ident]
            inside = [x for x in sides if isinstance(x, int)]
            if len(inside) != 1 or "outside_or_unresolved" not in sides:
                raise ValueError(f"{ident}: supplied entrance does not have one modeled interior side")
            roots.add(inside[0])
        reached = set(roots)
        stack = list(roots)
        while stack:
            for nxt in adjacency[stack.pop()]:
                if nxt not in reached:
                    reached.add(nxt)
                    stack.append(nxt)
        access = {"source_asserted_entry_doors": entry_ids, "reachable_spaces": len(reached),
                  "unreachable_space_ids": sorted(set(adjacency)-reached)}
    labels = data.get("room_labels", [])
    for label in labels:
        require_evidence(label)
        p = Point(point(label["point"], "room label"))
        face_ids = face_tree.query(p, predicate="within")
        if len(face_ids)!=1 or before.contains(p):
            raise ValueError(f"{label['text']}: label is not inside a centerline space")
        if "display_point" in label:
            target = Point(point(label["display_point"],"label display point"))
            if not face_list[int(face_ids[0])].contains(target) or before.covers(target):
                raise ValueError(f"{label['text']}: label display point must be clear and in the same space")
    return {"walls":walls, "columns":columns, "wall_before":before, "wall_after":after, "corner_model":corner_model,
            "openings": openings, "spaces": faces, "labels": labels,
            "cuts": cuts, "dangles": dangles, "invalid": invalid, "flow_links": flow_links,
            "access": access, "numeric_nodes": numeric_nodes}


def polygons(geom):
    if isinstance(geom, Polygon):
        return [geom]
    if isinstance(geom, MultiPolygon):
        return list(geom.geoms)
    return [g for g in getattr(geom, "geoms", []) if isinstance(g, Polygon)]


def seed_points(data):
    """Legacy labels are annotations unless the input opts into using them as seeds."""
    use_labels = data.get("labels_as_seeds", False)
    if type(use_labels) is not bool or (use_labels and "room_seeds" in data):
        raise ValueError("Choose room_seeds OR labels_as_seeds=true")
    if "room_seeds" in data:
        source, raw = "room_seeds", data["room_seeds"]
    else:
        source = "labels_as_seeds" if use_labels else "labels_only"
        raw = data.get("room_labels", [])
    if not isinstance(raw, list) or (source != "labels_only" and not raw):
        raise ValueError("Set a nonempty list of room seeds")
    rows, names = [], set()
    for item in raw:
        require_evidence(item)
        if data["purpose"] == "field_review" and item["evidence"] == "demo":
            raise ValueError("Demo seeds cannot verify field-review data")
        if source == "room_seeds":
            name = str(item.get("id", "")).strip()
            if not name or name in names or item["id"] is None:
                raise ValueError(f"Missing or duplicate seed id: {name}")
            names.add(name)
        else:
            name = str(item["text"])
        rows.append((name, point(item["point"], name)))
    return source, rows


def require_flat_structure(doc):
    """Inspect reachable INSERT definitions before measuring flat modelspace material.

    A wall or column in a block can fill a real opening while the top-level
    outline is unchanged. Do not infer transformed solids or read external files.
    Only the known top-level opening symbols are checked separately as blocks.
    """
    solids = {"A-WALL","A-COLS"}
    symbols = {"A-DOOR","A-WINDOW"}
    # A symbol used inside a wrapper must not inherit its top-level exemption.
    checked = set()
    for root in doc.modelspace().query("INSERT"):
        pending = [(root,True,False)]
        path = {}
        while pending:
            inst,top,leaving = pending.pop()
            name = inst.dxf.name
            key = name.upper()
            opening = top and (inst.dxf.layer.upper() in symbols or inst.has_xdata("WB_OPENING")
                               or key.startswith(("DOOR_","WINDOW_")))
            token = (key,opening)
            if leaving:
                checked.add(token)
                del path[key]
                continue
            if key in path:
                raise ValueError(f"INSERT {root.dxf.handle}: circular block reference at {name}")
            if token in checked:
                continue
            block = doc.blocks.get(name)
            if block is None or block.block.is_xref or block.block.is_xref_overlay:
                raise ValueError(f"INSERT {root.dxf.handle}: unresolved or external block {name}, inspect separately")
            path[key] = name
            pending.append((inst,top,True))
            for item in block:
                layer = item.dxf.layer.upper()
                if layer in solids or (not opening and (layer in symbols or item.has_xdata("WB_OPENING"))):
                    chain = " > ".join(path.values())
                    raise ValueError(f"INSERT {root.dxf.handle} ({chain}): nested {layer} "
                                     f"{item.dxftype()} {item.dxf.handle}, check block before room measurements")
                if item.dxftype()=="INSERT":
                    pending.append((item,False,False))


def wall_from_dxf(reopened):
    """Read actual flat straight rings. Reject unsupported planes and duplicate outlines."""
    from shapely import symmetric_difference
    if reopened.units != units.MM:
        raise ValueError("DXF is not in mm")
    require_flat_structure(reopened)
    rings = []
    for e in reopened.modelspace().query('*[layer=="A-WALL"]i'):
        if e.dxftype() != "LWPOLYLINE" or not e.closed or e.has_arc:
            raise ValueError(f"A-WALL {e.dxf.handle}: expected closed straight wall outline")
        if (e.dxf.elevation or e.dxf.thickness or e.has_width or tuple(e.dxf.extrusion) != (0, 0, 1)):
            raise ValueError(f"A-WALL {e.dxf.handle}: expected flat zero-width WCS outline at Z=0")
        ring = Polygon(e.get_points("xy"))
        if not ring.is_valid or not ring.area:
            raise ValueError(f"Invalid wall outline {e.dxf.handle}")
        rings.append(ring)
    if not rings:
        raise ValueError("No wall outlines in DXF")
    index = STRtree(rings)
    for i, q in enumerate(rings):
        for j in index.query(q, predicate="intersects"):
            if i < j and (q.overlaps(rings[j]) or q.boundary.intersection(rings[j].boundary).length):
                raise ValueError(f"A-WALL: overlapping or duplicate outlines {i+1} and {j+1}")
    # Parity preserves inner courtyards and islands regardless of ring winding.
    while len(rings) > 1:
        rings = [symmetric_difference(a,b) for a,b in zip(rings[::2],rings[1::2])] + (rings[-1:] if len(rings)%2 else [])
    return rings[0]


def corner_review(room):
    """A rotated rectangle still has four right turns. Do not straighten or simplify it."""
    angles, count = [], 0
    for ring in [room.exterior, *room.interiors]:
        coords = comparison_points(ring, numeric_limit(room))
        if len(coords)<3:
            raise ValueError("Indeterminate corner geometry at numeric resolution")
        for i, (x,y) in enumerate(coords):
            x0,y0 = coords[i-1]
            x1,y1 = coords[(i+1)%len(coords)]
            a = math.degrees(math.atan2(y-y0,x-x0))
            b = math.degrees(math.atan2(y1-y,x1-x))
            turn = abs((b-a+180)%360-180)
            if turn <= 1e-8:
                continue
            count += 1
            if abs(turn-90)>1e-8:
                angles.append({"at_mm":[x,y],"turn_deg":turn,"deviation_deg":abs(turn-90)})
    return {"rectangular":not room.interiors and count==4 and not angles, "turns":count,
            "non_right_turns":angles,"orthogonal_corners":not angles}


def difference_summary(geom):
    parts = [q for q in polygons(geom) if not q.is_empty]
    return {"area_mm2":geom.area, "parts":len(parts),
            "largest_bounds_mm":[list(p.bounds) for p in sorted(parts,key=lambda p:-p.area)[:8]]}


def numeric_limit(geometry):
    """DXF decimal round trip allowance only, never an engineering repair tolerance."""
    magnitude = max(1.0, *(abs(v) for v in geometry.bounds))
    return min(EXACT, 32 * math.ulp(magnitude))


def all_rings(g):
    for p in polygons(g):
        yield p.exterior
        yield from p.interiors


def comparison_points(ring, limit):
    # AutoCAD DXFOUT may omit adjacent vertices that represent the same point
    # within decimal serialization noise. Never write these comparison points.
    pts = []
    for xy in list(ring.coords)[:-1]:
        if not pts or math.dist(pts[-1],xy)>limit:
            pts.append(xy)
    if len(pts)>1 and math.dist(pts[0],pts[-1])<=limit:
        pts.pop()
    return pts


def subdivided_roundoff(src,dst,start,step,limit):
    """Keep every source vertex. Extra readback vertices must follow that same segment in order."""
    n,m = len(src),len(dst)
    used = 0
    worst = math.dist(src[0],dst[start])
    for k,a in enumerate(src):
        b = src[(k+1)%n]
        length = math.dist(a,b)
        if length<=limit:
            return None
        ux,uy = (b[0]-a[0])/length,(b[1]-a[1])/length
        previous = 0.
        while used<m:
            used += 1
            xy = dst[(start+step*used)%m]
            err = math.dist(xy,b)
            if err<=limit:
                worst = max(worst,err)
                break
            x,y = xy[0]-a[0],xy[1]-a[1]
            at,off = x*ux+y*uy,abs(x*uy-y*ux)
            if off>limit or at<=previous or at>=length:
                return None
            previous = at
            worst = max(worst,off)
        else:
            return None
    return worst if used==m else None


def contour_roundoff(expected, actual, limit):
    """Match every ring and original vertex, allowing cyclic shifts, reversal and subdivisions."""
    if sorted(len(p.interiors) for p in polygons(expected)) != sorted(len(p.interiors) for p in polygons(actual)):
        return None
    targets = list(all_rings(actual))
    tree = STRtree(targets)
    used, worst = set(), 0.0
    for ring in all_rings(expected):
        src = comparison_points(ring, limit)
        n = len(src)
        if n<3:
            return None
        x,y = src[0]
        from shapely.geometry import box
        match = None
        for j in tree.query(box(x-limit,y-limit,x+limit,y+limit)):
            if j in used:
                continue
            dst = comparison_points(targets[j], limit)
            if len(dst)<n:
                continue
            for start, xy in enumerate(dst):
                if math.dist(xy, src[0])>limit:
                    continue
                for step in (1,-1):
                    if len(dst)==n:
                        dist = max(math.dist(src[k], dst[(start+step*k)%n]) for k in range(n))
                    else:
                        dist = subdivided_roundoff(src,dst,start,step,limit)
                    if dist is not None and dist<=limit:
                        match = (j, dist)
                        break
                if match:
                    break
            if match:
                break
        if not match:
            return None
        used.add(match[0])
        worst = max(worst, match[1])
    return worst if len(used)==len(targets) else None


def jamb_chain(a,b,locations,limit):
    """Follow a single ring, permitting subdivisions but no excursion or backtracking."""
    length = math.dist(a,b)
    if length<=limit:
        return None
    ux,uy = (b[0]-a[0])/length,(b[1]-a[1])/length
    for ring,start in locations.get(a,()):
        for step in (1,-1):
            path = [a]
            at = 0.
            for k in range(1,len(ring)):
                xy = ring[(start+step*k)%len(ring)]
                if xy==b:
                    return [*path,b]
                x,y = xy[0]-a[0],xy[1]-a[1]
                s = x*ux+y*uy
                if abs(x*uy-y*ux)>limit or s<=at or s>=length:
                    break
                path.append(xy)
                at = s
    return None


def cap_actual_openings(actual, openings, limit, failures=None):
    """Bridge only an unobstructed aperture with two complete, physically continuous jambs."""
    if not openings:
        return actual, [], []
    if failures is None:
        failures = {}
    locations = {}
    for q in all_rings(actual):
        ring = list(q.coords)[:-1]
        for i,pt in enumerate(ring):
            locations.setdefault(pt,[]).append((ring,i))
    vertices = [Point(xy) for xy in locations]
    tree = STRtree(vertices)
    caps, verified, unavailable = [], [], []
    for op in openings:
        cx,cy = op["center"]
        tx,ty = op["tangent"]
        nx,ny = op["normal"]
        hw,hd = op["width"]/2, op["host_width"]/2
        corners = []
        for side, face in ((-1,-1),(-1,1),(1,1),(1,-1)):
            probe = Point(cx+side*hw*tx+face*hd*nx, cy+side*hw*ty+face*hd*ny)
            hit = vertices[int(tree.nearest(probe))]
            if probe.distance(hit)>limit:
                break
            corners.append(hit.coords[0])
        reason = None
        if len(set(corners))!=4:
            reason = "missing_jamb_corner"
        else:
            left = jamb_chain(corners[0],corners[1],locations,limit)
            right = jamb_chain(corners[2],corners[3],locations,limit)
            if not left or not right:
                reason = "discontinuous_or_bent_jamb"
            else:
                # Use the measured vertices along both sides, including any subdivisions.
                cap = Polygon(left+right)
                if not cap.is_valid or not cap.area:
                    reason = "invalid_opening_outline"
                elif not cap.relate_pattern(actual,"F********"):
                    reason = "material_inside_aperture"
        if reason:
            failures[op["id"]] = reason
            unavailable.append(op["id"])
            continue
        caps.append(cap)
        verified.append({"id":op["id"], "corners_mm":corners,
                         "jamb_segments":[len(left)-1,len(right)-1],
                         "clear_widths_mm":[math.dist(corners[0],corners[3]),
                                            math.dist(corners[1],corners[2])]})
    return unary_union([actual,*caps]), verified, unavailable


def line_pieces(geometry):
    if geometry.is_empty:
        return
    if geometry.geom_type == "LineString":
        yield geometry
    else:
        for part in getattr(geometry, "geoms", []):
            yield from line_pieces(part)


def exposed_ranges(boundary, axis, width, i, hidden=()):
    """Intervals where BOTH wall faces are exposed in the planned cut geometry."""
    def xy(v,t):
        return (v,t) if i==0 else (t,v)
    a,b = axis.coords
    lo,hi = sorted((a[1-i],b[1-i]))
    def visible(sign):
        face = a[i] + sign*width/2
        line = LineString([xy(face,lo),xy(face,hi)])
        spans = []
        for piece in line_pieces(boundary.intersection(line)):
            bounds = piece.bounds
            spans.append(LineString([(bounds[1-i],0),(bounds[3-i],0)]))
        return unary_union(spans)
    common = visible(-1).intersection(visible(1))
    if hidden:
        covered = [LineString([(col.bounds[1-i],0),(col.bounds[3-i],0)]) for col in hidden]
        common = common.difference(unary_union(covered))
    intervals = []
    for lo,hi in sorted((q.bounds[0],q.bounds[2]) for q in line_pieces(common)):
        if intervals and intervals[-1][1]==lo:
            intervals[-1] = (intervals[-1][0],hi)
        else:
            intervals.append((lo,hi))
    return [(a,b) for a,b in intervals if b-a>EXACT]


def review_runs(data, model, material, limit):
    """Compare member faces with a fixed documented datum; do not align to another member."""
    groups, errors, names = [], [], set()
    rules = data.get("wall_runs", [])
    if not isinstance(rules,list):
        raise ValueError("wall_runs must be a list")
    if not rules:
        return groups,errors
    boundary = model["wall_after"].boundary
    ext = material.bounds
    for rule in rules:
        keys = {"id","members","coord","feature","value_mm","tolerance_mm","ref"}
        if not isinstance(rule,dict) or set(rule)!=keys:
            raise ValueError(f"Wall run needs exactly these fields: {sorted(keys)}")
        ident = str(rule["id"]).strip()
        members = rule["members"]
        value,tol = rule["value_mm"],rule["tolerance_mm"]
        if (not ident or ident in names or not isinstance(members,list) or len(members)<2
                or len(set(str(m) for m in members))!=len(members)
                or rule["coord"] not in ("x","y") or rule["feature"] not in ("axis","min_face","max_face")
                or not isinstance(rule["ref"],str) or not rule["ref"].strip()
                or any(type(z) not in (float,int) or not math.isfinite(z) for z in (value,tol)) or tol<0):
            raise ValueError(f"{ident}: invalid long-wall reference, members or tolerance")
        names.add(ident)
        i = "xy".index(rule["coord"])
        group = {"control":rule,"measurements":[]}
        groups.append(group)
        def xy(v,t):
            return (v,t) if i==0 else (t,v)
        for key in members:
            wid = str(key)
            wall = model["walls"].get(wid)
            if wall is None:
                raise ValueError(f"{ident}: missing member {wid}")
            row = {"wall":wid,"samples":[]}
            group["measurements"].append(row)
            if wall["a"][i]!=wall["b"][i]:
                errors.append(f"{ident}/{wid}: not on the specified grid direction; check source, do not straighten")
                continue
            hidden = [c["solid"] for c in model["columns"].values() if c["solid"].intersects(wall["solid"])]
            spans = exposed_ranges(boundary,wall["axis"],wall["width"],i,hidden)
            row["exposed_ranges_mm"] = spans
            if not spans:
                errors.append(f"{ident}/{wid}: no two exposed faces available for measurement")
                continue
            center = wall["a"][i]
            for lo,hi in spans:
                for fraction in (0.25,0.5,0.75):
                    t = lo+(hi-lo)*fraction
                    cross = LineString([xy(ext[i]-1,t),xy(ext[i+2]+1,t)])
                    at = Point(xy(center,t))
                    visible = [seg for seg in line_pieces(material.intersection(cross)) if seg.contains(at)]
                    if len(visible)!=1:
                        errors.append(f"{ident}/{wid}: no unique wall section at {t:g} mm")
                        continue
                    bounds = visible[0].bounds
                    lower,upper = bounds[i],bounds[i+2]
                    measured = {"axis":(lower+upper)/2,"min_face":lower,"max_face":upper}[rule["feature"]]
                    row["samples"].append({"station_mm":t,"faces_mm":[lower,upper],"value_mm":measured,
                                           "delta_mm":measured-value,"thickness_mm":upper-lower})
            if row["samples"]:
                worst = max(row["samples"],key=lambda z:abs(z["delta_mm"]))
                row["max_abs_delta_mm"] = abs(worst["delta_mm"])
                if row["max_abs_delta_mm"]>tol+limit:
                    errors.append(f"{ident}/{wid}: {rule['feature']} at {worst['station_mm']:g} mm "
                                  f"deviates {worst['delta_mm']:+.9g} mm, tolerance {tol:g} mm")
                if any(abs(z["thickness_mm"]-wall["width"])>limit for z in row["samples"]):
                    errors.append(f"{ident}/{wid}: measured wall thickness differs from declared thickness")
    return groups,errors


def opening_symbol(op):
    width = op["width"]
    token = repr(width).replace(".", "_").replace("+", "P").replace("-", "M")
    if op["kind"]=="window":
        token += "_" + repr(op["host_width"]).replace(".", "_").replace("+", "P").replace("-", "M")
    return f"{op['kind'].upper()}_{token}_{op['swing'] or 'NA'}"


def angle_error(a,b):
    return abs((a-b+180.0)%360.0-180.0)


def model_layer_states(doc):
    """Modelspace layer settings only. Ignore unused layers and paper-space viewports."""
    controlled = {"A-WALL","A-COLS","A-DOOR","A-WINDOW","A-ANNO","A-NOTE"}
    counts,hidden = Counter(),Counter()
    for e in doc.modelspace():
        key = e.dxf.layer.upper()
        if key in controlled:
            counts[key] += 1
            if e.dxf.invisible:
                hidden[key] += 1
    result = {}
    for key in sorted(counts):
        layer = doc.layers.get(key) if key in doc.layers else None
        result[key] = {"model_entities":counts[key],"hidden_entities":hidden[key],
                       "present":layer is not None,
                       "off":layer.is_off() if layer is not None else None,
                       "frozen":layer.is_frozen() if layer is not None else None,
                       "plot_enabled":bool(layer.dxf.plot) if layer is not None else None}
    return result


def visible_layer(doc, name):
    if name not in doc.layers:
        return False
    layer = doc.layers.get(name)
    return not (layer.is_off() or layer.is_frozen())


def symbol_definition(doc, insert, op, expected_layer, limit):
    """Check block contents in local coordinates, independent of the INSERT transform."""
    block = doc.blocks.get(insert.dxf.name)
    if block is None:
        return ["missing block definition"]
    problems = []
    if math.dist(block.block.dxf.base_point, (0,0,0))>limit:
        problems.append("nonzero block origin")
    width = op["width"]
    door = op["kind"]=="door"
    if door:
        side = 1 if op["swing"]=="left" else -1
        expected = [((0,0,0),(0,side*width,0))]
    else:
        g = min(25.0, op["host_width"]/4)
        expected = [((0,y,0),(width,y,0)) for y in (-g,g)] + [((x,-g,0),(x,g,0)) for x in (0,width)]
    arcs = []
    for item in block:
        if item.dxftype() not in {"LINE","ARC"}:
            problems.append(f"unexpected {item.dxftype()} in block")
            continue
        attr = item.dxf
        if (attr.layer.upper()!=expected_layer or attr.invisible or attr.thickness
                or tuple(attr.extrusion)!=(0,0,1)):
            problems.append("hidden, nonplanar or wrong-layer block component")
        if item.dxftype()=="ARC":
            arcs.append(item)
            continue
        for k,(a,b) in enumerate(expected):
            if any(math.dist(attr.start,p)<=limit and math.dist(attr.end,q)<=limit for p,q in ((a,b),(b,a))):
                expected.pop(k)
                break
        else:
            problems.append("unexpected line in block")
    if expected:
        problems.append("missing or displaced leaf or glazing line")
    if len(arcs)!=int(door):
        problems.append("wrong number of swing arcs")
    elif door:
        arc = arcs[0].dxf
        # DXF arcs travel counterclockwise. A right swing ends on the closed leaf.
        start,end = (0,90) if side==1 else (270,0)
        if (math.dist(arc.center,(0,0,0))>limit or abs(arc.radius-width)>limit
                or angle_error(arc.start_angle,start)>1e-9 or angle_error(arc.end_angle,end)>1e-9):
            problems.append("swing center, radius or direction differs")
    return list(dict.fromkeys(problems))


def review_symbols(doc, openings, limit):
    """Identify by persistent opening/host tags; old exports require one unique insert at each start."""
    layers = {"A-DOOR","A-WINDOW"}
    tagged = "WB_OPENING" in doc.appids
    by_id, extras, issues = {}, [], []
    mode = "opening_id" if tagged else "legacy_geometry"
    for e in doc.modelspace():
        attr = e.dxf
        has_id = e.has_xdata("WB_OPENING")
        if attr.layer.upper() in {"A-WALL","A-COLS"} and (attr.invisible or not visible_layer(doc,attr.layer)):
            issues.append(f"{attr.handle}: hidden wall or column")
        if e.dxftype()!="INSERT":
            if attr.layer.upper() in layers or has_id:
                issues.append(f"{attr.handle}: expected opening INSERT, found {e.dxftype()}")
            continue
        if not (has_id or attr.layer.upper() in layers or attr.name.upper().startswith(("DOOR_","WINDOW_"))):
            continue
        if has_id:
            tags = e.get_xdata("WB_OPENING")
            if len(tags)!=2 or any(t.code!=1000 for t in tags) or tags[0].value in by_id:
                issues.append(f"{attr.handle}: missing or duplicate opening identity")
                continue
            by_id[tags[0].value] = (e,tags[1].value)
        elif tagged:
            issues.append(f"{attr.handle}: untagged opening INSERT")
        else:
            extras.append(e)
    rows = []
    for op in openings:
        name = op["id"]
        problems = []
        start = (*op["start"],0.0)
        if tagged:
            inst,wall = by_id.pop(name,(None,None))
            if inst is not None and wall!=op["wall"]:
                problems.append(f"host tag {wall} differs from {op['wall']}")
        else:
            indices = [i for i,e in enumerate(extras) if math.dist(e.dxf.insert,start)<=limit]
            inst = extras.pop(indices[0]) if len(indices)==1 else None
        if inst is None:
            issues.append(f"{name}: missing or ambiguous opening INSERT")
            rows.append({"id":name,"status":"missing_or_ambiguous"})
            continue
        attr = inst.dxf
        layer = "A-DOOR" if op["kind"]=="door" else "A-WINDOW"
        scales = [attr.xscale,attr.yscale,attr.zscale]
        rot = math.degrees(math.atan2(op["tangent"][1],op["tangent"][0]))
        rotation_error = angle_error(attr.rotation,rot)
        shift = math.dist(attr.insert,start)
        if shift>limit:
            problems.append(f"insert moved {shift:.9g} mm")
        if rotation_error>1e-9:
            problems.append(f"insert rotation differs by {rotation_error:.9g} degrees")
        if any(abs(s-1)>1e-12 for s in scales):
            problems.append("non-unit or reflected scale")
        if (attr.row_count!=1 or attr.column_count!=1 or tuple(attr.extrusion)!=(0,0,1)
                or inst.attribs):
            problems.append("unexpected array, extrusion or attached attributes")
        if attr.name.upper()!=opening_symbol(op).upper():
            problems.append("wrong block reference")
        if attr.layer.upper()!=layer or attr.invisible or not visible_layer(doc,layer):
            problems.append("hidden or wrong opening layer")
        problems.extend(symbol_definition(doc,inst,op,layer,limit))
        radius = None
        if op["kind"]=="door" and not problems:
            radius = next(q.dxf.radius for q in doc.blocks.get(attr.name) if q.dxftype()=="ARC")
        issues.extend(f"{name}: {p}" for p in problems)
        rows.append({"id":name,"wall":op["wall"],"method":mode,"block":attr.name,"layer":attr.layer,
                     "insert_mm":list(attr.insert),"shift_mm":shift,"rotation_deg":attr.rotation,
                     "rotation_error_deg":rotation_error,"scale":scales,"leaf_radius_mm":radius,
                     "status":"review_required" if problems else "checked","issues":problems})
    issues.extend(f"{name}: extra tagged opening INSERT" for name in by_id)
    issues.extend(f"{e.dxf.handle}: extra unmatched opening INSERT" for e in extras)
    return rows,issues


def opening_relationships(data, model, caps, rooms, exterior, groups, strict, limit, symbols):
    """Match full jamb-to-jamb spans to physical voids. The wall start-to-end direction defines left."""
    if not model["openings"]:
        return [],None,[]
    outside = "$outside"
    voids = [*rooms,*exterior]
    tree = STRtree(voids)
    checked = {q["id"] for q in symbols if q["status"]=="checked"}
    count = Counter(k for group in groups for k in group)
    names = {i+1:g[0] for i,g in enumerate(groups)
             if strict and len(g)==1 and count[g[0]]==1 and g[0]!=outside}
    names[outside] = outside
    issues,rows = [],[]
    by_id = {cap["id"]:cap for cap in caps}
    entries = data.get("outside_access_doors",[])
    roots = set()
    graph = {i+1:set() for i in range(len(rooms))}
    complete_graph = True
    for raw,op in zip(data["openings"],model["openings"]):
        oid = op["id"]
        door = op["kind"]=="door"
        record = {"id":oid, "kind":op["kind"], "wall":op["wall"], "sides":{},
                  "symbol_checked":oid in checked,"reference_status":"unasserted"}
        rows.append(record)
        if oid not in by_id:
            record["reference_status"] = "uncapped"
            if door:
                complete_graph = False
            continue
        p = by_id[oid]["corners_mm"]
        targets = {}
        for side,ends in (("right",(p[0],p[3])),("left",(p[1],p[2]))):
            span = LineString(ends)
            matches = []
            covered = 0.0
            for j in tree.query(span):
                contact = span.intersection(voids[j].boundary).length
                covered += contact
                if contact>limit and abs(contact-span.length)<=limit:
                    matches.append(int(j)+1 if j<len(rooms) else outside)
            key = matches[0] if len(matches)==1 and abs(covered-span.length)<=limit else None
            targets[side] = key
            record["sides"][side] = {"space":key,"seed_or_outside":names.get(key),
                                     "span_mm":span.length,"contact_mm":covered}
            if key is None:
                issues.append(f"{oid}: {side} edge does not border one clear region across its full width")
        right,left = targets["right"],targets["left"]
        if right==left and (strict or data.get("expected_spaces") is not None):
            issues.append(f"{oid}: both edges meet the same region; review leakage or open boundary")
        if door:
            leaf_side = "left" if op["swing"]=="left" else "right"
            record["leaf_side_from_input"] = leaf_side
            record["leaf_target"] = names.get(targets[leaf_side])
            if None in (right,left) or right==left:
                complete_graph = False
            elif outside not in (right,left):
                graph[right].add(left)
                graph[left].add(right)
            if oid in entries:
                if outside in (right,left) and right!=left and None not in (right,left):
                    roots.add(left if right==outside else right)
                else:
                    complete_graph = False
                    issues.append(f"{oid}: stated entrance lacks one exterior and one clear interior edge")
        if "adjacency" in raw:
            rule = raw["adjacency"]
            required = {"left","right","ref"}
            allowed = required|({"opens_into"} if door else set())
            if (not isinstance(rule,dict) or not required<=set(rule)<=allowed
                    or any(not isinstance(v,str) or not v.strip() for v in rule.values())
                    or rule["left"]==rule["right"] or rule.get("opens_into",rule["left"]) not in (rule["left"],rule["right"])):
                raise ValueError(f"{oid}: invalid adjacency reference")
            record["assertion"] = rule
            differences = [side for side in ("right","left") if rule[side]!=names.get(targets[side])]
            if "opens_into" in rule and rule["opens_into"]!=record["leaf_target"]:
                differences.append("opens_into")
            if not strict or outside in count:
                differences.append("distinct confirmed seed IDs required; $outside is reserved")
            record["reference_status"] = "conflict" if differences else "matches"
            if differences:
                issues.append(f"{oid}: adjacency conflict at {', '.join(differences)} ({rule['ref']})")
    access = None
    if entries:
        found,queue = set(roots),list(roots)
        while queue:
            here = queue.pop()
            for other in graph[here]-found:
                found.add(other)
                queue.append(other)
        access = {"entry_ids":entries,"all_door_edges_resolved":complete_graph,
                  "reachable_count":len(found),"unreachable_spaces":sorted(set(graph)-found),
                  "reachable_seeds":sorted(names[n] for n in found if n in names),
                  "unreachable_seeds":sorted(names[n] for n in set(graph)-found if n in names)}
    return rows,access,issues


def sweep_pair_point(one, two):
    """Return a witness shared by two open quarter disks, without tessellating the arcs."""
    a,b = one["hinge"],two["hinge"]
    ra,rb = one["radius"]-one["epsilon"],two["radius"]-two["epsilon"]
    if math.dist(a,b)>=ra+rb:
        return None
    patch = one["quadrant"].intersection(two["quadrant"])
    if not patch.area or patch.geom_type!="Polygon":
        return None
    # This point is inside both disks. If outside the convex clipped quadrants,
    # any path to a shared interior point must cross one of the clipping edges.
    mid = [a[i]+(b[i]-a[i])*ra/(ra+rb) for i in (0,1)]
    if patch.covers(Point(mid)):
        return mid
    coords = list(patch.exterior.coords)
    for p,q in zip(coords,coords[1:]):
        length = math.dist(p,q)
        if not length:
            continue
        ux,uy = (q[0]-p[0])/length,(q[1]-p[1])/length
        lo,hi = 0.0,length
        for center,radius in ((a,ra),(b,rb)):
            vx,vy = center[0]-p[0],center[1]-p[1]
            d = abs(vx*uy-vy*ux)
            if d>=radius:
                hi = lo
                break
            offset = vx*ux+vy*uy
            reach = math.sqrt((radius-d)*(radius+d))
            lo,hi = max(lo,offset-reach),min(hi,offset+reach)
        if hi>lo:
            t = (hi+lo)/2
            return [p[0]+t*ux,p[1]+t*uy]
    return None


def sweep_interference(sweep, material):
    """Check positive penetration of the zero-thickness quarter turn. Tangency is not penetration."""
    from shapely.ops import nearest_points
    hinge = Point(sweep["hinge"])
    radius,eps = sweep["radius"],sweep["epsilon"]
    clipped = material.intersection(sweep["quadrant"])
    hits = []
    for part in polygons(clipped):
        if part.is_empty or part.area<=eps**2:
            continue
        near = hinge.distance(part)
        if near>=radius-eps:
            continue
        far = max(math.dist(sweep["hinge"],q) for q in part.exterior.coords)
        hits.append((near,far,part))
    if not hits:
        return None
    near,_,piece = min(hits,key=lambda item:item[0])
    witness = nearest_points(hinge,piece)[1]
    # Ignore coincident jamb edges and isolated tangencies of the fully open leaf.
    inner = material.intersection(sweep["leaf"].envelope.buffer(eps*8))
    opened = sweep["leaf"].intersection(inner.buffer(-eps)).length>eps
    return {"closest_mm":list(witness.coords[0]),"radius_at_contact_mm":near,
            "open_leaf_intersects":opened,"tip_arc_crosses":any(far>radius+eps for _,far,_ in hits)}


def review_sweeps(openings, symbols, wall, columns, reopened, limit):
    """Use only directly verified symbols on a reopened plan; keep aperture-only reachability separate."""
    actual = {r["id"]:r for r in symbols}
    rows,problems,blocked,pairs,sweeps = [],[],[],[],[]
    obstacles = [("A-WALL",q) for q in polygons(wall)] + list(columns.items())
    index = STRtree([q for _,q in obstacles])
    for op in openings:
        if op["kind"]!="door":
            continue
        oid = op["id"]
        row = {"id":oid,"interferences":[]}
        rows.append(row)
        if reopened:
            record = actual.get(oid,{})
            if record.get("status")!="checked":
                row["status"] = "symbol_unverified"
                continue
            hinge = tuple(record["insert_mm"][:2])
            angle = math.radians(record["rotation_deg"])
            tx,ty = math.cos(angle),math.sin(angle)
            radius = record["leaf_radius_mm"]
        else:
            hinge = op["start"]
            tx,ty = op["tangent"]
            radius = op["width"]
        sign = 1 if op["swing"]=="left" else -1
        nx,ny = -ty*sign,tx*sign
        def xy(u,v):
            return (hinge[0]+tx*u+nx*v,hinge[1]+ty*u+ny*v)
        # Small computational exclusion at the hinge and jamb, never a clearance allowance.
        eps = max(limit,32*math.ulp(max(radius,abs(hinge[0]),abs(hinge[1]),1.0)))
        if radius<=2*eps:
            problems.append(f"{oid}: door width below numerical resolution")
            row["status"] = "unresolved"
            continue
        end = 2*radius
        quadrant = Polygon([xy(eps,eps),xy(end,eps),xy(end,end),xy(eps,end)])
        leaf = LineString([hinge,xy(0,radius)])
        sweep = {"id":oid,"quadrant":quadrant,"leaf":leaf,"hinge":hinge,"radius":radius,"epsilon":eps}
        sweeps.append(sweep)
        row.update(hinge_mm=hinge,open_tip_mm=xy(0,radius),radius_mm=radius,numeric_limit_mm=eps)
        for j in sorted(index.query(quadrant)):
            ident,shape = obstacles[j]
            impact = sweep_interference(sweep,shape)
            if impact:
                row["interferences"].append({"obstacle":ident,**impact})
        if row["interferences"]:
            blocked.append(oid)
            names = sorted({i["obstacle"] for i in row["interferences"]})
            problems.append(f"{oid}: door sweep enters {', '.join(names)}; review hinge and clear space")
            row["status"] = "intrusion"
        else:
            row["status"] = "no_material_intrusion_detected"
    tree = STRtree([s["quadrant"] for s in sweeps])
    for i,one in enumerate(sweeps):
        for j in sorted(tree.query(one["quadrant"])):
            if j<=i:
                continue
            two = sweeps[j]
            pt = sweep_pair_point(one,two)
            if pt is not None:
                pairs.append({"doors":[one["id"],two["id"]],"shared_point_mm":pt})
    return {"checked_from":"verified_insert" if reopened else "model",
            "scope":"Ideal 90-degree line leaf; no hardware, thickness or clearance assumptions",
            "doors":rows,"material_intrusions":blocked,"simultaneous_use_review":pairs}, problems


def parallel_end_pairs(model, limit):
    """Look only across a shared end section, never infer that nearby parallel walls should move."""
    from shapely.geometry import box
    ends = []
    for wid,w in model["walls"].items():
        a,b = w["a"],w["b"]
        length = w["axis"].length
        dx,dy = (b[0]-a[0])/length,(b[1]-a[1])/length
        ends.extend([(wid,a,(dx,dy)),(wid,b,(-dx,-dy))])
    tree = STRtree([Point(p) for _,p,_ in ends])
    widest = max(w["width"] for w in model["walls"].values())
    for i,(wid,p,u) in enumerate(ends):
        a = model["walls"][wid]
        radius = (a["width"]+widest)/2
        x,y = p
        for j in sorted(tree.query(box(x-radius,y-radius,x+radius,y+radius))):
            if j<=i:
                continue
            other,q,v = ends[j]
            if wid==other or u[0]*v[0]+u[1]*v[1]>=0:
                continue
            b = model["walls"][other]
            span = min(a["axis"].length,b["axis"].length)
            if abs(u[0]*v[1]-u[1]*v[0])*span>limit:
                continue
            if abs((q[0]-x)*u[0]+(q[1]-y)*u[1])>limit:
                continue
            if math.dist(p,q)>=(a["width"]+b["width"])/2-limit:
                continue
            # Canonical forward direction, independent of drawing order or reversed segments.
            main = 0 if abs(u[0])+limit/span>=abs(u[1]) else 1
            first,second = ((wid,p),(other,q)) if u[main]<0 else ((other,q),(wid,p))
            t = u if u[main]>0 else (-u[0],-u[1])
            n = (-t[1],t[0]) if main==0 else (t[1],-t[0])
            yield first,second,t,n


def unmasked_stations(wid, wall, joint, direction, solids, solid_index, openings, limit):
    """Mask other solids and actual cut positions in the member's own coordinate frame."""
    from shapely import get_coordinates
    def station(p):
        return (p[0]-joint[0])*direction[0]+(p[1]-joint[1])*direction[1]
    blocked = []
    for j in solid_index.query(wall["solid"],predicate="intersects"):
        key,shape = solids[j]
        if key==wid:
            continue
        coords = get_coordinates(wall["solid"].intersection(shape))
        if len(coords):
            bounds = [station(p) for p in coords]
            blocked.append((min(bounds),max(bounds)))
    for op in openings:
        s = station(op["center"])
        blocked.append((s-op["width"]/2,s+op["width"]/2))
    length = wall["axis"].length
    cursor = 0.0
    spans = []
    for lo,hi in sorted(blocked):
        if lo>cursor+limit:
            spans.append((cursor,min(lo,length)))
        cursor = max(cursor,hi)
        if cursor>=length-limit:
            break
    if length-cursor>limit:
        spans.append((cursor,length))
    for lo,hi in spans:
        if hi-lo>limit:
            for fraction in (0.25,0.50,0.75):
                yield lo+(hi-lo)*fraction


def continuity_review(data, model, material, limit):
    """Nonbinding end-to-end checks. Neither axis nor face is assumed to be the required datum."""
    pairs = list(parallel_end_pairs(model,limit))
    if not pairs:
        return []
    walls = model["walls"]
    solids = [(k,w["solid"]) for k,w in walls.items()]
    solids.extend((None,c["solid"]) for c in model["columns"].values())
    tree = STRtree([q for _,q in solids])
    by_wall = {}
    for op in model["openings"]:
        by_wall.setdefault(op["wall"],[]).append(op)
    reports = []
    for (a,p),(b,q),t,n in pairs:
        declared = [rule["id"] for rule in data.get("wall_runs",[])
                    if {a,b}<=set(str(m) for m in rule["members"])]
        row = {"members":[a,b],"endpoints_mm":[p,q],"tangent":t,"positive_normal":n,
               "declared_controls":declared,"profiles":[],"classification":"unmeasured",
               "requires_review":True}
        reports.append(row)
        for wid,end,sign in ((a,p,-1),(b,q,1)):
            w = walls[wid]
            direction = (sign*t[0],sign*t[1])
            profile = {"wall":wid,"sections":[],"unresolved_at_mm":[]}
            row["profiles"].append(profile)
            offsets = []
            for s in unmasked_stations(wid,w,end,direction,solids,tree,by_wall.get(wid,[]),limit):
                x,y = end[0]+s*direction[0],end[1]+s*direction[1]
                x0,y0,x1,y1 = material.bounds
                extent = math.hypot(max(abs(x-x0),abs(x-x1)),max(abs(y-y0),abs(y-y1)))+1
                line = LineString([(x-n[0]*extent,y-n[1]*extent),(x+n[0]*extent,y+n[1]*extent)])
                choices = []
                for seg in line_pieces(material.intersection(line)):
                    points = list(seg.coords)
                    vals = [((pos[0]-x)*n[0]+(pos[1]-y)*n[1],pos) for pos in (points[0],points[-1])]
                    (lower,lo),(upper,hi) = sorted(vals)
                    if lower < -limit and upper > limit:
                        choices.append((lo,hi))
                if len(choices)!=1:
                    profile["unresolved_at_mm"].append([x,y])
                    continue
                lo,hi = choices[0]
                v0,v1 = [(pt[0]-p[0])*n[0]+(pt[1]-p[1])*n[1] for pt in (lo,hi)]
                profile["sections"].append({"at_mm":[x,y],"faces_mm":[lo,hi]})
                offsets.append((v0,(v0+v1)/2,v1,v1-v0))
            if offsets:
                fields = ("min_face","axis","max_face","thickness")
                profile["values_mm"] = {key:sum(vec)/len(vec) for key,vec in zip(fields,zip(*offsets))}
                profile["variation_mm"] = max(max(vec)-min(vec) for vec in zip(*offsets))
        left,right = row["profiles"]
        if any(not item["sections"] or item["unresolved_at_mm"] for item in (left,right)):
            continue
        if max(left["variation_mm"],right["variation_mm"])>limit:
            row["classification"] = "variable_section"
            continue
        delta = {k:right["values_mm"][k]-v for k,v in left["values_mm"].items()}
        row["second_minus_first_mm"] = delta
        shared = [f for f in ("min_face","axis","max_face") if abs(delta[f])<=limit]
        row["shared"] = shared
        row["classification"] = ("same_axis_and_faces" if len(shared)==3 else
                                 "common_"+shared[0] if len(shared)==1 else
                                 "no_common_datum" if not shared else "near_numeric_limit")
        row["requires_review"] = not declared and len(shared) not in (1,3)
    return reports


def assess_rooms(data, model, reopened=None, native_textboxes=None):
    """Return diagnostics even on a changed drawing. Virtual caps never change the file."""
    from shapely.geometry import box
    source, samples = seed_points(data)
    strict = source != "labels_only"
    issues, delta = [], {}
    cap_records, unavailable, symbols = [], [], []
    limit = numeric_limit(model["wall_after"])
    compare = {"numeric_limit_mm":limit, "method":"model_only"}
    observed = {k:col["solid"] for k,col in model["columns"].items()}
    if reopened is not None:
        actual = wall_from_dxf(reopened)
        symbols, symbol_issues = review_symbols(reopened,model["openings"],limit)
        issues.extend(symbol_issues)
        expected = model["wall_after"]
        exact = actual.equals(expected)
        deviation = 0.0 if exact else contour_roundoff(expected, actual, limit)
        compare.update(method="exact" if exact else ("roundtrip" if deviation is not None else "different"),
                       largest_vertex_shift_mm=deviation)
        if deviation is None:
            delta = {"missing":difference_summary(expected.difference(actual)),
                     "extra":difference_summary(actual.difference(expected))}
            issues.append("DXF wall/opening geometry differs from input")
        observed = read_columns(reopened)
    wall_material = actual if reopened is not None else model["wall_after"]
    material = unary_union([wall_material,*observed.values()]) if observed else wall_material
    opening_failures = {}
    sealed, cap_records, unavailable = cap_actual_openings(material, model["openings"], limit, opening_failures)
    cap_count = len(cap_records)
    if unavailable:
        issues.append(f"Unverified opening jambs or obstructed apertures, left uncapped: {opening_failures}")
    checked_columns,column_issues = column_review(model,wall_material,observed)
    issues.extend(column_issues)
    runs, run_errors = review_runs(data, model, wall_material, limit)
    issues.extend(run_errors)
    measured_corners,corner_issues = corners.check(model["corner_model"],wall_material,limit,all_rings)
    issues.extend(corner_issues)
    measured_tees,tee_issues,tee_notes = corners.check_tees(model["corner_model"],wall_material,limit,all_rings)
    issues.extend(tee_issues)
    measured_splices,splice_issues = splices.review(data,model,wall_material,observed,limit,all_rings)
    issues.extend(splice_issues)
    continuity = continuity_review(data,model,wall_material,limit)
    x0,y0,x1,y1 = sealed.bounds
    frame = box(x0,y0,x1,y1).buffer(max(x1-x0,y1-y0))
    rooms, exterior = [], []
    for p in polygons(frame.difference(sealed)):
        (rooms if p.disjoint(frame.boundary) else exterior).append(p)
    faces = list(model["spaces"].geoms)
    index, axis_index = STRtree(rooms), STRtree(faces)
    seeds, annotations, axis_groups = ([[] for _ in rooms], [[] for _ in rooms], [[] for _ in faces])
    for label in model["labels"]:
        hits = index.query(Point(label["point"]),predicate="within")
        if len(hits)==1:
            annotations[int(hits[0])].append(label["text"])
    seed_results = []
    for name, xy in samples:
        pt = Point(xy)
        clear = index.query(pt,predicate="within")
        axis = axis_index.query(pt,predicate="within")
        item = {"id":name, "point_mm":list(xy), "axis_face":None, "clear_space":None}
        if len(axis)==1:
            item["axis_face"] = int(axis[0])+1
            axis_groups[int(axis[0])].append(name)
        if len(clear)==1:
            item["clear_space"] = int(clear[0])+1
            seeds[int(clear[0])].append(name)
            item["location"] = "inside"
        else:
            item["location"] = "wall_or_boundary" if sealed.covers(pt) else "outside_or_leak"
        if strict and (len(clear)!=1 or len(axis)!=1):
            issues.append(f"{name} at {xy}: {item['location']}, expected one axis face and one clear space")
        seed_results.append(item)
    rows = []
    for i, room in enumerate(rooms):
        rows.append({"space":i+1, "labels":annotations[i], "seeds":seeds[i] if strict else [],
                     "net_area_m2":room.area/1e6,"bounds_mm":list(room.bounds), **corner_review(room)})
    if data.get("expected_spaces") is not None or strict:
        if len(rooms)!=len(faces):
            issues.append(f"Clear room count {len(rooms)} differs from enclosed axis count {len(faces)}")
    if strict:
        for domain, groups in (("clear space", seeds), ("axis face", axis_groups)):
            shared = [g for g in groups if len(g)>1]
            missing = [i+1 for i,g in enumerate(groups) if not g]
            if shared:
                issues.append(f"Room seeds share a {domain}: {shared}")
            if missing:
                issues.append(f"Missing room seeds for {domain} numbers {missing}")
    span_rows,span_issues = spans.review(data,rooms,seeds,strict,wall_material,observed,cap_records,limit)
    issues.extend(span_issues)
    links, access, edge_issues = opening_relationships(
        data, model, cap_records, rooms, exterior, seeds, strict, limit, symbols)
    issues.extend(edge_issues)
    motion,sweep_issues = review_sweeps(model["openings"],symbols,wall_material,observed,reopened is not None,limit)
    issues.extend(sweep_issues)
    if access is not None:
        access["scope"] = "Aperture topology only; door motion is reported separately"
    pending = [{"check":"compare_wall_datums","walls":row["members"],
                "classification":row["classification"],"ends_mm":row["endpoints_mm"],
                "offsets_mm":row.get("second_minus_first_mm")}
               for row in continuity if row["requires_review"]]
    pending.extend(model["corner_model"]["unresolved"])
    pending.extend(tee_notes)
    pending.extend({"check":"simultaneous_door_use",**pair} for pair in motion["simultaneous_use_review"])
    if access and access["unreachable_spaces"]:
        pending.append({"check":"confirm_modeled_door_connections","spaces":access["unreachable_spaces"],
                        "seeds":access["unreachable_seeds"]})
    notes,layer_states = None,None
    if reopened is not None:
        layer_states = model_layer_states(reopened)
        for key, state in layer_states.items():
            if key in {"A-WALL","A-COLS","A-DOOR","A-WINDOW"} and state["plot_enabled"] is False:
                issues.append(f"{key}: layer plotting disabled on the reopened drawing")
        notes = cad_notes.review_text(reopened,model,wall_material,observed,cap_records,limit,
                                      native_textboxes,purpose=data["purpose"])
    return {"wall_splices":measured_splices,"clear_spans":span_rows,"wall_tees":measured_tees,"wall_corners":measured_corners,"model_layer_states":layer_states,"annotations":notes,"review_items":pending,"wall_continuity":continuity,"door_motion":motion, "opening_relationships":links,"clear_door_access":access,
            "opening_symbols":symbols, "columns":checked_columns, "wall_runs":runs, "numeric_axis_nodes":model["numeric_nodes"], "checked_from":"DXF" if reopened is not None else "model", "virtual_caps":cap_count,
            "geometry_comparison":compare, "verified_jambs":cap_records, "uncapped_ids":unavailable,"opening_failures":opening_failures,
            "clear_spaces":len(rooms),"spaces":rows, "seed_source":source, "point_results":seed_results,
            "all_seeded_once":strict and bool(rooms) and len(samples)==len(rooms)==len(faces)
                              and all(len(g)==1 for g in seeds+axis_groups),
            "wall_difference":delta, "issues":issues,
            "as_drawn_walls":[w["id"] for w in data["walls"] if w["alignment"]=="as_drawn"]}


def review_status(review):
    if review["issues"]:
        return "review_required"
    if not review["all_seeded_once"]:
        return "seeds_unverified"
    if review["review_items"]:
        return "geometry_checked_with_notes"
    return "seeded_geometry_checked"


def room_review(data, model, reopened=None, native_textboxes=None):
    report = assess_rooms(data, model, reopened, native_textboxes)
    if report["issues"]:
        raise ValueError(" | ".join(report["issues"]))
    return report


def build_dxf(data, model, path):
    doc = ezdxf.new("R2018")
    doc.units = units.MM
    for name, color in (("A-WALL", 7), ("A-DOOR", 2), ("A-WINDOW", 4), ("A-ANNO", 7), ("A-NOTE", 2)):
        doc.layers.new(name, dxfattribs={"color": color})
    msp = doc.modelspace()
    draw_columns(doc,msp,model)
    if model["openings"]:
        doc.appids.new("WB_OPENING")
    for poly in polygons(model["wall_after"]):
        for ring in [poly.exterior, *poly.interiors]:
            msp.add_lwpolyline(list(ring.coords)[:-1], close=True, dxfattribs={"layer": "A-WALL"})
    for o in model["openings"]:
        width = o["width"]
        name = opening_symbol(o)
        if name not in doc.blocks:
            block = doc.blocks.new(name)
            layer = "A-DOOR" if o["kind"] == "door" else "A-WINDOW"
            if o["kind"] == "door":
                side = 1 if o["swing"] == "left" else -1
                block.add_line((0, 0), (0, side*width), dxfattribs={"layer": layer})
                start, end = (0, 90) if side == 1 else (270, 360)
                block.add_arc((0, 0), width, start, end, dxfattribs={"layer": layer})
            else:
                # Symbolic glazing lines, not a claim about real frame details.
                spacing = min(25.0, o["host_width"]/4)
                for y in (-spacing, spacing):
                    block.add_line((0, y), (width, y), dxfattribs={"layer": layer})
                for x in (0, width):
                    block.add_line((x, -spacing), (x, spacing), dxfattribs={"layer": layer})
        tx, ty = o["tangent"]
        rotation = math.degrees(math.atan2(ty, tx))
        layer = "A-DOOR" if o["kind"] == "door" else "A-WINDOW"
        reference = msp.add_blockref(name, o["start"], dxfattribs={"rotation": rotation, "layer": layer})
        reference.set_xdata("WB_OPENING",[(1000,o["id"]),(1000,o["wall"])])
    for label in model["labels"]:
        text = str(label["text"]) + (" VERIFY" if label["evidence"] == "estimated" else "")
        msp.add_text(text, dxfattribs={"insert": point(label.get("display_point",label["point"]), "label"), "height": 160, "layer": "A-ANNO"})
    for ident, wall in model["walls"].items():
        if wall["evidence"] != "estimated":
            continue
        a, b, axis = wall["a"], wall["b"], wall["axis"]
        nx, ny = -(b[1]-a[1])/axis.length, (b[0]-a[0])/axis.length
        mid = axis.interpolate(0.5, normalized=True)
        offset = wall["width"]/2 + 120
        msp.add_text(f"{ident} EST VERIFY", dxfattribs={
            "insert": (mid.x+nx*offset, mid.y+ny*offset), "height": 100, "layer": "A-NOTE"})
    minx, miny, _, _ = model["wall_before"].bounds
    banner = cad_notes.PURPOSE_NOTES[data["purpose"]]
    msp.add_text(banner, dxfattribs={"insert": (minx, miny-600), "height": 180, "layer": "A-NOTE"})
    if data["purpose"] == "field_review" and any(w["evidence"] == "estimated" for w in model["walls"].values()):
        msp.add_text(cad_notes.WALL_WARNING, dxfattribs={"insert": (minx, miny-850), "height": 120, "layer": "A-NOTE"})
    cad_notes.place_tags(doc,model)
    auditor = doc.audit()
    if auditor.has_errors:
        raise ValueError(f"DXF audit failed: {len(auditor.errors)} errors")
    doc.saveas(path)
    reopened = ezdxf.readfile(path)
    check = reopened.audit()
    if check.has_errors or reopened.units != units.MM:
        raise ValueError("DXF reopen audit or units check failed")
    return doc, Counter(e.dxftype() for e in reopened.modelspace())


def render(doc, path):
    """Render the last reopened document. All color and weight overrides are preview-only."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from ezdxf.addons.drawing import Frontend, RenderContext
    from ezdxf.addons.drawing.matplotlib import MatplotlibBackend
    fig = plt.figure(figsize=(12,8),dpi=250)
    ax = fig.add_axes((0,0,1,1))
    try:
        backend = MatplotlibBackend(ax)
        context = RenderContext(doc)
        try:
            from ezdxf.addons.drawing.config import BackgroundPolicy, Configuration
            config = Configuration(background_policy=BackgroundPolicy.WHITE,min_lineweight=0.36)
            front = Frontend(context,backend,config=config)
            palette = {"A-WALL":("#203248",0.82),"A-COLS":("#11665e",0.90),
                       "A-DOOR":("#a34513",0.55),"A-WINDOW":("#086c95",0.57),
                       "A-ANNO":("#122238",0.42),"A-NOTE":("#8f4914",0.46)}
            def paper_colors(entity, props):
                props.color,props.lineweight = palette.get(entity.dxf.layer.upper(),("#243344",0.44))
            front.push_property_override_function(paper_colors)
        except (ImportError,AttributeError,TypeError):
            front = Frontend(context,backend)
        front.draw_layout(doc.modelspace(),finalize=True)
        # The stroke font may be emitted as very thin filled paths.
        from matplotlib.colors import to_hex
        for shape in ax.patches:
            if shape.get_linewidth()==0 and to_hex(shape.get_facecolor()) in ("#122238","#8f4914"):
                shape.set_linewidth(0.32)
                shape.set_joinstyle("round")
        fig.savefig(path,dpi=250)
    finally:
        plt.close(fig)


def decode_console(raw):
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    if raw[:500].count(b"\x00") > 30:
        return raw.decode("utf-16-le", errors="replace")
    return raw.decode("gb18030", errors="replace")


def run_console(exe, drawing, script, readback=None):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    env = None
    if readback is not None:
        env = dict(os.environ, CAD_BATCH_TMP_DXF=readback.resolve().as_posix())
    # Core Console can create a plan_*.log in its process cwd. Keep it out of the skill and source trees.
    command = Path(exe)
    if command.is_file() or command.parent != Path("."):
        command = command.resolve()
    done = subprocess.run([str(command), "/i", str(drawing.resolve()), "/s", str(script.resolve())],
                          cwd=script.resolve().parent,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          timeout=55, creationflags=flags, check=False, env=env)
    output = decode_console(done.stdout)
    if done.returncode != 0:
        raise RuntimeError(f"AutoCAD background exited {done.returncode}: {output[-1800:]}")
    return output


def convert_and_verify(exe, dxf, outdir, workdir, dxf_counts, column_count=0):
    dwg = outdir / "plan.dwg"
    save_script = workdir / "convert.scr"
    verify_script = workdir / "verify.scr"
    readback = workdir / "plan.reopened.dxf"
    if any(q.exists() for q in (dwg, save_script, verify_script, readback)):
        raise FileExistsError("DWG or background scripts already exist")
    # AutoCAD suppresses file dialogs while a script/AutoLISP program is active.
    # Do not alter the registry-backed FILEDIA system variable.
    save_script.write_text('(command "_.SAVEAS" "2018" (strcat (getvar "DWGPREFIX") "plan.dwg"))\n'
                           '(princ "\\nCAD_BATCH_SAVE_DONE\\n")\n'
                           '(command "_.QUIT")\n', encoding="ascii")
    save_log = run_console(exe, dxf, save_script)
    if "CAD_BATCH_SAVE_DONE" not in save_log or not dwg.is_file() or dwg.stat().st_size < 1000:
        raise RuntimeError("AutoCAD did not confirm a nonempty DWG save")
    def fingerprint(path):
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda:stream.read(1024*1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    original_hash = fingerprint(dwg)
    verify_script.write_text('(setq s (ssget "_X" \'((0 . "INSERT") (410 . "Model"))))\n'
                             '(princ (strcat "\\nCADVERIFY_INSERT=" (itoa (if s (sslength s) 0))))\n'
                             '(setq s (ssget "_X" \'((0 . "LWPOLYLINE") (8 . "A-WALL") (410 . "Model"))))\n'
                             '(princ (strcat "\\nCADVERIFY_WALLPOLY=" (itoa (if s (sslength s) 0))))\n'
                             '(setq s (ssget "_X" \'((0 . "LWPOLYLINE") (8 . "A-COLS") (410 . "Model"))))\n'
                             '(princ (strcat "\\nCADVERIFY_COLPOLY=" (itoa (if s (sslength s) 0))))\n'
                             '(princ (strcat "\\nCADVERIFY_UNITS=" (itoa (getvar "INSUNITS"))))\n'
                             '(setq s (ssget "_X" \'((0 . "TEXT") (410 . "Model"))) k 0)\n'
                             '(if s (repeat (sslength s) (setq e (entget (ssname s k)) k (1+ k) b (textbox e)) (if b (princ (strcat "\\nWBBOX=" (cdr (assoc 5 e)) "|" (rtos (caar b) 2 12) "|" (rtos (cadar b) 2 12) "|" (rtos (caadr b) 2 12) "|" (rtos (cadadr b) 2 12) "\\n")))))\n'
                             '(princ "\\nWBBOX_DONE\\n")\n'
                             '(setq p (getenv "CAD_BATCH_TMP_DXF"))\n'
                             '(if (and p (not (findfile p))) (command "_.DXFOUT" p "16"))\n'
                             '(princ "\\nCADVERIFY_DONE\\n")\n'
                             '(command "_.QUIT")\n', encoding="ascii")
    verify_log = run_console(exe, dwg, verify_script, readback)
    if not readback.is_file() or readback.stat().st_size==0 or original_hash!=fingerprint(dwg):
        raise RuntimeError("DWG re-export missing or saved DWG changed during verification")
    def value(key):
        found = re.findall(r"CADVERIFY_" + key + r"=(\d+)", verify_log)
        if not found:
            raise RuntimeError(f"Missing DWG verification marker {key}")
        return int(found[-1])
    observed = {"inserts": value("INSERT"), "wall_polylines": value("WALLPOLY"), "column_polylines":value("COLPOLY"), "units": value("UNITS")}
    if "CADVERIFY_DONE" not in verify_log or observed != {
        "inserts": dxf_counts["INSERT"], "wall_polylines": dxf_counts["LWPOLYLINE"]-column_count, "column_polylines":column_count, "units": 4
    }:
        raise RuntimeError(f"DWG reopen check mismatch: {observed}")
    observed["textboxes"] = cad_notes.parse_textboxes(verify_log)
    observed["sha256"] = original_hash
    observed["reopened_dxf_sha256"] = fingerprint(readback)
    return dwg, observed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--work", type=Path, help="Separate directory for AutoCAD scratch scripts")
    parser.add_argument("--accoreconsole", type=Path, help="Optional AutoCAD core console executable")
    args = parser.parse_args()
    start = time.perf_counter()
    data = json.loads(args.input.read_text(encoding="utf-8"))
    model = prepare(data)
    room_review(data, model)
    prepared = time.perf_counter()
    args.output.mkdir(parents=True, exist_ok=True)
    names = ["plan.dxf", "plan.png", "result.json"]
    if args.accoreconsole:
        workdir = args.work or (args.output / "_work")
        if any((workdir / n).exists() for n in ("convert.scr","verify.scr","plan.reopened.dxf")):
            raise FileExistsError("Choose a new AutoCAD work directory")
    if args.accoreconsole:
        names += ["plan.dwg"]
    if any((args.output / n).exists() for n in names):
        raise FileExistsError("A planned output exists; refusing to overwrite")
    doc, counts = build_dxf(data, model, args.output / "plan.dxf")
    final_doc = ezdxf.readfile(args.output / "plan.dxf")
    checked_rooms = room_review(data,model,final_doc)
    drafted = time.perf_counter()
    dwg, verified, native_rooms = None, None, None
    if args.accoreconsole:
        workdir = args.work or (args.output / "_work")
        workdir.mkdir(parents=True, exist_ok=True)
        dwg, verified = convert_and_verify(args.accoreconsole, args.output / "plan.dxf", args.output, workdir, counts, len(model["columns"]))
        final_doc = ezdxf.readfile(workdir / "plan.reopened.dxf")
        boxes = verified.pop("textboxes")
        verified["textbox_count"] = len(boxes)
        native_rooms = room_review(data,model,final_doc,boxes)
        native_rooms["checked_from"] = "DWG_DXFOUT"
    reloaded = time.perf_counter()
    render(final_doc,args.output / "plan.png")
    finish = time.perf_counter()
    final_review = native_rooms if native_rooms is not None else checked_rooms
    result = {
        "annotation_status":final_review["annotations"]["status"],
        "preview_source":final_review["checked_from"],
        "review_status":review_status(final_review),"review_items":final_review["review_items"],
        "room_review": checked_rooms, "dwg_room_review": native_rooms,
        "purpose": data["purpose"], "units": "mm", "source_wall_segments": len(model["walls"]),
        "centerline_spaces": len(model["spaces"].geoms),
        "openings": len(model["openings"]), "entity_counts_dxf": dict(counts),
        "door_candidate_connections": model["flow_links"],
        "door_access_graph": model["access"],
        "centerline_dangles": len(model["dangles"].geoms), "centerline_cuts": len(model["cuts"].geoms),
        "estimated_wall_ids": [name for name, wall in model["walls"].items() if wall["evidence"] == "estimated"],
        "source_columns":len(model["columns"]),
        "estimated_column_ids":[k for k,col in model["columns"].items() if col["spec"]["evidence"]=="estimated"],
        "estimated_opening_ids": [o["id"] for o in model["openings"] if o["evidence"] == "estimated"],
        "wall_union_valid": model["wall_before"].is_valid,
        "wall_after_openings_valid": model["wall_after"].is_valid,
        "opening_probes_clear": True, "dwg_reopen": verified,
        "seconds": {"geometry": round(prepared-start, 3), "dxf_and_preview": round(drafted-prepared+finish-reloaded, 3),
                    "dwg_conversion_and_reopen": round(reloaded-drafted, 3), "total": round(finish-start, 3)},
        "limits": ["Synthetic demo unless source data is supplied and reviewed",
                   "Straight wall segments only; not Tianzheng smart objects",
                   "Centerline spaces and door connections are candidates, not architectural or site acceptance",
                   "Access graph only considers modeled doors; it is not an egress or fire-safety check",
                   "Door sweeps use ideal 90-degree line leaves. Check hardware and simultaneous use separately",
                   "Windows are symbolic; columns require explicit axis-aligned rectangular footprints and continuous wall axes. No stairs or dimensions"],
    }
    (args.output / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    access_summary = None if model["access"] is None else {
        "reachable_spaces": model["access"]["reachable_spaces"],
        "unreachable_spaces": len(model["access"]["unreachable_space_ids"]),
    }
    print(json.dumps({"annotation_status":result["annotation_status"],"review_status":result["review_status"],"review_item_count":len(result["review_items"]),
                      "purpose": result["purpose"], "source_wall_segments": result["source_wall_segments"],
                      "centerline_spaces": result["centerline_spaces"], "openings": result["openings"],
                      "door_access_graph": access_summary, "dwg_reopen": verified,
                      "seconds": result["seconds"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
