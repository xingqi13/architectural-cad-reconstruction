"""Controlled corners and T joints. Input axes, openings and widths stay fixed."""
from __future__ import annotations
import math
from collections import defaultdict

from shapely import STRtree
from shapely.geometry import MultiPoint, Point, Polygon


def dot(u,v):
    return u[0]*v[0]+u[1]*v[1]


def cross(u,v):
    return u[0]*v[1]-u[1]*v[0]


def vector(p,q):
    return q[0]-p[0],q[1]-p[1]


def direction(w,end):
    xy = vector(w[end],w["b" if end=="a" else "a"])
    return tuple(t/w["axis"].length for t in xy)


def original_cap(w,end):
    """Left and right, looking into the segment from this endpoint."""
    unit = direction(w,end)
    pts = list(w["solid"].exterior.coords)[:-1]
    pts.sort(key=lambda xy:dot(unit,vector(w[end],xy)))
    return sorted(pts[:2],key=lambda xy:-cross(unit,vector(w[end],xy)))


def scalar(v):
    return type(v) in (int,float) and math.isfinite(v)


def controls(plan,walls):
    rules = plan.get("wall_corners",[])
    if not isinstance(rules,list):
        raise ValueError("wall_corners must be a list")
    table,ids = {},set()
    for rule in rules:
        fields = {"id","members","face_points_mm","max_shift_mm","tolerance_mm","ref"}
        if not isinstance(rule,dict) or set(rule)!=fields:
            raise ValueError("Wall corner requires id, two members, face_points_mm, max_shift_mm, tolerance_mm and ref")
        name,pair,pts = rule["id"],rule["members"],rule["face_points_mm"]
        if (not all(isinstance(rule[k],str) and rule[k].strip() for k in ("id","ref"))
                or name in ids or not isinstance(pair,list) or len(pair)!=2
                or not all(isinstance(k,str) and k in walls for k in pair)
                or pair[0]==pair[1] or frozenset(pair) in table
                or not isinstance(pts,list) or len(pts)!=2
                or not all(isinstance(p,list) and len(p)==2 and all(map(scalar,p)) for p in pts)
                or pts[0]==pts[1] or not all(scalar(rule[k]) and rule[k]>=0 for k in ("max_shift_mm","tolerance_mm"))):
            raise ValueError(f"{name}: invalid or duplicate wall corner control")
        ids.add(name)
        table[frozenset(pair)] = rule
    return table


