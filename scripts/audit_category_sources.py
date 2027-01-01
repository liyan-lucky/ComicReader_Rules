#!/usr/bin/env python3
"""Search and audit readable sources for every work in one refined category."""
from __future__ import annotations
import argparse, hashlib, html, json, os, re, time
from pathlib import Path
from threading import Lock
from urllib.parse import urljoin, urlparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
import reader_evidence as reader
import platform_metadata as publisher
from bs4 import BeautifulSoup
from title_normalization import clean_title, identity_key

UA='Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/124 Mobile Safari/537.36'
CHAPTER=re.compile(r'(第\s*[0-9一二三四五六七八九十百千零〇两]+\s*[话話章回集]|chapter\s*\d+|episode\s*\d+)',re.I)
IMAGE_BAD=re.compile(r'(logo|avatar|icon|banner|cover|poster|thumb|sprite|loading|placeholder|mascot|comment|recommend|header|footer|qrcode|advert)',re.I)
IMAGE_EXT=re.compile(r'\.(?:jpe?g|png|webp|avif)(?:\?|$)',re.I)
BAD_PATH=re.compile(r'/(?:login|register|category|genre|rank|history|search)(?:/|$)',re.I)
NON_COMIC_PATH=re.compile(r'/(?:novel|xiaoshuo|txt|article)(?:/|\d|$)',re.I)
from source_contract import POLICY_VERSION
CHECKPOINT_SCHEMA='chapter-manifest-v12-serper-brave-fallback'
PIPELINE=json.loads((Path(__file__).resolve().parents[1]/'config/pipeline.json').read_text(encoding='utf-8-sig'))
MIN_IMAGES=int(PIPELINE['minimumReadableImagesPerSample'])
BLOCKED_DOMAINS={str(x).lower().removeprefix('www.') for x in PIPELINE.get('blockedSourceDomains',[])}
# 搜索结果黑名单：知乎、百科、新闻等通用内容站永远不会是可读漫画站，
# 却高频出现在通用查询里，挤占有限的候选审计预算并拖慢逐书验证。
SEARCH_BLOCKED_HOSTS={str(x).lower().removeprefix('www.') for x in PIPELINE.get('blockedSearchHosts',[])}
def search_blocked(url):
    result_host=host(url)
    return any(result_host==b or result_host.endswith('.'+b) for b in SEARCH_BLOCKED_HOSTS)
PREFERRED_READABLE_DOMAINS=[str(x).lower().removeprefix('www.') for x in PIPELINE.get('preferredReadableDomains',[])]

class SearchUnavailable(RuntimeError):
    """No configured search provider successfully answered this work."""


GOOGLE_API_KEY = os.getenv('GOOGLE_API_KEY', '')
GOOGLE_CX = os.getenv('GOOGLE_CX', '')
SERPER_API_KEY = os.getenv('SERPER_API_KEY', '')
BRAVE_API_KEY = os.getenv('BRAVE_SEARCH_API_KEY', '')
_provider_lock = Lock()
_provider_resume = {}


def configured_providers():
    providers = []
    if BRAVE_API_KEY:
        providers.append('Brave')
    if SERPER_API_KEY:
        providers.append('Serper')
    if GOOGLE_API_KEY and GOOGLE_CX:
        providers.append('Google')
    return providers


def quota_delay(provider, response):
    if provider != 'Brave':
        return 0
    try:
        limits, remaining, resets = (
            [int(part.strip()) for part in response.headers.get(name, '').split(',')]
            for name in ('X-RateLimit-Limit', 'X-RateLimit-Remaining', 'X-RateLimit-Reset')
        )
    except ValueError:
        return 0
    return max((max(1, reset) for limit, left, reset in zip(limits, remaining, resets)
                if limit > 0 and left <= 0), default=0)


def provider_request(session, provider, query, limit):
    if provider == 'Serper':
        return session.post('https://google.serper.dev/search', headers={'X-API-KEY': SERPER_API_KEY},
                            json={'q': query, 'num': min(10, limit)}, timeout=12)
    if provider == 'Brave':
        return session.get('https://api.search.brave.com/res/v1/web/search',
                           headers={'X-Subscription-Token': BRAVE_API_KEY, 'Accept': 'application/json'},
                           params={'q': query, 'count': min(20, limit)}, timeout=12)
    return session.get('https://www.googleapis.com/customsearch/v1',
                       params={'key': GOOGLE_API_KEY, 'cx': GOOGLE_CX, 'q': query, 'num': min(10, limit)},
                       timeout=12)


