"""Prevent silent loss of public titles, direct bindings or chapter coverage."""
import argparse
import json
from pathlib import Path
from urllib.parse import urlparse
from reader_evidence import retained_chapters


def records(doc):
    return {row['id']: row for group in doc['categories'].values() for row in group['items']}


def bindings(data):
    return {(wid,source["detailUrl"]):source for wid,item in data.items()
            for source in item["sources"] if source.get("detailUrl")}


def gate(before,after,compact):
    old=records(before)
    full=records(after)
    lite=records(compact)
    problems=[]
    if not old.keys()<=full.keys():
        problems.append(f"missing work ids: {len(old.keys()-full.keys())}")
    if full.keys()!=lite.keys() or after["version"]!=compact["version"]:
        problems.append("transport version or work set differs")
    for wid,row in full.items():
        if wid in old and old[wid]['title']!=row['title']:
            problems.append(f"changed identity of {wid}")
        if wid not in lite or lite[wid]["title"]!=row['title']:
            problems.append(f"transport title mismatch: {wid}")
    prev,now,thin=map(bindings,(old,full,lite))
    # A title can legitimately replace a source, but never silently remove
    # every direct option, even when total index size grows.
    direct={wid for wid,_ in now}
    prior={wid for wid,_ in prev}
    if prior-direct:problems.append(f"direct to search-only downgrade: {len(prior-direct)}")
    if set(now)!=set(thin):problems.append("reading routes not preserved in transport")
    if not now:problems.append('empty direct catalog')
    for key,s in now.items():
        if key in prev and not retained_chapters(prev[key],s):
            problems.append(f"existing chapter disappeared: {key[0]}")
        if not s.get('chapters') or any(urlparse(z['url']).scheme!='https' for z in s['chapters']):
            problems.append(f"bad chapter route {key[0]}")
        if thin.get(key,{}).get("chapters") and thin[key]["chapters"]!=s["chapters"]:
            problems.append(f"transport changes chapter data {key[0]}")
    return dict(passed=not problems,total=len(full),readingWorks=len(direct),searchOnly=len(full)-len(direct),
                publishedSources=len(now),newBindings=len(now.keys()-prev.keys()),
                lostTitles=len(old.keys()-full.keys()),directLoss=len(prior-direct),
                replacedBindings=len(prev.keys()-now.keys()),
                changedChapters=sum(prev[k].get('chapters')!=now[k].get('chapters')for k in prev.keys()&now.keys()),
                deferred=sum(not s.get("chapters") for s in thin.values()),errors=problems[:50])


if __name__=="__main__":
    p=argparse.ArgumentParser()
    for k in ('before','after','compact'):
        p.add_argument('--'+k,required=True,type=Path)
    p.add_argument('--report',type=Path,required=True)
    opt=p.parse_args()
    res=gate(*(json.loads(f.read_bytes())for f in (opt.before,opt.after,opt.compact)))
    opt.report.parent.mkdir(parents=True,exist_ok=True)
    opt.report.write_text(json.dumps(res,ensure_ascii=False,indent=2)+'\n',encoding='utf8')
    print(json.dumps(res,ensure_ascii=False))
    raise SystemExit(0 if res['passed']else 1)
