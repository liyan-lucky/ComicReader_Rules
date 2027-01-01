"""Offline release invariants; no live provider or device needed."""
import io
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from bs4 import BeautifulSoup
from PIL import Image

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
import audit_category_sources as engine
import incremental_category_search as search
import reader_evidence as reader
import refresh_sources as refresh
import source_hints
from select_sources import valid_audit,choose
from publish_online_title_catalog import load_verified_sources

def doc(fragment):
    return BeautifulSoup(fragment,'lxml')


def test_offline_publisher_does_not_require_crawler_packages():
    subprocess.run([sys.executable, '-S', str(ROOT/'scripts'/'validate_catalog_continuity.py'), '--help'],
                   cwd=ROOT, check=True, capture_output=True)


def test_same_series_pages_reorder_and_dont_follow_recommendations():
    home=f'https://www.{reader.EPISODE_HOST}/LOVE/hero/list?title_no=15&page=1'
    def link(n,series=15):
        return f'<a href="/hero/viewer?title_no={series}&amp;episode_no={n}">第{n}话</a>'
    first=doc(link(3)+link(2)+link(3,72)+
              '<a href="?title_no=15&amp;page=2">2</a><a href="https://else.invalid/?page=99">广告</a>')
    fetch=Mock(return_value=link(1)+link(2)+'<a href="?title_no=15&amp;page=1">1</a>')
    rows=reader.episode_catalog(first,home,fetch)
    assert [reader.number(link) for _,link in rows]==[1,2,3]
    assert engine.chapter_order_audit(rows)['complete']
    assert not engine.chapter_order_audit(rows[:1]+rows[2:])['complete']
    fetch.assert_called_once_with(home.replace('page=1','page=2'))
    with pytest.raises(ValueError):
        reader.episode_catalog(first,home,lambda _: '<html>empty</html>')
    with pytest.raises(ValueError):
        reader.episode_catalog(first,home,fetch,limit=1)


def test_manifest_alias_and_fractional_chapters():
    u='https://'+reader.ROUTE_HOST+'/comic/85'
    links='<a href="/read/521/%E7%AC%AC01%E8%AF%9D">开始阅读</a>'+''.join(
        f'<a class="ch" href="/read/521/第{n}话">第{n}话</a>'for n in ('01','02.1','02.2','03.1'))
    cols=engine.chapters(doc(links+'<a href="/read/43/1">第999话</a>'),u)
    assert len(cols)==4 and cols[0][0]=='第01话'
    assert engine.chapter_order_audit(cols)['complete']
    assert not engine.chapter_order_audit([(x.replace('03.1','91'),y)for x,y in cols])['complete']


def test_reader_payload_uses_page_order_and_excludes_recommendations():
    prefix='https://cdn.'+reader.ROUTE_HOST
    body=[{'currentChapterName':3,'pages':1},[4,2],prefix+'/2.webp','第1话',prefix+'/1.webp','https://other.invalid/ad.jpg']
    def parse():
        return engine.images('<script type="application/json">'+json.dumps(body)+'</script>',
                             'https://'+reader.ROUTE_HOST+'/read/2/ep')
    assert parse()==[body[4],body[2]]
    body[1]=[2,5]
    assert parse()==[]
    body[1]=[2,-1]
    assert parse()==[]


def test_bad_public_detail_links_and_hint_import(tmp_path):
    platform=next(k for k in source_hints.PLATFORMS if k.startswith('kuaikan'))
    name='斗破苍穹'
    host=source_hints.PLATFORMS[platform]
    public='https://www.'+host+'/web/topic/987'
    for url in ('https://'+host+'.bad.invalid/web/topic/987','https://evil@'+host+'/web/topic/987',
                'https://'+host+':12345/x','https://'+host+'/search/','http://'+host+'/web/topic/987'):
        assert not source_hints.public_detail(platform,url)
    source_hints.write_hints(tmp_path/(platform+'.jsonl'),[(name,public),(name,public)])
    assert dict(source_hints.load_hints(tmp_path))=={name:[public]}
    assert '斗破苍穹第二季' not in source_hints.load_hints(tmp_path)


