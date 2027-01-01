"""Reader-specific manifest checks. Public metadata only; never persist image bytes."""
import hashlib
import io
import time
import threading
from collections import defaultdict
import ipaddress
import json
import re
import socket
from urllib.parse import parse_qs, unquote, urljoin, urlsplit, urlunsplit

ROUTE_HOST = 'aquarium-comic.com'
EPISODE_HOST = 'dongmanmanhua.cn'


def site(url):
    return (urlsplit(url).hostname or '').lower().removeprefix('www.')


def query(url):
    return parse_qs(urlsplit(url).query)


def title_no(url):
    q = query(url)
    return (q.get('title_no') or q.get('titleNo') or [''])[0]


def number(url):
    v = query(url).get('episode_no', [''])[0]
    return int(v) if v.isdigit() else None


def normalize(url):
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, unquote(p.path), p.query, ''))


def episode_catalog(doc, url, fetch_page, limit=80):
    """Only enumerate linked, public pages for the same publisher title."""
    # Offline publishing imports retained_chapters without the crawler dependencies.
    from bs4 import BeautifulSoup

    series = title_no(url)
    if not series.isdigit():
        raise ValueError('missing title identity')
    episodes, pending, visited = {}, [(1, url, doc)], set()
    while pending:
        page, page_url, soup = pending.pop(0)
        if soup is None and fetch_page is None:continue
        if page in visited:
            continue
        if len(visited) >= limit:
            raise ValueError('chapter_pagination_limit')
        visited.add(page)
        if soup is None:
            soup = BeautifulSoup(fetch_page(page_url), 'lxml')
        added = 0
        for anchor in soup.select('a[href]'):
            link = urljoin(page_url, anchor['href'])
            p = urlsplit(link)
            if (p.netloc != urlsplit(url).netloc or p.scheme != 'https' or title_no(link) != series):
                continue
            idx = number(link)
            if idx is not None and re.search(r'/(?:viewer|episode)/?$', p.path):
                label = anchor.get_text(' ', strip=True)
                if idx not in episodes or re.search(r'第\s*\d+\s*[话話章回]',label):
                    episodes[idx] = (label or f'第{idx}话', link.split('#')[0])
                added += 1
            elif p.path == urlsplit(url).path:
                page_id = query(link).get('page',[''])[0]
                if page_id.isdigit() and int(page_id)>0 and int(page_id) not in visited:
                    pending.append((int(page_id), link, None))
        if not added:
            raise ValueError('chapter_pagination_empty')
    # A launcher is not a chapter. Prefer the actual anchor on a later page.
    return [episodes[n] for n in sorted(episodes)]


def route_pages(doc, url, *, terminal_bonus=False):
    if site(url)!=ROUTE_HOST or not urlsplit(url).path.startswith('/read/'):
        return []
    for script in doc.select('script[type="application/json"]'):
        if len(script.get_text())>4000000:continue
        try:
            values = json.loads(script.get_text())
        except (ValueError, RecursionError):
            continue
        if not isinstance(values,list) or len(values)>120000:
            continue
        for row in values:
            if not isinstance(row,dict) or 'currentChapterName' not in row:
                continue
            ref = row.get('pages')
            if terminal_bonus:
                # Only a final, explicitly named public supplement in the site's own manifest.
                title_ref=row.get('currentChapterName')
                next_ref=row.get('nextChapter')
                if (type(title_ref) is not int or not 0<=title_ref<len(values)
                        or values[title_ref]!='特典' or 'nextChapter' not in row
                        or type(next_ref) is not int or not 0<=next_ref<len(values)
                        or values[next_ref] is not None):
                    return []
            if type(ref) is not int or not 0 <= ref < len(values):
                continue
            pages=values[ref]
            if not isinstance(pages, list) or not 2 <= len(pages) <= 1500:
                continue
            if any(type(n) is not int or not 0 <= n < len(values) for n in pages):
                continue
            urls=[values[n] for n in pages]
            if all(isinstance(u,str) and u.startswith('https://') and
                   site(u) in {ROUTE_HOST, 'cdn.'+ROUTE_HOST} for u in urls):
                if terminal_bonus and len(set(urls))!=len(urls):return []
                return list(dict.fromkeys(urls))
    return []