def call_provider(session, provider, query, limit):
    # The search threads share credentials and cooldowns. Only one request at
    # a time may check and update the quota state in this process.
    with _provider_lock:
        if _provider_resume.get(provider, 0) > time.monotonic():
            return None, 'cooldown'
        try:
            response = provider_request(session, provider, query, limit)
        except requests.RequestException as error:
            _provider_resume[provider] = time.monotonic() + 30
            return None, type(error).__name__
        try:
            body = response.json()
        except ValueError:
            body = None
        status = response.status_code
        delay = quota_delay(provider, response)
        if not response.ok:
            reason = f'HTTP {status}'
            if status in {400, 401, 402, 403}:
                delay = max(delay, 900)
            elif status == 429:
                retry = response.headers.get('Retry-After', '')
                error = body.get('error', {}) if isinstance(body, dict) else {}
                code = error.get('code') if isinstance(error, dict) else None
                floor = 900 if code == 'QUOTA_LIMITED' else 60 if provider != 'Brave' else 2
                delay = max(delay, int(retry) if retry.isdecimal() else 0, floor)
            else:
                delay = max(delay, 30)
            _provider_resume[provider] = time.monotonic() + delay
            return None, reason
        if delay:
            _provider_resume[provider] = time.monotonic() + delay
            print(f'[search-provider] {provider} quota window exhausted; paused {delay}s', flush=True)
        if not isinstance(body, dict) or 'error' in body:
            _provider_resume[provider] = max(_provider_resume.get(provider, 0), time.monotonic() + 60)
            return None, 'invalid response'
        if provider == 'Serper':
            rows = body.get('organic', [])
        elif provider == 'Brave':
            web = body.get('web')
            rows = web.get('results', []) if isinstance(web, dict) else []
        else:
            rows = body.get('items', [])
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            _provider_resume[provider] = max(_provider_resume.get(provider, 0), time.monotonic() + 60)
            return None, 'invalid result list'
        return rows, 'ok'


def provider_search(session, query, limit):
    skip = set(os.getenv('DISABLED_SEARCH_PROVIDERS', '').split(','))
    for provider in configured_providers():
        if provider in skip:
            continue
        rows, status = call_provider(session, provider, query, limit)
        if rows is not None:
            yield rows
        elif status != 'cooldown':
            print(f'[search-provider] {provider} unavailable ({status}); trying next provider', flush=True)


def preflight_providers(session):
    disabled = []
    for provider in configured_providers():
        _, status = call_provider(session, provider, '漫画', 1)
        if status == 'ok' and _provider_resume.get(provider, 0) - time.monotonic() > 60:
            status = 'quota exhausted'
        if status != 'ok':
            disabled.append(provider)
        print(f'[search-preflight] {provider}: {status}', flush=True)
    missing = [name for name, value in (('GOOGLE_API_KEY', GOOGLE_API_KEY), ('GOOGLE_CX', GOOGLE_CX)) if not value]
    if missing:
        print(f'[search-preflight] Google: missing {", ".join(missing)}', flush=True)
    if not (set(configured_providers()) - set(disabled)):
        print('::warning::No public search API passed preflight; SearXNG will be used as fallback.', flush=True)
    return disabled

def host(url): return (urlparse(url).hostname or '').lower().removeprefix('www.')
def same_title(query,matched,lang):
    query_key=identity_key(clean_title(query),lang)
    matched_key=identity_key(clean_title(matched),lang)
    if query_key==matched_key: return True
    query_text=query_key.split(':',1)[-1]; matched_text=matched_key.split(':',1)[-1]
    # Accept common page-title decorations such as “作品名漫画在线阅读-站名”,
    # but never accept a shorter/unrelated title merely returned by search.
    return len(query_text)>=4 and query_text in matched_text and len(matched_text)-len(query_text)<=18
