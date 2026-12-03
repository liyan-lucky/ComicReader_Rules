"""Merge domain reports without losing a previously verified rule on failure."""
import json
import shutil
import sys
from pathlib import Path

incoming, current = map(Path, sys.argv[1:])
current.mkdir(parents=True, exist_ok=True)
for report in sorted(incoming.glob("*.json")):
    data = json.loads(report.read_text(encoding="utf-8-sig"))
    if report.stem != data.get("domain"):
        raise ValueError(f"Domain report filename mismatch: {report.name}")
    destination = current / report.name
    if not destination.exists() or data.get("status") == "verified":
        shutil.copyfile(report, destination)
