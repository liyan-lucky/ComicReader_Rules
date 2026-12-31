"""Private-to-discovery sidecar. A listing link is never a reading verdict."""
import argparse
import json
import re
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from publish_online_title_catalog import title_key

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / 'observations/rough/zh-Hans/hints'
PLATFORMS = {p["id"]: urlsplit(p["baseUrl"]).hostname.removeprefix('www.')
             for p in json.loads((ROOT/'config/platforms.json').read_text(encoding="utf-8-sig"))["platforms"]
             if p.get("enabled")}
BAD = re.compile(r'^/(?:$|manhua-(?:list-|tag-)|tag/|category/|search/|genre/|Comic/all/|catalog/|login/)', re.I)


def public_detail(platform, url):
    try:
        parts = urlsplit(url)
        if (not url or len(url)>1024 or re.search(r'[\s\\\x00-\x1f]',url) or
                parts.scheme!='https' or parts.port not in (443,None) or parts.username is not None
                or (parts.hostname or '').removeprefix('www.') != PLATFORMS.get(platform)
                or BAD.match(parts.path or '/') or '..' in parts.path):
            return ''
        return urlunsplit(('https',parts.netloc,parts.path,parts.query,''))
    except ValueError:
        return ''


def write_hints(path, pairs):
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('w',encoding='utf-8',newline='\n') as out:
        for title,link in sorted(set(pairs)):
            out.write(json.dumps([title,link],ensure_ascii=False,separators=(',',':'))+'\n')


def load_hints(folder=FOLDER):
    index=defaultdict(list)
    for path in sorted(folder.glob('*.jsonl')):
        with path.open(encoding='utf-8-sig') as f:
            for line in f:
                title,url=json.loads(line)
                valid=public_detail(path.stem,url)
                if valid and valid not in index[title_key(title)]:
                    index[title_key(title)].append(valid)
    return index


def import_index(source, catalog, folder):
    doc=json.loads(catalog.read_bytes())
    names={b['id']:b['title'] for c in doc['categories'].values() for b in c['items']}
    groups=defaultdict(set)
    with source.open(encoding='utf-8-sig') as stream:
        for line in stream:
            r=json.loads(line)
            if r.get('title') != names.get(r.get('id')) or not r.get('title'):
                raise ValueError('candidate identity differs from release')
            platform=r['platform']
            link=public_detail(platform,r['url'])
            if not link:raise ValueError('unapproved platform link: '+platform)
            groups[platform].add((r['title'],link))
    for platform,values in groups.items():
        dest=folder/(platform+'.jsonl')
        if dest.exists():
            for l in dest.read_text(encoding='utf8').splitlines():
                if not l:continue
                name,href=json.loads(l)
                link=public_detail(platform,href)
                if link:values.add((name,link))
        write_hints(dest,values)
        print(platform,len(values))


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('input',type=Path)
    parser.add_argument('--catalog',type=Path,default=ROOT/'catalog/catalog.zh-Hans.json')
    args=parser.parse_args()
    import_index(args.input,args.catalog,FOLDER)
