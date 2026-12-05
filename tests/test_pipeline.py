import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from title_normalization import build, clean_title, identity_key
from select_sources import choose
import audit_category_sources as source_audit
from audit_category_sources import BLOCKED_DOMAINS, MIN_IMAGES, NON_COMIC_PATH, chapter_order_audit, clean_chapter_title, images
from domain_ledger import build as build_domain_ledger
from publish_catalog import rule_supports_source
from build_cover_index import build as build_cover_index
from incremental_category_search import try_diy_fallbacks
import github_search_fallback as github_search
from analyze_domain_rule import bounded_works
from verify_search_coverage import quality_gate
import build_app_catalog_transport as app_transport
from verify_catalog_replay import evaluate
from publish_online_title_catalog import index_verified_titles
from incremental_category_search import choose_pending
from aggregate_rough_catalog import would_drop_snapshot
from release_sources_changed import signature


def test_full_collection_detects_incomplete_healthy_snapshot(tmp_path):
    current, previous = (tmp_path / 'current.jsonl', tmp_path / 'previous.jsonl')
    previous.write_text('{}\n' * 100, encoding='utf-8')
    current.write_text('{}\n' * 79, encoding='utf-8')
    assert would_drop_snapshot(current, previous, 80)
    assert not would_drop_snapshot(current, previous, 0)
    current.write_text('{}\n' * 80, encoding='utf-8')
    assert not would_drop_snapshot(current, previous, 80)


def test_release_signature_ignores_rejections_but_tracks_reading_changes():
    a, b = {'workId': 'a', 'chapters': [{'url': '/1'}]}, {'workId': 'b', 'chapters': []}
    first = {'selected': [a,b], 'rejected': ['one']}
    assert signature(first) == signature({'selected': [b,a], 'rejected': ['two']})
    assert signature(first) != signature({'selected': [b, {'workId': 'a', 'chapters': [{'url': '/2'}]}]})


def test_title_links_are_ranked_across_categories_without_merging_sequels():
    row = lambda name, count, url: {'title': name, 'language': 'zh-Hans', 'verifiedChapterCount': count, 'detailUrl': url}
    first = row('某某 第一季', 8, 'https://a.example/first')
    second = row('某某 第二季', 1, 'https://a.example/second')
    longer = row('某某第一季', 12, 'https://b.example/first')
    result = index_verified_titles({'id1': [first], 'id2': [second, first], 'id3': [longer]})
    assert result['某某第一季'] == [longer, first]
    assert result['某某第二季'] == [second]


def test_pending_scheduler_preserves_most_slots_for_general_discovery():
    rows = [{'id': str(n), 'canonicalTitle': str(n)} for n in range(12)]
    assert [row['id'] for row in choose_pending(rows, {'9': 1, '10': 1, '11': 1}, 6)] == ['9', '10', '0', '1', '2', '3']


def test_legacy_transport_keeps_previously_shipped_chapters_first():
    def item(name):
        return {'id': name, 'sources': [{'detailUrl': f'https://example.com/{name}',
                                         'chapters': [{'title': 'x' * 200, 'url': 'https://example.com/1'}]}]}
    first, second = item('new'), item('old')
    doc = {'categories': {'x': {'items': [first, second]}}}
    prior = {'categories': {'x': {'items': [second]}}}
    payload, missing = app_transport.pack(doc, prior, len(app_transport.encoded(doc)) - 40)
    rows = json.loads(payload)['categories']['x']['items']
    assert missing == 1 and 'chapters' not in rows[0]['sources'][0] and rows[1] == second
    assert first['sources'][0]['chapters']


def test_replay_gate_detects_replacements_even_at_the_same_total():
    prior = {('x', str(i), f'old {i}') for i in range(100)}
    updated = {row for row in prior if int(row[1]) >= 10} | {('x', str(i), f'new {i}') for i in range(10)}
    result = evaluate(updated, updated, prior, minimum=100)
    assert not result['passed'] and result['retainedTitles'] == 90
    assert evaluate(prior, prior, prior, minimum=100)['passed']
    assert not evaluate(prior, updated, prior, minimum=100)['passed']