def test_public_images_reject_private_targets(monkeypatch):
    monkeypatch.setattr(reader.socket,'getaddrinfo',lambda *a,**k:[(0,0,0,0,('127.0.0.1',443))])
    for u in ['https://localhost.invalid/x','https://user@unsafe.invalid/y','file:///tmp/x']:
        with pytest.raises(ValueError):reader.require_public(u)


def test_public_viewer_keeps_panel_queries_and_excludes_lazy_placeholder(monkeypatch):
    base='https://cdn.example.org/panels/'
    urls=[base+str(i)+'.jpg?process=resize,w_690&fmt=webp' for i in range(10)]
    html=''.join(f'<img src="/image/bg_transparency.png" data-url="{url.replace("&","&amp;")}">' for url in urls)
    assert engine.images(html,base)==urls
    viewer=f'https://www.{reader.EPISODE_HOST}/viewer?title_no=1&episode_no=2'
    other='<img src="/rec.jpg"><script>var rec="https://cdn.example.org/rec.jpg"</script>'
    assert engine.images(other,viewer)==[]
    assert engine.images(other+'<img class="_images" data-url="'+urls[0]+'" src="/wrong.jpg">',viewer)==urls[:1]
    assert engine.images('<source srcset="'+urls[0]+' 1x, '+urls[1]+' 2x">',base)==urls[:2]
    monkeypatch.setattr(reader,'require_public',lambda url:None)
    session=Mock()
    session.get.return_value.is_redirect=False
    session.get.return_value.text='ok'
    assert engine.fetch(session,'https://ac.qq.com/Comic/comicInfo/id/1')=='ok'
    assert 'Mobile' not in session.get.call_args.kwargs['headers']['User-Agent']
    assert not session.get.call_args.kwargs['allow_redirects']


def test_byte_checks_and_cdn_denial(monkeypatch):
    monkeypatch.setattr(reader,'require_public',lambda u:None)
    monkeypatch.setattr(reader.time,'sleep',lambda delay:None)
    stream=io.BytesIO()
    Image.effect_noise((480,500),65).convert('RGB').save(stream,'PNG')
    response=Mock(headers={'Content-Type':'image/png'},status_code=200)
    response.iter_content.side_effect=lambda n:[stream.getvalue()]
    session=Mock()
    session.get.return_value.__enter__=Mock(return_value=response)
    session.get.return_value.__exit__=Mock(return_value=False)
    urls=['https://cdn.example.com/'+str(n)for n in range(3)]
    result=reader.prove(session,'https://reader.example.com/view',urls)
    assert not result['imageProof'] and len(result['panelHashes'])==1
    response.status_code=403
    result=reader.prove(session,'https://reader.example.com/view',urls)
    assert result['imageErrors']==['image_http_403']
    assert search.diagnosis([{'samples':[result]}])=='image_restricted'


def proof():
    ch=[dict(title=f'第{n}话',url=f'https://reader.test/read/{n}')for n in range(1,4)]
    return dict(workId='001',canonicalTitle='斗破苍穹',queryTitle='斗破苍穹',matchedTitle='斗破苍穹',
        detailUrl='https://reader.test/comic/7',domain='reader.test',category='xuanhuan',
        language='zh-Hans',chapterCount=len(ch),chapters=ch,status='verified',policyVersion=engine.POLICY_VERSION,
        panelProofVersion=1,chapterOrder={'complete':True},samples=[
            dict(position=pos,chapterUrl=c["url"],imageProof=True,readable=True,imageCount=20,
                 panelHashes=[str(i+1)*64, str(i+4)*64])
            for i,(pos,c) in enumerate(zip(("first","middle","latest"),ch))])


