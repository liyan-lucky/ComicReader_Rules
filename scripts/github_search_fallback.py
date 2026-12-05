"""Independent publisher search executed directly by the GitHub runner."""

import re
import time
from threading import Lock
from urllib.parse import quote, urljoin

import requests
from bs4 import BeautifulSoup

import audit_category_sources as engine


PUBLISHERS = (
    ("https://www.dongmanmanhua.cn/search?keyword={}",
     'a[href^="/episodeList?titleNo="]:has(p.subj)', r"/episodeList\?titleNo=\d+", "p.subj"),
    ("https://ac.qq.com/Comic/searchList/search/{}",
     'a.f14[href^="/Comic/comicInfo/id/"]', r"/Comic/comicInfo/id/\d+", None),
)
_publisher_lock = Lock()
_paused_until = {}


def publisher_rows(session, title, spec):
    template, selector, path_pattern, title_selector = spec
    origin = template.split('/', 3)[2]
    with _publisher_lock:
        if _paused_until.get(origin, 0) > time.monotonic():
            return []
    url = template.format(quote(title, safe=""))
    try:
        response = session.get(url, timeout=8, allow_redirects=False)
        if response.status_code != 200:
            delay = 900 if response.status_code in {401, 403, 429} else 60
            with _publisher_lock:
                _paused_until[origin] = time.monotonic() + delay
            return []
    except requests.RequestException:
        with _publisher_lock:
            _paused_until[origin] = time.monotonic() + 60
        return []
    soup = BeautifulSoup(response.content, "lxml")
    rows = []
    for anchor in soup.select(selector):
        path = anchor.get("href", "")
        if not re.fullmatch(path_pattern, path):
            continue
        node = anchor.select_one(title_selector) if title_selector else None
        observed_title = node.get_text(" ", strip=True) if node else anchor.get("title", "")
        rows.append((observed_title, urljoin(url, path)))
    return rows


def search(session, title, language, known_urls=(), limit=8):
    """Use same-work historical links and public publisher pages, not an external search API."""
    urls = [url for url in known_urls if isinstance(url, str) and url.startswith("https://")
            and engine.host(url) not in engine.BLOCKED_DOMAINS and not engine.search_blocked(url)
            and not engine.BAD_PATH.search(url) and not engine.NON_COMIC_PATH.search(url)]
    for spec in PUBLISHERS:
        urls.extend(url for name, url in publisher_rows(session, title, spec)
                    if name and engine.same_title(title, name, language))
    return engine.diverse_urls(urls, limit)