def fetch(s,url,referer='',retries=3):
    h={'Referer':referer} if referer else {}
    # Platform hints and the parsers refer to desktop detail pages. A mobile
    # client gets redirected to an unsupported host before we can match a title.
    if host(url) in {'dm5.com', publisher.KUA_HOST, 'ac.qq.com'}:
        h['User-Agent']='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
    for attempt in range(retries):
        try:
            for redirect in range(4):
                reader.require_public(url)
                r=s.get(url,headers=h,timeout=15,allow_redirects=False)
                if r.is_redirect:
                    target=urljoin(url,r.headers['Location'])
                    if host(target)!=host(url):raise ValueError('redirect_to_another_site')
                    url=target
                    r.close()
                    continue
                r.raise_for_status()
                r.encoding=r.apparent_encoding or 'utf-8'
                return r.text
            raise ValueError('too_many_redirects')
        except ValueError:
            raise
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code in (401,403,429): raise
            if attempt<retries-1: time.sleep((attempt+1)*0.5)
            else: raise
        except ValueError:
            raise
        except Exception:
            if attempt<retries-1: time.sleep((attempt+1)*0.5)
            else: raise
def page_title(soup):
    n=soup.select_one('h1')
    if not n or n.get_text(' ',strip=True) in {'登录','注册','登录账号','请先登录','登入','搜索','Login'}:
        n=soup.select_one('meta[property="og:title"]') or soup.select_one('title')
    if n and n.name=='title' and n.get_text(strip=True).endswith('动漫屋'):
        return clean_title(re.sub(r'漫画_.*(?:连载中|已完结|在线漫画).*动漫屋\Z','',n.get_text(strip=True)))
    return clean_title(str(n.get('content') if n and n.name=='meta' else n.get_text(' ') if n else ''))
def cover(soup,base):
    for sel,attr in [('meta[property="og:image"]','content'),('meta[name="twitter:image"]','content'),('img.cover','src'),('img[class*="cover"]','src')]:
        n=soup.select_one(sel); value=str(n.get(attr) or '') if n else ''
        if value: return urljoin(base,value)
    return ''
def clean_chapter_title(value):
    value=re.sub(r'\s+',' ',value).strip()
    value=re.sub(r'\s+\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?:\s+like\s*\d+)?(?:\s+#\d+)?\s*$','',value,flags=re.I)
    value=re.sub(r'\s+like\s*\d+(?:\s+#\d+)?\s*$','',value,flags=re.I)
    return value.strip()
def chapters(soup,detail):
    values=[]; seen={}
    if host(detail)==publisher.KUA_HOST:
        return publisher.free_episodes(soup,detail)
    # A work identifier appearing in the detail URL must remain present in its
    # chapter URLs.  This rejects recommendation cards from another comic.
    if host(detail)==reader.EPISODE_HOST and reader.title_no(detail):
        return reader.episode_catalog(soup,detail,None)
    detail_ids=re.findall(r'(?<!\d)(\d{4,})(?!\d)',urlparse(detail).path)
    anchors=soup.select('a[href]')
    # Read the chapter table first. Header shortcuts to the newest/first issue
    # must not take its place ahead of an otherwise ordered list.
    if host(detail)=='hlgmh.com':
        anchors=soup.select('.mcd-catalog a[href]') or anchors
    if host(detail)=='ac.qq.com':
        anchors=soup.select('.works-chapter-list a[href]') or anchors
    if host(detail)=='dm5.com':
        anchors=soup.select('ul.chapteritem a[href]')
    for a in anchors:
        title=clean_chapter_title(a.get_text(' ',strip=True)); url=urljoin(detail,str(a.get('href','')))
        if host(url)!=host(detail) or url==detail or BAD_PATH.search(url) or not (CHAPTER.search(title) or re.search(r'/(?:chapter|chap|read|viewer|episode)/',url,re.I)): continue
        if host(detail)==reader.ROUTE_HOST:
            if not re.fullmatch(r'/read/\d+/[^/]+/?',urlparse(url).path) or 'ch' not in a.get('class',[]):continue
            if values and urlparse(url).path.split('/')[2] != urlparse(values[0][1]).path.split('/')[2]:
                continue
        if host(detail)=='ac.qq.com':
            work=re.fullmatch(r'/Comic/comicInfo/id/(\d+)/?',urlparse(detail).path,re.I)
            if not work or not re.fullmatch(r'/ComicView/index/id/'+work[1]+r'/cid/\d+/?',urlparse(url).path,re.I):continue
        elif host(detail) not in (reader.ROUTE_HOST,'dm5.com') and detail_ids and not any(token in urlparse(url).path for token in detail_ids): continue
        key=reader.normalize(url)
        if key not in seen:
            seen[key]=len(values); values.append((title or url,url))
        elif CHAPTER.search(title):
            j=seen[key]
            if not CHAPTER.search(values[j][0]): values[j]=(title,url)
    return values
