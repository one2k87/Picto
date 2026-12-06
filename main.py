"""
main.py - 카테고리 집중 애드센스 수익형 파이프라인 (한국어 전용).

하루 흐름:
1) 히스토리(과거 발행 제목) 로드 → 중복 방지용
2) 선택한 고단가 카테고리 안에서 주제 생성
     long   = 저경쟁 롱테일 (상위노출 쉬움)
     season = 시즌/이벤트 선점 (2~4주 미리)
3) (옵션) 네이버 검색량 실측으로 저경쟁 후보 선별
4) 각 주제로 수익형 글 생성 (이전 글로 내부링크 → 카테고리 클러스터)
5) (옵션) WordPress 게시 / 복붙 HTML 저장
6) 히스토리 갱신 + 구글시트 로깅 + 대시보드 데이터 저장

실행: python main.py   설정: config.json
"""

import os
import json
import re
import time
import html as html_mod
from datetime import datetime

import random
import products
import kokpick
import topics
import metrics
import images
import quality
import strategy
import ramp
import accuracy
import monitor
import notify
import insights
import supabase_client
from llm import chat
import generator
from generator import generate_article, generate_series
from publisher import (publish_to_wordpress, upload_media, add_update_banner,
                       submit_indexnow, get_post, update_post_content, trash_post)
from sheets import log_rows

BASE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(BASE, "output")
DASH_DATA = os.path.join(BASE, "dashboard", "data")
HISTORY = os.path.join(DASH_DATA, "history.json")


def load_config():
    path = os.path.join(BASE, "config.json")
    if not os.path.exists(path):
        raise SystemExit("config.json 이 없습니다. config.example.json 을 복사해 만드세요.")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_history():
    if os.path.exists(HISTORY):
        try:
            with open(HISTORY, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"articles": []}   # [{title, slug, url, kind, keyword, date}]


def save_history(hist):
    os.makedirs(DASH_DATA, exist_ok=True)
    with open(HISTORY, "w", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False, indent=2)


def _hist_entry(a, today=None):
    """글 한 편의 발행 기록 한 줄."""
    return {
        "title": a["title"], "slug": a.get("slug", ""), "url": a.get("post_url", ""),
        "post_id": a.get("post_id"), "status": a.get("status", ""),
        "kind": a["kind"], "keyword": a["keyword"], "category": a.get("category", ""),
        "intent": a.get("intent") or strategy.classify_intent(f"{a.get('title','')} {a.get('keyword','')}"),
        "date": today or datetime.now().strftime("%Y-%m-%d"), "series_id": a.get("series_id", ""),
    }


def _record_history(hist, a, today=None, save=False):
    """발행 기록에 글을 적는다. 같은 글(post_id)이 이미 있으면 그 줄을 고친다.

    2026-12-07(코드리뷰 P0): 기록은 실행 맨 끝에 한 번만 저장됐다. 글을 올린 뒤 뒤 단계에서 죽으면
    워드프레스에는 글이 있는데 기록에는 없어, 다음 실행이 같은 주제를 다시 쓴다.
    그래서 글을 올린 직후에도 한 번 적어 저장한다(save=True). 끝에서 다시 부르면 같은 줄을 갱신한다.
    """
    e = _hist_entry(a, today)
    with _HIST_LOCK:
        arts = hist.setdefault("articles", [])
        pid = e.get("post_id")
        for i in range(len(arts) - 1, max(-1, len(arts) - 60), -1):
            if pid and arts[i].get("post_id") == pid:
                arts[i] = e
                break
        else:
            arts.append(e)
        if save:
            try:
                save_history(hist)
            except Exception as ex:
                print(f"  · 발행 기록 중간 저장 실패(계속 진행): {type(ex).__name__}")


def get_categories(cfg):
    """config에서 카테고리 목록을 만든다(구버전 site.category 호환)."""
    if cfg.get("categories"):
        return [{"name": c.get("name", ""), "desc": c.get("desc", ""),
                 "wp_category": c.get("wp_category", c.get("name", "")),
                 "wp_slug": c.get("wp_slug", "")} for c in cfg["categories"]]
    site = cfg.get("site", {})
    return [{"name": site.get("category", ""), "desc": site.get("category_desc", ""),
             "wp_category": site.get("category", ""), "wp_slug": ""}]


def _split_dup_topics(cands, ref):
    """기존 글과 '주제'가 겹치는 후보를 글을 쓰기 전에 골라낸다.

    품질 게이트(quality.topic_overlap)가 '기존글과유사'로 잡아내던 판정을 주제 선정
    단계로 끌어온 것이다. 그 판정은 discard — 구제도 재생성도 하지 않으므로, 하나만
    걸려도 그날 새 글이 0편이 된다.
      실측 계기(2026-10-01): 아침 주제가 '음식물처리기 탈취필터 교체주기'로 나와
      #216·#228과 핵심어 4개가 겹쳐 폐기됐고, 그날 발행이 0편이었다.
    기준은 자사 32편 전수로 보정(2026-10-02, 오탐 0 · 10/1 폐기 건은 정탐):
      · 핵심어 4개 이상 겹치고 비율 0.60 이상, 또는
      · 핵심어 3개 이상 겹치고 비율 0.75 이상(짧은 키워드가 통째로 포함된 경우)
    반환: (남길 후보, [(후보, 겹친수, 비율, 겹친 제목)])
    """
    kept, hits = [], []
    for c in cands:
        kw = (c.get("keyword") or "").strip()
        hit = None
        if kw:
            for t in ref:
                n, r = quality.topic_overlap(kw, t)
                if (n >= 4 and r >= 0.60) or (n >= 3 and r >= 0.75):
                    hit = (n, r, t)
                    break
        if hit:
            hits.append((c, hit[0], hit[1], hit[2]))
        else:
            kept.append(c)
    return kept, hits


def _portfolio_text(cfg, lane, depth):
    """키워드 배분 블록(portfolio.py). 저경쟁 갈래의 첫 요청에만 넣는다 — 재요청은 중복 회피가 목적이라 뺀다."""
    if lane != "long" or depth or not cfg.get("_portfolio"):
        return ""
    try:
        import portfolio as _pf
        return _pf.prompt_block(cfg["_portfolio"])
    except Exception:
        return ""