def prepare(plan,walls,columns):
    """Both calculated face intersections must match the supplied pair. No snapping."""
    controls_by_pair = controls(plan,walls)
    locked = {str(w["id"]) for w in plan["walls"] if w.get("locked")}
    endpoints = defaultdict(list)
    for key,w in walls.items():
        for end in ("a","b"):
            endpoints[w[end]].append((key,end))
    controls_used,unresolved,regions = [],[],[]
    changes = {}
    keys = list(walls)
    raw_tree = STRtree([walls[k]["solid"] for k in keys])
    for p,pair in endpoints.items():
        if len(pair)!=2:
            continue
        (i,ei),(j,ej) = pair
        x,y = walls[i],walls[j]
        u,v = direction(x,ei),direction(y,ej)
        sine,cosine = cross(u,v),dot(u,v)
        rule = controls_by_pair.pop(frozenset((i,j)),None)
        if abs(sine)<1e-10:
            if rule:
                raise ValueError(f"{i}/{j}: corner directions are parallel or unstable")
            continue
        a,b = x["width"]/2,y["width"]/2
        if rule is None:
            if abs(cosine)>1e-10 or a!=b:
                # A column that completely encloses the joint owns the visible edge.
                # Do not conceal a partially exposed return at a wall-column joint.
                if columns:
                    offsets = original_cap(x,ei)+original_cap(y,ej)
                    t = (b+a*cosine)/abs(sine)
                    h = math.copysign(a,sine)
                    offsets.extend((p[0]+z*(u[0]*t-u[1]*h),p[1]+z*(u[1]*t+u[0]*h)) for z in (1,-1))
                    footprint = MultiPoint(offsets+[p]).convex_hull
                    if any(c["solid"].covers(footprint) for c in columns.values()):
                        continue
                unresolved.append({"check":"confirm_wall_corner","members":[i,j],"axis_corner_mm":p,
                                   "angle_deg":math.degrees(math.atan2(abs(sine),cosine)),
                                   "thickness_mm":[2*a,2*b],"reason":"uncertified square end caps"})
            continue
        tag = rule["id"]
        if i in locked or j in locked:
            raise ValueError(f"{tag}: locked wall corner")
        # Offsets intersect at P +/- vector. Use the same two coordinates for both walls.
        tangent = (b+a*cosine)/abs(sine)
        side = math.copysign(a,sine)
        delta = (u[0]*tangent-u[1]*side,u[1]*tangent+u[0]*side)
        inner,outer = [(p[0]+s*delta[0],p[1]+s*delta[1]) for s in (1,-1)]
        if not all(map(scalar,inner+outer)):
            raise ValueError(f"{tag}: unstable corner geometry")
        cap = [inner,outer]
        refs = rule["face_points_mm"]
        def error(points):
            return max(math.dist(pt,ref) for pt,ref in zip(points,refs))
        calculated = min([cap,cap[::-1]],key=error)
        lim = min(1e-7,32*math.ulp(max(1.,*(abs(t) for t in inner+outer))))
        if error(calculated)>rule["tolerance_mm"]+lim:
            raise ValueError(f"{tag}: face intersections conflict with evidence")
        former,shifts = [],[]
        for k,end,unit in ((i,ei,u),(j,ej,v)):
            w = walls[k]
            old = original_cap(w,end)
            new = sorted(cap,key=lambda xy:-cross(unit,vector(p,xy)))
            former.extend(old)
            if max(abs(dot(unit,vector(p,pt))) for pt in cap)>=w["axis"].length-lim:
                raise ValueError(f"{tag}: corner reaches the other end of {k}")
            shifts.extend(math.dist(o,q) for o,q in zip(old,new))
            changes[k,end] = new
        if max(shifts)>rule["max_shift_mm"]+lim:
            raise ValueError(f"{tag}: corner exceeds max_shift_mm")
        region = MultiPoint(former+cap+[p]).convex_hull
        conflicts = [keys[n] for n in raw_tree.query(region,predicate="intersects") if keys[n] not in (i,j)]
        if conflicts or any(region.intersects(c["solid"]) for c in columns.values()):
            raise ValueError(f"{tag}: corner overlaps another wall or column")
        regions.append((tag,region))
        controls_used.append({"control":rule,"axis_corner_mm":p,"calculated_mm":calculated,
                              "largest_cap_shift_mm":max(shifts)})
    if controls_by_pair:
        raise ValueError("Wall corner needs exactly two walls with a common endpoint")
    tees = prepare_tees(plan,walls,columns,locked,changes,regions,keys,raw_tree)
    for key in sorted({k for k,end in changes}):
        w = walls[key]
        left,right = [changes.get((key,end)) or original_cap(w,end) for end in ("a","b")]
        solid = Polygon(left+right)
        if (not solid.is_valid or not solid.area
                or any(dot(direction(w,"a"),vector(a,b))<=0 for a,b in zip(left,reversed(right)))):
            raise ValueError(f"{key}: corner corrections collapse a wall face")
        w["solid"] = solid
    if regions:
        index = STRtree([shape for tag,shape in regions])
        for k,(tag,shape) in enumerate(regions):
            if any(n!=k for n in index.query(shape,predicate="intersects")):
                raise ValueError(f"{tag}: intersecting corner control regions")
    return {"tees":tees,"controls":controls_used,"unresolved":unresolved,"protected":regions}


