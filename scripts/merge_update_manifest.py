"""Rebase independent manifest sections without discarding either publisher."""
import json
import subprocess
from pathlib import Path

MANIFEST = "generated/update_manifest.json"


def merge(base, remote, local):
    result = dict(remote)
    missing = object()
    for key in base.keys() | local.keys():
        if key == "updatedAt" or (key in base and key in local and base[key] == local[key]):
            continue
        if key not in local:
            raise ValueError(f"Refusing to remove manifest section: {key}")
        if remote.get(key, missing) != base.get(key, missing) and remote.get(key, missing) != local[key]:
            raise ValueError(f"Concurrent changes to manifest section: {key}")
        result[key] = local[key]
    stamp = max(remote.get("updatedAt", ""), local.get("updatedAt", ""))
    if stamp:
        result["updatedAt"] = stamp
    return result


def main():
    def stage(number):
        blob = subprocess.check_output(["git", "show", f":{number}:{MANIFEST}"])
        return json.loads(blob)

    updated = merge(stage(1), stage(2), stage(3))
    Path(MANIFEST).write_text(json.dumps(updated, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