def test_short_bonus_needs_every_public_page_in_addition_to_three_regular_probes(monkeypatch):
    base='https://'+reader.ROUTE_HOST
    url=base+'/read/9/特典'
    panels=[base+'/p/'+str(i)+'.webp'for i in range(7)]
    def body(name='特典',after=None,ordered=panels):
        state=[{'currentChapterName':1,'nextChapter':2,'pages':3},name,after,list(range(4,4+len(ordered))),*ordered]
        return '<script type="application/json">'+json.dumps(state)+'</script>'
    hashes=[f'{n+12:064x}'for n in range(len(panels))]
    decode=Mock(side_effect=hashes)
    monkeypatch.setattr(reader,'image_digest',decode)
    bonus=reader.full_bonus_proof(Mock(),url,body(),panels,8)
    assert bonus['panelHashes']==hashes and decode.call_count==7
    for bad in (body('第27话'),body(after=2),body(ordered=panels[::-1]),body(ordered=panels+[panels[0]])):
        assert not reader.full_bonus_proof(Mock(),url,bad,panels,8)
    data=proof()
    data.update(domain=reader.ROUTE_HOST,detailUrl=base+'/comic/7',chapterCount=4)
    data['chapters'].append({'title':'特典','url':url})
    data['chapterOrder'].update(terminalBonus=bonus,inaccessibleTailSkipped=0)
    assert valid_audit(data)
    for change in (dict(manifestCount=8),dict(panelHashes=hashes[:-1]),
                   dict(panelHashes=[hashes[0]]*7),dict(chapterUrl=base+'/read/other/特典'),
                   dict(panelHashes=[data['samples'][0]['panelHashes'][0]]+hashes[1:])):
        broken={**data,'chapterOrder':{**data['chapterOrder'],'terminalBonus':{**bonus,**change}}}
        assert not valid_audit(broken)
    data['samples'][2]['imageCount']=7
    assert not valid_audit(data)
    monkeypatch.setattr(reader,'image_digest',Mock(return_value=hashes[0]))
    assert not reader.full_bonus_proof(Mock(),url,body(),panels,8)


def test_legacy_evidence_preserved_but_fresh_checks_need_bytes(tmp_path):
    data=proof()
    assert search.eligible(data)
    assert valid_audit(data)
    legacy=dict(data)
    del legacy["panelProofVersion"]
    assert valid_audit(legacy) and not search.eligible(legacy)
    assert not search.eligible({**data,"matchedTitle":"斗破苍穹 第一季"})
    document=choose([data])
    f=tmp_path/'sources.json'
    f.write_text(json.dumps(document),encoding='utf8')
    assert load_verified_sources(f)['001'][0]['panelProofVersion']==1
    data['samples'][1]['panelHashes']=data['samples'][0]['panelHashes']
    assert not valid_audit(data)
    assert not choose([data])['selected']


def test_legacy_false_completion_backoff_and_refresh(monkeypatch):
    stamp='2026-12-30T00:00:00+00:00'
    book=dict(id='a',canonicalTitle="作品一",language='zh-Hans')
    row=dict(status='searched',workFingerprint=search.fingerprint(book,{}))
    monkeypatch.setattr(search,'released_titles',lambda:{})
    entry=search.search_entries([book],{},dict(entries={'a':row}))['a']
    assert search.due(entry,stamp)
    search.record_attempt(entry,"no_hits",0,stamp)
    assert entry['status']=='pending' and not search.due(entry,stamp)
    reloaded=search.search_entries([book],{},dict(entries={'a':entry}))['a']
    assert search.due(reloaded,'2027-01-10T00:00:00+00:00')
    search.record_attempt(entry,'readable',2,stamp)
    assert search.search_entries([book],{},dict(entries={'a':entry}))['a']['status']=='searched'
    assert not entry['nextAttemptAt']
    assert search.diagnosis([],False)=="unavailable"
    assert search.diagnosis([],True)=="no_hits"
    assert search.diagnosis([dict(status='unreachable',rejectionReasons=['HTTPError: 403 Client Error'])])=='throttled'