def test_app_transport_preserves_titles_and_readable_chapter_manifests(monkeypatch):
    monkeypatch.setattr(app_transport, 'MIN_BOOKS', 2)
    readable = {'id': 'r', 'title': '可读', 'category': 'x', 'language': 'zh-Hans', 'verifiedChapterCount': 1,
                'sources': [{'detailUrl': 'https://example.com/book/1', 'chapters': [{'title': '第一话', 'url': 'https://example.com/c/1'}]}]}
    search_only = {'id': 's', 'title': '可搜索', 'category': 'x', 'language': 'zh-Hans',
                   'sources': [{'searchUrl': 'online-search://s'}]}
    catalog = {'schema': 'comic_catalog_v1', 'version': '1', 'totalItems': 2, 'categoryCount': 1,
               'categories': {'x': {'id': 'x', 'count': 2, 'items': [readable, search_only]}}}
    compact, count = app_transport.build(catalog)
    assert compact['version'] == '1' and compact['totalItems'] == 2 and count == 1
    assert compact['categories']['x']['items'] == [readable, {'id': 's', 'title': '可搜索', 'sources': []}]
    assert search_only['sources'] and catalog['categories']['x']['items'][1]['language'] == 'zh-Hans'


def test_rule_replay_bounds_large_domains_but_keeps_both_ends():
    works = [{"workId": str(n), "verifiedChapterCount": n} for n in range(630)]
    sample = bounded_works(list(reversed(works)), 12)
    assert len(sample) == 12 and sample[0] == works[0] and sample[-1] == works[-1]
    assert len({row["workId"] for row in sample}) == 12


def test_monitor_requires_readable_unique_works_and_successful_upstream():
    rows = [{"diy_web": {"titleMatched": True, "sampleReadable": n < 16},
             "github_fallback": {"sampleReadable": n < 16}} for n in range(64)]
    assert quality_gate(rows, {"03": "success"})["passed"]
    assert not quality_gate(rows, {"03": "failure", "11": "skipped"})["passed"]
    rows[15]["diy_web"]["sampleReadable"] = rows[15]["github_fallback"]["sampleReadable"] = False
    gate = quality_gate(rows, {})
    assert gate["liveReadable"] == 15 and not gate["passed"]


def test_identical_source_merge_keeps_existing_ledger_version(tmp_path):
    source_dir = tmp_path / "best"
    source_dir.mkdir()
    (source_dir / "a.json").write_text('{"selected": [], "rejected": []}', encoding="utf-8")
    ledger = tmp_path / "ledger.json"
    expected = '{"schema":"comic_domain_ledger_v3","generatedAt":"original","domains":[]}'
    ledger.write_text(expected, encoding="utf-8")
    command = [sys.executable, str(ROOT / "scripts/merge_best_sources.py"), "--input-dir", str(source_dir),
               "--output", str(tmp_path / "sources.json"), "--domain-output", str(ledger)]
    subprocess.run(command, check=True, timeout=15)
    assert ledger.read_text(encoding="utf-8") == expected


def test_diy_web_uses_snippet_and_diversifies_candidates(monkeypatch):
    monkeypatch.setenv("DIY_SEARCH_URL", "http://127.0.0.1:8080/search")
    session = Mock()
    session.get.return_value.json.return_value = {"results": [
        {"url": "https://same.example/comic/1", "title": "斗破苍穹"},
        {"url": "https://same.example/comic/2", "title": "斗破苍穹"},
        {"url": "https://other.example/comic/1", "title": "漫画目录", "content": "斗破苍穹章节"},
        {"url": "https://noise.example/comic/1", "title": "漫画目录", "content": "其他作品"},
    ]}
    actual = source_audit.search_diy(session, "斗破苍穹", "zh-Hans", 2, web=True, strict=True)
    assert actual == ["https://same.example/comic/1", "https://other.example/comic/1"]


def test_github_fallback_uses_public_publisher_and_known_links_without_diy(monkeypatch):
    monkeypatch.delenv("DIY_SEARCH_URL", raising=False)
    monkeypatch.setattr(github_search, "_paused_until", {})
    session = Mock()
    dongman = Mock(status_code=200, content=(
        '<a href="/episodeList?titleNo=1464"><p class="subj">再婚皇后</p></a>'
        '<a href="/episodeList?titleNo=1804"><p class="subj">非人哉</p></a>'
    ).encode("utf-8"))
    tencent = Mock(status_code=429)
    session.get.side_effect = [dongman, tencent]
    known = "https://known.example/comic/1"
    result = github_search.search(session, "再婚皇后", "zh-Hans", [known, "https://www.zhihu.com/question/1"])
    assert result == [known, "https://www.dongmanmanhua.cn/episodeList?titleNo=1464"]
    assert session.get.call_count == 2
    assert github_search.publisher_rows(session, "再婚皇后", github_search.PUBLISHERS[1]) == []
    assert session.get.call_count == 2


