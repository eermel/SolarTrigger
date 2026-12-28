#!/usr/bin/env python3
"""Maintainer review only; never installs or overwrites production data."""
import argparse
import json
from pathlib import Path
import sys
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.camera_community import (catalog, document, from_issue, unpack, pack, MAX_ZIP)
from backend.runtime_paths import CONFIGS_DIR


def load(path):
    if path.stat().st_size > MAX_ZIP * 2:
        raise ValueError("Input too large")
    return unpack(path.read_bytes()) if path.suffix.lower() == ".zip" else from_issue(path.read_text())


def identity(doc):
    return doc["transport"], doc["profile"].get("manufacturer", "Sony").casefold(), doc["profile"]["model"].casefold()


def timing_evidence(doc):
    return doc["profile"].get("timing_contract") or doc.get("usb_timing")


def review(doc, previous):
    matches = [p for p in previous if identity(p) == identity(doc)]
    duplicates = [p for p in matches if p["measurement_sha256"] == doc["measurement_sha256"]]
    return {"decision": "DUPLICATE" if duplicates else "REVIEW_REQUIRED",
            "identity": identity(doc), "measurement_sha256": doc["measurement_sha256"],
            "evidence": doc["evidence"], "reported_reference_check": doc.get("reference_check_reported"),
            "incoming_timing": timing_evidence(doc),
            "references": [{"measurement_sha256": p["measurement_sha256"],
                            "timing": timing_evidence(p),
                            "changed_commands": sorted(k for k in set(p["profile"].get("commands", {})) |
                                                       set(doc["profile"].get("commands", {}))
                                                       if p["profile"].get("commands", {}).get(k) != doc["profile"].get("commands", {}).get(k))}
                           for p in matches],
            "physical_validation_required": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="Contribution ZIP or saved GitHub issue body")
    parser.add_argument("--against", type=Path, action="append", default=[], help="Previously accepted/staged contribution ZIP")
    parser.add_argument("--stage", type=Path, help="Optional review-only directory; stores ZIP, not a runtime profile")
    args = parser.parse_args()
    try:
        doc = load(args.input)
        old = list(catalog().values())
        for path in (CONFIGS_DIR / "sony_wifi_references/models").glob("*.json"):
            old.append(document("wifi", json.loads(path.read_text())))
        old.extend(load(p) for p in args.against)
        if args.stage and args.stage.exists():
            old.extend(load(p) for p in args.stage.glob("*.zip"))
        report = review(doc, old)
        if args.stage and report["decision"] != "DUPLICATE":
            args.stage.mkdir(parents=True, exist_ok=True)
            dest = args.stage / (doc["measurement_sha256"] + ".zip")
            with dest.open("xb") as stream:
                stream.write(pack(doc))
            report["staged"] = str(dest)
        print(json.dumps(report, indent=2))
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError, RuntimeError, zipfile.BadZipFile) as exc:
        parser.exit(2, f"Contribution rejected: {type(exc).__name__}\n")


if __name__ == "__main__":
    main()
