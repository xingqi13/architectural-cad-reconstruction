"""Recheck an exported plan against the input used to build it. Writes JSON only."""
import argparse
import json
from pathlib import Path
import ezdxf
import cad_batch as cad


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--dxf", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    report = {"drawing":args.dxf.name, "status":"review_required"}
    try:
        data = json.loads(args.input.read_text(encoding="utf-8-sig"))
        model = cad.prepare(data)
        doc = ezdxf.readfile(args.dxf)
        review = cad.assess_rooms(data, model, doc)
        report["room_review"] = review
        report["status"] = cad.review_status(review)
        report["annotation_status"] = review["annotations"]["status"]
        report["review_items"] = review["review_items"]
    except (ValueError, TypeError, KeyError, OSError, ezdxf.DXFError) as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
    args.report.parent.mkdir(parents=True, exist_ok=True)
    with args.report.open("x", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2, allow_nan=False)
    print(report["status"], report.get("annotation_status",""), report.get("error",""))
    return 0 if report["status"] in {"seeded_geometry_checked","geometry_checked_with_notes"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
