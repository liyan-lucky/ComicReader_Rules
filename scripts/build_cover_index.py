#!/usr/bin/env python3
"""Build the App-facing, title-bound cover correction index.

Only covers attached to readability-v5 catalog entries are published.  The
catalog gate already proves exact work-title identity; this step additionally
checks that the image is reachable, is an image response and is not a tiny
placeholder before a phone is allowed to replace a local cover with it.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from threading import Semaphore
from urllib.parse import urlsplit

import requests


def title_key(value: str) -> str:
    return re.sub(r"[\W_]+", "", value, flags=re.UNICODE).casefold()


def verify_image(url: str, timeout: int = 15) -> dict:
    try:
        with requests.get(url, timeout=timeout, stream=True,
                          headers={"User-Agent": "ComicReader-CoverAudit/1.0"}) as response:
            response.raise_for_status()
            content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
            data = bytearray()
            for chunk in response.iter_content(65536):
                data.extend(chunk)
                if len(data) > 2_000_000:
                    break
        valid = content_type.startswith("image/") and len(data) >= 10_000
        return {"reachable": True, "validImage": valid, "contentType": content_type,
                "byteSize": len(data), "sha256": hashlib.sha256(data).hexdigest() if valid else ""}
    except requests.RequestException as exc:
        return {"reachable": False, "validImage": False, "error": type(exc).__name__}


def inspect_covers(urls, workers):
    domains = defaultdict(list)
    for url in dict.fromkeys(urls):
        domains[urlsplit(url).hostname].append(url)
    queues = list(domains.values())
    # Interleave domains so slow covers on one origin do not occupy all workers.
    ordered = [queue[i] for i in range(max(map(len, queues), default=0)) for queue in queues if i < len(queue)]
    limits = {domain: Semaphore(3) for domain in domains}

    def run(url):
        with limits[urlsplit(url).hostname]:
            return verify_image(url)

    proofs = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = {pool.submit(run, url): url for url in ordered}
        for i, job in enumerate(as_completed(jobs), start=1):
            proofs[jobs[job]] = job.result()
            if i % 50 == 0 or i == len(ordered):
                print(f'cover progress: {i}/{len(ordered)} unique images checked', flush=True)
    return proofs


def build(catalog: dict, online: bool = True, previous: tuple = (), workers: int = 8) -> dict:
    entries = []
    seen_work_ids = set()
    proofs = inspect_covers((source['coverUrl'] for category in catalog['categories'].values()
                            for item in category['items'] if item.get('validationPolicy') == 'readability-v5'
                            for source in item.get('sources', [])
                            if str(source.get('coverUrl', '')).startswith('https://')
                            and str(source.get('detailUrl', '')).startswith('https://')), workers) if online else {}
    previous_by_binding = {
        (item.get("workId"), item.get("detailUrl"), item.get("coverUrl")): item
        for item in previous
        if item.get("confidence") == "verified-title-bound-cover"
        and item.get("imageProof", {}).get("validImage")
    }
    for category in catalog.get("categories", {}).values():
        for item in category.get("items", []):
            if item.get("validationPolicy") != "readability-v5":
                continue
            title = str(item.get("title", "")).strip()
            work_id = str(item.get("id", ""))
            if not work_id or work_id in seen_work_ids:
                continue
            fallback = None
            for rank, source in enumerate(item.get("sources", []), 1):
                cover = str(source.get("coverUrl", ""))
                detail = str(source.get("detailUrl", ""))
                if not title or not cover.startswith("https://") or not detail.startswith("https://"):
                    continue
                proof = proofs[cover] if online else {"reachable": True, "validImage": True,
                    "contentType": "image/test", "byteSize": 10000, "sha256": "offline"}
                if not proof.get("validImage"):
                    prior = previous_by_binding.get((work_id, detail, cover))
                    if not proof.get("reachable") and prior and prior.get("titleKey") == title_key(title):
                        fallback = fallback or prior
                    continue
                entries.append({"workId": str(item.get("id", "")), "title": title,
                    "titleKey": title_key(title), "language": str(item.get("language", "zh-Hans")),
                    "coverUrl": cover, "detailUrl": str(source.get("detailUrl", "")),
                    "domain": str(source.get("domain", "")), "sourceRank": rank,
                    "verifiedChapterCount": len(source.get("chapters", [])),
                    "confidence": "verified-title-bound-cover", "imageProof": proof})
                seen_work_ids.add(work_id)
                break
            if fallback is not None and work_id not in seen_work_ids:
                entries.append(fallback)
                seen_work_ids.add(work_id)
    now = datetime.now(timezone.utc)
    return {"schema": "comic_cover_accuracy_index_v1", "version": now.strftime("%Y%m%d%H%M%S"),
        "updatedAt": now.isoformat(), "language": {"code": "zh-Hans", "name": "简体中文"},
        "count": len(entries), "entries": entries}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    previous = {}
    if args.output.exists() and not args.offline:
        previous = json.loads(args.output.read_text(encoding="utf-8-sig"))
    result = build(json.loads(args.catalog.read_text(encoding="utf-8-sig")), not args.offline,
                   tuple(previous.get("entries", ())))
    if result["entries"] == previous.get("entries"):
        print(f"kept {result['count']} existing covers; no changes")
        return 0
    if not result["entries"] and previous.get("entries"):
        raise SystemExit("Refusing to overwrite the published cover index with an empty result.")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"published {result['count']} verified title-bound covers")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
