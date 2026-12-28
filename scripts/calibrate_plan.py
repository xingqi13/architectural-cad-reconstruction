"""Estimate scan pixel to CAD millimetre coordinates from signed, independent plan controls.

Only estimates are returned. No image, CAD entity, wall or opening is modified.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

from shapely.geometry import MultiPoint, Point


def finite(x, label):
    if type(x) not in (int,float) or not math.isfinite(x):
        raise ValueError(f"{label} must be a finite number")
    return float(x)


def xy(pair, label):
    if not isinstance(pair,(list,tuple)) or len(pair)!=2:
        raise ValueError(f"{label} requires an XY pair")
    return tuple(finite(v,label) for v in pair)


def require_text(s, label):
    if not isinstance(s,str) or not s.strip():
        raise ValueError(f"{label} needs a nonempty string")
    return s.strip()


def average(values):
    return math.fsum(values)/len(values)


def fit(controls, sign):
    # Center and scale first so a large raster origin does not dominate the solve.
    xp,yp = (average([p["px"][j] for p in controls]) for j in (0,1))
    xm,ym = (average([p["mm"][j] for p in controls]) for j in (0,1))
    scale = max(math.dist((xp,yp),p["px"]) for p in controls)
    if scale==0:
        raise ValueError("Coincident control pixels")
    obs = [((p["px"][0]-xp)/scale,sign*(p["px"][1]-yp)/scale,
            p["mm"][0]-xm,p["mm"][1]-ym) for p in controls]
    def dot(i,j):
        return math.fsum(v[i]*v[j] for v in obs)
    xx,xy_,yy = dot(0,0),dot(0,1),dot(1,1)
    trace = xx+yy
    det = xx*yy-xy_**2
    major = (trace+math.hypot(xx-yy,2*xy_))/2
    ratio_sq = det/(major*major)
    if ratio_sq<=64*sys.float_info.epsilon:
        raise ValueError("Collinear or numerically unstable scan controls")
    # Rotation + uniform scale using the same training points as the affine fit.
    a,b = (dot(0,2)+dot(1,3))/trace,(dot(0,3)-dot(1,2))/trace
    similarity = [[a/scale,-sign*b/scale],[b/scale,sign*a/scale]]
    affine = []
    for i in (2,3):
        u,v = dot(0,i),dot(1,i)
        affine.append([(yy*u-xy_*v)/(det*scale),sign*(xx*v-xy_*u)/(det*scale)])
    def transform(matrix):
        return {"origin_px":[xp,yp],"origin_mm":[xm,ym],"linear_mm_per_px":matrix}
    return transform(similarity),transform(affine),math.sqrt(ratio_sq)


def project(transform, pt):
    x,y = (a-b for a,b in zip(pt,transform["origin_px"]))
    return [math.fsum((m[0]*x,m[1]*y,c)) for m,c in zip(transform["linear_mm_per_px"],transform["origin_mm"])]


def errors(points, transform, hull):
    rows = []
    for p in points:
        actual = project(transform,p["px"])
        dx,dy = (a-b for a,b in zip(actual,p["mm"]))
        rows.append({**p,"projected_mm":actual,"delta_mm":[dx,dy],"error_mm":math.hypot(dx,dy),
                     "inside_control_hull":bool(hull.covers(Point(p["px"])))})
    d = [r["error_mm"] for r in rows]
    return {"count":len(rows),"rms_mm":math.sqrt(average([v*v for v in d])) if rows else None,
            "maximum_mm":max(d) if rows else None,"points":rows}


def calibrate(spec):
    fields = {"purpose","source_id","units","pixel_y","controls","holdouts"}
    if not isinstance(spec,dict) or not fields<=set(spec)<=fields|{"samples","limit_mm"}:
        raise ValueError("Provide purpose, source_id, units, pixel_y, controls and holdouts; optional samples and limit_mm")
    if spec["units"]!="mm" or spec["pixel_y"] not in ("up","down") or spec["purpose"] not in ("demo","field_review"):
        raise ValueError("Use mm, state pixel_y=up or down and purpose=demo or field_review")
    source = require_text(spec["source_id"],"page and level")
    sign = 1 if spec["pixel_y"]=="up" else -1
    limit = finite(spec["limit_mm"],"limit_mm") if "limit_mm" in spec else None
    if limit is not None and limit<0:
        raise ValueError("limit_mm cannot be negative")
    ids,pixels,targets = set(),set(),set()
    groups = {}
    for role in ("controls","holdouts","samples"):
        group = spec.get(role,[])
        if not isinstance(group,list):
            raise ValueError(f"{role} must be a list")
        rows = []
        for raw in group:
            expected = {"id","px"} if role=="samples" else {"id","px","mm","ref","evidence"}
            if not isinstance(raw,dict) or set(raw)!=expected:
                raise ValueError(f"{role}: use exactly {sorted(expected)}")
            name = require_text(raw["id"],"point id")
            if name in ids:
                raise ValueError(f"{name}: duplicate point ID")
            ids.add(name)
            px = xy(raw["px"],name+" px")
            item = {"id":name,"px":px}
            if role!="samples":
                mm = xy(raw["mm"],name+" mm")
                if px in pixels or mm in targets:
                    raise ValueError(f"{name}: duplicate pixel or target; reserve separate validation points")
                pixels.add(px)
                targets.add(mm)
                evidence = raw["evidence"]
                if evidence not in ("source","estimated","demo") or (spec["purpose"]=="field_review" and evidence=="demo"):
                    raise ValueError(f"{name}: invalid calibration evidence")
                item.update(mm=mm,ref=require_text(raw["ref"],name+" ref"),evidence=evidence)
            rows.append(item)
        groups[role] = rows
    anchors = groups["controls"]
    if len(anchors)<3:
        raise ValueError("At least three noncollinear training controls are required")
    hull = MultiPoint([p["px"] for p in anchors]).convex_hull
    similarity,affine,spread = fit(anchors,sign)
    (a,b),(c,d) = affine["linear_mm_per_px"]
    sx,sy = math.hypot(a,c),math.hypot(b,d)
    determinant = a*d-b*c
    if not sx or not sy or abs(determinant)<=math.sqrt(sys.float_info.epsilon)*sx*sy:
        raise ValueError("Collapsed or numerically singular map to CAD coordinates")
    orientation_ok = determinant*sign>0
    def evaluate(t):
        return {"transform":t,"controls":errors(anchors,t,hull),"holdouts":errors(groups["holdouts"],t,hull)}
    baseline,solution = evaluate(similarity),evaluate(affine)
    reasons = []
    if not orientation_ok:
        reasons.append("unexpected_mirror_check_axis_directions")
    if not groups["holdouts"]:
        reasons.append("no_independent_holdouts")
    if limit is None:
        reasons.append("no_declared_error_limit")
    for group in ("controls","holdouts"):
        for p in solution[group]["points"]:
            if not p["inside_control_hull"]:
                reasons.append(f"{p['id']}:outside_control_hull")
            if p["evidence"]=="estimated":
                reasons.append(f"{p['id']}:estimated_reference")
            if limit is not None and p["error_mm"]>limit:
                reasons.append(f"{p['id']}:above_declared_limit")
    if groups["holdouts"]:
        before,after = baseline["holdouts"]["rms_mm"],solution["holdouts"]["rms_mm"]
        magnitude = max(1.0,*(abs(v) for key in ("controls","holdouts") for row in groups[key] for v in row["mm"]))
        if after>before+64*math.ulp(magnitude):
            reasons.append("affine_worsens_holdout_rms")
    samples = []
    for pt in groups["samples"]:
        covered = bool(hull.covers(Point(pt["px"])))
        status = ("outside_control_hull" if not covered else "withheld_for_review" if reasons else "estimate_only")
        samples.append({**pt,"status":status,"estimated_mm":project(affine,pt["px"]) if status=="estimate_only" else None})
    return {"source_id":source,"purpose":spec["purpose"],"pixel_y":spec["pixel_y"],"units":"mm",
            "status":"review_required" if reasons else "within_declared_limit",
            "review_items":reasons,"limit_mm":limit,"control_hull_px":list(hull.exterior.coords)[:-1],
            "control_spread_ratio":spread,"similarity_baseline":baseline,"affine":solution,
            "axis_diagnostics":{"scale_mm_per_px":[sx,sy],"x_rotation_deg":math.degrees(math.atan2(c,a)),
                                "axis_angle_deg":math.degrees(math.atan2(abs(determinant),sign*(a*b+c*d))),
                                "orientation_ok":orientation_ok},
            "samples":samples,"limits":"Pixel estimates only. Never use a disputed feature as its own control or auto-move CAD geometry."}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input",type=Path,required=True)
    ap.add_argument("--report",type=Path,required=True)
    args = ap.parse_args()
    try:
        result = calibrate(json.loads(args.input.read_text(encoding="utf-8-sig")))
        text = json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False)
    except (KeyError,ValueError,TypeError,OverflowError,ArithmeticError,OSError) as exc:
        result = {"status":"invalid_input","error":str(exc)}
        text = json.dumps(result,ensure_ascii=False,indent=2)
    args.report.parent.mkdir(parents=True,exist_ok=True)
    with args.report.open("x",encoding="utf8") as stream:
        stream.write(text+"\n")
    print(result["status"],result.get("review_items",result.get("error","")))
    return 0 if result["status"]=="within_declared_limit" else 2


if __name__=="__main__":
    raise SystemExit(main())