def test_diy_web_search_explicitly_selects_web_engines(monkeypatch):
    monkeypatch.setenv("DIY_SEARCH_URL", "http://127.0.0.1:8080/search")
    monkeypatch.setenv("DIY_WEB_ENGINES", "baidu,bing")
    url = "https://comics.example/comic/123"
    session = Mock()
    session.get.return_value.json.return_value = {
        "results": [{"url": url, "title": "斗破苍穹"}],
        "unresponsive_engines": [["bing", "timeout"]],
    }
    assert source_audit.search_diy(session, "斗破苍穹", "zh-Hans", 3, web=True, strict=True) == [url]
    params = session.get.call_args.kwargs["params"]
    assert params == {"q": "斗破苍穹 漫画", "format": "json", "language": "zh-CN", "engines": "baidu,bing"}


def test_diy_web_distinguishes_empty_results_from_total_outage(monkeypatch):
    monkeypatch.setenv("DIY_SEARCH_URL", "http://127.0.0.1:8080/search")
    monkeypatch.setenv("DIY_WEB_ENGINES", "baidu,bing")
    session = Mock()
    response = session.get.return_value.json
    response.return_value = {"results": [], "unresponsive_engines": [["bing", "timeout"]]}
    assert source_audit.search_diy(session, "斗破苍穹", "zh-Hans", 3, web=True, strict=True) == []
    response.return_value["unresponsive_engines"].append(["baidu", "timeout"])
    with pytest.raises(source_audit.SearchUnavailable, match="web engines"):
        source_audit.search_diy(session, "斗破苍穹", "zh-Hans", 3, web=True, strict=True)


def test_diy_fallback_tries_web_after_publisher_failure(monkeypatch):
    source = "https://comics.example/comic/123"
    search = Mock(side_effect=[source_audit.SearchUnavailable(), [source]])
    monkeypatch.setattr(source_audit, "search_diy", search)
    candidates = []
    work = {"canonicalTitle": "斗破苍穹", "language": "zh-Hans"}
    assert try_diy_fallbacks(Mock(), work, candidates.extend, lambda: bool(candidates))
    assert candidates == [source]
    assert [call.kwargs["web"] for call in search.call_args_list] == [False, True]


def test_diy_fallback_stops_as_soon_as_a_source_is_verified(monkeypatch):
    candidates = []
    search = Mock(return_value=["https://ac.qq.com/Comic/comicInfo/id/123"])
    monkeypatch.setattr(source_audit, "search_diy", search)
    work = {"canonicalTitle": "斗破苍穹", "language": "zh-Hans"}
    assert try_diy_fallbacks(Mock(), work, candidates.extend, lambda: bool(candidates))
    assert search.call_count == 1
    assert not search.call_args.kwargs["web"]


def test_chapter_suffix_is_not_a_separate_work():
    assert clean_title("斗破苍穹 第1话") == "斗破苍穹"
    assert clean_title("斗破苍穹 第一集 在线阅读") == "斗破苍穹"
    assert identity_key(clean_title("斗破苍穹 第1话"), "zh-Hans") == identity_key("斗破苍穹", "zh-Hans")


def test_season_and_side_story_remain_distinct():
    assert identity_key(clean_title("某某 第一季"), "zh-Hans") != identity_key(clean_title("某某 第二季"), "zh-Hans")
    assert identity_key(clean_title("某某"), "zh-Hans") != identity_key(clean_title("某某 外传"), "zh-Hans")


def test_platform_observations_are_deduplicated_with_evidence():
    observations = [
        {"platform": "A", "url": "https://a.example/work/1", "title": "斗破苍穹", "category": "xuanhuan", "language": "zh-Hans"},
        {"platform": "B", "url": "https://b.example/work/2", "title": "斗破苍穹 第1话", "category": "xuanhuan", "language": "zh-Hans"},
    ]
    result = build(observations, "zh-Hans", "xuanhuan")
    assert len(result["works"]) == 1
    assert len(result["works"][0]["platformEvidence"]) == 2


def test_simplified_chinese_catalog_excludes_english_only_titles():
    observations = [{"platform": "A", "title": "Hero Killer", "category": "dongzuo", "language": "zh-Hans"},
                    {"platform": "A", "title": "英雄杀手 Hero Killer", "category": "dongzuo", "language": "zh-Hans"}]
    result = build(observations, "zh-Hans", "dongzuo")
    assert [work["canonicalTitle"] for work in result["works"]] == ["英雄杀手 Hero Killer"]


