"""Preview all records or drain a fixed set of completed runs in safe batches."""
import gzip
import json
import os
import time
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BATCH_SIZE = 200
RETAINED = {404, 409, 422}


def api(path, method="GET", **params):
    url = os.environ.get("GITHUB_API_URL", "https://api.github.com") + "/" + path
    if params:
        url += "?" + urlencode(params)
    request = Request(url, method=method, headers={
        "Authorization": "Bearer " + os.environ["GH_TOKEN"],
        "Accept": "application/vnd.github+json",
        "Accept-Encoding": "gzip",
    })
    for attempt in range(4):
        try:
            with urlopen(request, timeout=20) as response:
                body = response.read()
                if response.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return json.loads(body) if body else {}
        except HTTPError as error:
            body = error.read().decode("utf-8", errors="replace")
            remaining = error.headers.get("X-RateLimit-Remaining")
            throttled = error.code == 429 or (error.code == 403 and (
                remaining == "0" or "rate limit" in body.lower() or error.headers.get("Retry-After")))
            if attempt == 3 or (not throttled and error.code not in {500, 502, 503, 504}):
                raise
            delay = 2 ** (attempt + 1)
            if throttled:
                reset = int(error.headers.get("X-RateLimit-Reset", "0")) if remaining == "0" else 0
                delay = max(int(error.headers.get("Retry-After", "0")), reset - int(time.time()) + 2,
                            60 * (2 ** attempt) if not reset else 1)
            print(f"GitHub API HTTP {error.code}, retrying in {delay}s", flush=True)
            time.sleep(delay)
        except (URLError, TimeoutError, ConnectionError):
            if attempt == 3:
                raise
            time.sleep(2 ** (attempt + 1))


def list_runs(endpoint):
    page = 1
    while True:
        batch = api(endpoint, per_page=100, page=page)["workflow_runs"]
        yield from batch
        if len(batch) < 100:
            return
        if page % 20 == 0:
            print(f"Scanned {page} pages", flush=True)
        page += 1


def preview_runs(endpoint):
    def page(number):
        return api(endpoint, per_page=100, page=number)["workflow_runs"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        start = 1
        while True:
            for batch in pool.map(page, range(start, start + 4)):
                yield from batch
                if len(batch) < 100:
                    return
            start += 4
            if (start - 1) % 20 == 0:
                print(f"Scanned {start - 1} pages", flush=True)


def eligible_run(run, protected, cutoff):
    run_id = run.get("id")
    if not isinstance(run_id, int) or run_id in protected or run.get("status") != "completed":
        return False
    if cutoff is None:
        return True
    created = run.get("created_at")
    if not isinstance(created, str) or not created:
        raise ValueError(f"GitHub returned no creation time for run {run_id}")
    return created <= cutoff


def process(endpoint, protected, dry_run, cutoff):
    stats = {"eligible": 0, "protected": 0, "deleted": 0, "changed": 0}
    seen = set()
    targets = []
    # GitHub caps filtered Actions results. Apply status and cutoff locally
    # against the complete listing, and collect a batch before deleting it.
    runs = preview_runs(endpoint) if dry_run else list_runs(endpoint)
    for run in runs:
        run_id = run.get("id")
        if not isinstance(run_id, int) or run_id in seen:
            continue
        seen.add(run_id)
        if not eligible_run(run, protected, None if dry_run else cutoff):
            stats["protected"] += 1
            continue
        stats["eligible"] += 1
        if not dry_run:
            targets.append(run_id)
            if len(targets) > BATCH_SIZE:
                break

    for run_id in targets[:BATCH_SIZE]:
        path = f"{endpoint}/{run_id}"
        try:
            if api(path).get("status") != "completed":
                stats["changed"] += 1
                continue
            api(path, "DELETE")
            stats["deleted"] += 1
        except HTTPError as error:
            if error.code not in RETAINED:
                raise
            # A 409/422 on a still-completed record is a real deletion failure.
            if error.code != 404:
                try:
                    status = api(path).get("status")
                except HTTPError as recheck:
                    if recheck.code != 404:
                        raise
                    status = None
                if status == "completed":
                    raise
            stats["changed"] += 1
        if stats["deleted"] and stats["deleted"] % 25 == 0:
            print(f"Deleted {stats['deleted']} records in this batch", flush=True)
        time.sleep(1)

    if dry_run or not targets:
        return stats, False
    if len(targets) > BATCH_SIZE:
        return stats, True
    print("Rechecking for remaining completed records before finishing", flush=True)
    remaining = any(eligible_run(run, protected, cutoff) for run in list_runs(endpoint))
    return stats, remaining


def main():
    current = int(os.environ["CURRENT_RUN_ID"])
    prior_origin = os.environ.get("CLEANUP_ORIGIN", "")
    prior_cutoff = os.environ.get("CLEANUP_CUTOFF", "")
    if bool(prior_origin) != bool(prior_cutoff):
        raise SystemExit("Continuation requires both original run ID and cutoff")
    origin = int(prior_origin) if prior_origin else current
    cutoff = prior_cutoff or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    moment = datetime.strptime(cutoff, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    if moment > datetime.now(timezone.utc):
        raise SystemExit("Cleanup cutoff cannot be in the future")
    dry_run = os.environ.get("DRY_RUN", "true").lower() != "false"
    stats, more = process(f"repos/{os.environ['REPO']}/actions/runs", {current, origin}, dry_run, cutoff)
    summary = (
        "## Actions 运行记录清理\n\n"
        f"- 预览模式：{dry_run}\n"
        f"- 本次扫描候选：{stats['eligible']} 条\n"
        f"- 跳过受保护、未结束或超出本轮范围的任务：{stats['protected']} 条\n"
        f"- 跳过状态变化或已不存在：{stats['changed']} 条\n"
        f"- 本次实际删除：{stats['deleted']} 条\n"
        f"- 本轮状态：{'仅预览' if dry_run else '本批完成，将续跑' if more else '已确认本轮范围内无剩余记录'}\n"
    )
    Path("cleanup-summary.md").write_text(summary, encoding="utf-8")
    print(summary)
    if os.environ.get("GITHUB_OUTPUT"):
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
            output.write(f"more={str(more).lower()}\ncutoff={cutoff}\norigin={origin}\n")


if __name__ == "__main__":
    main()