def test_rotation_has_no_overlap_and_excludes_search_only():
    rows=[dict(id=f'{k:016x}',sources=[{'detailUrl':'https://example.org/a'}])for k in range(30)]
    rows.append(dict(id='test',sources=[{'searchUrl':'remote://test'}]))
    catalog={'categories':{'a':{'items':rows}}}
    by_day=[b['id']for j in range(21)for b,n,s in refresh.publisher_rows(catalog,j,21,'rotate')]
    assert len(by_day)==len(set(by_day))==30
    assert len(list(refresh.publisher_rows(catalog,0,21,'full','example.org')))==30
    assert not list(refresh.publisher_rows(catalog,0,21,'full','example.org.fake'))


def test_health_report_distinguishes_complete_but_unreadable_from_unfinished():
    report=dict(mode='full',provider='',expected=28,checked=28,pending=0,heldForReview=0,
                outcomes={'readable':25,'chapter_gate':3})
    assert refresh.health_failures(report)==['3/28 checked sources failed the reading checks']
    assert not refresh.health_failures(dict(report,mode='rotate'))
    assert refresh.health_failures(dict(report,mode='rotate',expected=30,pending=2))==['2 sources were not checked']
    assert refresh.health_failures(dict(report,mode='rotate',heldForReview=2))


def test_provider_review_never_writes_or_succeeds_on_missing_provider(tmp_path,monkeypatch):
    source=tmp_path/'catalog.json'
    source.write_text(json.dumps({'version':'1','categories':{}}),encoding='utf8')
    report=tmp_path/'output.jsonl'
    args=['check','--mode','full','--catalog',str(source),'--output',str(report),
          '--audits',str(tmp_path/'none'),'--provider','www.example.org']
    monkeypatch.setattr(sys,'argv',args)
    assert refresh.main()!=0
    assert json.loads(report.with_suffix('.json').read_bytes())['provider']=='example.org'
    monkeypatch.setattr(sys,'argv',args+['--apply'])
    with pytest.raises(SystemExit):
        refresh.main()


def test_refresh_never_drops_chapters_or_overwrites_another_work(tmp_path):
    r=proof()
    path=tmp_path/'sample.jsonl'
    path.write_text(json.dumps(r)+'\n',encoding='utf8')
    key=(r['workId'],r['detailUrl'])
    assert not refresh.retained_chapters(r,dict(r,chapters=r['chapters'][:-1]))
    with pytest.raises(ValueError):
        refresh.apply_proofs(tmp_path,{key:dict(r,chapters=r['chapters'][:-1])})
    with pytest.raises(ValueError):
        refresh.apply_proofs(tmp_path,{key:dict(r,matchedTitle="其他作品")})
    assert refresh.apply_proofs(tmp_path,{key:r})==1
    assert json.loads(path.read_text(encoding='utf8'))==r

def test_publisher_directory_filters_login_and_recommendations():
    doc1=doc('<h1>登录</h1><title>测试作品漫画_第9话连载中_在线漫画_动漫屋</title>'
             '<ul class="chapteritem"><li><a href="/m123/">第1话</a></li></ul>'
             '<a href="/m999/">第90话</a>')
    assert engine.page_title(doc1)=='测试作品'
    assert len(engine.chapters(doc1,'https://www.dm5.com/manhua-hello-world/'))==1
    qq=doc('<a href="/ComicView/index/id/1001/cid/11">第1话</a>'
           '<a href="/ComicView/index/id/9001/cid/12">第34话</a>')
    assert len(engine.chapters(qq,"https://ac.qq.com/Comic/comicInfo/id/1001"))==1


