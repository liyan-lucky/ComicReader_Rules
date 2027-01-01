"""Refresh a rotating shard of shipped sources. Never replace a complete record with a failed probe."""
import argparse
import json
import os
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import requests

import audit_category_sources as engine
from incremental_category_search import diagnosis, eligible
from reader_evidence import ROUTE_HOST, needs_repair, retained_chapters
from publish_online_title_catalog import title_key

ROOT=Path(__file__).resolve().parents[1]
LANG='zh-Hans'


def publisher_rows(catalog,slot,slots,mode,provider=''):
    for category in catalog['categories'].values():
        for book in category["items"]:
            for index,source in enumerate(book["sources"]):
                if not source.get("detailUrl"):
                    continue
                if provider and engine.host(source['detailUrl'])!=provider:continue
                if mode=="routes" and not needs_repair(source):continue
                if mode=="rotate" and int(book["id"],16)%slots!=slot:continue
                yield book,index,source


def apply_proofs(directory,proofs):
    remaining=dict(proofs)
    for path in sorted(directory.glob("*.jsonl")):
        if not remaining:break
        lines=path.read_text(encoding="utf-8-sig").splitlines()
        changed=False
        for i,line in enumerate(lines):
            if not line.strip():continue
            row=json.loads(line)
            key=(row.get("workId"),row.get("detailUrl"))
            if key not in remaining or row.get('status')!='verified':continue
            new=remaining[key]
            if (not eligible(new) or title_key(new['queryTitle'])!=title_key(row['queryTitle'])
                    or row['detailUrl']!=new['detailUrl'] or row['workId']!=new['workId']):
                raise ValueError('refresh cannot change work identity')
            if not retained_chapters(row,new):
                print(f"::warning::Review required for {key[0]}: old chapter identities not covered.")
                continue
            lines[i]=json.dumps({**new,"category":row['category']},ensure_ascii=False)
            remaining.pop(key)
            changed=True
        if changed:
            temp=path.with_suffix(".jsonl.refresh")
            temp.write_text("\n".join(lines)+"\n",encoding="utf8",newline="\n")
            temp.replace(path)
    return len(proofs)-len(remaining)