def chapter_order_audit(values):
    numbers=[]
    for title,link in values:
        episode=reader.number(link) if host(link)==reader.EPISODE_HOST else None
        if episode is not None:
            numbers.append(episode)
            continue
        match=re.search(r'第\s*(\d+)(?:\.\d+)?\s*[话話章回集]',title)
        if not match and host(link)==publisher.KUA_HOST and re.fullmatch(r'/web/comic/\d+/?',urlparse(link).path):
            # Some official episode titles use "001契约结婚" without the 第/话 wrappers.
            match=re.match(r'^(\d{3})(?![\d.])',title)
        if match: numbers.append(int(match.group(1)))
    unique=sorted(set(numbers))
    ascending=all(numbers[i]<=numbers[i+1] for i in range(len(numbers)-1)) if numbers else False
    descending=all(numbers[i]>=numbers[i+1] for i in range(len(numbers)-1)) if numbers else False
    span=(unique[-1]-unique[0]+1) if unique else 0
    coverage=(len(unique)/span) if span else 0.0
    require_series=any(host(link)==reader.EPISODE_HOST for _,link in values)
    contiguous=not require_series or (len(unique)==len(values) and unique[0]==1 and coverage==1)
    return {'numberedCount':len(numbers),'firstNumber':numbers[0] if numbers else None,
            'lastNumber':numbers[-1] if numbers else None,'minimumNumber':unique[0] if unique else None,
            'maximumNumber':unique[-1] if unique else None,'direction':'ascending' if ascending else 'descending' if descending else 'mixed',
            'monotonic':ascending or descending,'coverage':round(coverage,4),
            'complete':contiguous and len(numbers)>=3 and (ascending or descending) and unique[0]<=3 and coverage>=0.80}
def images(body,base):
    soup=BeautifulSoup(body,'lxml'); values=[]; seen=set()
    if host(base)==publisher.KUA_HOST:
        return publisher.public_panels(soup,base)
    if host(base)==reader.ROUTE_HOST:
        return reader.route_pages(soup,base)
    # Mirror the App rule for this viewer: unrelated recommendations use the
    # same CDN and file types. A missing panel list must not trigger script mining.
    episode_viewer=host(base)==reader.EPISODE_HOST
    attributes=('data-url',) if episode_viewer else ('data-original','data-src','data-lazy-src','data-url','data-echo','data-lazyload','data-original-src','data-img','data-delay','src','srcset')
    for img in soup.select('img._images[data-url]' if episode_viewer else 'img,source'):
        marker=' '.join([img.name,str(img.get('id') or ''),str(img.get('class') or ''),str(img.get('alt') or '')])
        # Viewer thumbnail strips often contain the first pages of another or
        # previous chapter and were previously counted as readable content.
        # They made every sampled chapter share the same "first image" while
        # the App rendered only covers/thumbnails. Audit only main-view images.
        if IMAGE_BAD.search(marker) or re.search(r'(?:thumbnail|_thmb|\bthmb\b)',marker,re.I):
            continue
        for attr in attributes:
            raw=str(img.get(attr) or '')
            # A comma in an ordinary URL (e.g. an image resize query) is data,
            # not a srcset separator. Also omit the lazy loader's transparent pixel.
            if attr=='src' and re.search(r'/bg_transparency\.png(?:[?#]|$)',raw,re.I):
                continue
            for token in (re.split(r',(?=\s+|https?://|/)',raw) if attr=='srcset' else [raw]):
                url=urljoin(base,token.strip().split(' ')[0]) if token.strip() else ''
                if url and url not in seen and IMAGE_EXT.search(url) and not IMAGE_BAD.search(url): seen.add(url); values.append(url)
    # Script/JSON fallback is useful for viewers without image nodes, but
    # mixing it into a valid DOM result reintroduces logos, thumbnails and
    # recommendation assets from unrelated page regions.
    if not episode_viewer and len(values)<MIN_IMAGES:
        for match in re.finditer(r'https?:\\?/\\?/[^\s\"\']+?\.(?:jpe?g|png|webp|avif)(?:\?[^\s\"\']*)?',body,re.I):
            url=html.unescape(match.group(0).replace('\\/','/'))
            if url not in seen and not IMAGE_BAD.search(url): seen.add(url); values.append(url)
    return values