def _audit(domain: str, chapters: int, title: str = "斗破苍穹", readable: bool = True):
    chapter_manifest = [
        {"title": f"第{index + 1}话", "url": f"https://{domain}/chapter/{index + 1}"}
        for index in range(chapters)
    ]
    return {"workId": "work-1", "language": "zh-Hans", "category": "xuanhuan",
            "queryTitle": "斗破苍穹", "matchedTitle": title,
            "detailUrl": f"https://{domain}/comic/1", "domain": domain, "chapterCount": chapters,
            "policyVersion": "readability-v5", "chapters": chapter_manifest,
            "status": "verified", "samples": [
                {"position": position, "chapterUrl": f"https://{domain}/chapter/{position}",
                 "imageCount": 20 if readable else 1, "readable": readable}
                for position in ("first", "middle", "latest")
            ]}


def test_best_source_uses_highest_verified_chapter_count():
    result = choose([_audit("a.example", 100), _audit("b.example", 250)])
    assert result["selected"][0]["domain"] == "b.example"
    assert result["selected"][0]["verifiedChapterCount"] == 250
    assert result["selected"][0]["category"] == "xuanhuan"
    assert {x["domain"] for x in result["verifiedCandidates"]} == {"a.example", "b.example"}


def test_unreadable_or_wrong_title_source_cannot_win():
    result = choose([_audit("bad.example", 999, readable=False), _audit("wrong.example", 888, title="斗罗大陆"),
                     _audit("good.example", 120)])
    assert result["selected"][0]["domain"] == "good.example"
    assert len(result["rejected"]) == 2


def test_readability_policy_rejects_sparse_or_novel_sources():
    assert MIN_IMAGES >= 8
    assert "ffppt.com" in BLOCKED_DOMAINS
    assert NON_COMIC_PATH.search("https://example.com/novel16827/")


def test_descending_source_chapter_order_is_detected_before_publication():
    audit = chapter_order_audit([('第10话', 'https://example.com/10'),
                                 ('第9话', 'https://example.com/9'),
                                 ('第8话', 'https://example.com/8')])
    assert audit["direction"] == "descending"
    assert audit["monotonic"] is True


def test_reader_images_exclude_thumbnail_strip_when_content_nodes_exist():
    content = ''.join(
        f'<img class="_images" data-url="https://cdn.example/page-{index}.jpg" src="placeholder.png">'
        for index in range(max(MIN_IMAGES, 8))
    )
    html = '<img class="_thumbnailImages" data-url="https://cdn.example/cover.jpg">' + content
    found = images(html, 'https://reader.example/chapter/1')
    assert len(found) == max(MIN_IMAGES, 8)
    assert found[0] == 'https://cdn.example/page-0.jpg'
    assert all('cover.jpg' not in url for url in found)


def test_chapter_title_keeps_source_name_but_drops_page_metadata():
    assert clean_chapter_title('[第1话] 吴一天 2021-10-11 like 0 #1') == '[第1话] 吴一天'


def test_domain_ledger_deduplicates_same_work_proof():
    source = _audit('good.example', 10)
    source.update({'title': '斗破苍穹', 'verifiedChapterCount': 10, 'validationPolicy': 'readability-v5'})
    ledger = build_domain_ledger({'verifiedCandidates': [source, dict(source)]})
    assert ledger['domains'][0]['verifiedWorkCount'] == 1
    assert len(ledger['domains'][0]['works']) == 1
    assert ledger['domains'][0]['policyVersions'] == ['readability-v5']


def test_catalog_requires_same_work_precise_v5_domain_rule():
    source = {'workId': 'work-1'}
    precise = {'readerImageGroups': [1], 'audit': {'status': 'verified', 'policyVersion': 'readability-v5',
               'verifiedWorkIds': ['work-1']}}
    assert rule_supports_source(precise, source)
    assert not rule_supports_source({**precise, 'readerImageGroups': [1, 2]}, source)
    assert not rule_supports_source({**precise, 'audit': {**precise['audit'], 'verifiedWorkIds': ['other']}}, source)


def test_search_enforces_title_evidence_across_queries(monkeypatch):
    def provider_rows(session, query, limit):
        if not query.startswith('"'):
            yield [
                {"url": "https://noise.example/category", "title": "目标漫画"},
                {"url": "https://good.example/comic/unrelated", "title": "完全无关作品"},
                {"url": "https://good.example/comic/1", "title": "目标漫画"},
            ]
        else:
            yield [{"url": "https://new.example/comic/target", "title": "目标漫画在线阅读"}]

    monkeypatch.setattr(source_audit, "provider_search", provider_rows)
    urls = source_audit.search(Mock(), "目标漫画", 8)
    assert urls == ["https://good.example/comic/1", "https://new.example/comic/target"]


