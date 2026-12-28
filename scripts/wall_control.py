"""Inspect wall axes, then optionally produce an evidence-constrained NEW copy.
Straight symmetric walls in mm. No global snapping. See references/tools.md.
"""
from __future__ import annotations

import argparse
import copy
import json
import math
from fractions import Fraction
from pathlib import Path

from shapely import STRtree
from shapely.geometry import LineString, Point, box
from shapely.ops import unary_union

import cad_batch as cad

ENDS = ("start", "end")
FACE = {"axis": 0, "min_face": -1, "max_face": 1}


def number(x, label, minimum=None):
    if type(x) not in (float, int) or not math.isfinite(x) or (minimum is not None and x < minimum):
        raise ValueError(f"{label}: invalid number {x!r}")
    return float(x)


def require_keys(obj, required, optional=()):
    if not isinstance(obj, dict):
        raise ValueError("Expected a JSON object")
    missing = set(required).difference(obj)
    extra = set(obj).difference(required, optional)
    if missing or extra:
        raise ValueError(f"Missing keys {sorted(missing)}, unknown keys {sorted(extra)}")
    if "ref" in required and (not isinstance(obj["ref"], str) or not obj["ref"].strip()):
        raise ValueError("A specific control or dimension reference is required")


def read_walls(plan):
    if plan.get("units") != "mm" or not plan.get("walls"):
        raise ValueError("Expected walls in mm")
    result = {}
    for wall in plan["walls"]:
        wid = str(wall["id"])
        if wid in result:
            raise ValueError(f"{wid}: duplicate wall")
        a, b = (cad.point(wall[k], wid) for k in ENDS)
        if math.dist(a, b) <= cad.EPS:
            raise ValueError(f"{wid}: degenerate axis")
        cad.positive(wall["thickness"], wid)
        result[wid] = wall
    return result


def inspect_axes(plan):
    """Measure dangling endpoints separately from voids in the uncut wall mass."""
    walls = read_walls(plan)
    ids = list(walls)
    lines = [LineString([w[k] for k in ENDS]) for w in walls.values()]
    index = STRtree(lines)
    free, skew = [], []
    for i, line in enumerate(lines):
        a, b = line.coords
        dx, dy = abs(b[0] - a[0]), abs(b[1] - a[1])
        if min(dx, dy) > cad.EXACT:
            skew.append({"wall": ids[i], "alignment": walls[ids[i]]["alignment"],
                         "from_grid_deg": math.degrees(math.atan2(min(dx, dy), max(dx, dy))),
                         "transverse_mm": min(dx, dy), "start": a, "end": b})
        for key, xy in zip(ENDS, (a, b)):
            pt = Point(xy)
            if any(j != i and lines[j].distance(pt) <= cad.EXACT
                   for j in index.query(box(xy[0]-cad.EXACT, xy[1]-cad.EXACT,
                                            xy[0]+cad.EXACT, xy[1]+cad.EXACT))):
                continue
            row = {"wall": ids[i], "endpoint": key, "at_mm": xy}
            if len(lines) > 1:
                dist, j = min((other.distance(pt), j) for j, other in enumerate(lines) if j != i)
                near = lines[j].interpolate(lines[j].project(pt))
                row.update(nearest_wall=ids[j], nearest_mm=list(near.coords[0]), distance_mm=dist)
            free.append(row)
    # Diagnostic only. Centers and thicknesses before any cuts do not prove that
    # the openings are valid or that the exported drawing agrees.
    mass = unary_union([line.buffer(float(walls[ids[i]]["thickness"])/2, cap_style="square")
                        for i, line in enumerate(lines)])
    columns = cad.column_specs(plan)
    if columns:
        mass = unary_union([mass, *(q["solid"] for q in columns.values())])
    column_joints = []
    for cid, col in columns.items():
        for wid in col["spec"]["walls"]:
            axis = lines[ids.index(wid)]
            footprint = axis.buffer(float(walls[wid]["thickness"])/2,cap_style="square")
            column_joints.append({"column":cid, "wall":wid, "uncut_gap_mm":col["solid"].distance(footprint)})
    x0, y0, x1, y1 = mass.bounds
    frame = box(x0, y0, x1, y1).buffer(max(x1-x0, y1-y0))
    voids = cad.polygons(frame.difference(mass))
    enclosed = [q for q in voids if q.disjoint(frame.boundary)]
    groups = [[] for q in enclosed]
    outside, blocked = [], []
    for label in plan.get("room_seeds", plan.get("room_labels", [])):
        pt = Point(cad.point(label["point"], "seed"))
        name = label.get("id", label.get("text", "?"))
        for n, q in enumerate(enclosed):
            if q.contains(pt):
                groups[n].append(name)
                break
        else:
            (blocked if mass.covers(pt) else outside).append(name)
    return {"wall_splices":cad.splices.inspect(plan),"column_joints":column_joints, "free_axis_ends": free, "off_grid": skew,
            "uncut_wall_diagnostic": {"clear_spaces": len(enclosed), "groups": groups,
                                      "outside": outside, "on_material_or_edge": blocked}}