def full_bonus_proof(session, url, body, panels, minimum):
    """Prove every page of a short publisher-declared bonus, never a partial main chapter."""
    from bs4 import BeautifulSoup
    if not max(4,(minimum+1)//2)<=len(panels)<minimum or len(panels)>12:return None
    if route_pages(BeautifulSoup(body,'lxml'),url,terminal_bonus=True)!=panels:return None
    hashes=[]
    for panel in panels:
        digest=image_digest(session,panel,url)
        if digest in hashes:return None
        hashes.append(digest)
    return {'chapterUrl':url,'title':'特典','manifestCount':len(panels),'panelHashes':hashes}


def require_public(url):
    p=urlsplit(url)
    if (p.scheme!='https' or p.port not in (443,None) or p.username is not None or not p.hostname
            or '\\' in url or len(url)>4096 or not re.fullmatch(r'[a-z0-9.-]+\.[a-z]{2,}',p.hostname)):
        raise ValueError('invalid public URL')
    addresses=socket.getaddrinfo(p.hostname,443,type=socket.SOCK_STREAM)
    if not addresses or not all(ipaddress.ip_address(x[4][0]).is_global for x in addresses):
        raise ValueError('non-public address')


# Avoid a burst of panel probes against one CDN across category workers.
_locks=defaultdict(threading.Lock)
_resume=defaultdict(float)


def image_digest(session,url,referer):
    from PIL import Image
    require_public(url)
    domain=site(url)
    with _locks[domain]:
        wait=_resume[domain]-time.monotonic()
        if wait>5:raise ValueError("image_backoff")
        if wait>0:time.sleep(wait)
        _resume[domain]=time.monotonic()+0.55
    with session.get(url,headers={'Referer':referer,'Accept':'image/*'},stream=True,
                     allow_redirects=False,timeout=(4,9)) as resp:
        if resp.status_code==429:
            _resume[domain]=time.monotonic()+300
        if resp.status_code!=200:
            raise ValueError('image_http_'+str(resp.status_code))
        if not resp.headers.get('Content-Type','').lower().startswith('image/'):
            raise ValueError('image_content_type')
        data=bytearray()
        for chunk in resp.iter_content(16384):
            data.extend(chunk)
            if len(data)>8*1024*1024:
                raise ValueError('image_size_limit')
        if len(data)<4096:
            raise ValueError('tiny_image')
        with Image.open(io.BytesIO(data)) as img:
            width,height=img.size
            if (img.format not in {'JPEG','PNG','WEBP','AVIF'} or width<240 or height<120
                    or width*height>24000000):
                raise ValueError('invalid_panel_dimensions')
            img.load()
            img.thumbnail((96,96))
            return hashlib.sha256(img.convert('RGB').tobytes()).hexdigest()


def prove(session, chapter, images):
    """Try more than the first two assets: the header can be a repeated splash."""
    digests=[]
    failures=[]
    for url in images[:5]:
        try:
            digest=image_digest(session,url,chapter)
        except Exception as e:
            reason=str(e) if isinstance(e,ValueError) else type(e).__name__
            failures.append(reason[:48])
            if reason in ('image_backoff','image_http_401','image_http_403','image_http_429'):
                break
            continue
        if digest not in digests:
            digests.append(digest)
        if len(digests)==2:
            break
    return {'panelHashes':digests, 'imageErrors':failures, 'imageProof':len(digests)==2}



def needs_repair(source):
    return site(source['detailUrl'])==ROUTE_HOST and any(
        urlsplit(c["url"]).path.startswith('/chapter/') for c in source.get('chapters',[]))


def episode_key(ch):
    slug=unquote(urlsplit(ch['url']).path.rstrip('/').split('/')[-1])
    match=re.fullmatch(r'第0*(\d+)(?:\.(\d+))?[话話](前篇|后篇|後篇)?',slug)
    if match:
        part=match[2] or {'前篇':'1','后篇':'2','後篇':'2'}.get(match[3],'')
        slug='ep:'+str(int(match[1]))+('.'+part if part else '')
    return slug


def rebound_directory(source, live):
    """Match the shipped directory to a site's new routes, never to its row count.

    A provider can add unrelated jumps or a short bonus while migrating. Keep
    every old episode, in live order. The normal three-chapter image audit and
    the publication retention check still apply to this exact manifest.
    """
    if not needs_repair(source) or not live:return []
    wanted={episode_key(ch) for ch in source['chapters']}
    by_key={}
    for label,link in live:
        parsed=urlsplit(link)
        if parsed.scheme!='https' or site(link)!=ROUTE_HOST or not parsed.path.startswith('/read/'):return []
        token=episode_key({'url':link})
        if token in by_key and by_key[token]!=link:return []
        by_key[token]=link
    keep=set()
    for key in wanted:
        if key in by_key:
            keep.add(key)
        elif key.startswith('ep:') and key+'.1' in by_key and key+'.2' in by_key:
            keep.update((key+'.1',key+'.2'))
        else:
            return []
    return [(label,link)for label,link in live if episode_key({'url':link}) in keep]


def shipped_directory(source,live):
    """Recheck the current App's exact HTTPS episode list, never a look-alike or an arbitrary prefix."""
    previous=source.get('chapters',[])
    if site(source.get('detailUrl',''))!=ROUTE_HOST or len(previous)<3 or len(previous)>=len(live):
        return []
    published=[normalize(ch['url'])for ch in previous]
    if len(set(published))!=len(published):return []
    indexed={}
    for label,link in live:
        p=urlsplit(link)
        if (p.scheme!='https' or site(link)!=ROUTE_HOST or not p.path.startswith('/read/')
                or normalize(link) in indexed):return []
        indexed[normalize(link)]=(label,link)
    if not set(published).issubset(indexed):return []
    # Keep the actual site's order for auditing; never sort a broken series into passing.
    shipped=set(published)
    selected=[key for key in indexed if key in shipped]
    if selected!=published and selected!=published[::-1]:return []
    return [indexed[key] for key in selected]


def retained_chapters(row,new):
    old=row.get('chapters',[])
    if not needs_repair(row):
        # A longer manifest can still have lost a previously published episode.
        urls={normalize(ch['url'])for ch in new['chapters']}
        return all(normalize(ch['url'])in urls for ch in old)
    # This host changed both route and numeric identifier. Match decoded episode
    # slugs, not row counts: the old "start reading" link was listed twice.
    def tokens(rows):
        return {episode_key(ch) for ch in rows}
    current=tokens(new["chapters"])
    return all(token in current or (token.startswith('ep:') and token+'.1' in current and
                                    token+'.2' in current) for token in tokens(old))
