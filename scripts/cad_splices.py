"""Evidence-defined joins between two pieces of a straight, constant-width wall."""
from __future__ import annotations
from fractions import Fraction
import math

from shapely import STRtree
from shapely.geometry import LineString,box


def _number(v):
    return type(v) in (int,float) and math.isfinite(v)


def _exact(v):
    return Fraction(str(v))


def _items(plan):
    rules = plan.get("wall_splices",[])
    if not isinstance(rules,list):
        raise ValueError("wall_splices must be a list")
    if not rules:
        return
    walls = {str(w["id"]):w for w in plan["walls"]}
    used,ids = set(),set()
    for r in rules:
        fields = {"id","ends","coord","value_mm","max_gap_mm","ref"}
        if (not isinstance(r,dict) or set(r)!=fields
                or not all(isinstance(r[k],str) and r[k].strip() for k in ("id","ref"))
                or not isinstance(r["ends"],list) or len(r["ends"])!=2
                or r["coord"] not in ("x","y") or not _number(r["value_mm"])
                or not _number(r["max_gap_mm"]) or r["max_gap_mm"]<0):
            raise ValueError("A wall splice requires id, two ends, coord, value_mm, max_gap_mm and ref")
        tag = r["id"]
        if tag in ids:
            raise ValueError(f"{tag}: duplicate splice id")
        ids.add(tag)
        axis = "xy".index(r["coord"])
        entries = []
        for item in r["ends"]:
            if (not isinstance(item,list) or len(item)!=2 or not isinstance(item[0],str)
                    or item[0] not in walls or item[1] not in ("start","end") or tuple(item) in used):
                raise ValueError(f"{tag}: unknown, repeated or conflicting splice endpoint")
            used.add(tuple(item))
            key,end = item
            w = walls[key]
            if w["alignment"]!="orthogonal":
                raise ValueError(f"{tag}/{key}: as-drawn axes are protected")
            point = tuple(map(_exact,w[end]))
            other = tuple(map(_exact,w["end" if end=="start" else "start"]))
            length = other[axis]-point[axis]
            if abs(length)<=abs(other[1-axis]-point[1-axis]):
                raise ValueError(f"{tag}/{key}: ambiguous splice direction")
            entries.append((point,1 if length>0 else -1,_exact(w["thickness"])))
        (a,sa,ta),(b,sb,tb) = entries
        if r["ends"][0][0]==r["ends"][1][0] or sa==sb or ta!=tb:
            raise ValueError(f"{tag}: splice needs two opposing pieces of equal thickness")
        gap = sa*(a[axis]-b[axis])
        offset = a[1-axis]-b[1-axis]
        distance2 = gap**2+offset**2
        yield r,axis,{"id":tag,"signed_gap_mm":float(gap),"offset_mm":float(offset),
                      "endpoint_distance_mm":math.sqrt(float(distance2)),
                      "within_limit":distance2<=_exact(r["max_gap_mm"])**2}


def inspect(plan):
    return [row for _,_,row in _items(plan)]


def apply(original,walls,moves):
    """All station targets are given on the source. Do not average or propagate adjacent corrections."""
    changes = []
    for r,i,seen in _items(original):
        tag,target = r["id"],r["value_mm"]
        if not seen["within_limit"]:
            raise ValueError(f"{tag}: original separation exceeds max_gap_mm")
        offsets = set()
        for key,end in r["ends"]:
            w = walls[key]
            if key in moves:
                rule,normal = moves[key]
                if normal==i or end+"_on" in rule:
                    raise ValueError(f"{tag}/{key}: conflicting end or axis control")
                changes.append((w,end,i,target))
            elif _exact(w[end][i])!=_exact(target):
                raise ValueError(f"{tag}/{key}: endpoint would move without a local control")
            offsets.update(_exact(w[k][1-i]) for k in ("start","end"))
        if len(offsets)!=1:
            raise ValueError(f"{tag}: offset wall pieces cannot be joined")
    for wall,end,i,target in changes:
        wall[end][i] = float(target)


def _max_gap(edges,tree,a,b,i,limit):
    """Largest uncovered interval on a horizontal or vertical face, allowing split collinear edges."""
    lo,hi = a[i],b[i]
    spans = []
    for j in tree.query(box(a[0]-limit,a[1]-limit,b[0]+limit,b[1]+limit)):
        ends = edges[j].coords
        if max(abs(q[1-i]-a[1-i]) for q in ends)>limit:
            continue
        x,y = sorted(q[i] for q in ends)
        if lo<y and x<hi:
            spans.append((max(lo,x),min(hi,y)))
    reached,gap = lo,0.
    for x,y in sorted(spans):
        gap = max(gap,x-reached)
        reached = max(reached,y)
    return max(gap,hi-reached)


def review(plan,model,material,columns,limit,rings):
    """Check model endpoints separately from the final merged outline, which has no seam marker."""
    items = list(_items(plan))
    if not items:
        return [],[]
    edges = []
    for ring in rings(material):
        pts = list(ring.coords)
        edges.extend(LineString((a,b)) for a,b in zip(pts,pts[1:]) if a!=b)
    tree = STRtree(edges)
    rows,issues = [],[]
    for r,i,seen in items:
        tag = r["id"]
        location = float(r["value_mm"])
        offsets = set()
        members = set()
        for k,end in r["ends"]:
            members.add(k)
            w = model["walls"][k]
            p = w["a" if end=="start" else "b"]
            offsets.update([w["a"][1-i],w["b"][1-i]])
            if p[i]!=location:
                raise ValueError(f"{tag}: model endpoint {k}/{end} is off the documented splice station")
        if len(offsets)!=1 or seen["endpoint_distance_mm"]!=0:
            raise ValueError(f"{tag}: model piece axes must meet exactly")
        center = offsets.pop()
        half = w["width"]/2
        def xy(t,s):
            return (t,s) if i==0 else (s,t)
        # Inspect one full wall thickness centered at the confirmed station.
        lo,hi = location-half,location+half
        low,high = center-half,center+half
        window = box(*xy(lo,low),*xy(hi,high))
        if (any(col.intersects(window) for col in columns.values())
                or any(q["solid"].intersects(window) for name,q in model["walls"].items() if name not in members)):
            issues.append(f"{tag}: splice is not isolated from another wall or column")
        spans = []
        for value in (low,high):
            a,b = xy(lo,value),xy(hi,value)
            spans.append({"face_mm":[a,b],"max_uncovered_mm":_max_gap(edges,tree,a,b,i,limit)})
        solid = material.covers(box(*xy(lo+limit,low+limit),*xy(hi-limit,high-limit)))
        faces_ok = all(row["max_uncovered_mm"]<=limit for row in spans)
        if not solid or not faces_ok:
            issues.append(f"{tag}: wall body or splice face discontinuity at the documented station")
        rows.append({"control":r,"model_axis_point_mm":xy(location,center),"face_checks":spans,
                     "solid_across_section":solid,"faces_continuous":faces_ok})
    return rows,issues
