#!/usr/bin/env python3
"""Incrementally search one category while keeping one durable state/result file."""
from __future__ import annotations

import argparse
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import requests

import audit_category_sources as engine
import github_search_fallback
from publish_online_title_catalog import index_verified_titles, load_verified_sources, title_key


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_json(path: Path, default):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else default


def try_diy_fallbacks(session, work, audit_candidates, has_verified, web_limit=8):
    """Try publisher search first, then the explicit SearXNG web engines."""
    answered = False
    for web in (False, True):
        if has_verified():
            break
        try:
            urls = engine.search_diy(session, work["canonicalTitle"], work["language"],
                                     limit=web_limit if web else 3, web=web, strict=True)
        except engine.SearchUnavailable:
            continue
        answered = True
        audit_candidates(urls)
    return answered


def fingerprint(work: dict, policy: dict, cycle_count: int = 0) -> str:
    value = engine.POLICY_VERSION + engine.CHECKPOINT_SCHEMA + str(cycle_count) + str(work.get("id", "")) + str(work.get("canonicalTitle", ""))
    return hashlib.sha256(value.encode()).hexdigest()


def choose_pending(pending, known, size):
    # Keep most of each batch in the normal retry rotation; use at most a
    # third for independently proven, exact-name links from other categories.
    priority = [work for work in pending if title_key(work['canonicalTitle']) in known][:size // 3]
    prioritized = {work['id'] for work in priority}
    return priority + [work for work in pending if work['id'] not in prioritized][:size - len(priority)]


def search_entries(works, policy, previous):
    previous_entries = previous.get("entries", {})
    cycle_count = int(previous.get("cycleCount", 0))
    entries = {}
    for work in works:
        work_id = str(work["id"])
        work_fp = fingerprint(work, policy, cycle_count)
        saved = previous_entries.get(work_id, {})
        searched = saved.get("status") == "searched" and saved.get("workFingerprint") == work_fp
        entries[work_id] = {
            "title": work["canonicalTitle"],
            "workFingerprint": work_fp,
            "status": "searched" if searched else "pending",
            "searchedAt": saved.get("searchedAt", "") if searched else "",
        }
        if not searched and saved.get("workFingerprint") == work_fp and saved.get("lastAttemptAt"):
            entries[work_id]["lastAttemptAt"] = saved["lastAttemptAt"]
    return entries


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--parameters", type=Path, required=True)
    parser.add_argument("--category-config", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--audits", type=Path, required=True)
    parser.add_argument("--checkpoint-dir", type=Path, required=True)
    parser.add_argument("--max-works", type=int, default=50)
    parser.add_argument("--search-workers", type=int, default=4, help="parallel search threads")
    parser.add_argument("--job-time-budget", type=int, default=12600, help="stop cleanly before the Actions job timeout")
    args = parser.parse_args()

    doc = load_json(args.parameters, {})
    works = doc.get("works", [])
    if not works:
        raise SystemExit(f"empty category parameter file: {args.parameters}")
    policy = load_json(args.category_config, {})
    batch_size = min(args.max_works, int(policy.get("incrementalBatchSize", args.max_works)))
    candidate_limit = int(policy.get("candidateLimit", 12))
    engine.MIN_IMAGES = int(policy.get("minimumReadableImagesPerSample", engine.MIN_IMAGES))
    engine.BLOCKED_DOMAINS |= {str(x).lower().removeprefix("www.") for x in policy.get("extraBlockedDomains", [])}
    engine.SEARCH_BLOCKED_HOSTS |= {str(x).lower().removeprefix("www.") for x in policy.get("extraBlockedSearchHosts", [])}
    ledger = load_json(Path("generated/v3/domain_ledger.zh-Hans.json"), {})
    discovered_domains = [str(item.get("domain", "")).lower().removeprefix("www.")
                          for item in ledger.get("domains", []) if item.get("domain")]
    engine.PREFERRED_READABLE_DOMAINS = list(dict.fromkeys(engine.PREFERRED_READABLE_DOMAINS + discovered_domains))

    previous = load_json(args.state, {})
    cycle_count = int(previous.get("cycleCount", 0))
    entries = search_entries(works, policy, previous)

    pending = [work for work in works if entries[str(work["id"])]["status"] == "pending"]

    def sort_key(work):
        t = work.get("canonicalTitle", "")
        c0 = t[:1] if t else ""
        if "\u4e00" <= c0 <= "\u9fff": return (0, t)
        if c0.isalpha(): return (1, t)
        if c0.isdigit(): return (2, t)
        return (3, t)
    pending.sort(key=lambda work: (entries[str(work["id"])].get("lastAttemptAt", ""), sort_key(work)))

    known_titles = index_verified_titles(load_verified_sources(Path('generated/v3/best_sources.zh-Hans.json')))
    selected = choose_pending(pending, known_titles, batch_size)
    existing = {}
    if args.audits.exists():
        for line in args.audits.read_text(encoding="utf-8-sig").splitlines():
            if line.strip():
                item = json.loads(line)
                existing.setdefault(str(item.get("workId", "")), []).append(item)
    prior_best = {str(item.get("workId", "")): item.get("detailUrl")
                  for item in load_json(Path("generated/v3/best") / args.parameters.name, {}).get("selected", [])}

    args.checkpoint_dir.mkdir(parents=True, exist_ok=True)
    session = requests.Session()
    session.headers.update({"User-Agent": engine.UA, "Accept-Language": "zh-CN,zh;q=0.9"})
    started = time.monotonic()
    processed = 0
    errors = 0
    deferred = 0
    stop_reason = "no_pending" if not selected else "batch_complete"

    def search_one_work(work):
        wid = str(work["id"])
        ckpt = args.checkpoint_dir / f"{wid}.json"
        audits = None
        if ckpt.exists():
            saved = load_json(ckpt, {})
            if saved.get("workFingerprint") == entries[wid]["workFingerprint"] and saved.get("audits"):
                audits = saved.get("audits", [])
        if audits is None:
            title = work["canonicalTitle"]
            try:
                urls = engine.search(session, title, candidate_limit, policy.get("searchTerms"))
            except engine.SearchUnavailable:
                urls = []
            audits = []
            tried = set()

            def audit_candidates(candidates):
                fresh = [url for url in candidates if url not in tried]
                if not fresh:
                    return
                tried.update(fresh)
                with ThreadPoolExecutor(max_workers=min(len(fresh), 6)) as audit_pool:
                    audit_futures = {audit_pool.submit(engine.audit, session, work, url): url for url in fresh}
                    for future in as_completed(audit_futures):
                        url = audit_futures[future]
                        try:
                            audits.append(future.result())
                        except Exception as exc:
                            print(f"  AUDIT ERROR [{work['canonicalTitle'][:30]}] {url}: {exc}", flush=True)
            audit_candidates(urls)
            def has_verified():
                return any(item.get("status") == "verified" for item in audits)

            known = [row['detailUrl'] for row in known_titles.get(title_key(title), ())]
            if known:
                audit_candidates(engine.diverse_urls(known, min(3, candidate_limit)))
                if has_verified():
                    print(f"[pinned-title] {title}: verified a historical exact-name candidate", flush=True)
            try_diy_fallbacks(session, work, audit_candidates, has_verified, web_limit=min(8, candidate_limit))
            if not has_verified():
                known = [prior_best.get(wid), *(row.get("detailUrl") for row in existing.get(wid, [])
                                                if row.get("status") == "verified")]
                urls = github_search_fallback.search(session, title, work["language"], known,
                                                     limit=min(8, candidate_limit))
                if urls:
                    print(f"[github-fallback] {title}: {len(urls)} candidates", flush=True)
                audit_candidates(urls)
            if not has_verified():
                return wid, audits, False
            ckpt.write_text(json.dumps({"workFingerprint": entries[wid]["workFingerprint"], "workId": wid, "audits": audits}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return wid, audits, True

    search_workers = max(1, args.search_workers)

    def save_progress():
        ordered = [item for items in existing.values() for item in items]
        args.audits.parent.mkdir(parents=True, exist_ok=True)
        args.audits.write_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in ordered), encoding="utf-8")
        sc = sum(item["status"] == "searched" for item in entries.values())
        st = {
            "schema": "comic_category_search_state_v1",
            "language": doc.get("language", "zh-Hans"),
            "category": args.parameters.stem,
            "updatedAt": now(),
            "cycleCount": cycle_count,
            "total": len(entries),
            "searched": sc,
            "pending": len(entries) - sc,
            "complete": sc == len(entries),
            "entries": entries,
        }
        args.state.parent.mkdir(parents=True, exist_ok=True)
        args.state.write_text(json.dumps(st, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    with ThreadPoolExecutor(max_workers=search_workers) as pool:
        for chunk_start in range(0, len(selected), search_workers):
            if chunk_start > 0 and time.monotonic() - started >= args.job_time_budget:
                print(f"time budget reached after {processed} works; not starting new searches", flush=True)
                stop_reason = "time_budget"
                break
            chunk = selected[chunk_start:chunk_start + search_workers]
            futures = {pool.submit(search_one_work, work): work for work in chunk}
            chunk_errors = 0
            for future in as_completed(futures):
                work = futures[future]
                try:
                    work_id, work_audits, completed = future.result()
                except Exception as exc:
                    print(f"  ERROR [{work['canonicalTitle'][:30]}]: {exc}", flush=True)
                    entries[str(work["id"])]["lastAttemptAt"] = now()
                    chunk_errors += 1
                    errors += 1
                    continue
                prior = {str(item.get("detailUrl", "")): item for item in existing.get(work_id, [])}
                for item in work_audits:
                    url = str(item.get("detailUrl", ""))
                    if prior.get(url, {}).get("status") != "verified" or item.get("status") == "verified":
                        prior[url] = item
                existing[work_id] = list(prior.values())
                if not completed:
                    entries[work_id]["lastAttemptAt"] = now()
                    deferred += 1
                    continue
                entries[work_id]["status"] = "searched"
                entries[work_id]["searchedAt"] = now()
                processed += 1
                print(f"[{processed}/{len(selected)}] {work['canonicalTitle']}: {sum(x.get('status') == 'verified' for x in work_audits)}/{len(work_audits)}", flush=True)
                if processed % 10 == 0:
                    save_progress()
                    print(f"  [checkpoint] saved {processed} works", flush=True)

            if chunk_errors == len(chunk):
                stop_reason = "batch_errors"
                print("All searches in this batch failed; retaining unprocessed works for retry.", flush=True)
                break

    save_progress()
    searched_count = sum(item["status"] == "searched" for item in entries.values())
    print(f"progress: {searched_count}/{len(entries)} ({searched_count * 100 // max(1, len(entries))}%), pending={len(entries)-searched_count}")
    if deferred:
        print(f"::warning::{deferred} works remain pending: no verified source from any search path.", flush=True)
    print(f"batch: completed={processed}/{len(selected)}, deferred={deferred}, errors={errors}, stop={stop_reason}", flush=True)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
