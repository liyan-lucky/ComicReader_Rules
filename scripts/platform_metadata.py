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


def public_panels(doc,url):
    """Only the current, explicitly free viewer. Never evaluate embedded JavaScript."""
    page=urlsplit(url)
    if site(url)!=KUA_HOST or page.scheme!='https' or not re.fullmatch(r'/web/comic/[1-9]\d{0,12}/?',page.path):
        return []
    for script in doc.find_all('script'):
        text=script.string or ''
        if len(text)>3000000 or 'window.__NUXT__' not in text:continue
        series=re.search(r'\bcomic_info:\{id:([^,}]+),[^{}]{0,1500}?\bcomic_images:\[',text)
        if not series:continue
        variables=parameter_map(text,series.start())
        key=literal(series[1],variables)
        if type(key)!=int or key!=int(page.path.rstrip('/').split('/')[-1]):return []
        end=text.find(']',series.end())
        if end<0:return []
        flags=text[end+1:].split('}',1)[0][:1500]
        access={k:literal(v,variables)for k,v in re.findall(
            r',(is_pay_comic|need_vip|locked|is_free|is_vip_exclusive):([\w$]+)(?=,|$)',flags)}
        if access.get('is_free') is not True or any(access.get(k) is not False for k in
                ('is_pay_comic','need_vip','locked','is_vip_exclusive')):
            return []
        panels=[]
        for entry in text[series.end():end].split('},{'):
            token=re.search(r'(?:^|[,{])url:("(?:\\.|[^"\\])*"|[\w$]+)(?=,|}|$)',entry)
            image=literal(token[1],variables) if token else None
            if not isinstance(image,str) or len(image)>4096 or not re.fullmatch(
                    r'https://(?:[a-z0-9-]+\.)*(?:kkmh\.com|kuaikanmanhua\.com)/[^\s\\#]+',image):
                return []
            panels.append(image)
        return panels if len(panels)==len(set(panels)) and len(panels)<=1500 else []
    return []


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