def health_failures(report):
    """Keep strict gate decisions independent from how many probes actually ran."""
    issues=[]
    if report['provider'] and not report['expected']:
        issues.append('No published sources for this provider and scope')
    if report['pending']:
        issues.append(f"{report['pending']} sources were not checked")
    if report['heldForReview']:
        issues.append(f"{report['heldForReview']} refreshes held for manual review")
    failed=report['checked']-report['outcomes'].get('readable',0)
    if failed and (report['mode']!='rotate' or failed==report['checked']):
        issues.append(f"{failed}/{report['checked']} checked sources failed the reading checks")
    return issues


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--catalog',type=Path,default=ROOT/f'catalog/catalog.{LANG}.json')
    parser.add_argument('--audits',type=Path,default=ROOT/'generated/v3/audits')
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--mode',choices=('routes','rotate','full'),default='rotate')
    parser.add_argument('--slots',type=int,default=21)
    parser.add_argument('--slot',type=int)
    parser.add_argument('--budget',type=int,default=3600)
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--provider',default='',help='Only audit this exact catalog host (read-only).')
    args=parser.parse_args()
    provider=args.provider.strip().lower().removeprefix('www.')
    if args.provider.strip() and (not provider or args.apply):
        parser.error('A provider filter requires a nonempty host and read-only mode.')
    if args.slots<1 or args.budget<1:parser.error("slots and budget must be positive")
    clock=datetime.now(timezone.utc)
    slot=clock.date().toordinal()%args.slots if args.slot is None else args.slot
    if not 0<=slot<args.slots:parser.error('invalid shard')
    snapshot=json.loads(args.catalog.read_bytes())
    rows=list(publisher_rows(snapshot,slot,args.slots,args.mode,provider))
    output=args.output
    output.parent.mkdir(parents=True,exist_ok=True)
    proofs={}; outcomes=Counter(); start=time.monotonic()
    expansion_holds=0
    work_ids=defaultdict(set)
    for f in args.audits.glob('*.jsonl'):
        with f.open(encoding='utf-8-sig')as stream:
            for line in stream:
                if not line.strip():continue
                row=json.loads(line)
                if row.get('status')=='verified':
                    work_ids[(title_key(row["queryTitle"]),row["detailUrl"])].add(row["workId"])
    paused=set()
    skipped=Counter()
    with requests.Session() as session, output.open('w',encoding='utf8') as out:
        session.trust_env=False
        session.headers.update({'User-Agent':engine.UA})
        for b,n,s in rows:
            if time.monotonic()-start>=args.budget:break
            url=s['detailUrl']
            domain=engine.host(url)
            if domain in paused:
                skipped[domain]+=1
                continue
            work=dict(id=b['id'],canonicalTitle=b['title'],language=b['language'],category=b['category'])
            if needs_repair(s):
                work['rebindDirectory']=s
            check=engine.audit(session,work,url)
            verdict=diagnosis([check])
            for detail in check.get("rejectionReasons",[]):
                if "403 Client Error" in detail or "429 Client Error" in detail:
                    verdict='throttled'
            expansion=None
            if (not args.apply and domain==ROUTE_HOST and not needs_repair(s)
                    and verdict=='chapter_gate' and check.get('chapterCount',0)>len(s.get('chapters',[]))
                    and not any(e in ('image_http_401','image_http_403','image_http_429','image_backoff')
                                for sample in check.get('samples',[]) for e in sample.get('imageErrors',[]))):
                # A bad new episode is a discovery issue only when the entire
                # shipped directory still exists and independently replays.
                prior=engine.audit(session,{**work,'shippedDirectory':s},url)
                if diagnosis([prior]) in ('throttled','image_restricted'):
                    if diagnosis([prior])=='throttled' or any('image_http_429' in sample.get('imageErrors',[])for sample in prior.get('samples',[])):
                        paused.add(domain)
                if (prior.get('publishedRecheck') and eligible(prior) and retained_chapters(s,prior)
                        and len(prior['chapters'])==len(s['chapters'])):
                    expansion=dict(liveCount=check['chapterCount'],reasons=check.get('rejectionReasons',[]),
                                   imageCounts=[x.get("imageCount",0)for x in check.get("samples",[])])
                    expansion_holds+=1
                    check=prior
                    verdict=diagnosis([check])
            if eligible(check) and not retained_chapters(s,check):
                verdict="directory_regression"
            if verdict=="readable" and eligible(check):
                for wid in work_ids[(title_key(b['title']),url)]:
                    proofs[(wid,url)]={**check,"workId":wid}
            outcomes[verdict]+=1
            evidence=dict(id=b["id"],title=b["title"],source=n,host=engine.host(url),
                          publishedRecheck=check.get('publishedRecheck'),
                          verdict=verdict,chapters=check.get("chapterCount",0),
                          previous=len(s.get("chapters",[])),reasons=check.get("rejectionReasons",[]),
                          routeRebind=check.get('routeRebind'),
                          expansionHeld=expansion,
                          imageCounts=[x.get("imageCount",0)for x in check.get("samples",[])],
                          order=check.get('chapterOrder',{}),
                          bonusPanels=len(check.get('chapterOrder',{}).get('terminalBonus',{}).get('panelHashes',[])),
                          imageErrors=[x.get("imageErrors",[])for x in check.get("samples",[])],
                          proofCounts=[len(x.get('panelHashes',[]))for x in check.get('samples',[])])
            print(json.dumps(evidence,ensure_ascii=False),file=out,flush=True)
            print(b['id'],n,verdict,flush=True)
            if verdict=="throttled" or any("image_http_429" in a for a in evidence["imageErrors"]):
                paused.add(domain)
                print(f"::warning::Pausing {domain} for this run; continuing with unrelated providers.")
            time.sleep(1)
    updated=apply_proofs(args.audits,proofs) if args.apply else 0
    withheld=len(proofs)-updated if args.apply else 0
    done=sum(outcomes.values())
    info=dict(version=snapshot["version"],mode=args.mode,provider=provider,slot=slot,slots=args.slots,
              expected=len(rows),checked=done,pending=len(rows)-done,outcomes=dict(outcomes),updated=updated,heldForReview=withheld,
              pausedProviders=sorted(paused),skippedByProvider=dict(skipped))
    info['unpublishedExpansionsHeld']=expansion_holds
    if expansion_holds:
        print(f'::warning::{expansion_holds} live directory expansions failed; only the separately checked shipped chapters are readable.')
    info['errors']=health_failures(info)
    output.with_suffix('.json').write_text(json.dumps(info,ensure_ascii=False,indent=2)+'\n',encoding='utf8')
    print(json.dumps(info))
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],'a',encoding='utf8') as f:
            print("### 已发布来源复查",json.dumps(info,ensure_ascii=False),sep="\n\n",file=f)
    if info['errors']:
        for issue in info['errors']:
            print(f'::error::{issue}; last known good bindings retained.')
        return 1
    return 0


if __name__=='__main__':
    raise SystemExit(main())