def search(s,title,limit,search_terms=None):
    anchor = re.sub(r'[^0-9a-z\u3400-\u9fff]+', '', clean_title(title).lower())[:8]
    results = []
    answered = False
    title_phrase = title.replace('"', ' ').strip()
    for query in (f'{title} 漫画', f'"{title_phrase}" 漫画 章节'):
        start_count = len(results)
        for rows in provider_search(s, query, max(10, limit)):
            answered = True
            for row in rows:
                url = str(row.get('url') or row.get('link') or '').split('#', 1)[0]
                evidence = html.unescape(' '.join(str(row.get(key) or '') for key in ('title','description','snippet'))).lower()
                evidence = re.sub(r'[^0-9a-z\u3400-\u9fff]+', '', evidence)
                if not url.startswith(('http://','https://')) or url in results or (anchor and anchor not in evidence):
                    continue
                if host(url) in BLOCKED_DOMAINS or search_blocked(url) or NON_COMIC_PATH.search(url) or BAD_PATH.search(url):
                    continue
                results.append(url)
            if len(results) > start_count:
                break
        if len({host(url) for url in results}) >= min(2, limit):
            break
        if not answered:
            break
    if not answered:
        raise SearchUnavailable('No search provider answered. Check GitHub repository search secrets and quotas.')
    # Validate a different domain before trying a second URL on the same host.
    # A host-wide 403 should not consume the entire per-title validation budget.
    return diverse_urls(results, limit)


def diverse_urls(results, limit):
    grouped = {}
    seen = set()
    for url in results:
        if url in seen:
            continue
        seen.add(url)
        grouped.setdefault(host(url), []).append(url)
    ranked = [urls[rank] for rank in range(max(map(len, grouped.values()), default=0))
              for urls in grouped.values() if rank < len(urls)]
    return ranked[:limit]

def search_diy(session, title, language, limit, *, web=False, strict=False):
    endpoint = os.getenv('DIY_SEARCH_URL', '')
    if not endpoint:
        if strict:
            raise SearchUnavailable('SearXNG fallback is not running.')
        return []
    configured = os.getenv('DIY_WEB_ENGINES', 'google,bing,duckduckgo,brave,qwant,startpage,mojeek,baidu')
    engines = [name.strip() for name in configured.split(',') if name.strip()] if web else ['dongman comics', 'tencent comics']
    if not engines:
        if strict:
            raise SearchUnavailable('SearXNG fallback has no registered web engines.')
        return []
    mode = 'web' if web else 'publisher'
    locale = {'zh-Hans': 'zh-CN', 'zh-Hant': 'zh-TW'}.get(language, language)
    try:
        params = {'q': f'{title} 漫画' if web else title, 'format': 'json', 'language': locale,
                  'engines': ','.join(engines)}
        response = session.get(endpoint, params=params, timeout=12)
        response.raise_for_status()
        payload = response.json()
        rows = payload.get('results') if isinstance(payload, dict) else None
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError('invalid SearXNG result list')
        failed = {item[0] for item in (payload.get('unresponsive_engines') or [])
                  if isinstance(item, list) and item}
        if strict and not rows and set(engines) <= failed:
            raise SearchUnavailable(f'All SearXNG {mode} engines are unavailable.')
    except (requests.RequestException, ValueError):
        if strict:
            raise SearchUnavailable(f'SearXNG {mode} fallback did not return valid search results.') from None
        return []
    results = []
    title_key = identity_key(clean_title(title), language).split(':', 1)[-1]
    for row in rows:
        url = str(row.get('url') or '').split('#', 1)[0]
        if not url.startswith('https://') or (not web and host(url) not in {'dongmanmanhua.cn', 'ac.qq.com'}):
            continue
        if host(url) in BLOCKED_DOMAINS or search_blocked(url) or url in results or (web and (
                BAD_PATH.search(url) or NON_COMIC_PATH.search(url))):
            continue
        evidence = str(row.get('content') or '')
        snippet_key = re.sub(r'[^0-9a-z\u3400-\u9fff]+', '', evidence.lower())
        if same_title(title, str(row.get('title') or ''), language) or (
                web and len(title_key) >= 4 and title_key in snippet_key):
            results.append(url)
    if results:
        print(f'[diy-search] {title}: {len(results)} matched {mode} URLs', flush=True)
    return diverse_urls(results, limit)


