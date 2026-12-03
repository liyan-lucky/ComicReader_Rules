"""Delete completed Actions runs across the repository, leaving live runs alone."""
import os
import subprocess
from pathlib import Path


def api(*args):
    return subprocess.run(["gh", "api", *args], capture_output=True, encoding="utf-8", check=True).stdout


def clean(repo, current_id, dry_run):
    endpoint = f"repos/{repo}/actions/runs"
    # Finish listing before any deletion so changing pages do not skip records.
    # The unfiltered endpoint also avoids the 1,000-result cap of status searches.
    listing = api("--paginate", f"{endpoint}?per_page=100",
                  "--jq", ".workflow_runs[] | [.id, .status] | @tsv")
    runs = dict(line.split("\t", 1) for line in listing.splitlines() if line)
    stats = {"eligible": 0, "protected": 0, "deleted": 0, "failed": 0}
    for run_id, status in reversed(list(runs.items())):
        if run_id == current_id or status != "completed":
            stats["protected"] += 1
            continue
        stats["eligible"] += 1
        if dry_run:
            continue
        path = f"{endpoint}/{run_id}"
        try:
            # A completed run can be requeued after the initial listing.
            if api(path, "--jq", ".status").strip() != "completed":
                stats["protected"] += 1
                continue
            api("--method", "DELETE", path)
            stats["deleted"] += 1
        except subprocess.CalledProcessError as error:
            if "HTTP 404" not in error.stderr:
                stats["failed"] += 1
                print(f"Run {run_id} could not be processed: {error.stderr.strip()}", flush=True)
    return stats


def main():
    dry_run = os.environ.get("DRY_RUN", "true").lower() != "false"
    current_id = os.environ["CURRENT_RUN_ID"]
    if not current_id.isdecimal():
        raise SystemExit("Missing current Actions run ID")
    stats = clean(os.environ["REPO"], current_id, dry_run)
    summary = (
        "## Actions 运行记录清理\n\n"
        f"- 预览模式：{dry_run}\n"
        f"- 初次扫描符合清理条件：{stats['eligible']} 条\n"
        f"- 保留未完成的任务及当前清理任务：{stats['protected']} 条\n"
        f"- 实际删除：{stats['deleted']} 条\n"
        f"- 处理失败：{stats['failed']} 条\n"
    )
    Path("cleanup-summary.md").write_text(summary, encoding="utf-8")
    print(summary)
    return 1 if stats["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
