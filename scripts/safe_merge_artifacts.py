#!/usr/bin/env python3
"""Safely merge category artifacts without overwriting better local data."""
import json
import os
import sys
from pathlib import Path

def load_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except Exception:
        return None

def get_updated_at(path):
    d = load_json(path)
    if d and isinstance(d, dict):
        return d.get("updatedAt", "")
    return ""

def merge_file(src, dst):
    """Copy src to dst only if dst doesn't exist or src is newer."""
    if not os.path.exists(src):
        return False
    if not os.path.exists(dst):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        os.replace(src, dst)
        print(f"  {dst}: new (copied)")
        return True
    src_mtime = os.path.getmtime(src)
    dst_mtime = os.path.getmtime(dst)
    if src_mtime > dst_mtime:
        os.replace(src, dst)
        print(f"  {dst}: updated (src newer)")
        return True
    print(f"  {dst}: skipped (dst newer or same)")
    return False

def merge_state(merged_dir, repo_dir):
    """Merge state files - artifact state (rebuilt from current parameters works) is authoritative."""
    merged_state = Path(merged_dir) / "state" / "search" / "zh-Hans"
    repo_state = Path(repo_dir) / "state" / "search" / "zh-Hans"
    if not merged_state.exists():
        return
    repo_state.mkdir(parents=True, exist_ok=True)
    import shutil
    for f in merged_state.glob("*.json"):
        dst = repo_state / f.name
        src_doc = load_json(f)
        if not src_doc or not isinstance(src_doc, dict):
            continue
        src_entries = src_doc.get("entries", {})
        if not dst.exists():
            shutil.copy2(f, dst)
            print(f"  state/{f.name}: new ({len(src_entries)} entries)")
            continue
        dst_doc = load_json(dst)
        if not isinstance(dst_doc, dict):
            shutil.copy2(f, dst)
            print(f"  state/{f.name}: replaced (dst unreadable)")
            continue
        if not src_entries:
            print(f"  state/{f.name}: kept local (artifact has no entries)")
            continue
        searched = sum(1 for e in src_entries.values() if e.get("status") == "searched")
        total = len(src_entries)
        merged_doc = dict(src_doc)
        merged_doc.update({
            "entries": src_entries,
            "total": total,
            "searched": searched,
            "pending": total - searched,
            "complete": searched == total,
        })
        dst.write_text(json.dumps(merged_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        stale = sum(1 for wid in dst_doc.get("entries", {}) if wid not in src_entries)
        print(f"  state/{f.name}: replaced with artifact ({total} total, {searched} searched, {stale} stale entries dropped)")

def merge_audits(merged_dir, repo_dir):
    """Merge by work and detail URL; keep stronger historical evidence."""
    incoming = Path(merged_dir) / "generated" / "v3" / "audits"
    current = Path(repo_dir) / "generated" / "v3" / "audits"
    if not incoming.exists():
        return
    current.mkdir(parents=True, exist_ok=True)

    def read_rows(path):
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]

    def key(item):
        return item.get("workId"), item.get("detailUrl")

    for source in incoming.glob("*.jsonl"):
        destination = current / source.name
        existing = read_rows(destination)
        rows = {key(item): item for item in existing}
        for item in read_rows(source):
            previous = rows.get(key(item), {})
            if previous.get("status") != "verified" or item.get("status") == "verified":
                rows[key(item)] = item
        merged = list(rows.values())
        if merged != existing:
            destination.write_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in merged), encoding="utf-8")
        print(f"  audits/{source.name}: {len(existing)} existing, {len(merged)} after merge")


def main():
    merged_dir = sys.argv[1] if len(sys.argv) > 1 else "merged"
    repo_dir = sys.argv[2] if len(sys.argv) > 2 else "."
    print("Merging state files...")
    merge_state(merged_dir, repo_dir)
    print("Merging audit files...")
    merge_audits(merged_dir, repo_dir)
    print("Merge complete!")

if __name__ == "__main__":
    main()
