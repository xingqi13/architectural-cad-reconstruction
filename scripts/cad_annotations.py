"""Place generated opening tags; check flat left-baseline TEXT on the saved drawing."""
from __future__ import annotations

import math
from collections import Counter

from ezdxf import bbox
from shapely import STRtree
from shapely.geometry import Point, Polygon, LineString, box


def parse_textboxes(log):
    """Match AutoCAD's local TEXTBOX extents to DXFOUT handles on the same reopen."""
    boxes = {}
    for line in log.splitlines():
        if not line.startswith("WBBOX="):
            continue
        values = line[6:].split("|")
        if len(values)!=5:
            continue
        try:
            x0,y0,x1,y1 = [float(s.replace(",",".")) for s in values[1:]]
        except ValueError:
            continue
        if all(math.isfinite(v) for v in (x0,y0,x1,y1)) and x0<x1 and y0<y1:
            boxes[values[0].upper()] = (x0,y0,x1,y1)
    return boxes


def text_box(e, native=None):
    attr = e.dxf
    origin = attr.insert
    flat = (not attr.rotation and not attr.halign and not attr.valign
            and not attr.text_generation_flag and tuple(attr.extrusion)==(0,0,1)
            and not origin.z and not attr.thickness)
    if native and flat and attr.handle.upper() in native:
        x0,y0,x1,y1 = native[attr.handle.upper()]
        return box(origin.x+x0,origin.y+y0,origin.x+x1,origin.y+y1),"AutoCAD_TEXTBOX"
    bounds = bbox.extents([e])
    if not bounds.has_data:
        return None,"unmeasured"
    return box(bounds.extmin.x,bounds.extmin.y,bounds.extmax.x,bounds.extmax.y),(
        "DXF_estimate" if flat else "nonstandard_DXF_estimate")


def opening_strokes(doc):
    """Index linework and arc bounds. Only direct line/arc symbols are supported."""
    shapes,parts = [],[]
    for ref in doc.modelspace().query("INSERT"):
        layer = ref.dxf.layer.upper()
        if layer not in ("A-DOOR","A-WINDOW"):
            continue
        for e in ref.virtual_entities():
            if e.dxftype()=="LINE":
                shapes.append(LineString([(v.x,v.y) for v in (e.dxf.start,e.dxf.end)]))
                parts.append(("door_leaf" if layer=="A-DOOR" else "window_line",None))
            elif e.dxftype()=="ARC":
                p,r = e.dxf.center,e.dxf.radius
                shapes.append(box(p.x-r,p.y-r,p.x+r,p.y+r))
                parts.append(("door_arc",e))
    return STRtree(shapes),parts


def arc_touches(arc, bounds):
    """Exact circle/box intersection candidates, filtered to the counterclockwise ARC interval."""
    x0,y0,x1,y1 = bounds
    p,r = arc.dxf.center,arc.dxf.radius
    if r<=0:
        return True
    a = math.radians(arc.dxf.start_angle)
    sweep = math.radians((arc.dxf.end_angle-arc.dxf.start_angle)%360)
    choices = [a,a+sweep]
    for x in (x0,x1):
        d = (x-p.x)/r
        if abs(d)<=1:
            theta = math.acos(d)
            choices.extend([theta,-theta])
    for y in (y0,y1):
        d = (y-p.y)/r
        if abs(d)<=1:
            theta = math.asin(d)
            choices.extend([theta,math.pi-theta])
    eps = 32*math.ulp(max(abs(x0),abs(x1),abs(y0),abs(y1),abs(r),1.0))
    for angle in choices:
        if (angle-a)%math.tau>sweep+1e-12:
            continue
        x,y = p.x+r*math.cos(angle),p.y+r*math.sin(angle)
        if x0-eps<=x<=x1+eps and y0-eps<=y<=y1+eps:
            return True
    return False


def stroke_hits(rect, index):
    tree,parts = index
    hits = set()
    for j in tree.query(rect,predicate="intersects"):
        label,arc = parts[j]
        if arc is None or arc_touches(arc,rect.bounds):
            hits.add(label)
    return hits


def with_mark(text, evidence):
    return str(text)+(" VERIFY" if evidence=="estimated" else "")


def font_support(name, text):
    """Check the local glyph map by file name. No font file is copied or embedded."""
    wanted = {ord(k) for k in text if ord(k)>127 and not k.isspace()}
    if not wanted:
        return True
    try:
        from ezdxf.fonts import fonts
        fm = fonts.font_manager
        if not name or not fm.has_font(name) or not name.lower().endswith((".ttf",".ttc",".otf")):
            return False
        cmap = fm.get_ttf_font(name).getBestCmap() or {}
        return all(cmap.get(code) not in (None,".notdef") for code in wanted)
    except (ImportError,AttributeError,KeyError,ValueError,OSError,TypeError):
        return False


