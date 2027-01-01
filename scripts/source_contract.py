"""Shared release-side replay checks; deliberately dependency free."""
import re
from urllib.parse import urlparse

POLICY_VERSION='readability-v5'

def valid_audit(item: dict, min_images: int = 8) -> bool:
    samples = item.get("samples", [])
    if not isinstance(samples,list) or any(not isinstance(s,dict)for s in samples):
        return False
    positions = {sample.get("position") for sample in samples if isinstance(sample, dict)}
    if item.get("policyVersion") != POLICY_VERSION:
        return False
    if item.get("status") != "verified" or int(item.get("chapterCount") or 0) <= 0:
        return False
    chapters = item.get("chapters", [])
    if len(chapters) != int(item.get("chapterCount") or 0):
        return False
    chapter_urls = [str(chapter.get("url", "")) for chapter in chapters if isinstance(chapter, dict)]
    if len(chapter_urls) != len(chapters) or len(chapter_urls) != len(set(chapter_urls)):
        return False
    if item.get('panelProofVersion') is not None:
        if (any(not isinstance(sample,dict)for sample in samples) or item['panelProofVersion']!=1
                or len(samples)!=3 or not item.get("chapterOrder",{}).get("complete")):
            return False
        if any(not isinstance(s.get("panelHashes"),list)
                or len(s["panelHashes"])!=2 or any(not isinstance(d,str) or len(d)!=64 for d in s["panelHashes"])
                for s in samples if isinstance(s,dict)) or len(positions)!=3:
            return False
        regular=chapter_urls
        extra=item['chapterOrder'].get('terminalBonus')
        if extra is not None:
            from reader_evidence import ROUTE_HOST,site
            if (not isinstance(extra,dict) or len(chapters)<4 or site(item.get('detailUrl',''))!=ROUTE_HOST
                    or site(chapter_urls[-1])!=ROUTE_HOST or not urlparse(chapter_urls[-1]).path.startswith('/read/')
                    or not chapter_urls[-1].startswith('https://') or chapters[-1].get('title')!='特典'
                    or extra.get('title')!='特典' or len(set(chapter_urls))!=len(chapter_urls)
                    or extra.get('chapterUrl')!=chapter_urls[-1] or item['chapterOrder'].get('inaccessibleTailSkipped')!=0):
                return False
            count=extra.get('manifestCount')
            hashes=extra.get('panelHashes')
            if (type(count)!=int or not max(4,(min_images+1)//2)<=count<min_images or count>12
                    or not isinstance(hashes,list) or len(hashes)!=count
                    or not all(isinstance(h,str) and re.fullmatch(r'[0-9a-f]{64}',h) for h in hashes)
                    or len(set(hashes))!=count or any(set(hashes).intersection(sample['panelHashes']) for sample in samples)):
                return False
            regular=chapter_urls[:-1]
        expected=[regular[0],regular[len(regular)//2],regular[-1]]
        actual={sample.get("position"):sample.get("chapterUrl") for sample in samples}
        if [actual.get(label)for label in ("first","middle","latest")]!=expected:
            return False
        sets=[set(sample.get('panelHashes',[])) for sample in samples]
        if (len({x.get('chapterUrl') for x in samples})!=3
                or any(x.get('chapterUrl') not in chapter_urls for x in samples)
                or any(not u.startswith('https://') for u in chapter_urls)
                or any(len(group)!=2 for group in sets)
                or any(not x.get('imageProof') for x in samples)
                or len({tuple(sorted(group)) for group in sets})!=3):
            return False
    if not {"first", "middle", "latest"}.issubset(positions):
        return False
    if any(not sample.get("readable") or int(sample.get("imageCount") or 0) < min_images for sample in samples):
        return False
    host = (urlparse(str(item.get("detailUrl", ""))).hostname or "").lower().removeprefix("www.")
    return bool(host and host == str(item.get("domain", "")).lower().removeprefix("www."))