def catalog_chapters(session,soup,url):
    if host(url)==reader.EPISODE_HOST:
        return reader.episode_catalog(soup,url,lambda page:fetch(session,page,url,retries=1))
    return chapters(soup,url)


def audit(s,work,url):
    base={'workId':work['id'],'language':work['language'],'category':work.get('category',''),
          'queryTitle':work['canonicalTitle'],'detailUrl':url,'domain':host(url),'policyVersion':POLICY_VERSION}
    try:
        if not url.startswith("https://"):
            return {**base,'matchedTitle':'','chapterCount':0,'samples':[],'status':'rejected','rejectionReasons':['https_required']}
        if base['domain'] in BLOCKED_DOMAINS or search_blocked(url) or NON_COMIC_PATH.search(url):
            return {**base,'matchedTitle':'','chapterCount':0,'samples':[],'status':'rejected','rejectionReasons':['non_comic_source']}
        body=fetch(s,url); soup=BeautifulSoup(body,'lxml'); title=page_title(soup); base['matchedTitle']=title
        if not same_title(work['canonicalTitle'],title,work['language']): return {**base,'chapterCount':0,'samples':[],'status':'rejected','rejectionReasons':['title_identity_mismatch']}
        ch=catalog_chapters(s,soup,url)
        if work.get('rebindDirectory') and base['domain']==reader.ROUTE_HOST:
            previous=work['rebindDirectory']
            if previous.get('detailUrl')!=url:
                raise ValueError('route_rebind_identity_mismatch')
            rebound=reader.rebound_directory(previous,ch)
            if rebound and len(rebound)<len(ch):
                base['routeRebind']={'liveCount':len(ch),'retainedCount':len(rebound)}
                ch=rebound
        if not ch: return {**base,'chapterCount':0,'samples':[],'status':'rejected','rejectionReasons':['no_chapters']}
        if work.get('shippedDirectory'):
            released=work['shippedDirectory']
            if released.get('detailUrl')!=url:raise ValueError('published_series_mismatch')
            matched=reader.shipped_directory(released,ch)
            if not matched:
                return {**base,'chapterCount':len(ch),'samples':[],'status':'rejected',
                        'rejectionReasons':['shipped_chapters_missing_or_reordered']}
            base['publishedRecheck']={'liveCount':len(ch),'appCount':len(matched)}
            ch=matched
        order_audit=chapter_order_audit(ch)
        if not order_audit['complete']:
            return {**base,'chapterCount':len(ch),'chapterOrder':order_audit,'samples':[],
                    'status':'rejected','rejectionReasons':['chapter_order_or_completeness_gate_failed']}
        # Most comic sites render the newest chapter first.  The published
        # manifest is an app-facing reading order and must start at chapter 1;
        # keep the detected source direction as audit evidence while reversing
        # a complete descending list before sampling and publication.
        source_direction=order_audit['direction']
        if order_audit['complete'] and source_direction=='descending': ch=list(reversed(ch))
        order_audit={**order_audit,'sourceDirection':source_direction,
                     'publishedDirection':'ascending' if source_direction=='descending' else source_direction}
        # A site can leave one or more dead/locked trailing episodes in an
        # otherwise readable catalog. Find the newest readable episode and
        # publish the longest accessible prefix instead of discarding hundreds
        # of earlier readable chapters because the final link is broken.
        original_chapter_count=len(ch); latest_probe=None; latest_index=len(ch)-1
        probe_range=list(range(len(ch)-1,max(-1,len(ch)-21),-1))
        images_for_latest={}
        bonus=None
        bonus_urls=[]
        bonus_page={}
        def probe_chapter(probe_index):
            chapter_title,chapter_url=ch[probe_index]
            try:
                chapter_body=fetch(s,chapter_url,url,retries=1); found=images(chapter_body,chapter_url)
                if probe_index==len(ch)-1 and chapter_title=='特典' and host(chapter_url)==reader.ROUTE_HOST:
                    bonus_page[chapter_url]=chapter_body
            except requests.exceptions.HTTPError as ex:
                if ex.response is not None and ex.response.status_code in (403,429):
                    raise
                found=[]
            except Exception:
                found=[]
            images_for_latest[chapter_url]=found
            return probe_index,{'position':'latest','chapterTitle':chapter_title,'chapterUrl':chapter_url,
                   'imageCount':len(found),'readable':len(found)>=MIN_IMAGES,
                   'firstImageUrl':found[0] if found else ''},set(found)
        with ThreadPoolExecutor(max_workers=min(len(probe_range), 4)) as pool:
            for start in range(0, len(probe_range), 4):
                # Keep results in newest-first order regardless of request completion order.
                for probe_index, probe, found_set in pool.map(probe_chapter, probe_range[start:start + 4]):
                    if probe['readable']:
                        latest_probe = (probe, found_set)
                        latest_index = probe_index
                        break
                    if latest_probe is None:
                        latest_probe = (probe, found_set)
                if latest_probe is not None and latest_probe[0]['readable']:
                    break
        # A separate supplement is not a substitute for the latest regular
        # episode. Keep the three standard probes intact and require a fourth
        # proof covering every panel in the original trailing special.
        if bonus_page and latest_index==len(ch)-2 and len(ch)>=4 and latest_probe and latest_probe[0]['readable']:
            final_url=ch[-1][1]
            bonus_urls=images_for_latest.get(final_url,[])
            bonus=reader.full_bonus_proof(s,final_url,bonus_page[final_url],bonus_urls,MIN_IMAGES)
            if bonus:
                bonus_chapter=ch[-1]
                ch=ch[:-1]
        inaccessible_tail=max(0,original_chapter_count-latest_index-1) if latest_probe and latest_probe[0]['readable'] else 0
        if bonus:inaccessible_tail=0
        if inaccessible_tail: ch=ch[:latest_index+1]
        indexes=[0,len(ch)//2,len(ch)-1]; positions=['first','middle','latest']; samples=[]; image_sets=[]
        for pos,index in zip(positions,indexes):
            chapter_title,chapter_url=ch[index]
            if pos=='latest' and latest_probe and latest_probe[0]['chapterUrl']==chapter_url:
                sample,found_set=latest_probe
            else:
                chapter_body=fetch(s,chapter_url,url,retries=1); found=images(chapter_body,chapter_url);found_set=set(found)
                sample={'position':pos,'chapterTitle':chapter_title,'chapterUrl':chapter_url,
                        'imageCount':len(found),'readable':len(found)>=MIN_IMAGES,
                        'firstImageUrl':found[0] if found else ''}
            sample['_orderedImages']=list(found) if pos!='latest' else images_for_latest[sample['chapterUrl']]
            samples.append(sample);image_sets.append(found_set)
        # Static decorations and recommendation thumbnails repeat between
        # chapters. Real comic pages must provide substantially different image
        # sets for first/middle/latest samples.
        distinct_chapters=len({x['chapterUrl'] for x in samples})==len(samples)
        overlaps=[]
        for left in range(len(image_sets)):
            for right in range(left+1,len(image_sets)):
                union=image_sets[left]|image_sets[right]
                overlaps.append(len(image_sets[left]&image_sets[right])/len(union) if union else 1.0)
        content_varies=bool(overlaps) and max(overlaps)<0.50
        panel_sets=[]
        for sample in samples:
            urls=sample.pop('_orderedImages',[])
            if sample['readable']:
                sample.update(reader.prove(s,sample['chapterUrl'],urls))
            panel_sets.append(set(sample.get('panelHashes',[])))
        true_panels=all(len(group)>=2 for group in panel_sets) and all(
            group-other for i,group in enumerate(panel_sets) for j,other in enumerate(panel_sets) if i!=j)
        readable=true_panels and all(x['readable'] for x in samples) and distinct_chapters and content_varies
        if bonus:
            if any(set(bonus_urls)&group for group in image_sets) or any(set(bonus['panelHashes'])&group for group in panel_sets):
                readable=False
            else:
                order_audit['terminalBonus']=bonus
                ch.append(bonus_chapter)
        ok=readable and order_audit['complete']
        reasons=[]
        if not true_panels: reasons.append('missing_or_repeated_image_bytes')
        if not readable: reasons.append('chapter_identity_or_content_variation_gate_failed')
        if not order_audit['complete']: reasons.append('chapter_order_or_completeness_gate_failed')
        chapter_manifest=[{'title':chapter_title,'url':chapter_url} for chapter_title,chapter_url in ch]
        order_audit={**order_audit,'sourceChapterCount':original_chapter_count,
                     'publishedChapterCount':len(ch),'inaccessibleTailSkipped':inaccessible_tail}
        return {**base,'matchedTitle':title,'coverUrl':cover(soup,url),'panelProofVersion':1,'chapterCount':len(ch),'chapters':chapter_manifest,'chapterOrder':order_audit,'samples':samples,
                'status':'verified' if ok else 'rejected','rejectionReasons':reasons}
    except Exception as exc: return {**base,'matchedTitle':'','chapterCount':0,'samples':[],'status':'unreachable','rejectionReasons':[f'{type(exc).__name__}: {exc}']}
def main():
    p=argparse.ArgumentParser(); p.add_argument('--parameters',type=Path,required=True); p.add_argument('--output',type=Path,required=True); p.add_argument('--checkpoint-dir',type=Path,required=True); p.add_argument('--category-config',type=Path); p.add_argument('--candidate-limit',type=int); a=p.parse_args()
    category_policy=json.loads(a.category_config.read_text(encoding='utf-8-sig')) if a.category_config else {}
    global MIN_IMAGES, BLOCKED_DOMAINS
    MIN_IMAGES=int(category_policy.get('minimumReadableImagesPerSample',MIN_IMAGES))
    BLOCKED_DOMAINS=BLOCKED_DOMAINS|{str(x).lower().removeprefix('www.') for x in category_policy.get('extraBlockedDomains',[])}
    SEARCH_BLOCKED_HOSTS.update(str(x).lower().removeprefix('www.') for x in category_policy.get('extraBlockedSearchHosts',[]))
    candidate_limit=a.candidate_limit or int(category_policy.get('candidateLimit',12))
    doc=json.loads(a.parameters.read_text(encoding='utf-8-sig'))
    works=doc.get('works',[])
    if not works: raise SystemExit(f'empty category: {a.parameters}')
    a.checkpoint_dir.mkdir(parents=True,exist_ok=True); session=requests.Session(); session.headers.update({'User-Agent':UA,'Accept-Language':'zh-CN,zh;q=0.9'})
    all_audits=[]
    for i,work in enumerate(works,1):
        fingerprint=hashlib.sha256((POLICY_VERSION+CHECKPOINT_SCHEMA+json.dumps(category_policy,sort_keys=True,ensure_ascii=False)+json.dumps(work,sort_keys=True,ensure_ascii=False)).encode()).hexdigest(); checkpoint=a.checkpoint_dir/f"{work['id']}.json"
        if checkpoint.exists():
            saved=json.loads(checkpoint.read_text(encoding='utf-8'))
            if saved.get('workFingerprint')==fingerprint: all_audits.extend(saved['audits']); print(f'[{i}/{len(works)}] resume {work["canonicalTitle"]}',flush=True); continue
        urls=search(session,work['canonicalTitle'],candidate_limit,category_policy.get('searchTerms'))
        audits=[audit(session,work,u) for u in urls]; payload={'workFingerprint':fingerprint,'workId':work['id'],'audits':audits}
        checkpoint.write_text(json.dumps(payload,ensure_ascii=False,indent=2)+'\n',encoding='utf-8'); all_audits.extend(audits); print(f'[{i}/{len(works)}] {work["canonicalTitle"]}: {sum(x["status"]=="verified" for x in audits)}/{len(audits)}',flush=True)
        time.sleep(.15)
    a.output.parent.mkdir(parents=True,exist_ok=True); a.output.write_text(''.join(json.dumps(x,ensure_ascii=False)+'\n' for x in all_audits),encoding='utf-8'); return 0
if __name__=='__main__': raise SystemExit(main())