def supported_style(doc, text):
    if text.isascii():
        return "Standard"
    candidates = ("simhei.ttf","Deng.ttf","msyh.ttc","simsun.ttc","NotoSansSC-Regular.ttf",
                  "SourceHanSansSC-Regular.otf","NotoSansCJK-Regular.ttc","ARIALUNI.ttf")
    for i,name in enumerate(candidates):
        if not font_support(name,text):
            continue
        key = "WB_TEXT_"+str(i+1)
        if key not in doc.styles:
            from ezdxf.fonts import fonts
            face = fonts.font_manager.get_font_face(name)
            style = doc.styles.new(key,dxfattribs={"font":face.filename})
            if hasattr(style,"set_extended_font_data"):
                style.set_extended_font_data(face.family)
        return key
    return "Standard"


def set_generated_text_styles(doc):
    for entity in doc.modelspace().query("TEXT"):
        if not entity.dxf.text.isascii():
            entity.dxf.style = supported_style(doc,entity.dxf.text)


def place_tags(doc, model):
    """Only newly generated opening numbers can move. Source text and seed coordinates stay fixed."""
    msp = doc.modelspace()
    set_generated_text_styles(doc)
    if not model["openings"]:
        return
    strokes = opening_strokes(doc)
    reserved = []
    for e in msp.query("TEXT"):
        rect,_ = text_box(e)
        if rect is not None:
            reserved.append(rect)
    if "WB_TAG" not in doc.appids:
        doc.appids.new("WB_TAG")
    for op in model["openings"]:
        label = with_mark(op["id"],op["evidence"])
        height = 100
        tag = msp.add_text(label,dxfattribs={"insert":(0,0),"height":height,"layer":"A-ANNO"})
        tag.dxf.style = supported_style(doc,label)
        rect,_ = text_box(tag)
        tx,ty = op["tangent"]
        nx,ny = op["normal"]
        x,y = op["center"]
        x0,y0,x1,y1 = rect.bounds
        width,h = x1-x0,y1-y0
        # Layout spacing is a fraction of glyph height, not a structural clearance.
        depth = op["host_width"]/2 + (abs(nx)*width+abs(ny)*h)/2
        preferred = -1 if op["kind"]=="door" and op["swing"]=="left" else 1
        selected = None
        for margin in (0.65,1.25,2.0):
            for sign in (preferred,-preferred):
                for shift in (0.0,-0.20,0.20):
                    dx,dy = sign*(depth+margin*height),shift*op["width"]
                    cx,cy = x+nx*dx+tx*dy,y+ny*dx+ty*dy
                    pad = 0.25*height
                    candidate = box(cx-width/2-pad,cy-h/2-pad,cx+width/2+pad,cy+h/2+pad)
                    if (model["wall_before"].intersects(candidate) or stroke_hits(candidate,strokes)
                            or any(candidate.intersects(r) for r in reserved)):
                        continue
                    selected = (cx-(x0+x1)/2,cy-(y0+y1)/2)
                    break
                if selected is not None:
                    break
            if selected is not None:
                break
        point = selected if selected is not None else (x+nx*130,y+ny*130)
        tag.dxf.insert = point
        tag.set_xdata("WB_TAG",[(1000,op["id"]),(1010,(*point,0)),(1070,int(selected is not None))])
        reserved.append(box(point[0]+x0,point[1]+y0,point[0]+x1,point[1]+y1))


PURPOSE_NOTES = {"demo":"DEMO ONLY - NOT PROJECT DIMENSIONS",
                 "field_review":"FIELD REVIEW - VERIFY UNCERTAIN DATA"}
WALL_WARNING = "ESTIMATED WALLS - FIELD VERIFY"


def check_notices(model, purpose, actual):
    """Only evaluate known warnings for this plan, allowing additional project notes."""
    if purpose not in PURPOSE_NOTES:
        return []
    required = Counter([PURPOSE_NOTES[purpose]])
    walls = [k for k,w in model["walls"].items() if w["evidence"]=="estimated"]
    cols = [k for k,c in model["columns"].items() if c["spec"]["evidence"]=="estimated"]
    required.update(f"{key} EST VERIFY" for key in walls+cols)
    if purpose=="field_review" and walls:
        required[WALL_WARNING] += 1
    managed = set(required)|set(PURPOSE_NOTES.values())|{WALL_WARNING}
    return [{"reason":"review_notice_count","text":text,"expected":required[text],"observed":actual[text]}
            for text in sorted(managed) if actual[text]!=required[text]]