def test_shortcuts_do_not_reorder_real_catalog_or_leak_other_titles():
    def row(i):
        return f'<a href="/chapter/1001/{i}">第{i}话</a>'
    listing=doc(row(1)+row(3)+'<div class="mcd-catalog">'+''.join(row(n)for n in (3,2,1))+'</div>')
    directory=engine.chapters(listing,'https://hlgmh.com/comic/1001')
    assert engine.chapter_order_audit(directory)['direction']=='descending'
    assert len(directory)==3
    other=doc('<a href="/ComicView/index/id/10012/cid/11">第1话</a>')
    assert not engine.chapters(other,'https://ac.qq.com/Comic/comicInfo/id/1001')
    import platform_metadata as listing
    public=[(f'{n:03}章节',f'https://www.{listing.KUA_HOST}/web/comic/{100000+n}')for n in (1,2,3)]
    assert engine.chapter_order_audit(public)['complete']
    assert not engine.chapter_order_audit(public[::-1][:1]+public[:2])['complete']
    assert not engine.chapter_order_audit([(x.replace('003','007'),y) for x,y in public])['complete']


def test_public_listing_never_admits_locked_or_other_series_episodes():
    import platform_metadata as listing
    entry='https://www.'+listing.KUA_HOST+'/web/topic/3'
    def row(chapter,title,locked='b'):
        return ('{id:'+chapter+',title:'+title+',cover_image_url:x,is_pay_comic:b,need_vip:b,locked:'+locked+
                ',is_free:y,is_vip_exclusive:b}')
    series=','.join([row('e','t'),row('u','v','y'),row('z','w')])
    body=('<a data-href="/web/comic/302">开始阅读</a><script>window.__NUXT__=(function(b,y,a,e,t,u,v,z,w){'
          'return {comics:['+series+']}}(false,true,Array(7),302,"第1话",303,"第2话",304,"第3话"));</script>')
    available=listing.free_episodes(doc(body),entry)
    assert [title for title,url in available]==['第1话','第3话']
    assert not listing.free_episodes(doc(body.replace('302">开始','999">开始')),entry)
    assert not listing.free_episodes(doc(body.replace('Array(7)','danger()')),entry)
    assert not listing.free_episodes(doc(body),'https://other.invalid/web/topic/3')


def test_shipped_recheck_requires_exact_old_urls_and_preserves_live_order():
    base='https://'+reader.ROUTE_HOST
    links=[('第'+str(i)+'话',base+'/read/13/'+str(i))for i in (1,2,3)]
    source={'detailUrl':base+'/comic/7','chapters':[dict(title=t,url=u)for t,u in links]}
    extra=('第55话',base+'/read/13/55')
    assert reader.shipped_directory(source,links+[extra])==links
    assert not reader.shipped_directory(source,links[1:]+[extra,extra])
    assert not reader.shipped_directory(source,[links[1],links[0],links[2],extra])
    assert not reader.shipped_directory(source,[*links[:2],extra,('第3话',base+'/read/14/3')])
    assert not reader.shipped_directory(source,[*links,links[0]])


def test_migration_distinguishes_renames_from_losses():
    h='https://'+reader.ROUTE_HOST
    def src(prefix,names):
        return dict(detailUrl=h+'/comic/17',chapters=[{'url':h+'/'+prefix+'/'+t}for t in names])
    old=src('chapter/17',['第1话','第01话','第2话前篇','第2话后篇','第3话'])
    fresh=src('read/176',['第01话','第02.1话','第02.2话','第03.1话','第03.2话'])
    assert refresh.retained_chapters(old,fresh)
    links=[('row',x['url'])for x in fresh['chapters']]
    extra=('new special',f'https://{reader.ROUTE_HOST}/read/176/special')
    assert reader.rebound_directory(old,links+[extra])==links
    assert not reader.rebound_directory(old,links[:-1]+[extra])
    assert not reader.rebound_directory(old,links+[('wrong','https://other.invalid/read/176/a')])
    assert not reader.rebound_directory(old,links+[('other volume',f'https://{reader.ROUTE_HOST}/read/998/第01话')])
    assert not refresh.retained_chapters(old,src('read/176',['第01话','第02.1话','第03话']))