def test_search_blocked_hosts_filter():
    assert source_audit.search_blocked("https://www.zhihu.com/question/1")
    assert source_audit.search_blocked("https://baike.baidu.com/item/x")
    assert source_audit.search_blocked("https://gat.zj.gov.cn/x")
    assert not source_audit.search_blocked("https://guazimanhua.com/comic/1")
    assert not source_audit.search_blocked("https://www.dongmanmanhua.cn/BOY/x")


def test_search_excludes_blocked_hosts_from_results(monkeypatch):
    def provider_rows(session, query, limit):
        yield [
            {"url": "https://www.zhihu.com/question/target", "title": "目标漫画", "content": ""},
            {"url": "https://ok.example/comic/target", "title": "目标漫画在线阅读", "content": ""},
        ]
    monkeypatch.setattr(source_audit, "provider_search", provider_rows)
    urls = source_audit.search(Mock(), "目标漫画", 8)
    assert urls == ["https://ok.example/comic/target"]


def test_platforms_config_theme_keys_are_valid_categories():
    config = json.loads((ROOT / "config/platforms.json").read_text(encoding="utf-8-sig"))
    valid = {"lianai", "xuanhuan", "yineng", "kongbu", "juqing", "kehuan", "xuanyi", "qihuan",
             "maoxian", "fanzui", "dongzuo", "richang", "jingji", "wuxia", "lishi", "zhanzheng"}
    for key in config["tencentThemeIds"]:
        assert key in valid, f"tencentThemeIds key {key} is not a standard category"
    for key in config["kuaikanThemeIds"]:
        assert key in valid, f"kuaikanThemeIds key {key} is not a standard category"
    for key in config["boluobaoThemeIds"]:
        assert key in valid, f"boluobaoThemeIds key {key} is not a standard category"


def test_boluobao_theme_ids_accept_list_values():
    config = json.loads((ROOT / "config/platforms.json").read_text(encoding="utf-8-sig"))
    for value in config["boluobaoThemeIds"].values():
        tids = value if isinstance(value, list) else [value]
        assert all(isinstance(tid, int) for tid in tids)


def test_validate_release_gates_are_not_bypassed(tmp_path):
    catalog = tmp_path / "undersized-catalog.json"
    catalog.write_text(json.dumps({"schema": "comic_catalog_v1", "categories": {}, "totalItems": 0}), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/validate_release.py"),
         "--catalog", str(catalog), "--rules", str(ROOT / "rules/index.zh-Hans.json")],
        capture_output=True, text=True, timeout=120)
    report = json.loads(result.stdout)
    assert result.returncode == 1
    assert report["passed"] is False
    assert any("non-empty categories below minimum" in error for error in report["errors"])


def test_validate_release_reports_category_search_progress(tmp_path):
    states_dir = tmp_path / "states"
    states_dir.mkdir()
    (states_dir / "lianai.json").write_text(json.dumps(
        {"total": 4965, "searched": 500, "pending": 4465, "complete": False}), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/validate_release.py"),
         "--catalog", str(ROOT / "catalog/catalog.zh-Hans.json"),
         "--rules", str(ROOT / "rules/index.zh-Hans.json"),
         "--states", str(states_dir)],
        capture_output=True, text=True, timeout=120)
    report = json.loads(result.stdout)
    assert report["categorySearchProgress"]["lianai"] == {"searched": 500, "total": 4965, "complete": False}


def test_cover_index_only_publishes_title_bound_v5_https_cover():
    catalog = {"categories": {"x": {"items": [
        {"id": "1", "title": "目标漫画", "language": "zh-Hans", "validationPolicy": "readability-v5",
         "sources": [{"domain": "good.example", "detailUrl": "https://good.example/book/1",
                      "coverUrl": "https://img.example/cover.jpg", "chapters": [{"url": "c1"}]}]},
        {"id": "2", "title": "旧规则作品", "validationPolicy": "readability-v4",
         "sources": [{"coverUrl": "https://img.example/wrong.jpg"}]}
    ]}}}
    result = build_cover_index(catalog, online=False)
    assert result["count"] == 1
    assert result["entries"][0]["titleKey"] == "目标漫画"
    assert result["entries"][0]["confidence"] == "verified-title-bound-cover"
