"""Read the public series listing metadata. No JS execution or private APIs."""
import json
import re
from urllib.parse import urljoin, urlsplit

from reader_evidence import site

KUA_HOST = 'www.kuaikanmanhua.com'.removeprefix('www.')
TOKEN = re.compile(r'\{\}|\[\]|Array\(\d{1,6}\)|"(?:\\.|[^"\\])*"|true\b|false\b|null\b|-?\d+(?:\.\d+)?\b|[A-Za-z_$][\w$]*')
WIRE = re.compile(r'window\.__NUXT__\s*=\s*\(function\(([\w$,\s]+)\)\s*\{',re.ASCII)
EPISODE = re.compile(r'(?:^|\{)id:([^,}]+),title:("(?:\\.|[^"\\])*"|[\w$]+),cover_image_url:[^,}]+,'
                     r'is_pay_comic:([^,}]+),need_vip:([^,}]+),locked:([^,}]+),[^{}]{0,800}?is_free:([^,}]+),is_vip_exclusive:([^,}]+)')


def literal(token, values):
    try:
        return json.loads(token)
    except ValueError:
        return values.get(token)


def parameter_map(text, start):
    names=WIRE.search(text)
    if not names or names.end()>start:
        return {}
    args=text.rfind('}(',start)
    if args<0:
        return {}
    position=args+2
    table={}
    for key in names[1].split(','):
        match=TOKEN.match(text,position)
        if not match:
            break
        position=match.end()
        if text[position:position+1] not in {',',')'}:
            break
        table[key.strip()]=literal(match[0],{})
        position+=1
    return table


def free_episodes(doc,url):
    """Only explicit public/free episodes of the exact series, never unlocks."""
    if site(url)!=KUA_HOST or not re.fullmatch(r"/web/topic/\d+/?",urlsplit(url).path):
        return []
    first=doc.select_one('a[data-href^="/web/comic/"]')
    if not first:return []
    for script in doc.find_all("script"):
        text=script.string or ''
        if len(text)>3000000 or 'window.__NUXT__' not in text:continue
        pos=text.find('comics:[{')
        if pos<0:continue
        listing=text[pos:text.find(']',pos)+1]
        table=parameter_map(text,pos)
        rows={}
        for m in EPISODE.finditer(listing):
            wid,title,paid,vip,locked,free,exclusive=[literal(z,table)for z in m.groups()]
            if (type(wid)!=int or not 1<=wid<10**13 or not isinstance(title,str)
                    or paid is not False or vip is not False or locked is not False
                    or free is not True or exclusive is not False):
                continue
            rows[wid]=(title,urljoin(url,'/web/comic/'+str(wid)))
        if rows and first['data-href']==('/web/comic/'+str(next(iter(rows)))):
            return list(rows.values())
    return []
