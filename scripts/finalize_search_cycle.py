#!/usr/bin/env python3
"""Report search progress and reset markers only after every category completes."""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from datetime import datetime, timezone, timedelta
from pathlib import Path
from plan_category_search import catalog_progress


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--cycle-file", type=Path, required=True)
    parser.add_argument("--parameters-dir", type=Path, default=Path("parameters/catalog/zh-Hans"))
    parser.add_argument("--category-configs", type=Path, default=Path("config/categories"))
    args = parser.parse_args()
    progress = catalog_progress(args.parameters_dir, args.category_configs, args.state_dir)
    paths = [args.state_dir / f"{category}.json" for category in progress
             if (args.state_dir / f"{category}.json").exists()]
    if not paths:
        raise SystemExit("no category search states found")
    states = [(path, json.loads(path.read_text(encoding="utf-8-sig"))) for path in paths]
    total = sum(total for total, _ in progress.values())
    pending = sum(pending for _, pending in progress.values())
    searched = total - pending
    complete = pending == 0
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    lines = ["## 第二步逐类搜索进度", "", f"- 总进度：**{searched}/{total}（{searched * 100 // total if total else 0}%）**", ""]
    lines.append(f"- 本批结束后仍待搜索：**{pending} 本**")
    for category, (count, remaining) in progress.items():
        lines.append(f"- {category}: {count - remaining}/{count}, 待搜索 {remaining}")
    statuses=Counter(entry.get("outcome","legacy_or_unattempted")
                     for _,doc in states for entry in doc.get("entries",{}).values())
    lines.append("")
    lines.append("最近证据（状态文件，不等同发布数）：" + json.dumps(statuses,ensure_ascii=False))
    if complete:
        stamp = datetime.now(timezone.utc).isoformat()
        cycle_count = max(int(s.get("cycleCount", 0)) for _, s in states) + 1
        reset_count = 0
        for path, state in states:
            for entry in state.get("entries", {}).values():
                if entry.get("status") == "searched":
                    entry["status"] = "pending"
                    entry["searchedAt"] = ""
                    reset_count += 1
            total_n = len(state.get("entries", {}))
            state.update({"searched": 0, "pending": total_n,
                          "complete": False, "cycleCount": cycle_count,
                          "lastCycleCompletedAt": stamp})
            path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        lines.extend(["", f"整轮完成（cycle {cycle_count}）：{reset_count} 个条目重置为 pending，从头开始新一轮搜索以保持数据有效性。结果文件继续保留，供发布使用。"])
    args.cycle_file.parent.mkdir(parents=True, exist_ok=True)
    args.cycle_file.write_text(json.dumps({
        "schema": "comic_search_cycle_v1",
        "updatedAt": datetime.now(timezone.utc).isoformat(),
        "readyForDomainAnalysis": complete,
        "outcomes": dict(statuses),
        "searched": searched,
        "pending": pending,
        "total": total,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as stream:
            stream.write("\n".join(lines) + "\n")
    output = os.getenv("GITHUB_OUTPUT")
    if output:
        with Path(output).open("a", encoding="utf-8") as stream:
            stream.write(f"cycle_complete={'true' if complete else 'false'}\n")
            # 永久循环：整轮完成后 state 已重置为全量 pending，必须继续触发下一轮；
            # 仅当目录为空（total=0）时才停止自触发。
            stream.write(f"pending={'true' if total > 0 else 'false'}\n")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