def collect_lane(cfg, cat, lane, n_slots, exclude, dup_ref=None, _depth=0):
    """
    한 카테고리(cat) 안에서 한 갈래(lane)의 주제를 n_slots개 확보한다.
      1) 후보 생성 → 2) 저경쟁/시즌 지속 판별 → 3) long은 네이버 실측 선별
    """
    mcfg = cfg.get("metrics", {}) or {}
    measured = mcfg.get("provider", "none") not in ("none", None)
    pool = max(3, n_slots + 2)

    raw = chat(topics.build_topic_prompt(cat["name"], cat["desc"], lane, pool, exclude=exclude,
                                         winners=cfg.get("_insight_hints"),
                                         intent=cfg.get("_today_intent"),
                                         must_products=cfg.get("_pending_products"),
                                         portfolio_text=_portfolio_text(cfg, lane, _depth)),
               cfg["llm"], max_tokens=900, temperature=0.9)
    cand = topics.parse_topics(raw, pool)
    # 금지·위험 주제 필터(성인/도박/과장의료/저작권/전쟁 등 자동 제외)
    extra_block = (cfg.get("safety", {}) or {}).get("blocklist_extra", [])
    before = len(cand)
    cand = [c for c in cand if not topics.is_blocked(c["keyword"], extra_block)]
    if len(cand) < before:
        print(f"  · 금지·위험 주제 {before - len(cand)}개 제외")
    # 일반인이 클릭 안 하는 기업·전문가·B2B 주제 제거(안전망)
    before = len(cand)
    cand = [c for c in cand if not topics.is_corporate(c["keyword"])]
    if len(cand) < before:
        print(f"  · 기업·전문가용 주제 {before - len(cand)}개 제외(일반인 관점 유지)")
    # 쿠팡에서 살 물건이 특정되지 않는 주제 제거 — 픽담은 커머스 블로그다.
    # (서비스 견적·렌탈 위약금·환급·금융 등: 검색량은 많아도 수수료가 0원이고
    #  원더랜드(애드센스 라인)와 주제가 겹친다. 2026-09-07 실측 후 도입)
    if (cfg.get("coupang", {}) or {}).get("commerce_only", True):
        before = len(cand)
        cand = [c for c in cand if not topics.is_non_commerce(c["keyword"])]
        if len(cand) < before:
            print(f"  · 살 물건 없는 주제 {before - len(cand)}개 제외(커머스 전용)")

    # 주제 중복 사전 차단(2026-10-02) — 품질 게이트의 discard를 생성 전으로 끌어온다.
    # 후보가 전부 중복으로 판정되면 아무것도 거르지 않는다(발행이 멈추면 안 된다).
    if dup_ref:
        kept, dup_hits = _split_dup_topics(cand, dup_ref)
        if dup_hits and kept:
            cand = kept
            print("  · 주제 중복 사전 제외 %d개: %s" % (
                len(dup_hits),
                " / ".join("%s↔%s(%d개)" % (c.get("keyword", "")[:18], t[:18], n)
                           for c, n, r, t in dup_hits[:3])))
        elif dup_hits:
            print("  · 주제 중복 사전 제외 보류 — 후보 %d개가 전부 중복 판정이라 그대로 씁니다"
                  % len(dup_hits))
            dup_hits = []
        # 걸러서 슬롯보다 적어졌으면 한 번만 다시 받아 보충한다.
        if dup_hits and len(cand) < n_slots and _depth == 0:
            more_ex = list(exclude) + [c.get("keyword", "") for c, _n, _r, _t in dup_hits]
            print("  · 후보 부족(%d/%d) → 주제 재요청" % (len(cand), n_slots))
            extra = collect_lane(cfg, cat, lane, n_slots - len(cand), more_ex,
                                 dup_ref=dup_ref, _depth=1)
            have = {c.get("keyword", "") for c in cand}
            cand += [e for e in extra if e.get("keyword", "") not in have]

    # 검색 수요 게이트(2026-09-15) — 실제로 찾는 말인지 보고 나서 쓴다.
    # 도입 근거: 3개월 누적 노출 51·클릭 3인데 평균 게재순위는 7위였다.
    # 순위가 아니라 '그 말을 아무도 안 친다'가 원인이라는 뜻이라, 생성 전에 거른다.
    # 키가 없거나 조회가 실패하면 아무것도 거르지 않는다 — 발행이 멈추면 안 되니까.
    try:
        import demand as _demand
        # 키워드 배분의 씨앗을 품은 후보는 게이트를 면제한다. 씨앗 자체가 키워드도구에서 검색량을
        # 확인한 말(또는 운영자가 지정한 글감)인데, 주제는 문장이라 그대로 조회하면 '월 0회'로 떨어진다.
        _seeded = []
        if lane == "long" and cfg.get("_portfolio"):
            try:
                import portfolio as _pf
                _seeded = [c for c in cand if _pf.match_seed(c.get("keyword"), cfg["_portfolio"])]
            except Exception:
                _seeded = []
        _rest = [c for c in cand if not any(c is x for x in _seeded)]
        _rest, _vol, _cut = _demand.filter_by_demand(_rest, cfg) if _rest else ([], {}, 0)
        cand = _seeded + _rest
        if _vol:
            _top = sorted(_vol.items(), key=lambda kv: -kv[1])[:3]
            print(f"  · 검색 수요 확인: {len(_vol)}개 조회 · {_cut}개 제외 "
                  f"(상위 {', '.join(f'{k[:14]} {v}' for k, v in _top)})")
    except Exception as e:
        print(f"  · 검색 수요 조회 건너뜀({str(e)[:60]})")

    # 지속 판별(저경쟁 vs 시즌). 속도 위해 perf.classify=false 면 건너뜀
    # (이미 lane별 프롬프트로 생성했으므로 끄더라도 분류 자체는 유지됨)
    if cfg.get("perf", {}).get("classify", True):
        print(f"  · 주제 판별(저경쟁/시즌) 중…")
        topics.classify_topics(cand, cat["name"], chat, cfg["llm"])
        match = [c for c in cand if c.get("lane_ai") == lane]
        ordered = match + [c for c in cand if c.get("lane_ai") != lane]  # 부족하면 나머지로 보충
    else:
        ordered = cand

    # 3) long은 네이버 실측 + '비율(traffic_ratio)'로 선별
    #    traffic_ratio: 검색량 우선의 비율(0~100). 0=상위노출만, 100=검색량만, 30=상위노출 위주+검색량 약간
    ratio = cfg.get("traffic_ratio")
    if ratio is None:  # 구버전 keyword_strategy 호환
        ratio = {"rankable": 0, "traffic": 100, "balanced": 30}.get(
            (cfg.get("keyword_strategy") or "balanced").lower(), 30)
    ratio = max(0, min(100, int(ratio)))
    traffic_set = set()

    if lane == "long" and measured:
        print(f"  · 저경쟁 후보 검색량 측정(네이버)… (검색량 비율={ratio}%)")
        metrics.enrich(ordered, mcfg, geo="KR", want_steadiness=True)
        floor = mcfg.get("low_volume_floor", 1000)
        comp_rank = {"낮음": 0, "중간": 1, "높음": 2, "": 1}

        def v(x):
            return x.get("volume") if x.get("volume") is not None else (x.get("interest") or 0)

        above = [x for x in ordered if (x.get("volume") is None or v(x) >= floor)] or ordered
        n_traffic = round(n_slots * ratio / 100.0)          # 검색량 우선으로 뽑을 개수
        n_rank = n_slots - n_traffic                        # 상위노출(경쟁낮음) 우선 개수
        rank_sorted = sorted(above, key=lambda x: (comp_rank.get(str(x.get("competition", "")), 1), -v(x)))
        traffic_sorted = sorted(above, key=lambda x: -v(x))

        picked = []
        for x in rank_sorted:                               # 상위노출 몫 먼저
            if len(picked) >= n_rank:
                break
            if x not in picked:
                picked.append(x)
        for x in traffic_sorted:                            # 검색량 몫
            if len([p for p in picked if id(p) in traffic_set]) >= n_traffic:
                break
            if x not in picked:
                picked.append(x); traffic_set.add(id(x))
        for x in rank_sorted + traffic_sorted:              # 모자라면 채우기
            if len(picked) >= n_slots:
                break
            if x not in picked:
                picked.append(x)
        print("  · 선별(검색량/경쟁):", [(p["keyword"], p.get("volume"), p.get("competition")) for p in picked[:n_slots]])
        ordered = picked

    sel = ordered[:n_slots]
    # 키워드 배분: 씨앗을 품은 후보가 선별에서 밀렸으면 첫 자리에 되돌린다(실패해도 기존 결과 그대로).
    if lane == "long" and cfg.get("_portfolio"):
        try:
            import portfolio as _pf
            sel = _pf.prefer(sel, ordered, cfg["_portfolio"], n_slots)
        except Exception as e:
            print(f"  · [배분] 선별 보정 건너뜀({str(e)[:60]})")
    # 상위노출 강화 대상 표시: 검색량 몫으로 뽑혔거나 경쟁도 중간/높음이면 강화 글로 작성
    for kw in sel:
        comp = str(kw.get("competition", ""))
        kw["competitive"] = (id(kw) in traffic_set) or (comp in ("중간", "높음")) or (ratio >= 60 and not measured)
    return sel


IMG_ERRS = []   # 이미지 생성 실패 사유 수집(관측용)

def make_image_resolver(cfg, auto_publish, category="", budget=None):
    """[[IMG:설명]] → 실제 이미지 자동 생성 후 <figure> 반환하는 콜백(카테고리별).
    budget={"used":n,"max":N} 로 실행 1회당 이미지 개수를 제한(비용 상한)."""
    imgcfg = dict(cfg.get("images", {}) or {})
    if imgcfg.get("provider") in ("gemini", "imagen", "google", "free") and not imgcfg.get("api_key"):
        imgcfg["api_key"] = cfg["llm"].get("api_key_paid") or cfg["llm"].get("api_key", "")   # Gemini 키 재사용(free도 도해 1순위)
    # 글자 검수(_check_text)는 유료 키를 먼저 쓴다 — 무료 키는 429 로 검수가 조용히 죽는다(2026-11-13 실측).
    imgcfg.setdefault("check_api_key", cfg["llm"].get("api_key_paid") or cfg["llm"].get("api_key", ""))
    wp_cfg = cfg.get("wordpress", {})
    out = os.path.join(OUT_DIR, "images")

    if imgcfg.get("provider", "none") in ("none", None, ""):
        return None

    def resolver(desc, idx):
        # 2026-12-07(코드리뷰 P1): images 모듈은 마지막 결과를 전역(LAST_KIND·LAST_DESC·LAST_ATTRIB)에
        # 남긴다. 글 여러 편을 스레드로 만들 때 다른 글의 값이 섞이면 캡션과 사진 출처가 뒤바뀐다
        # (스톡 사진 출처 표기는 약관 사항). 그림을 그리고 그 값을 읽는 동안은 한 스레드만 들어온다.
        with _IMG_LOCK:
            if budget is not None and budget.get("used", 0) >= budget.get("max", 10 ** 9):
                return None                      # 비용 상한 초과 → 자리표시로 대체
            path = images.generate_image(desc, imgcfg, out, idx, category=category)
            if not path:
                err = getattr(images, "LAST_ERR", "")
                if err:
                    IMG_ERRS.append(err[:180])
                return None
            if budget is not None:
                budget["used"] = budget.get("used", 0) + 1
            alt = getattr(images, "LAST_DESC", "") or desc   # 스타일 태그 뗀 순수 묘사
            _style = getattr(images, "LAST_STYLE", "")
            _kind = getattr(images, "LAST_KIND", "")
            at = getattr(images, "LAST_ATTRIB", None)
        src = None
        if auto_publish and wp_cfg.get("enabled"):
            src = upload_media(path, wp_cfg, alt=alt)
        if not src:
            src = images.to_data_uri(path)     # 미게시/업로드 실패 시 인라인
        _notes = {"diagram": "이해를 돕기 위한 도해입니다",
                  "illust": "내용을 표현한 일러스트입니다",
                  # 2026-11-20: "참고 이미지" 로는 약하다. 이 그림은 특정 제품의
                  # 사진이 아니라는 사실을 캡션에서 분명히 말한다(사용자 지적).
                  "photo": "특정 제품의 사진이 아니라, 이해를 돕기 위해 AI로 그린 그림입니다",
                  "object": "특정 제품의 사진이 아니라, 이해를 돕기 위해 AI로 그린 그림입니다"}
        note = (_notes.get(_style, None) if _kind == "ai" else None)
        # Pexels·Unsplash 약관: 쓴 사진마다 작가 이름과 사진 페이지 링크를
        # 보이게 둬야 한다. 모아 뒀다가 글 끝에 한 번에 붙인다(2026-11-09).
        if _kind != "ai" and at and at.get("url"):
            _credits().append(at)
        return images.figure_html(src, alt, note)

    return resolver


# 이 글에서 쓴 무료 스톡 사진의 출처. 글 하나를 만들 때마다 비운다.
# 스레드마다 따로 둔다 — 글 여러 편을 동시에 만들 때 다른 글의 출처가 섞이지 않게(2026-12-07).
import threading as _threading
_IMG_LOCK = _threading.Lock()
_HIST_LOCK = _threading.Lock()
_TL = _threading.local()


def _credits():
    if not hasattr(_TL, "credits"):
        _TL.credits = []
    return _TL.credits


def photo_credit_html():
    """무료 스톡 출처 블록. 쓴 사진이 없으면 빈 문자열."""
    if not _credits():
        return ""
    seen, items = set(), []
    for c in _credits():
        key = c.get("url")
        if not key or key in seen:
            continue
        seen.add(key)
        who = html_mod.escape(c.get("author") or "작가 미상")
        items.append(f'<a href="{html_mod.escape(key)}" target="_blank" '
                     f'rel="nofollow noopener">{who}</a>')
    if not items:
        return ""
    src = "Pexels" if any(c.get("src") == "pexels" for c in _credits()) else "Unsplash"
    home = "https://www.pexels.com" if src == "Pexels" else "https://unsplash.com"
    return ('<p style="margin:22px 0 0;font-size:12px;color:#98a2b3;line-height:1.7">'
            f'사진 제공: <a href="{home}" target="_blank" rel="nofollow noopener">'
            f'Photos provided by {src}</a> · ' + " · ".join(items) + '</p>')