def decimal_value(value):
    """Use the decimal representation retained by JSON. Do not widen a local control tolerance."""
    return Fraction(str(value))


def exact_coordinate(wall, feature, i):
    if feature in ENDS:
        return decimal_value(cad.point(wall[feature], wall["id"])[i])
    if feature not in FACE:
        raise ValueError(f"Unknown reference {feature}")
    a, b = (cad.point(wall[k], wall["id"]) for k in ENDS)
    if a[i] != b[i]:
        raise ValueError(f"{wall['id']}: {feature} lacks a fixed {'xy'[i]} coordinate")
    return decimal_value(a[i]) + FACE[feature] * decimal_value(wall["thickness"]) / 2


def coordinate(wall, feature, i):
    return float(exact_coordinate(wall,feature,i))


def require_axis(value):
    if value not in ("x", "y"):
        raise ValueError("Specify x or y as the controlled coordinate")
    return "xy".index(value)


def dimension(check, walls):
    require_keys(check, ("from", "to", "coord", "value_mm", "tolerance_mm", "ref"))
    i = require_axis(check["coord"])
    values = []
    for key in ("from", "to"):
        pair = check[key]
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError(f"{check['ref']}: expected [wall, feature]")
        wid, feature = pair
        values.append(exact_coordinate(walls[str(wid)], feature, i))
    span = abs(values[1] - values[0])
    actual = float(span)
    required = number(check["value_mm"], "dimension", 0)
    tolerance = number(check["tolerance_mm"], "dimension tolerance", 0)
    if abs(span - decimal_value(required)) > decimal_value(tolerance):
        raise ValueError(f"{check['ref']}: measured {actual:.16g} mm, required {required:.16g} +/- {tolerance:.16g}")
    return {**check, "actual_mm": actual}