def test_legacy_or_forged_cache_must_not_advance_the_queue():
    data=proof()
    data['samples'][0]['panelHashes'][0]='bogus'
    assert not search.eligible(data)
    assert not valid_audit(data)
    assert not valid_audit(dict(data,samples=[None,1,{}]))
    assert search.diagnosis([dict(data,status="rejected",samples=[])])=='chapter_gate'
    assert search.diagnosis([dict(data,status='unreachable',rejectionReasons=[])])=='unreachable'


def test_real_hints_are_title_index_only():
    index=source_hints.load_hints()
    assert len(index)>=10000
    assert all(url.startswith('https://')for group in index.values()for url in group)
    assert all('online-search://' not in url for group in index.values()for url in group)
    origin=next((p for p in (ROOT/'observations/rough/zh-Hans/platforms').glob('*.jsonl') if p.stat().st_size),None)
    assert origin
    with origin.open(encoding='utf-8-sig') as source:
        assert all('_hint'not in json.loads(line) for line in source if line.strip())


def test_public_viewer_only_accepts_current_free_chapter_assets():
    import platform_metadata as listing
    page='https://www.'+listing.KUA_HOST+'/web/comic/88'
    asset='https://tn1.kkmh.com/pages/001.webp'
    body=('<script>window.__NUXT__=(function(a,b,e,x){return {comic_info:{id:e,title:"1",'
          'comic_images:[{width:800,url:x},{width:800,url:"https://tn1.kkmh.com/002.webp"}],'
          'is_pay_comic:a,need_vip:a,locked:a,is_free:b,is_vip_exclusive:a},other:{is_free:b}}'
          '}('+f'false,true,88,"{asset}"))</script><img src="/rec.jpg">')
    assert engine.images(body,page)==[asset,'https://tn1.kkmh.com/002.webp']
    assert not engine.images(body,page+'1')
    for key in ('is_pay_comic','need_vip','locked','is_vip_exclusive'):
        assert not engine.images(body.replace(key+':a',key+':b'),page)
    for change in (('is_free:b','is_free:a'),('is_free:b','unknown:b'),('tn1.kkmh.com','kkmh.com.bad.test'),
                   ('url:x','url:fetch(y)'),('comic_images','recommendations')):
        assert not engine.images(body.replace(*change),page)


def test_public_free_items_have_identity_without_login():
    from platform_metadata import KUA_HOST
    public='https://www.'+KUA_HOST+'/web/topic/3'
    series=doc('<a data-href="/web/comic/88"></a><script>window.__NUXT__=(function(a,b,e,x){return {comics:['
         '{id:e,title:"第1话",cover_image_url:x,is_pay_comic:a,need_vip:a,locked:a,is_free:b,is_vip_exclusive:a}'
         ']}}(false,true,88,{}))</script>')
    assert engine.chapters(series,public)==[('第1话','https://www.'+KUA_HOST+'/web/comic/88')]


def test_gate_consults_real_image_probe_for_middle(monkeypatch):
    import verify_search_coverage as monitor
    monkeypatch.setattr(engine,'fetch',lambda *a,**kw:'<h1>斗破苍穹</h1>')
    monkeypatch.setattr(engine,'catalog_chapters',lambda *a:[(f'第{i}话',f'https://test.invalid/read/{i}')for i in [1,2,3]])
    monkeypatch.setattr(engine,'images',lambda *a:['https://cdn.invalid/sprite.jpg']*10)
    fake=Mock(return_value={'imageProof':False})
    monkeypatch.setattr(reader,'prove',fake)
    outcome=monitor.probe(Mock(),{'language':'zh-Hans','title':'斗破苍穹'},['https://test.invalid/works/1'])
    assert outcome['titleMatched'] and outcome['hasChapters'] and not outcome['sampleReadable']
    fake.assert_called_once()
    assert outcome['attempts'][0]['outcome']=='image_proof_failed'