def save_copy_html(article):
    os.makedirs(OUT_DIR, exist_ok=True)
    safe = "".join(c for c in article["keyword"][:40] if c.isalnum() or c in " _-").strip()
    cat = "".join(c for c in article.get("category", "")[:10] if c.isalnum())
    fname = f"{datetime.now():%Y%m%d}_{cat}_{article['kind']}_{safe}.html"
    path = os.path.join(OUT_DIR, fname)
    doc = (f'<!doctype html><html lang="ko"><head><meta charset="utf-8">'
           f'<title>{html_mod.escape(article["title"])}</title>'
           f'<meta name="description" content="{html_mod.escape(article["meta"])}"></head>'
           f'<body>{article["html"]}</body></html>')
    with open(path, "w", encoding="utf-8") as f:
        f.write(doc)
    return path


def _category_active_today(cat):
    """카테고리별 '격일' 운영. active_days: all(기본)/odd(홀수날)/even(짝수날).
    day-of-year 기준이라 요일과 무관하게 정확히 하루걸러 하루 실행된다."""
    mode = str(cat.get("active_days") or "all").strip().lower()
    if mode not in ("odd", "even"):
        return True
    doy_is_odd = (datetime.now().timetuple().tm_yday % 2 == 1)
    return doy_is_odd if mode == "odd" else (not doy_is_odd)


def _theme_guard(cats, hist, topic_width=None):
    """주제(카테고리) 전환 완충 장치.

    왜: 카테고리를 바꾸면 다음 실행부터 새 주제가 최대 물량으로 나간다.
    승인 직후 주제가 갑자기 바뀌는 것은 '검수 없는 대량 발행'과 함께
    애드센스가 가장 싫어하는 신호다(실제로 인테리어 블로그에 자격증
    초안이 하루 만에 생성된 사고가 있었다).

    규칙:
      · 그 주제로 이미 발행된 글 수(n)에 따라 하루 상한을 둔다
        n 0~4편 → 하루 1편, 5~9 → 2편, 10~14 → 3편, 15편↑ → 제한 없음
      · 램프의 topic_width(단계별 주제 폭)를 실제로 집행한다 —
        기존 주제를 우선하고, 폭을 넘는 '새' 주제는 이번 단계에선 보류
      · 블로그 자체가 새것(총 기록 10편 미만)이면 제한하지 않는다
        (승인 준비 단계의 첫 주제가 여기 해당)
    """
    arts = (hist or {}).get("articles") or []
    counts = {}
    for a in arts:
        c = a.get("category")
        if c:
            counts[c] = counts.get(c, 0) + 1
    total = sum(counts.values())
    if total < 10:
        return cats, []

    kept, notes = [], []
    ranked = sorted(cats, key=lambda c: -counts.get(c.get("name", ""), 0))
    width = len(ranked) if not topic_width else max(1, int(topic_width))
    for i, c in enumerate(ranked):
        n = counts.get(c.get("name", ""), 0)
        if i >= width and n == 0:
            notes.append(f"'{c['name']}' 보류 — 현 단계 주제 폭({width})을 넘는 새 주제")
            continue
        c = dict(c)
        if n < 15:
            cap = 1 + n // 5
            c["_daily_cap"] = cap
            notes.append(f"'{c['name']}' 완충 — 누적 {n}편이라 하루 최대 {cap}편(시리즈 금지)")
        kept.append(c)
    if not kept and ranked:            # 전부 보류되는 극단은 막는다
        c = dict(ranked[0]); c["_daily_cap"] = 1; kept = [c]
        notes.append(f"'{c['name']}' 최소 1편 유지")
    return kept, notes


def _plan_slots(cfg, cat=None):
    """각 갈래의 슬롯을 (series/single)로 계획. 시리즈=1슬롯(여러 편 생성).
    카테고리 dict에 'counts'가 있으면 그 카테고리 전용 발행량으로 우선 사용(없으면 전역 기본값)."""
    c = (cat or {}).get("counts") or cfg.get("counts", {})
    smin = c.get("series_min_parts", 2)
    smax = c.get("series_max_parts", 3)

    def parts():
        return random.randint(smin, smax)

    slots = []
    for _ in range(c.get("long_series", 2)):
        slots.append(("long", "series", parts()))
    for _ in range(c.get("long_single", 2)):
        slots.append(("long", "single", 1))
    for _ in range(c.get("season_series", 1)):
        slots.append(("season", "series", parts()))
    for _ in range(c.get("season_single", 1)):
        slots.append(("season", "single", 1))

    # 주제 전환 완충: 새 주제는 슬롯 수를 줄이고 시리즈(한 번에 여러 편)를 금지한다.
    cap = (cat or {}).get("_daily_cap")
    if cap:
        slots = [(lane, "single", 1) for lane, _m, _n in slots][:int(cap)]
    return slots


def _recent_for_template(hist, limit=30):
    """템플릿성 비교용 최근 글 목록. history.json에는 본문이 없으므로 제목만 사용한다
    (제목 어미 중복은 제목만으로 판정 가능. 도입부 비교는 같은 실행 내 글끼리 이뤄진다)."""
    arts = (hist or {}).get("articles", []) or []
    return [{"title": a.get("title", ""), "html": "", "opening": ""} for a in arts[-limit:]]