def solve(plan, controls, audit):
    """All controls refer to fixed datums. Resolve simultaneously or decline the whole copy."""
    require_keys(controls, ("units", "moves", "dimensions"))
    if controls["units"] != "mm" or not isinstance(controls["moves"], list) or not controls["moves"]:
        raise ValueError("Explicit local controls in mm are required")
    if not isinstance(controls["dimensions"], list):
        raise ValueError("dimensions must be a list")
    original = read_walls(plan)
    candidate = copy.deepcopy(plan)
    walls = read_walls(candidate)
    rules = {}
    for rule in controls["moves"]:
        require_keys(rule, ("wall", "coord", "feature", "value_mm", "max_shift_mm",
                            "max_rotation_deg", "ref"), ("start_on", "end_on"))
        wid = str(rule["wall"])
        if wid in rules:
            raise ValueError(f"{wid}: conflicting or duplicate controls")
        w = walls[wid]
        if (w["alignment"] != "orthogonal" or w.get("locked", False)
                or w["evidence"] not in {"estimated", "demo"}):
            raise ValueError(f"{wid}: as-drawn, locked, or source-defined geometry is protected")
        i = require_axis(rule["coord"])
        if rule["feature"] not in FACE:
            raise ValueError(f"{wid}: unknown control face")
        target = decimal_value(number(rule["value_mm"], "control"))
        value = float(target - FACE[rule["feature"]] * decimal_value(w["thickness"]) / 2)
        a, b = (cad.point(w[k], wid) for k in ENDS)
        if abs(a[1-i]-b[1-i]) <= abs(a[i]-b[i]):
            raise ValueError(f"{wid}: wrong control direction or ambiguous skew")
        for key, xy in zip(ENDS, (a, b)):
            w[key] = list(xy)
            w[key][i] = value
        rules[wid] = (rule, i)

    cad.splices.apply(plan,walls,rules)

    # Intersections use only fixed perpendicular axes, never last-edited end positions.
    joints = []
    for wid, (rule, i) in rules.items():
        w = walls[wid]
        for k in ENDS:
            if k+"_on" in rule:
                host_id = str(rule[k+"_on"])
                host = walls[host_id]
                if host["alignment"] != "orthogonal":
                    raise ValueError(f"{wid}/{host_id}: unconfirmed joint direction")
                w[k][1-i] = coordinate(host, "axis", 1-i)
                joints.append((wid, k, host_id, i))
    for wid, k, host_id, i in joints:
        host = walls[host_id]
        lo, hi = sorted(float(host[s][i]) for s in ENDS)
        if not lo <= walls[wid][k][i] <= hi:
            raise ValueError(f"{wid}/{host_id}: projected joint is outside the finite host")

    audit["proposed"] = []
    for wid, (rule, i) in rules.items():
        old = [cad.point(original[wid][k], wid) for k in ENDS]
        new = [walls[wid][k] for k in ENDS]
        limit = number(rule["max_shift_mm"], wid+" shift", 0)
        angle_limit = number(rule["max_rotation_deg"], wid+" rotation", 0)
        # Compare squared decimal displacements first. Keep the square root for the report only.
        shift2 = [sum((decimal_value(x)-decimal_value(y))**2 for x,y in zip(a,b)) for a,b in zip(old,new)]
        shift = [math.sqrt(float(d)) for d in shift2]
        delta = [float(abs(decimal_value(old[1][k])-decimal_value(old[0][k]))) for k in (i,1-i)]
        rotation = math.degrees(math.atan2(*delta))
        audit["proposed"].append({"wall": wid, "before_mm": old, "after_mm": new,
                                  "shift_mm": shift, "rotation_deg": rotation, "control": rule})
        if (new[1][1-i]-new[0][1-i]) * (old[1][1-i]-old[0][1-i]) <= 0:
            raise ValueError(f"{wid}: collapsed or reversed wall")
        if max(shift2) > decimal_value(limit)**2 or rotation > angle_limit:
            raise ValueError(f"{wid}: shift {max(shift):.16g} mm or rotation {rotation:.16g} deg exceeds local limits ({limit:.16g} mm, {angle_limit:.16g} deg)")
    audit["dimensions"] = [dimension(d, walls) for d in controls["dimensions"]]
    audit["after"] = inspect_axes(candidate)
    if type(candidate.get("expected_spaces")) is not int or candidate["expected_spaces"] < 1:
        raise ValueError("Set the confirmed expected_spaces before using a correction")
    review = cad.assess_rooms(candidate, cad.prepare(candidate))
    if review["clear_spans"]:
        audit["clear_spans"] = review["clear_spans"]
    if review["issues"]:
        raise ValueError(" | ".join(review["issues"]))
    if not review["all_seeded_once"]:
        raise ValueError("One independently verified seed is required per space for a correction")
    audit["model_check"] = review
    return candidate


def check(plan, controls=None):
    audit = {"status": "inspect_only"}
    try:
        audit["before"] = inspect_axes(plan)
        if controls is None:
            return None, audit
        candidate = solve(plan, controls, audit)
    except (TypeError, KeyError, ValueError, IndexError, OverflowError) as exc:
        audit.update(status="review_required", conflict=f"{type(exc).__name__}: {exc}")
        return None, audit
    audit["status"] = "candidate_requires_export_check"
    return candidate, audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--controls", type=Path, help="Explicit local controls and dimension checks")
    parser.add_argument("--output", type=Path, required=True, help="New directory")
    args = parser.parse_args()
    plan = json.loads(args.input.read_text(encoding="utf-8-sig"))
    controls = json.loads(args.controls.read_text(encoding="utf-8-sig")) if args.controls else None
    result, audit = check(plan, controls)
    args.output.mkdir(parents=True, exist_ok=False)
    for name, data in (("review.json", audit), ("candidate.json", result)):
        if data is not None:
            with (args.output / name).open("x", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2, ensure_ascii=False, allow_nan=False)
    print(audit["status"], audit.get("conflict", ""))
    return 2 if audit["status"] == "review_required" else 0


if __name__ == "__main__":
    raise SystemExit(main())