def check(model,material,limit,rings):
    """Match both visible wall vertices to their surveyed targets in either endpoint order."""
    if not model["controls"]:
        return [],[]
    points = [Point(xy) for ring in rings(material) for xy in list(ring.coords)[:-1]]
    if not points:
        return [],["No wall corner vertices in the drawing"]
    tree = STRtree(points)
    rows,issues = [],[]
    for item in model["controls"]:
        rule = item["control"]
        hits = [points[int(tree.nearest(Point(p)))].coords[0] for p in item["calculated_mm"]]
        delta = max(math.dist(a,b) for a,b in zip(hits,rule["face_points_mm"]))
        shifted = max(math.dist(a,b) for a,b in zip(hits,item["calculated_mm"]))
        valid = hits[0]!=hits[1] and delta<=rule["tolerance_mm"]+limit and shifted<=limit
        if not valid:
            issues.append(f"{rule['id']}: wall corner vertices missing or changed")
        rows.append({**item,"observed_mm":hits,"max_control_delta_mm":delta,
                     "max_export_delta_mm":shifted,"verified":valid})
    return rows,issues


def tee_controls(data,walls):
    rows = data.get("wall_tees",[])
    if not isinstance(rows,list):
        raise ValueError("wall_tees must be a list")
    rules,ids = {},set()
    for r in rows:
        fields = {"id","branch","end","host","face_points_mm","max_shift_mm","tolerance_mm","ref"}
        if (not isinstance(r,dict) or set(r)!=fields
                or not all(isinstance(r[k],str) and r[k].strip() for k in ("id","branch","end","host","ref"))):
            raise ValueError("A T joint requires id, branch, end, host, face_points_mm, max_shift_mm, tolerance_mm and ref")
        label,rays = r["id"],r["face_points_mm"]
        key = (r["branch"],r["end"])
        if (label in ids or key in rules or r["end"] not in ("start","end")
                or r["branch"] not in walls or r["host"] not in walls or r["branch"]==r["host"]
                or not isinstance(rays,list) or len(rays)!=2 or rays[0]==rays[1]
                or not all(isinstance(pt,list) and len(pt)==2 and all(map(scalar,pt)) for pt in rays)
                or not all(scalar(r[k]) and r[k]>=0 for k in ("max_shift_mm","tolerance_mm"))):
            raise ValueError(f"{label}: invalid or duplicate T joint control")
        ids.add(label)
        rules[key] = r
    return rules