def _log_hold(cfg, article, reason):
    """보류 사유를 누적 기록한다(dashboard/data/quality_log.json).

    나중에 이 로그를 통째로 AI에게 넘기면, 어떤 사유가 반복되는지 보고
    생성 로직(프롬프트·임계값)을 한 번에 고칠 수 있다.
    """
    path = os.path.join("dashboard", "data", "quality_log.json")
    try:
        log = json.load(open(path, encoding="utf-8")) if os.path.exists(path) else {"entries": [], "counts": {}}
    except Exception:
        log = {"entries": [], "counts": {}}
    items = quality.classify(reason)
    entry = {
        "date": datetime.now().strftime("%Y-%m-%d"),
        "title": article.get("title", ""),
        "keyword": article.get("keyword", ""),
        "category": article.get("category", ""),
        "reason": reason,
        "codes": [c["code"] for c in items],
        "kind": "discard" if quality.is_discard(reason) else "retry",
    }
    log.setdefault("entries", []).append(entry)
    log["entries"] = log["entries"][-1000:]          # 너무 커지지 않게 최근 1000건만
    counts = log.setdefault("counts", {})
    for c in items:
        counts[c["code"]] = counts.get(c["code"], 0) + 1
    log["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    # 가장 많이 걸리는 사유 = 로직을 고쳐야 할 지점
    log["top"] = sorted(counts.items(), key=lambda kv: -kv[1])[:5]
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        json.dump(log, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[품질로그] 기록 실패: {e}")


def _run_category(cfg, cat, hist, auto_publish, img_budget=None):
    """한 카테고리에 대해 슬롯 계획대로 글을 생성해 리스트로 반환."""
    name = cat["name"]
    blog_url = cfg.get("blog_url", "") or cfg.get("site", {}).get("blog_url", "")
    insert_ads = cfg.get("ads", {}).get("insert_slots", True)
    # 실제 광고 코드를 생성기에 넘긴다. 비어 있으면 generator가 광고 블록을
    # 아예 만들지 않는다(예전에는 빈 "[ 광고 자리 ]" 상자가 독자에게 보였다).
    generator.AD_CODE = (cfg.get("ads", {}) or {}).get("code", "") or ""
    # 한글 제목만 남았을 때 영문 슬러그를 한 번 더 물어본다(2026-09-13 실측 대응).
    # 짧은 호출이라 비용은 무시할 수준이고, 실패하면 기존 로마자 폴백으로 내려간다.
    def _slug_ask(text):
        if not text:
            return ""
        return chat("다음 한국어 제목을 블로그 주소용 영문 슬러그로 바꿔라.\n"
                    "규칙: 소문자 영문 낱말 3~6개를 하이픈으로 잇고, 숫자는 의미가 있을 때만 남긴다.\n"
                    "설명·따옴표·마침표 없이 슬러그 한 줄만 출력한다.\n"
                    f"제목: {text}", cfg["llm"], max_tokens=40, temperature=0)
    generator.SLUG_TRANSLATOR = _slug_ask
    author = cfg.get("author") or "편집부"
    author_bio = cfg.get("author_bio") or ""
    author_type = cfg.get("author_type") or "Organization"
    wp_cfg = cfg.get("wordpress", {})
    resolver = make_image_resolver(cfg, auto_publish, name, img_budget)

    # 이 카테고리의 과거 글만으로 중복방지 + 내부링크
    cat_hist = [a for a in hist["articles"] if a.get("category") == name]
    # 🚧 사이트 경계 가드 (2026-09-07) — 내 사이트 글만 내부링크에 쓴다.
    #    픽토 저장소는 스크립토에서 포크돼 history.json에 원더랜드 글 914편이 딸려왔고,
    #    그 결과 픽담 글이 본문에서 원더랜드로 링크를 걸고 있었다(실측). 데이터를 정리했지만
    #    이식·복원으로 또 섞일 수 있으므로 코드에서도 막는다.
    _host = re.sub(r"^https?://", "", (wp_cfg.get("site_url") or "")).strip("/").split("/")[0]
    if _host:
        _mine = [a for a in cat_hist if not (a.get("url") or "") or _host in (a.get("url") or "")]
        if len(_mine) != len(cat_hist):
            print(f"  · 내부링크 가드: 남의 사이트 글 {len(cat_hist)-len(_mine)}건 제외 (기준 {_host})")
        cat_hist = _mine
    exclude = [a["title"] for a in cat_hist] + [a.get("keyword", "") for a in cat_hist]
    # 사이트 간 중복 회피: 형제 사이트(원더랜드) 제목도 '쓰지 말 것' 목록에 넣는다.
    # 링크 후보(related_pool)에는 넣지 않는다 — 남의 사이트로 트래픽을 보내면 안 된다.
    # 근거: 2026-09-01 픽담과 원더랜드가 똑같은 제목을 생성했다(둘 다 품질 게이트에서 폐기).
    try:
        _sib = json.load(open(os.path.join(DASH_DATA, "sibling_titles.json"), encoding="utf-8"))
        _st = _sib.get("titles") or []
        if _st:
            exclude += _st
            print(f"  · 형제 사이트 중복 회피: 제목 {len(_st)}건 제외 목록에 추가")
    except Exception:
        pass
    # 주제 중복 판정용 기준 — '자사 글만'. exclude에는 형제 사이트 제목 900여 건이
    # 섞여 있어 그걸 기준으로 삼으면 거의 모든 후보가 중복으로 걸린다.
    dup_ref = [t for t in ([a.get("title", "") for a in cat_hist]
                           + [a.get("keyword", "") for a in cat_hist]) if t]

    related_pool = list(reversed(cat_hist))[:6]

    print(f"\n########## [{name}] ##########")
    slots = _plan_slots(cfg, cat)
    need = {"long": sum(1 for s in slots if s[0] == "long"),
            "season": sum(1 for s in slots if s[0] == "season")}
    topic_q = {}
    for lane in ("long", "season"):
        if need[lane] <= 0:
            continue
        label = "저경쟁 롱테일" if lane == "long" else "시즌 선점"
        print(f"[{label}] 슬롯 {need[lane]}개용 주제 확보…")
        got = collect_lane(cfg, cat, lane, need[lane], exclude, dup_ref=dup_ref)
        topic_q[lane] = got
        if lane == "long" and cfg.get("_portfolio"):
            try:
                import portfolio as _pf
                _pf.record(got, cfg["_portfolio"], category=name)
            except Exception as e:
                print(f"  · [배분] 기록 건너뜀({str(e)[:60]})")
        print(f"  · 주제:", [t["keyword"] for t in got])
        exclude += [t["keyword"] for t in got]

    # 슬롯 → 작업 목록 구성(주제 배정). 내부링크는 과거 글 기준(병렬 안전).
    related = [{"title": r["title"], "slug": r.get("slug", ""),
                "url": r.get("post_url") or r.get("url", "")} for r in related_pool[:3]]
    jobs = []
    slot_count = {"long": 0, "season": 0}
    for lane, mode, n_parts in slots:
        q = topic_q.get(lane, [])
        if not q:
            continue
        kw = q.pop(0)
        if not kw["keyword"]:
            continue
        slot_count[lane] += 1
        jobs.append((lane, mode, n_parts, kw))

    def gen_job(job):
        lane, mode, n_parts, kw = job
        comp = bool(kw.get("competitive"))
        _credits().clear()        # 글 한 편마다 출처 목록을 새로 모은다
        try:
            if mode == "series":
                print(f"-> [시리즈 {n_parts}편][{lane}]{'[상위노출강화]' if comp else ''} {kw['keyword']}")
                arts = generate_series(kw["keyword"], lane, n_parts, cfg["llm"],
                                       category=name, related=related, blog_url=blog_url,
                                       insert_ads=insert_ads, image_resolver=resolver, author=author,
                                       author_bio=author_bio, author_type=author_type,
                                       competitive=comp)
            else:
                print(f"-> [단일][{lane}]{'[상위노출강화]' if comp else ''} {kw['keyword']}")
                arts = generate_article(kw["keyword"], lane, cfg["llm"],
                                        category=name, related=related, blog_url=blog_url,
                                        insert_ads=insert_ads, image_resolver=resolver, author=author,
                                        author_bio=author_bio, author_type=author_type,
                                        competitive=comp)
        except Exception as e:
            print(f"[오류] '{kw['keyword']}' 글 생성 실패(건너뜀): {e}")
            return []
        credit = photo_credit_html()
        for a in arts:
            if credit and credit not in (a.get("html") or ""):
                a["html"] = (a.get("html") or "") + credit
            a["category"] = name
            a["wp_category"] = cat.get("wp_category", name)
            a["wp_category_slug"] = cat.get("wp_slug", "")
            a["volume"] = kw.get("volume")
            a["competition"] = kw.get("competition", "")
            a["steadiness"] = kw.get("steadiness")
            a["interest"] = kw.get("interest")
            a["lane_reason"] = kw.get("lane_reason", "")
        return arts

    # 생성은 병렬(이미지·글 대기시간 겹치기), 게시/저장은 순차(WP 안정)
    workers = max(1, int(cfg.get("perf", {}).get("workers", 3)))
    generated = []
    if workers > 1 and len(jobs) > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for arts in ex.map(gen_job, jobs):
                generated += arts
    else:
        for job in jobs:
            generated += gen_job(job)

    # 품질 게이트: 분량·구조·키워드 스터핑·중복 검사 (같은 실행 글끼리 유사도 비교)
    safety = cfg.get("safety", {}) or {}
    force_draft = safety.get("force_draft", True)
    # 템플릿성 비교용: 최근 생성/발행 글(제목·도입부)
    recent_ref = _recent_for_template(hist, limit=int(safety.get("template_window", 30)))
    for i, a in enumerate(generated):
        others = [b["html"] for j, b in enumerate(generated) if j != i]
        peers = recent_ref + [{"title": b.get("title", ""), "html": b.get("html", "")}
                              for j, b in enumerate(generated) if j < i]
        # 기계적으로 고칠 수 있는 상투 표현은 판정 전에 치환한다(2026-10-11).
        # 한 단어 때문에 글 한 편을 버리는 일을 없앤다 — 10/10·10/11 연속 폐기의 직접 원인.
        _nfix, _fixed = quality.autofix(a)
        if _nfix:
            print(f"  · 상투 표현 자동 치환 {_nfix}곳({', '.join(_fixed)}): {a.get('keyword','')[:28]}")
        ok, reason = quality.check(a, others, safety, recent=peers)
        a["quality"] = "통과" if ok else "보류"
        a["quality_reason"] = reason
        # 최신성·정확성 검증(연도/진행상태/불확실 주장) → 문제 있으면 '글을 다시 씀'
        try:
            hold, summ = accuracy.check(a, chat, cfg.get("llm", {}), safety)
            a["accuracy_summary"] = summ
            # 점검에서 끝내지 않고 실제 재작성(자동). safety.auto_revise=false면 표시만.
            auto_revise = safety.get("auto_revise", True) and str(safety.get("verify_accuracy", "flag")).lower() != "off"
            if auto_revise and (a.get("accuracy") in ("warn", "stale") or a.get("accuracy_issues")):
                if accuracy.revise(a, chat, cfg.get("llm", {})):
                    print(f"  · 최신성 재작성 완료: {a['keyword']}")
                    # 재작성 후 다시 점검해 상태 갱신
                    hold, summ = accuracy.check(a, chat, cfg.get("llm", {}), safety)
                    a["accuracy_summary"] = summ
                    # 재작성으로 분량 등이 바뀌었을 수 있어 품질도 재확인
                    others2 = [b["html"] for b in generated if b is not a]
                    ok2, reason2 = quality.check(a, others2, safety)
                    a["quality"] = "통과" if ok2 else "보류"
                    a["quality_reason"] = reason2
            if hold and a["quality"] == "통과":
                a["quality"] = "보류"
                a["quality_reason"] = (a.get("quality_reason") or "") + ("; " if a.get("quality_reason") else "") + "최신성 문제(" + summ + ")"
        except Exception as e:
            print(f"  · 정확도 검증/재작성 건너뜀: {e}")

    # 폐기 직전 구제(2026-09-01): '보류' 글을 버리기 전에 감점 사유를 명시한 보강 재작성 1회.
    # 실측 계기: 9/1 아침 글이 '실전신호없음' 하나로 폐기돼 그날 새 글이 0편이 됐다.
    # 서버 점검·수리(daily_check_fix)의 재작성 루틴이 평균 96점을 검증했으므로 같은 패턴을
    # 생성 단계에도 적용한다. 주제 중복(discard)은 고쳐도 또 겹치므로 구제하지 않는다.
    for a in generated:
        # 버그 수정(2026-09-02 실측): is_discard()는 '사유가 있으면 무조건 True'라
        # 보류 글 전부가 구제 대상에서 빠져 이 루프가 데드 코드였다(픽담 1~3차 연속 폐기로 발견).
        # 구제 제외는 원래 의도대로 '주제 중복'만 — 중복은 다시 써도 또 겹친다.
        _rsn = a.get("quality_reason", "") or ""
        if a.get("quality") != "보류" or ("중복" in _rsn or "유사" in _rsn):
            continue
        try:
            import re as _re
            # 2026-10-11: 구제가 1회뿐이라, 재작성이 원래 사유를 고치면서 **새 결함**을
            # 만들면 그대로 폐기됐다(10/11 실측: '살펴보겠습니다' → 고쳤지만 H2 3개 미만).
            # 그래서 2회까지 돌리고, 2회차에는 직전 실패 사유를 앞세운다.
            _prev_fail = ""
            for _round in (1, 2):
                fix_prompt = (
                "아래 한국어 블로그 글 HTML을 같은 주제로 다시 쓰세요. 반드시 고칠 것:\n"
                + (f"- ⚠️ 직전 재작성은 이것 때문에 또 걸렸습니다. 이번엔 반드시 피하세요: {_prev_fail}\n"
                   if _prev_fail else "")
                + f"- 현재 감점 사유: {a.get('quality_reason','')}\n"
                "- 출력 맨 첫 줄에 <!--TITLE: 새 제목--> 주석으로 제목도 새로 지을 것. 제목에 다음 표현 금지: "
                "'알아야 할', '알아보기', '총정리', '완벽 정리', '하는 방법', '확인하기', '핵심 정보', '한 번에', '활용법'. "
                "구체 조건이나 수치가 든 문장형 제목으로(예: '원룸 세탁기 15kg vs 21kg, 배수구 위치부터 재야 하는 이유')\n"
                "- 본문에 다음 상투 표현 절대 금지: '알아보겠습니다', '살펴보겠습니다', '이번 글에서는', "
                "'도움이 되셨기를', '마무리하겠습니다', '함께 알아봐요', '참고하시기 바랍니다'\n"
                "- 자주 나는 실수·실패 시나리오·조건 분기(예: '벽이 석고보드라면 A, 콘크리트라면 B')·"
                "방법 2가지 장단 비교 중 3개 이상 포함 (겪지 않은 1인칭 경험담은 창작 금지)\n"
                "- 실측형 수치 4개 이상(규격·가격대·시간·개수). 원문에 없는 수치는 범위로\n"
                "- 분량 절대 기준: 본문 텍스트 1,800자 이상(원문이 짧아도 반드시 늘릴 것), H2 소제목 4개 이상\n"
                "- 소제목(h2/h3)·이미지·광고 자리(<div class=\"ad-slot\">)는 그대로 유지\n"
                + "[출력] 순수 HTML 본문만. 코드블록 금지. <p>로 시작.\n\n[원문]\n" + a.get("html", ""))
                neo = chat(fix_prompt, cfg["llm"], max_tokens=16000, temperature=0.7)
                neo = _re.sub(r"^```html?\s*|\s*```$", "", (neo or "").strip())
                # 새 제목 파싱(<!--TITLE: ...-->) — 제목 감점(제목템플릿·어미중복)은 본문만 고쳐선 못 벗어난다
                new_title = ""
                mt = _re.match(r"\s*<!--\s*TITLE:\s*(.+?)\s*-->\s*", neo or "")
                if mt:
                    new_title = mt.group(1).strip()
                    neo = neo[mt.end():]
                if not (neo and neo.lstrip().startswith("<")):
                    break
                trial = dict(a); trial["html"] = neo
                if new_title:
                    trial["title"] = new_title
                quality.autofix(trial)          # 재작성본도 상투 표현부터 기계로 고친다
                ok3, reason3 = quality.check(trial, [b["html"] for b in generated if b is not a], safety)
                if ok3:
                    a["html"] = trial["html"]
                    if new_title:
                        a["title"] = new_title
                    a["quality"], a["quality_reason"] = "통과", ""
                    print(f"  · 폐기 구제(보강 재작성 {_round}회): {a['keyword']}")
                    break
                print(f"  · 구제 {_round}회 실패(여전히 보류: {reason3}): {a['keyword']}")
                _prev_fail = reason3
        except Exception as e:
            print(f"  · 구제 재작성 건너뜀: {e}")

    # 드립(분산) 발행: 한 번에 다 올리지 않고 '랜덤 간격'으로 시간차 예약
    drip_min = float(safety.get("drip_min_hours", 0) or 0)
    drip_max = float(safety.get("drip_max_hours", 0) or 0)
    _legacy = float(safety.get("drip_hours", 0) or 0)   # 하위호환(고정 간격)
    if drip_max <= 0 and _legacy > 0:
        drip_min = drip_max = _legacy
    if drip_min <= 0:
        drip_min = drip_max
    drip_i = 0
    drip_offset = 0.0        # 누적 시간(시간 단위)
    for a in generated:      # 제휴 삽입(설정 시): 애드센스 슬롯과 겹치지 않게 각각 다른 위치에
        _apply_product_link(a, cfg) # 글별 쿠팡 상품 링크: 2번째 소제목 앞(수익의 주력)
        _apply_kokpick(a, cfg)      # 콕픽(유튜브) 구조화 블록: 본문 끝 주석 + 메타
        _apply_coupang(a, cfg)      # 쿠팡 위젯: 있으면 함께(현재는 WP가 script를 지워 비활성)
        _apply_affiliate(a, cfg)    # 제휴 SaaS: 3번째 소제목 앞
    out = []
    for a in generated:
        if auto_publish and a["quality"] == "통과":
            # 초안 강제: 사람이 검토 후 발행(대량 자동 발행 방지)
            wp = dict(wp_cfg, status="draft") if force_draft else wp_cfg
            scheduled = False
            if not force_draft and drip_max > 0:
                from datetime import datetime as _dt, timedelta as _td
                if drip_i > 0:                      # 첫 글은 즉시, 이후는 랜덤 간격 누적
                    drip_offset += random.uniform(drip_min, drip_max)
                a["_schedule_date"] = (_dt.now() + _td(hours=drip_offset)).isoformat()
                scheduled = drip_i > 0
                drip_i += 1
            url = publish_to_wordpress(a, wp)
            if not url:
                a["status"] = "게시실패"
            elif force_draft:
                a["status"] = "초안저장됨"
            elif scheduled:
                a["status"] = "예약발행"
            else:
                a["status"] = "게시됨"
            a["post_url"] = url or ""
            if url:                                   # 올린 직후 기록부터 남긴다(중간에 죽어도 중복 발행이 안 나게)
                _record_history(hist, a, save=True)
        elif auto_publish and a["quality"] == "보류":
            # 보류 사유를 두 갈래로 나눈다.
            #   discard(주제 중복) = 고쳐도 또 겹침 → 즉시 폐기, 다시 쓰지 않음
            #   retry(분량·구조·템플릿) = 고쳐서 다시 쓸 수 있음 → 재생성 대기
            # 운영 방침: 품질 게이트에 걸린 글은 사유를 불문하고 즉시 폐기한다.
            # (사유는 quality_log.json에 남겨 생성 로직을 고치는 근거로만 쓴다)
            reason = a.get("quality_reason", "")
            _log_hold(cfg, a, reason)
            a["hold_detail"] = quality.classify(reason)
            a["status"] = "폐기"
            a["discarded"] = True
            a["post_url"] = ""
            # 이미 워드프레스에 초안이 올라갔다면 휴지통으로 보낸다(복구 가능)
            if a.get("post_id") and wp_cfg.get("enabled"):
                if trash_post(wp_cfg, a["post_id"]):
                    a["trashed"] = True
                    print(f"  · 폐기 → 워드프레스 휴지통: {a['keyword']} — {reason}")
                else:
                    print(f"  · 폐기(휴지통 이동 실패, 수동 확인 필요): {a['keyword']} — {reason}")
            else:
                print(f"  · 폐기: {a['keyword']} — {reason}")
        else:
            a["status"] = "복붙대기"
            a["post_url"] = ""
        a["copy_file"] = save_copy_html(a)
        out.append(a)
    print(f"  → [{name}] 슬롯 {sum(slot_count.values())}건 · 글 {len(out)}편"
          f"(폐기 {sum(1 for a in out if a.get('status')=='폐기')}편 · "
          f"휴지통 {sum(1 for a in out if a.get('trashed'))}편)")
    return out


def _apply_product_link(a, cfg):
    """글이 다루는 제품의 쿠팡 링크를 본문 중간에 삽입한다.
    - 링크가 대장에 없으면 아무것도 넣지 않는다(빈 카드·헛고지문 방지).
    - subid에 글 slug를 붙여 어느 글이 벌었는지 구분한다.
    - 위치는 2번째 소제목 앞 — 하단은 CTR이 낮고, 첫 문단 앞은 글을 읽기도 전에 광고가 된다.
    """
    if not (cfg.get("coupang", {}) or {}).get("product_links", True):
        return False
    prod = products.find_for(a)
    if not prod:
        return False
    card = products.card_html(prod, products.safe_subid(
        a.get("slug") or "", a.get("wp_id"), a.get("focus_keyword") or ""))
    if not card:
        return False                     # 링크 미등록 — 조용히 건너뛴다
    # 소급 삽입(scripts/backfill_product_links)과 같은 마커로 감싼다.
    # 2026-10-04 실측: 여기서 마커 없이 넣는 바람에 backfill 이 force 로 돌아도
    # 낡은 카드를 못 지워 한 글에 카드가 둘 남았다(#100).
    # 2026-10-14 실측(아이폰 390×844, Playwright): 쿠팡 카드가 모든 글에서
    # **2~3화면 아래**에 있었다 — 환급 2,388px(2.8화면)·할부 1,989(2.4)·
    # 문풍지 1,778(2.1)·비데 2,577(3.1). GSC 클릭은 월 10~15회인데 파트너스
    # 클릭이 0인 이유가 이것이다. 들어온 사람이 카드를 보지도 못한다.
    # 첫 h2 앞(도입부 직후)으로 올리면 1.3~1.6화면이 된다 — 거의 절반.
    a["html"] = _insert_mid_body(a.get("html", "") or "",
                                 "<!--picklink-->" + card + "<!--/picklink-->", nth_h2=1)
    a["_product_key"] = prod.get("key", "")
    print(f"[product] '{prod.get('key')}' 링크 삽입 · subid={a.get('slug','')[:40]}")
    return True


def _apply_kokpick(a, cfg):
    """캐스토(콕픽 유튜브)가 읽어갈 구조화 블록을 본문 끝 주석 + 글 메타로 남긴다.

    브리프 6-C. 두 경로에 같은 값을 넣는 이유:
      주석은 플러그인 없이도 content.rendered만으로 읽히고,
      메타는 HTML 파싱 없이 REST 한 번으로 읽힌다. 캐스토가 편한 쪽을 쓰면 된다.
    끄고 싶으면 config의 coupang.kokpick_block = false.
    """
    if not (cfg.get("coupang", {}) or {}).get("kokpick_block", True):
        return False
    prod = products.find_for(a)
    url = ""
    if prod:
        url = products.with_subid(prod.get("coupang_url") or "",
                                  a.get("slug") or a.get("focus_keyword") or "")
    data = kokpick.build(a, prod, url)
    a["kokpick_data"] = data
    a["kokpick_json"] = kokpick.to_json(data)
    html = kokpick.strip_block(a.get("html", "") or "")
    a["html"] = html + kokpick.block_html(data)
    if kokpick.is_empty(data):
        print(f"[kokpick] '{data.get('product','')}' 근거 필드가 비어 캐스토가 폴백함")
    else:
        print(f"[kokpick] '{data.get('product','')}' 블록 삽입 "
              f"(조건 {len(data.get('condition_branch') or [])} · 주의 {len(data.get('cautions') or [])})")
    return True


def _cp_trace(a, c, stage):
    """쿠팡 삽입 경로 진단 흔적(비밀값 없음). dashboard/data/coupang_echo.json에 누적."""
    try:
        p = "dashboard/data/coupang_echo.json"
        os.makedirs("dashboard/data", exist_ok=True)
        try:
            d = json.load(open(p, encoding="utf-8"))
        except Exception:
            d = {}
        d.setdefault("apply_trace", [])
        d["apply_trace"] = d["apply_trace"][-5:]      # 최근 6건만 유지
        d["apply_trace"].append({
            "stage": stage,
            "title": (a.get("title") or "")[:28],
            "enabled": bool(c.get("enabled")),
            "widget_len": len(c.get("widget_html") or ""),
            "h2": (a.get("html") or "").count("<h2"),
        })
        json.dump(d, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(f"[coupang] {stage} · enabled={bool(c.get('enabled'))} widget={len(c.get('widget_html') or '')}")
    except Exception as e:
        print(f"[coupang] trace 실패: {e}")


def _apply_coupang(a, cfg):
    """쿠팡 파트너스(API 불필요): 위젯 + 필수 고지문을 삽입.
    - 위젯은 '본문 중간'(2번째 소제목 뒤)에 넣어 전환율을 높인다(하단은 CTR 낮음).
    - 고지문은 글 첫 부분 규정 준수를 위해 위젯 바로 앞에 함께 붙인다.
    - 애드센스 슬롯([[AD]])과 위치가 겹치지 않게 독립적으로 배치된다.
    """
    c = cfg.get("coupang", {}) or {}
    _cp_trace(a, c, "진입")          # 진단(2026-09-07): 호출 여부·본 값을 저장소에 남긴다
    if not c.get("enabled"):
        _cp_trace(a, c, "중단:enabled=False")
        return
    widget = ""
    if c.get("widget_html"):
        # 쿠팡 다이나믹 배너는 고정 픽셀 폭(728x90 등)으로 발급된다. 모바일(360~430px)에서
        # 그대로 두면 페이지 전체에 가로 스크롤이 생겨 본문이 밀린다 — 픽담 방문자는
        # 콕픽 유입이라 대부분 모바일이므로 치명적이다. 배너를 '자기 상자 안에서만'
        # 가로 스크롤하게 가둬 레이아웃을 보호한다(배너 자체는 원본 크기 유지 = 정책 안전).
        widget = (
            '<div class="coupang-widget" style="margin:22px 0;max-width:100%;overflow-x:auto;'
            '-webkit-overflow-scrolling:touch">'
            f'<div style="text-align:center;min-width:min-content">{c["widget_html"]}</div>'
            '</div>'
        )
    notice = ""
    if c.get("disclosure", True):
        notice = ('<p class="coupang-notice" style="font-size:12px;color:#98a2b3;margin:10px 0 4px;'
                  'padding:8px 12px;background:#fafbfc;border-left:3px solid #ff5a5f">'
                  '이 포스팅은 쿠팡 파트너스 활동의 일환으로, 이에 따른 일정액의 수수료를 제공받습니다.</p>')
    block = notice + widget
    if not block:
        return
    html = a.get("html", "") or ""
    # 본문 중간(2번째 <h2> 앞) 삽입 → 없으면 하단 append
    before = len(html)
    a["html"] = _insert_mid_body(html, block, nth_h2=2)
    _cp_trace(a, c, f"삽입완료 {before}→{len(a['html'])} (block {len(block)}자)")


def _insert_mid_body(html, block, nth_h2=2):
    """<h2> 기준으로 본문 중간에 block을 끼워 넣는다(실패 시 하단 append)."""
    import re as _re
    idxs = [m.start() for m in _re.finditer(r"<h2\b", html)]
    if len(idxs) >= nth_h2:
        pos = idxs[nth_h2 - 1]           # nth번째 h2 '앞'에 삽입
        return html[:pos] + block + html[pos:]
    return html + block


def _apply_affiliate(a, cfg):
    """제휴 SaaS(쿠팡 외 일반 제휴): '추천 도구' 박스 + 고지문을 본문 중간에 삽입.
    - links: [{"name","url","desc"}] 목록을 카드형 박스로 렌더.
    - 링크는 rel='sponsored nofollow'(검색엔진 정책 준수).
    - 3번째 소제목 앞에 넣어 쿠팡(2번째)·애드센스 슬롯과 위치가 겹치지 않게 한다.
    """
    c = cfg.get("affiliate", {}) or {}
    if not c.get("enabled"):
        return
    links = [l for l in (c.get("links") or []) if l.get("url") and l.get("name")]
    if not links:
        return
    title = html_mod.escape(c.get("box_title") or "이 글에서 소개한 도구")
    items = ""
    for l in links:
        name = html_mod.escape(str(l.get("name", "")))
        url = html_mod.escape(str(l.get("url", "")), quote=True)
        desc = html_mod.escape(str(l.get("desc", "")))
        items += (
            f'<li style="margin:8px 0"><a href="{url}" target="_blank" '
            f'rel="sponsored nofollow noopener" style="font-weight:700;color:#2563eb;text-decoration:none">'
            f'{name} →</a>{(" — " + desc) if desc else ""}</li>')
    notice = ""
    if c.get("disclosure", True):
        notice = ('<p style="font-size:12px;color:#98a2b3;margin:0 0 6px">'
                  '※ 이 글에는 제휴 링크가 포함되어 있으며, 링크를 통해 가입·구매 시 '
                  '일정액의 수수료를 받을 수 있습니다(구매자 추가 부담 없음).</p>')
    box = (f'<div class="affiliate-box" style="margin:22px 0;padding:16px 18px;'
           f'border:1px solid #e5e7eb;border-radius:12px;background:#fafbfc">'
           f'<div style="font-weight:800;margin-bottom:6px">{title}</div>'
           f'{notice}<ul style="margin:6px 0 0;padding-left:18px">{items}</ul></div>')
    a["html"] = _insert_mid_body(a.get("html", "") or "", box, nth_h2=3)


def _kw_set(s):
    import re as _re
    return set(w for w in _re.findall(r"[가-힣A-Za-z0-9]+", str(s or "")) if len(w) > 1)


def _relink_old_posts(new_articles, hist, wp_cfg):
    """이번에 새로 쓴 글과 '같은 주제'인 과거 발행글을 찾아, 옛 글 상단에 최신글 링크 배너를 단다."""
    olds = [h for h in hist.get("articles", []) if h.get("post_id") and h.get("url")]
    if not olds:
        return
    done = 0
    for a in new_articles:
        if not a.get("post_url") or not a.get("post_id"):
            continue
        ka = _kw_set(a.get("keyword", ""))
        if not ka:
            continue
        linked = 0
        for h in olds:
            if h.get("category") != a.get("category"):
                continue
            kb = _kw_set(h.get("keyword", ""))
            if not kb:
                continue
            sim = len(ka & kb) / len(ka | kb)
            # 주제가 겹치면 옛 글 상단에 새 글 링크를 단다.
            # 제도·정책이 바뀌면 표현이 달라져 완전 일치하지 않으므로 기준을 55%로 둔다.
            if sim >= 0.55 and h.get("post_id") != a.get("post_id"):
                if add_update_banner(wp_cfg, h["post_id"], a["post_url"], a["title"]):
                    done += 1
                    linked += 1
                    if linked >= 3:      # 한 새 글이 옛 글 3개까지 갱신 표시
                        break
    if done:
        print(f"  · 예전글 {done}건에 최신글 링크 배너 추가")


STATUS_FILE = os.path.join(DASH_DATA, "status.json")
FREE_LLM_DAILY = 1000        # 무료 티어 하루 호출 여유(대략)
USD_KRW = 1400               # 대략 환율(예상비용 표시용)
IMAGEN_USD = 0.02            # 유료 이미지 1장(Imagen Fast)


def _save_status_and_notify(cfg, all_articles, start_t, ok=True, error=""):
    """헬스체크 + 사용량/비용 집계를 status.json 에 병합 저장하고 텔레그램 알림."""
    from datetime import date
    snap = monitor.snapshot()
    # 기존 status 로드(누적 유지)
    prev = {}
    try:
        with open(STATUS_FILE, encoding="utf-8") as f:
            prev = json.load(f)
    except Exception:
        prev = {}

    # 헬스: 이전 성공시각 + 이번 성공시각 병합
    health = dict(prev.get("health", {}))
    for name, ts in snap["marks"].items():
        health[name] = {"last_ok": ts}

    # 사용량 월 누적(월 바뀌면 리셋)
    month = date.today().strftime("%Y-%m")
    usage = prev.get("usage", {})
    if usage.get("month") != month:
        usage = {"month": month, "llm_calls": 0, "image_paid": 0, "image_free": 0}
    usage["llm_calls"] += snap["llm_calls"]
    usage["image_paid"] += snap["image_paid"]
    usage["image_free"] += snap["image_free"]
    cost_krw = int(usage["image_paid"] * IMAGEN_USD * USD_KRW)   # 텍스트는 무료 티어 가정=0

    # 어떤 연동이 '오늘 기대됐는데 실패'인지
    today = monitor.now_kst()[:10]
    expected = ["gemini"]
    # 네이버 검색광고 키워드도구는 **키가 실제로 있을 때만** 기대한다.
    # provider 기본값이 "naver"라서, 키가 없어도 매일 health_bad=["naver"]가 찍혔다.
    # 실측(2026-09-11): 9/4~9/11 전 실행에서 예외 없이 빨간불 → 텔레그램 경고가 항상 떠
    # '늘 빨간 신호'가 됐고, 정작 워드프레스·제미나이가 진짜로 죽는 날을 가릴 판이었다.
    # 키 미설정은 '실패'가 아니라 '미연동'이다. (키 발급은 사용자 판단 — inbox 참조)
    _m = cfg.get("metrics", {}) or {}
    _nv = _m.get("naver") or {}
    if str(_m.get("provider")) == "naver" and _nv.get("api_key") and _nv.get("secret_key"):
        expected.append("naver")
    if cfg.get("wordpress", {}).get("enabled"):
        expected.append("wordpress")
    health_bad = [n for n in expected
                  if not str(health.get(n, {}).get("last_ok", "")).startswith(today)]

    published = sum(1 for a in all_articles if a.get("status") == "게시됨")
    draft = sum(1 for a in all_articles if a.get("status") == "초안저장됨")
    held = sum(1 for a in all_articles if a.get("quality") == "보류")
    stats = {
        "at": monitor.now_kst(), "ok": ok and not error,
        "articles": len(all_articles), "published": published, "draft": draft,
        "held": held, "failed": 0 if ok else 1,
        "duration_s": int(time.time() - start_t),
        "cost": {"month_krw": cost_krw, "llm_calls": usage["llm_calls"]},
        "health_bad": health_bad,
        "image_errors": IMG_ERRS[-5:],   # 이미지 실패가 조용히 사라지지 않게(2026-08-30)
    }

    status = {
        "updated_at": monitor.now_kst(),
        "last_run": stats,
        "health": health,
        "usage": {**usage, "est_cost_krw": cost_krw,
                  "free_llm_daily": FREE_LLM_DAILY,
                  "llm_today": snap["llm_calls"]},
    }
    try:
        os.makedirs(DASH_DATA, exist_ok=True)
        with open(STATUS_FILE, "w", encoding="utf-8") as f:
            json.dump(status, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[status] 저장 실패: {e}")

    # 텔레그램 알림
    if error:
        notify.send(cfg, f"⛔ <b>{monitor.APP_NAME} 실행 실패</b>\n🕖 {monitor.now_kst()}\n{str(error)[:400]}")
    else:
        notify.send(cfg, notify.run_summary(cfg, stats))
    if snap["llm_calls"] >= FREE_LLM_DAILY * 0.8:
        notify.send(cfg, f"⚠️ 오늘 LLM 호출 {snap['llm_calls']}회 — 무료 한도({FREE_LLM_DAILY}) 근접")
    return status


def _refresh_old_posts(cfg, hist, wp_cfg):
    """오래된 발행글을 주기적으로 최신화(옛 정보 → 현재 기준으로 다시 씀)."""
    from datetime import datetime as _dt
    safety = cfg.get("safety", {}) or {}
    days = int(safety.get("refresh_days", 0) or 0)
    if days <= 0:
        return
    maxn = int(safety.get("refresh_max_per_run", 2) or 2)
    today = _dt.now().date()
    cands = []
    for h in hist.get("articles", []):
        if not h.get("post_id"):
            continue
        # 마지막 최신화(또는 최초 발행)로부터 days 이상 지난 글
        base = h.get("last_refreshed") or h.get("date")
        try:
            d0 = _dt.strptime(str(base)[:10], "%Y-%m-%d").date()
        except Exception:
            continue
        if (today - d0).days >= days:
            cands.append(h)
    cands = cands[:maxn]
    done = 0
    for h in cands:
        post = get_post(wp_cfg, h["post_id"])
        if not post or not post.get("html"):
            continue
        art = {"html": post["html"], "title": post.get("title", ""),
               "focus_keyword": h.get("keyword", "")}
        accuracy.check(art, chat, cfg.get("llm", {}), safety)
        if accuracy.revise(art, chat, cfg.get("llm", {})):
            if update_post_content(wp_cfg, h["post_id"], art["html"]):
                h["last_refreshed"] = today.strftime("%Y-%m-%d")
                done += 1
    if done:
        print(f"  · 오래된 글 {done}편 최신화 완료(주기 {days}일)")


def _notify_fatal(cfg, start_t, error):
    """글을 한 편도 못 만들고 끝날 때 상태 파일과 텔레그램에 사유를 남긴다. 실패해도 조용히 넘어간다."""
    try:
        _save_status_and_notify(cfg, [], start_t, ok=False, error=str(error)[:300])
    except Exception as ex:
        print(f"  · 실패 알림을 보내지 못했습니다: {type(ex).__name__}")


def run():
    start_t = time.time()
    cfg = load_config()

    # 승인 후 수익 최적화(광고 3개 등)는 '애드센스 승인됨'일 때만 적용
    _approved = bool(cfg.get("adsense_approved"))
    _rev = cfg.get("revenue", {}) or {}
    import generator as _gen
    _gen.ADS_BOOST = _approved and bool(_rev.get("ads_boost", True))
    # v1.1 픽 라인: 이 사이트가 쿠팡 트랙이면 생성 프롬프트를 구매의도형으로 전환
    _gen.COMMERCE_MODE = (cfg.get("track") == "coupang")
    if _gen.COMMERCE_MODE:
        print("[트랙] 🛒 픽 라인(쿠팡) — 커머스 모드로 생성합니다")

    # 일시정지: 매일 자동 생성을 꺼둔 상태면 아무것도 하지 않고 종료(초안 안 쌓임, API 호출 0)
    if cfg.get("paused"):
        print("⏸️ 자동 생성 일시정지 상태 — 오늘 생성을 건너뜁니다.")
        try:
            notify.send(cfg, f"⏸️ {monitor.APP_NAME} 일시정지 상태 — 오늘 자동 생성을 건너뛰었습니다.")
        except Exception:
            pass
        return

    wp_cfg = cfg.get("wordpress", {})
    auto_publish = wp_cfg.get("enabled", False)
    cats = get_categories(cfg)

    print(f"=== {datetime.now():%Y-%m-%d %H:%M} 수익형 글 생성 시작 · 카테고리 {len(cats)}개 ===")

    # --- LLM 사전 점검: 키/모델이 유효한지 먼저 확인(문제 시 명확히 실패) ---
    lcfg = cfg.get("llm", {})
    if not lcfg.get("api_key") or "여기에" in str(lcfg.get("api_key")):
        _notify_fatal(cfg, start_t, "LLM api_key 가 비어 있습니다(시크릿 LLM_API_KEY 확인)")
        raise SystemExit("[치명적] LLM api_key 가 비어 있습니다. GitHub 시크릿 LLM_API_KEY 를 확인하세요.")
    try:
        # max_tokens=8 이었다가 2026-10-30 에 발행을 멈췄다 — 2.5 계열은 사고
        # 토큰을 먼저 쓰기 때문에 8 토큰이면 텍스트가 하나도 안 나온다.
        t = chat("한 단어로 'OK' 만 답하세요.", lcfg, max_tokens=256, temperature=0)
        print(f"[preflight] LLM OK (provider={lcfg.get('provider')}, model={lcfg.get('model')}) → {str(t)[:30]!r}")
    except Exception as e:
        # 2026-10-30: 이 메시지가 열흘을 삼켰다. 10/23~10/30 매일 실행이 죽은
        # 진짜 이유는 **결제**였는데("429 Your prepayment credits are depleted"),
        # 화면에는 "키 또는 모델명을 확인하세요"만 떴다. 틀린 힌트는 없는 것보다
        # 나쁘다 — 사람을 엉뚱한 곳(키 재발급)으로 보낸다. 원인별로 갈라 말한다.
        m = str(e).lower()
        billing = any(k in m for k in (
            "prepayment credits", "credits are depleted", "billing", "quota exceeded",
            "insufficient", "payment", "402", "exceeded your current quota"))
        daily = ("per day" in m) or ("daily limit" in m) or ("free tier" in m)
        budget = ("valid `part`" in m) or ("finish_reason" in m) or ("max_tokens" in m)
        print("=" * 64)
        if billing:
            print("[치명적·결제] LLM 호출이 결제 문제로 거절됐습니다 — 키 문제가 아닙니다.")
            print("  사람이 할 일: Google AI Studio 결제 화면에서 크레딧을 충전하거나")
            print("                무료 등급 키로 교체하세요. https://aistudio.google.com/")
            print("  ※ 키를 재발급해도 같은 프로젝트면 그대로 막힙니다.")
        elif daily:
            print("[치명적·한도] 오늘 무료 사용 한도를 다 썼습니다. 내일 자동 복구됩니다.")
        elif budget:
            print("[치명적·출력예산] 모델이 **사고 토큰만 쓰고 답을 안 냈습니다**(finish_reason=2).")
            print("  키·결제 문제가 아닙니다. max_output_tokens 를 늘려야 합니다.")
            print("  2.5 계열은 답 전에 사고 토큰을 먼저 씁니다.")
        else:
            print("[치명적] LLM 호출 실패 — 키 또는 모델명을 확인하세요.")
            print("  힌트: 모델명을 바꿔보거나, LLM_API_KEY 가 올바른 키인지 확인하세요.")
        print(f"  provider={lcfg.get('provider')}  model={lcfg.get('model')}")
        print(f"  오류: {e}")
        print("=" * 64)
        # 무음 실패 스캐너가 집어가도록 원인 분류를 한 줄로 남긴다.
        try:
            import json as _j, os as _o, datetime as _dt
            _o.makedirs(os.path.join("dashboard", "data"), exist_ok=True)
            _j.dump({"at": _dt.datetime.now().isoformat()[:19],
                     "kind": ("billing" if billing else "daily_quota" if daily
                              else "output_budget" if budget else "unknown"),
                     "message": str(e)[:300]},
                    open(os.path.join("dashboard", "data", "llm_block.json"), "w",
                         encoding="utf-8"), ensure_ascii=False, indent=1)
        except Exception:
            pass
        _why = ("결제 문제(크레딧 소진)" if billing else "오늘 무료 한도 소진" if daily
                else "출력 토큰 부족" if budget else "키 또는 모델명 문제")
        print("::error::LLM_BLOCKED " + ("billing" if billing else
              "daily_quota" if daily else "output_budget" if budget else "unknown"))
        # 2026-12-07(코드리뷰 P1): 여기서 SystemExit 으로 나가면 맨 아래 예외 처리가 알림을 건너뛴다.
        # 10/23~10/30 에 결제 문제로 발행이 멈췄을 때 텔레그램이 조용했던 이유다. 나가기 전에 알린다.
        _notify_fatal(cfg, start_t, "LLM 사전 점검 실패 — " + _why + ": "
                      + images._redact(str(e), lcfg.get("api_key"), lcfg.get("api_key_paid"))[:160])
        raise SystemExit(1)

    hist = load_history()
    # 키워드 배분(2026-11-23): 이번 회차를 강화·에버그린·핫이슈·실험 중 어느 몫으로 쓸지 정하고 씨앗을 뽑는다.
    # 실패하면 None — 그러면 아래 흐름이 예전 그대로 돈다.
    try:
        import portfolio as _pf
        cfg["_portfolio"] = _pf.plan(cfg, [a.get("title", "") for a in (hist.get("articles") or [])])
    except Exception as e:
        cfg["_portfolio"] = None
        print(f"[배분] 계획 건너뜀({str(e)[:80]})")
    # 링크는 있는데 글이 없는 제품을 주제 생성에 자동 주입한다(사람이 매번 지시하지 않게).
    try:
        cfg["_pending_products"] = products.pending(hist.get("articles"))
        # 콕픽(캐스토)과 겹치는 제품을 **앞자리**에 올린다(2026-09-16).
        # 근거: 캐스토 큐 36종 중 픽토 수요 기준 통과는 10종뿐이었다. 그 10종이
        # 영상과 글이 같이 설 수 있는 유일한 자리라, 여기부터 쓰는 것이 시너지가 가장 크다.
        # 나머지 26종은 검색 수요가 없어 글을 쓰지 않는다(캐스토는 쿠팡 직링크로 보낸다).
        try:
            import casto_link
            _cx = casto_link.priority_topics(cfg, hist.get("articles"))
            if _cx:
                _have = {p.get("key") for p in cfg["_pending_products"]}
                cfg["_pending_products"] = [x for x in _cx if x["key"] not in _have] \
                    + cfg["_pending_products"]
                print(f"[콕픽] 교집합 제품 {len(_cx)}종을 주제 앞자리에 배치: "
                      + ", ".join(x["name"] for x in _cx[:4]))
        except Exception as e:
            print(f"[콕픽] 교집합 배치 건너뜀({str(e)[:70]})")
        if cfg["_pending_products"]:
            print("[상품] 링크 있는데 글 없는 제품 "
                  f"{len(cfg['_pending_products'])}종 → 주제 우선 배정: "
                  + ", ".join((p.get("name") or p.get("key") or "") for p in cfg["_pending_products"][:6]))
        else:
            # 대기 목록이 비었다고 대장 밖으로 나가면 수수료가 0원인 글이 쌓인다
            # (2026-09-30 실측: 최근 10편 전부 링크 없음). 각도를 바꿔 같은 대장에서 쓴다.
            _lk = products.linked()
            if _lk:
                import random as _rnd
                _rnd.shuffle(_lk)
                cfg["_pending_products"] = _lk[:6]
                print(f"[상품] 링크 등록 제품은 모두 글이 있다 → 대장 {len(_lk)}종에서 "
                      "**다른 각도**로 재배정: "
                      + ", ".join((p.get("name") or p.get("key") or "") for p in cfg["_pending_products"]))
            else:
                print("[상품] 링크 등록된 제품이 없다.")
    except Exception as e:
        cfg["_pending_products"] = []
        print(f"[상품] 대기 제품 계산 실패(무시): {e}")

    # 성과·수익 실측 연동(선택) → insights.json 저장 + 잘 되는 주제를 다음 주제 선정에 반영
    try:
        ins = insights.collect(cfg)
        if ins:
            os.makedirs(DASH_DATA, exist_ok=True)
            with open(os.path.join(DASH_DATA, "insights.json"), "w", encoding="utf-8") as f:
                json.dump(ins, f, ensure_ascii=False, indent=2)
            cfg["_insight_hints"] = insights.winner_topics(ins)
            if cfg["_insight_hints"]:
                print(f"[insights] 성과 피드백 반영: {cfg['_insight_hints'][:5]}")
    except Exception as e:
        print(f"[insights] 건너뜀: {e}")

    # 이미지 비용 상한: 실행 1회당 최대 개수(카테고리 합산)
    img_budget = {"used": 0, "max": int(cfg.get("images", {}).get("max_per_run", 10 ** 9))}

    # 승인→수익 램프: 단계에 맞춰 광고·발행량·깊이를 config에 덮어쓴다
    ramp.apply_to_config(cfg)
    _bias = cfg.get("_ramp_intent_bias", "auto")

    # 주제 전환 완충 — 새 주제가 하루아침에 물량을 차지하지 못하게 한다
    cats, _tnotes = _theme_guard(cats, hist, cfg.get("_ramp_topic_width"))
    for _tn in _tnotes:
        print(f"[주제 완충] {_tn}")
    try:  # 전략 탭이 전환 진행률을 보여줄 수 있게 남긴다
        _shift = {"at": datetime.now().isoformat(timespec="seconds"),
                  "notes": _tnotes,
                  "maturity": [{"category": c["name"],
                                "published": sum(1 for a in hist["articles"] if a.get("category") == c["name"]),
                                "daily_cap": c.get("_daily_cap")} for c in cats]}
        os.makedirs(DASH_DATA, exist_ok=True)
        with open(os.path.join(DASH_DATA, "theme_shift.json"), "w", encoding="utf-8") as f:
            json.dump(_shift, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[주제 완충] 상태 기록 건너뜀: {e}")

    # 오늘의 의도 배분(strategy.json 기반). 수익형/누적형을 요일별로 다르게 쓴다.
    _plan = strategy.load_plan()
    _todo = strategy.today_intents(_plan)
    # 램프 단계가 의도를 강제하면(승인 준비·전환 초기) 그쪽을 우선한다
    _ppd = int(cfg.get("_ramp_posts_per_day", 5))
    if _bias == "evergreen":
        _todo = {"revenue": 0, "evergreen": _ppd}
    elif _bias == "revenue":
        _todo = {"revenue": max(1, _ppd - 1), "evergreen": 1}
    elif _bias == "balanced":
        _todo = {"revenue": _ppd // 2, "evergreen": _ppd - _ppd // 2}
    _order = (["revenue"] * _todo.get("revenue", 0)) + (["evergreen"] * _todo.get("evergreen", 0))
    random.shuffle(_order)                      # 같은 의도가 몰려 보이지 않게 섞는다
    cfg["_intent_queue"] = _order
    print(f"[전략] 오늘 계획 — 수익형 {_todo.get('revenue',0)}편 · 누적형 {_todo.get('evergreen',0)}편"
          f" (기준 {_plan.get('data_status')})")
    if _plan.get("winners"):
        cfg["_insight_hints"] = _plan["winners"]

    all_articles = []
    for cat in cats:
        if not cat["name"]:
            continue
        if not _category_active_today(cat):
            print(f"[건너뜀] '{cat['name']}' — 오늘은 격일 휴무일(active_days={cat.get('active_days')})")
            continue
        q = cfg.get("_intent_queue") or []
        cfg["_today_intent"] = q.pop(0) if q else "evergreen"
        print(f"  · 의도: {'수익형' if cfg['_today_intent']=='revenue' else '누적형'}")
        try:
            all_articles += _run_category(cfg, cat, hist, auto_publish, img_budget)
        except Exception as e:
            import traceback
            print(f"[오류] '{cat['name']}' 카테고리 생성 실패(건너뜀): {e}")
            traceback.print_exc()

    # 예전글 → 최신글 링크: 이번에 발행한 글이 과거 글을 대체하면 옛 글 상단에 배너 추가
    if cfg.get("safety", {}).get("relink_old") and auto_publish:
        _relink_old_posts(all_articles, hist, wp_cfg)

    # 오래된 글 정기 리프레시(주기 설정 시): 옛 정보를 현재 기준으로 다시 씀
    if auto_publish:
        try:
            _refresh_old_posts(cfg, hist, wp_cfg)
        except Exception as e:
            print(f"  · 글 리프레시 건너뜀: {e}")

    today = datetime.now().strftime("%Y-%m-%d")
    for a in all_articles:
        _record_history(hist, a, today)        # 올린 직후 적어 둔 줄이 있으면 그 줄을 최신 상태로 고친다
    save_history(hist)
    log_rows(all_articles, cfg.get("sheets"))
    try:
        supabase_client.sync_backlog(cfg, all_articles, source="daily_run")
    except Exception as e:
        print(f"[supabase] 동기화 건너뜀: {e}")

    # 네이버·빙에 새 글 즉시 등록(IndexNow). 실제 '게시됨'(공개) 글만, 키가 있을 때만.
    inkey = wp_cfg.get("indexnow_key")
    if inkey:
        pub_urls = [a.get("post_url") for a in all_articles
                    if a.get("post_url") and a.get("status") == "게시됨"]
        if pub_urls:
            submit_indexnow(pub_urls, inkey, wp_cfg.get("site_url", ""),
                            key_location=wp_cfg.get("indexnow_key_location"))
        else:
            print("  · IndexNow: 공개 게시된 글이 없어 건너뜀(초안은 색인 대상 아님)")

    # 카테고리별 집계
    from collections import Counter
    per_cat = Counter(a.get("category", "") for a in all_articles)

    os.makedirs(DASH_DATA, exist_ok=True)
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "categories": [c["name"] for c in cats],
        "auto_publish": auto_publish,
        "per_category": dict(per_cat),
        "total_all": len(hist["articles"]),
        "articles": all_articles,
    }
    for p in (os.path.join(DASH_DATA, f"{today}.json"), os.path.join(DASH_DATA, "latest.json")):
        with open(p, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

    n_series = len({a.get("series_id") for a in all_articles if a.get("series_id")})
    print(f"\n=== 완료: 카테고리 {len(cats)}개 · 실제 글 {len(all_articles)}편"
          f"(시리즈 {n_series}개) · 전체 누적 {len(hist['articles'])}편 ===")

    # 운영 안전망: 헬스체크·비용 저장 + 텔레그램 알림
    _save_status_and_notify(cfg, all_articles, start_t, ok=True)


if __name__ == "__main__":
    _start = time.time()
    try:
        run()
    except SystemExit:
        raise
    except Exception as e:
        # 예기치 못한 실패도 텔레그램으로 알림
        import traceback
        traceback.print_exc()
        try:
            _save_status_and_notify(load_config(), [], _start, ok=False, error=str(e))
        except Exception:
            pass
        raise