def test_probe_budget_uses_distinct_sites_and_never_credits_an_unreturned_url(monkeypatch):
    import verify_search_coverage as monitor
    inspect=Mock(side_effect=['title_mismatch','image_restricted','readable'])
    monkeypatch.setattr(monitor,'inspect_detail',inspect)
    cache={}
    links=['https://one.invalid/1','https://one.invalid/1','https://one.invalid/2',
           'https://two.invalid/1','https://three.invalid/1']
    first=monitor.probe(Mock(),{},links,cache)
    assert first['sampleReadable'] and [a['host']for a in first['attempts']]==['one.invalid','two.invalid','three.invalid']
    assert not monitor.probe(Mock(),{},links[:2],cache)['sampleReadable']
    assert not monitor.probe(Mock(),{},[],cache)['sampleReadable']
    assert inspect.call_count==3


def test_source_retry_preserves_release_and_respects_cooldown():
    old=proof()
    path={'status':'pending'}
    unavailable=[{'status':'unreachable','rejectionReasons':['HTTPError: 429 Client Error']}]
    assert search.diagnosis(unavailable)=='throttled'
    search.record_attempt(path,'throttled',1,'2026-12-29T12:00:00+00:00')
    assert not search.due(path,'2026-12-30T00:00:00+00:00')
    assert search.due(path,'2027-01-11T00:00:00+00:00')
    assert search.diagnosis([dict(old,status='verified',detailUrl='http://reader.test/comic/7')])=='insecure'

def test_maintains_book_keys_and_never_uses_search_routes_to_replace_verified():
    from validate_catalog_continuity import gate
    f=proof()
    def sample(rows):
        return dict(version='v2',categories={'demo':dict(items=rows)})
    base=dict(id='W1',title='作品',sources=[dict(detailUrl=f['detailUrl'],chapters=f['chapters'])])
    extra=dict(id='W2',title='第二部',sources=[])
    assert gate(sample([base]),sample([base,extra]),sample([base,extra]))['passed']
    missing=sample([extra])
    assert gate(sample([base]),missing,missing)["lostTitles"]==1
    bad=sample([dict(base,sources=[{'searchUrl':'online-search://W1'}])])
    assert gate(sample([base]),bad,bad)['directLoss']==1
    assert not gate(sample([base]),sample([base]),bad)['passed']



def test_public_hint_first_can_complete_without_paid_api(tmp_path,monkeypatch):
    item=proof()
    item['workId']='001'
    q=tmp_path/'inputs.json'
    q.write_text(json.dumps({'works':[dict(id='001',canonicalTitle=item['queryTitle'],
        language=item["language"],category=item["category"])]}),encoding='utf8')
    config=tmp_path/'budget.json'
    config.write_text('{"minimumReadableImagesPerSample":8}',encoding='utf8')
    state=tmp_path/'search.json'
    audits=tmp_path/'proofs.jsonl'
    monkeypatch.setattr(search,'load_hints',lambda:{search.title_key(item['queryTitle']):[item['detailUrl']]})
    hit=Mock(return_value=item)
    monkeypatch.setattr(engine,'audit',hit)
    monkeypatch.setattr(engine,'search',Mock(side_effect=AssertionError('unexpected search')))
    monkeypatch.setattr(search,'load_verified_sources',lambda p:{})
    monkeypatch.setattr(sys,'argv',['search','--parameters',str(q),'--category-config',str(config),
        '--state',str(state),'--audits',str(audits),'--checkpoint-dir',str(tmp_path/'cache')])
    assert search.main()==0
    hit.assert_called_once()
    assert json.loads(audits.read_bytes())['workId']=='001'
    result=json.loads(state.read_bytes())
    assert result['entries']['001']['outcome']=='readable'
    assert result['complete'] and result['searched']==1
    assert search.main()==0
    hit.assert_called_once()


def test_publication_gate_disallows_same_pixels_misordered_probe_and_http():
    samples=proof()
    samples["samples"][1]["chapterUrl"]=samples['samples'][0]['chapterUrl']
    assert not valid_audit(samples)
    data=proof()
    data['chapters'][0]['url']='http://reader.test/1'
    assert not valid_audit(data)
    assert not search.eligible(dict(proof(),detailUrl='http://reader.test/1'))