def prepare_tees(data,walls,columns,locked,changes,regions,keys,solid_tree):
    """Terminate an isolated branch inside a continuous host. Preserve both axes and every exposed face."""
    from shapely.geometry import box
    rules = tee_controls(data,walls)
    model = {"controls":[],"candidates":[]}
    axes = STRtree([walls[k]["axis"] for k in keys])
    for key,w in walls.items():
        for end,label in (("a","start"),("b","end")):
            p = w[end]
            point = Point(p)
            rule = rules.get((key,label))
            hits = []
            for j in axes.query(box(p[0]-1e-7,p[1]-1e-7,p[0]+1e-7,p[1]+1e-7)):
                h = keys[j]
                if h==key:
                    continue
                line = walls[h]["axis"]
                resolution = min(1e-7,8*math.ulp(max(1.,*(abs(v) for v in line.bounds))))
                s = line.project(point)
                if resolution<s<line.length-resolution and line.distance(point)<=resolution:
                    hits.append((h,s))
            if len(hits)!=1 or (key,end) in changes:
                continue
            host,station = hits[0]
            if rule and rule["host"]!=host:
                continue
            main = walls[host]
            axis = direction(main,"a")
            unit = direction(w,end)
            normal = (-axis[1],axis[0])
            if dot(unit,normal)<0:
                normal = (-normal[0],-normal[1])
            slope = dot(unit,normal)
            if slope<1e-10:
                continue
            half,rad = main["width"]/2,w["width"]/2
            # The sign of normal is fixed by the branch direction, independent of host winding.
            old = original_cap(w,end)
            overrun = -min(dot(normal,vector(p,q)) for q in old)-half
            limit = min(1e-7,32*math.ulp(max(1.,*(abs(v) for v in main["solid"].bounds+w["solid"].bounds))))
            if not rule and overrun<=limit:
                continue
            def pair(depth):
                points = []
                for off in (rad,-rad):
                    offset = (-unit[1]*off,unit[0]*off)
                    t = (depth-dot(offset,normal))/slope
                    points.append((p[0]+offset[0]+t*unit[0],p[1]+offset[1]+t*unit[1]))
                return points
            inner,new = pair(half),pair(0)
            local = [dot(axis,vector(p,q)) for q in old+inner+new]
            lo,hi = min(local),max(local)
            def xy(s,d):
                return p[0]+axis[0]*s+normal[0]*d,p[1]+axis[1]*s+normal[1]*d
            back = [xy(lo,-half),xy(hi,-half)]
            region = MultiPoint(old+inner+new+back+[xy(lo,half),xy(hi,half)]).convex_hull
            if station+lo<=limit or station+hi>=main["axis"].length-limit:
                if rule:
                    raise ValueError(f"{rule['id']}: T joint reaches host end")
                continue
            conflict = (any(keys[j] not in (key,host) for j in solid_tree.query(region,predicate="intersects"))
                        or any(region.intersects(col["solid"]) for col in columns.values()))
            if conflict:
                if rule:
                    raise ValueError(f"{rule['id']}: T joint overlaps another wall or column")
                continue
            description = {"branch":key,"end":label,"host":host,"axis_point_mm":p,
                           "back_span_mm":back,"untrimmed_overrun_mm":max(0.,overrun)}
            if not rule:
                model["candidates"].append(description)
                continue
            tag = rule["id"]
            if key in locked or host in locked:
                raise ValueError(f"{tag}: locked T joint")
            refs = rule["face_points_mm"]
            def error(pts):
                return max(math.dist(a,b) for a,b in zip(pts,refs))
            calculated = min((inner,inner[::-1]),key=error)
            if error(calculated)>rule["tolerance_mm"]+limit:
                raise ValueError(f"{tag}: T joint face intersections conflict with evidence")
            if max(abs(dot(unit,vector(p,q))) for q in new+inner)>=w["axis"].length-limit:
                raise ValueError(f"{tag}: T joint reaches the far end of the branch")
            shift = max(math.dist(a,b) for a,b in zip(old,new))
            if shift>rule["max_shift_mm"]+limit:
                raise ValueError(f"{tag}: T joint exceeds max_shift_mm")
            changes[key,end] = new
            regions.append((tag,region))
            model["controls"].append({**description,"control":rule,"calculated_mm":calculated,
                                      "largest_cap_shift_mm":shift})
            rules.pop((key,label))
    if rules:
        raise ValueError("T joint requires a single continuous host through the specified branch endpoint")
    return model


def check_tees(model,material,limit,rings):
    """Verify exposed contact vertices and actual uninterrupted rear edge across the cap footprint."""
    from shapely.geometry import LineString,box
    tees = model["tees"]
    if not (tees["controls"] or tees["candidates"]):
        return [],[],[]
    rows,errors = check(tees,material,limit,rings)
    errors = [v.replace("wall corner vertices","T joint contact vertices") for v in errors]
    edges = [LineString((a,b)) for ring in rings(material)
             for a,b in zip(ring.coords, list(ring.coords)[1:]) if a!=b]
    index = STRtree(edges)
    pending = []
    for item in rows+tees["candidates"]:
        a,b = item["back_span_mm"]
        length = math.dist(a,b)
        if length<=limit:
            raise ValueError("T joint span below drawing resolution")
        u = tuple(t/length for t in vector(a,b))
        x0,y0,x1,y1 = LineString((a,b)).bounds
        spans = []
        for j in index.query(box(x0-limit,y0-limit,x1+limit,y1+limit)):
            offsets = [vector(a,q) for q in edges[j].coords]
            if max(abs(cross(u,q)) for q in offsets)>limit:
                continue
            lo,hi = sorted(dot(u,q) for q in offsets)
            if lo<length and hi>0:
                spans.append((max(0.,lo),min(length,hi)))
        end,gap = 0.,0.
        for left,right in sorted(spans):
            gap = max(gap,left-end)
            end = max(end,right)
        gap = max(gap,length-end)
        if "control" not in item:
            if gap>limit:
                pending.append({"check":"confirm_branch_return",**item,"largest_back_gap_mm":gap})
        else:
            item.update(largest_back_gap_mm=gap,back_continuous=gap<=limit)
            if gap>limit:
                item["verified"] = False
                errors.append(f"{item['control']['id']}: T joint host back edge discontinuous")
    return rows,errors,pending