def review_text(doc, model, walls, columns, caps, limit, native=None, purpose=None):
    """Screen regenerated modelspace text boxes; do not confuse a bounding box with glyph outlines."""
    rows,rects,findings = [],[],[]
    strokes = opening_strokes(doc)
    col_index = STRtree(list(columns.values()))
    cap_index = STRtree([Polygon(q["corners_mm"]) for q in caps])
    room_labels = [(with_mark(r["text"],r["evidence"]),r.get("display_point",r["point"])) for r in model["labels"]]
    expected = Counter(x for x,_ in room_labels)
    expected.update(with_mark(op["id"],op["evidence"]) for op in model["openings"])
    ids = {q["id"]:with_mark(q["id"],q["evidence"]) for q in model["openings"]}
    actual,origins,tags = Counter(),{},set()
    notices = Counter()
    for e in doc.modelspace():
        attr = e.dxf
        layer = attr.layer.upper()
        if layer not in ("A-NOTE","A-ANNO"):
            continue
        if e.dxftype()!="TEXT":
            findings.append({"handle":attr.handle,"reason":"unsupported_annotation_entity"})
            continue
        text = attr.text
        if layer=="A-ANNO":
            actual[text]+=1
            origins.setdefault(text,[]).append((attr.insert.x,attr.insert.y))
        else:
            notices[text]+=1
        rect,method = text_box(e,native)
        row = {"handle":attr.handle,"text":text,"layer":layer,"method":method,
               "bounds_mm":list(rect.bounds) if rect is not None else None,"hits":[]}
        if not text.isascii():
            style = doc.styles.get(attr.style) if attr.style in doc.styles else None
            font = style.dxf.font if style is not None else ""
            row["font_reference"] = font
            row["local_glyph_map_checked"] = font_support(font,text)
            if not row["local_glyph_map_checked"]:
                row["hits"].append("unverified_unicode_font")
        rows.append(row)
        rects.append(rect)
        if e.has_xdata("WB_TAG"):
            meta = e.get_xdata("WB_TAG")
            if len(meta)!=3 or [t.code for t in meta]!=[1000,1010,1070]:
                row["hits"].append("invalid_opening_tag")
            else:
                oid,origin,placed = (t.value for t in meta)
                row["opening_id"] = oid
                if ids.get(oid)!=text or oid in tags:
                    row["hits"].append("unknown_or_duplicate_tag")
                if math.dist(attr.insert,origin)>limit:
                    row["hits"].append("moved_tag")
                if not placed:
                    row["hits"].append("no_free_tag_position")
                tags.add(oid)
        if attr.invisible or layer not in doc.layers or doc.layers.get(layer).is_off() or doc.layers.get(layer).is_frozen():
            row["hits"].append("hidden")
        if layer in doc.layers and not doc.layers.get(layer).dxf.plot:
            row["hits"].append("layer_plot_disabled")
        if rect is None:
            row["hits"].append("text_bounds_unavailable")
            continue
        if method=="nonstandard_DXF_estimate":
            row["hits"].append("check_text_transform")
        if walls.intersects(rect):
            row["hits"].append("wall")
        if len(col_index.query(rect,predicate="intersects")):
            row["hits"].append("column")
        if len(cap_index.query(rect,predicate="intersects")):
            row["hits"].append("aperture")
        row["hits"].extend(sorted(stroke_hits(rect,strokes)))
    tree = STRtree(rects)
    for i,rect in enumerate(rects):
        if rect is None:
            continue
        for j in sorted(tree.query(rect,predicate="intersects")):
            if i<j:
                rows[i]["hits"].append("text:"+rows[j]["handle"])
                rows[j]["hits"].append("text:"+rows[i]["handle"])
    findings.extend(check_notices(model,purpose,notices))
    for value in sorted(set(expected)|set(actual)):
        if expected[value]!=actual[value]:
            findings.append({"text":value,"reason":"annotation_count","expected":expected[value],"observed":actual[value]})
    for value,pt in room_labels:
        positions = origins.get(value,[])
        i = next((k for k,p in enumerate(positions) if math.dist(p,pt)<=limit),None)
        if i is None:
            findings.append({"text":value,"reason":"room_text_missing_or_moved","expected_mm":pt})
        else:
            positions.pop(i)
    if "WB_TAG" in doc.appids:
        findings.extend({"opening_id":k,"reason":"missing_tag_identity"} for k in sorted(set(ids)-tags))
    findings.extend({"handle":r["handle"],"text":r["text"],"hits":r["hits"]} for r in rows if r["hits"])
    counts = Counter(r["method"] for r in rows)
    return {"status":"review_required" if findings else "no_box_conflicts_detected",
            "methods":dict(counts),"findings":findings,"texts":rows,
            "limits":"Flat modelspace TEXT only. Local glyph maps and text boxes cannot certify display on another device. Verify fonts and the plotted drawing."}