def test_platform_hint_cannot_bypass_title_identity():
    dto=proof()
    dto['matchedTitle']='封面推荐《另一部》'
    assert not search.eligible(dto)
    assert search.diagnosis([dto])=='identity'
    assert not choose([dto])['selected']


def test_rotating_stream_preserves_hash_mismatch_state_without_checkpoint():
    b={'id':'CC','canonicalTitle':'新题名','language':'zh-Hans'}
    legacy={"entries":{"CC":{"status":"searched","workFingerprint":"pre-hints","searchedAt":"old",
                             "outcome":"readable","lastAttemptAt":"bad","nextAttemptAt":"2099"}}}
    item=search.search_entries([b],{},legacy)['CC']
    assert item['status']=='pending'and not item.get("nextAttemptAt")


def test_same_length_with_a_missing_episode_does_not_replace_catalog():
    release=proof()
    revised=dict(release, chapters=[*release["chapters"][:2],dict(title="第04话",url="https://reader.test/read/4")])
    assert not refresh.retained_chapters(release,revised)
    extended=dict(release,chapters=release['chapters']+[dict(title="第4话",url="https://reader.test/read/4")])
    assert refresh.retained_chapters(release,extended)


def test_rotating_slots_and_legacy_direct_survive_offline_failure(tmp_path,monkeypatch):
    existing=proof()
    candidates=tmp_path/'audits'
    candidates.mkdir()
    history=candidates/'xuanhuan.jsonl'
    history.write_text(json.dumps(existing),encoding='utf-8')
    data={'version':'A','categories':{'sample':{'items':[dict(id=existing['workId'].encode().hex(),
        title=existing['queryTitle'],language=existing['language'],category=existing['category'],sources=[existing])]}}}
    pub=tmp_path/'pub.json';pub.write_text(json.dumps(data),encoding='utf8')
    dashboard=tmp_path/'health.jsonl'
    before=history.read_bytes()
    monkeypatch.setattr(sys,'argv',['check','--mode','full','--apply','--audits',str(candidates),
                             '--catalog',str(pub),'--output',str(dashboard)])
    monkeypatch.setattr(refresh.engine,'audit',lambda sess,work,url:dict(
           detailUrl=url,status='unreachable',rejectionReasons=['HTTPError: 403 Client Error']))
    monkeypatch.setattr(refresh.time,'sleep',lambda delay:None)
    assert refresh.main()!=0
    assert history.read_bytes()==before
    assert json.loads(dashboard.read_bytes())['verdict']=='throttled'
    summary=json.loads(dashboard.with_suffix('.json').read_bytes())
    assert summary['expected']==summary['checked']==1 and summary['updated']==0


def test_rate_limit_does_not_cancel_unrelated_providers(tmp_path,monkeypatch):
    book=dict(id='01',title='test',language='zh-Hans',category='test',sources=[
        dict(detailUrl='https://'+host+'/title/1') for host in ['a.test','www.a.test','b.test']])
    pub=tmp_path/'catalog.json'
    pub.write_text(json.dumps({'version':'1','categories':{'a':{'items':[book]}}}),encoding='utf8')
    output=tmp_path/'health.jsonl'
    monkeypatch.setattr(sys,'argv',['check','--mode','full','--audits',str(tmp_path/'empty'),
                                    '--catalog',str(pub),'--output',str(output)])
    monkeypatch.setattr(refresh.time,'sleep',lambda delay:None)
    audit=Mock(return_value=dict(status='unreachable',rejectionReasons=['HTTPError: 429 Client Error']))
    monkeypatch.setattr(refresh.engine,'audit',audit)
    assert refresh.main()!=0
    assert [a.args[2] for a in audit.call_args_list]==[book['sources'][i]['detailUrl'] for i in (0,2)]
    report=json.loads(output.with_suffix('.json').read_bytes())
    assert report['checked']==2 and report['pending']==1 and report['skippedByProvider']=={'a.test':1}
