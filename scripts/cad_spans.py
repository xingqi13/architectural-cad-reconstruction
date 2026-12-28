"""Measure a documented section through a clear room on physical wall and column faces."""
from __future__ import annotations

from collections import Counter
import math

from shapely import STRtree, get_coordinates
from shapely.geometry import Point, Polygon, LineString, box


def _finite(x):
    return type(x) in (int,float) and math.isfinite(x)


def _rules(data):
    rows = data.get("clear_spans",[])
    if not isinstance(rows,list):
        raise ValueError("clear_spans must be a list")
    keys = {"id","seed","point","direction","value_mm","tolerance_mm","ref"}
    ids = set()
    for rule in rows:
        if not isinstance(rule,dict) or set(rule)!=keys:
            raise ValueError("A clear span requires id, seed, point, direction, value_mm, tolerance_mm and ref")
        if (not all(isinstance(rule[k],str) and rule[k].strip() for k in ("id","seed","ref"))
                or rule["seed"]=="$outside" or rule["id"] in ids
                or not all(isinstance(rule[k],list) and len(rule[k])==2 and all(map(_finite,rule[k]))
                           for k in ("point","direction"))
                or not _finite(rule["value_mm"]) or rule["value_mm"]<=0
                or not _finite(rule["tolerance_mm"]) or rule["tolerance_mm"]<0):
            raise ValueError("Invalid clear span identity, station, dimension or tolerance")
        ids.add(rule["id"])
        length = math.hypot(*rule["direction"])
        if not math.isfinite(length) or length==0:
            raise ValueError(f"{rule['id']}: invalid span direction")
        yield rule,tuple(q/length for q in rule["direction"])


def _room_edges(room):
    edges = []
    for ring in [room.exterior,*room.interiors]:
        pts = list(ring.coords)
        edges.extend(LineString((a,b)) for a,b in zip(pts,pts[1:]) if a!=b)
    return edges,STRtree(edges)


def _near(p,shapes,tree,tol):
    x,y = p.coords[0]
    for i in tree.query(box(x-tol,y-tol,x+tol,y+tol)):
        if shapes[i].distance(p)<=tol:
            yield int(i)


def _face(pt,unit,edges,edge_tree,limit):
    """Reject grazes and corners. A split in an otherwise straight face is harmless."""
    vectors = []
    for i in _near(pt,edges,edge_tree,limit):
        e = edges[i]
        if e.length<=limit:
            continue
        (x,y),(u,v) = e.coords
        vectors.append(((u-x)/e.length,(v-y)/e.length))
    if not vectors:
        return False
    def cross(a,b):
        return abs(a[0]*b[1]-a[1]*b[0])
    return cross(unit,vectors[0])>1e-10 and all(cross(v,vectors[0])<=1e-10 for v in vectors[1:])


def review(data,rooms,groups,strict,walls,columns,caps,limit):
    """One chord sampled at a known station, never the minimum width of a whole room."""
    controls = list(_rules(data))
    if not controls:
        return [],[]
    counts = Counter(name for group in groups for name in group)
    mapping = {g[0]:i for i,g in enumerate(groups) if strict and len(g)==1 and counts[g[0]]==1}
    seals = [Polygon(c["corners_mm"]) for c in caps]
    seals_index = STRtree(seals)
    col_names,col_shapes = list(columns),list(columns.values())
    col_tree = STRtree(col_shapes)
    results,issues,cache = [],[],{}
    for rule,unit in controls:
        code,name = rule["id"],rule["seed"]
        row = {"control":rule,"status":"not_measurable","measured_mm":None,"delta_mm":None}
        results.append(row)
        try:
            if name not in mapping:
                raise ValueError("a unique verified room seed is required")
            i = mapping[name]
            room = rooms[i]
            row["clear_space"] = i+1
            center = Point(rule["point"])
            if not room.contains(center) or room.boundary.distance(center)<=limit:
                raise ValueError("station is outside the selected clear room or on its boundary")
            if i not in cache:
                cache[i] = _room_edges(room)
            edges,edge_tree = cache[i]
            x,y = rule["point"]
            dx,dy = unit
            x0,y0,x1,y1 = room.bounds
            far = 2*math.hypot(x1-x0,y1-y0)
            line = LineString([(x-far*dx,y-far*dy),(x+far*dx,y+far*dy)])
            # Order every hit on the actual ring, including inner rings and concave returns.
            hits = [(float((u-x)*dx+(v-y)*dy),(float(u),float(v)))
                    for u,v in get_coordinates(line.intersection(room.boundary))]
            left = max((hit for hit in hits if hit[0]<-limit),default=None)
            right = min((hit for hit in hits if hit[0]>limit),default=None)
            if left is None or right is None:
                raise ValueError("no two opposite boundary intersections")
            pts = [left[1],right[1]]
            row["endpoints_mm"] = pts
            contacts = []
            for xy in pts:
                p = Point(xy)
                cut = list(_near(p,seals,seals_index,limit))
                if cut:
                    raise ValueError(f"span meets virtual opening {caps[cut[0]]['id']}, not a solid face")
                if not _face(p,unit,edges,edge_tree,limit):
                    raise ValueError("span meets a corner or grazes a boundary")
                cols = list(_near(p,col_shapes,col_tree,limit))
                wall = walls.distance(p)<=limit
                if int(wall)+len(cols)!=1:
                    raise ValueError("ambiguous wall or column contact")
                contacts.append("wall" if wall else "column:"+col_names[cols[0]])
            measured = math.dist(*pts)
            delta = measured-rule["value_mm"]
            row.update(contacts=contacts,measured_mm=measured,delta_mm=delta,status="checked")
            if abs(delta)>rule["tolerance_mm"]+limit:
                row["status"] = "outside_tolerance"
                raise ValueError(f"measured {measured:.12g} mm, required {rule['value_mm']:g} +/- {rule['tolerance_mm']:g} mm")
        except ValueError as exc:
            row["reason"] = str(exc)
            issues.append(f"{code}: clear span in {name}: {exc} ({rule['ref']})")
    return results,issues
