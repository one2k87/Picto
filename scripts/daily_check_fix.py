# -*- coding: utf-8 -*-
"""매일 서버에서 점검하고, 옵트인 시 자동 수리까지 — '점검·수리의 서버 이전' v1 (2026-08-31).

왜: 종전엔 사용자가 대시보드를 열고 '전체 점검'과 '한 번에 고치기'를 눌러야 했다.
반복 작업은 자동화한다는 셀프서브 원칙에 따라, 대시보드의 본문 정밀 점검
(_dcQuickScore와 동일한 채점 스키마·임계값)을 파이썬으로 이식해 매일 실행에 넣었다.

- 결과는 dashboard/data/site_check.json → 앱의 '오늘 할 일' 인박스가 읽는다.
- data/site_categories.json 의 "auto_repair": true 면 60점 미만 글을
  Gemini로 재작성(하루 최대 5편 — 폭주 방지 캡)하고 검증 후 반영한다.
- 결과 요약을 텔레그램으로 보낸다(문제가 있거나 수리했을 때만).
"""
import json
import math
import os
import re
import sys
import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import requests

cfg = json.load(open("config.json", encoding="utf-8"))
wp = cfg.get("wordpress", {}) or {}
site = (wp.get("site_url") or "").rstrip("/")
if not site or "your-blog" in site:
    print("[check] site_url 없음 — 건너뜀"); raise SystemExit(0)

try:
    site_file = json.load(open("data/site_categories.json", encoding="utf-8"))
except Exception:
    site_file = {}
AUTO_REPAIR = bool(site_file.get("auto_repair"))
REPAIR_CAP = int(site_file.get("auto_repair_cap", 5))

# ── 대시보드 _dcQuickScore 이식 (임계값은 실측 보정값 그대로) ─────────────
EXP = [r"실수", r"주의", r"조심", r"자주 (?:나|생기|발생)", r"흔히", r"잘못", r"실패",
       r"경고", r"이라면", r"라면 ", r"경우에 따라", r"에 따라 (?:다르|갈리)", r"장단", r"비교"]
CLICHE = [r"알아보겠습니다", r"살펴보겠습니다", r"이번 글에서는", r"도움이 되셨", r"마무리하겠습니다",
          r"함께 알아봐", r"참고하시기 바랍니다"]
FAKE = r"제가 (?:직접|경험|현장에서|작업할|시공|준비한)|겪었(?:습니다|기 때문|던)|겪으면서|경험 때문이었|현장을 경험|체감하게 된|느끼게 됐|(?:이해|정리)하게 된 건"


def strip_tags(h):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", h or "")).strip()


def score_post(html):
    txt = strip_tags(html)
    sents = [s.strip() for s in re.split(r"(?<=[.!?다요죠])\s+", txt) if len(s.strip()) > 4]
    n = len(sents) or 1
    ends = {}
    for s in sents:
        m = re.search(r"(습니다|입니다|세요|해요|니다|있다|없다|한다|이다|까요|죠)\W*$", s)
        k = m.group(1) if m else "기타"
        ends[k] = ends.get(k, 0) + 1
    end_ratio = round(max(ends.values()) / n * 100) if ends else 0
    hedge = sum(1 for s in sents if re.search(r"(할 수 있습니다|일 수 있습니다|하는 것이 좋습니다|하시기 바랍니다)\W*$", s))
    hedge_ratio = round(hedge / n * 100)
    ordinal = len(re.findall(r"첫째[,.\s][\s\S]{0,120}?둘째[,.\s][\s\S]{0,120}?셋째", txt))
    comma3 = len(re.findall(r"[가-힣]+, [가-힣]+, [가-힣]+ 등", txt))
    triads = (ordinal + comma3) if (ordinal >= 2 or comma3 >= 4) else 0
    len_cv = 1.0
    if len(sents) >= 12:
        L = [len(s) for s in sents]
        mean = sum(L) / len(L)
        len_cv = math.sqrt(sum((x - mean) ** 2 for x in L) / len(L)) / mean if mean else 1
    fixed_end = bool(re.search(r"(결론적으로|요약하자면|지금까지 살펴본|이상으로)", txt[-260:]))
    exp = sum(1 for p in EXP if re.search(p, txt))
    cliche = sum(1 for p in CLICHE if re.search(p, txt))
    nums = len(re.findall(r"\d+(?:\.\d+)?\s*(?:mm|cm|m|만원|원|시간|분|kg|평|%|개|년|일)", txt))
    imgs = len(re.findall(r"<img", html or ""))
    fake_exp = len(re.findall(FAKE, txt))

    sc, issues = 100, []
    if exp == 0: sc -= 25; issues.append("실전 신호 0")
    elif exp <= 1: sc -= 10; issues.append("실전 신호 약함")
    if len(txt) < 800: sc -= 25; issues.append(f"본문 {len(txt)}자 — 너무 짧음")
    elif len(txt) < 1200: sc -= 12; issues.append(f"본문 {len(txt)}자 — 얇음")
    if nums < 3: sc -= 10; issues.append("구체 수치 부족")
    if end_ratio >= 80: sc -= 20; issues.append(f"어미 단조 {end_ratio}%")
    elif end_ratio >= 65: sc -= 10; issues.append(f"어미 단조 {end_ratio}%")
    if cliche >= 5: sc -= 20; issues.append(f"상투 표현 {cliche}종")
    elif cliche >= 3: sc -= 12; issues.append(f"상투 표현 {cliche}종")
    if imgs == 0: sc -= 8; issues.append("본문 이미지 없음")
    if hedge_ratio > 20: sc -= 12; issues.append(f"완충 표현 {hedge_ratio}%")
    if triads > 0: sc -= 8; issues.append(f"셋 묶음 {triads}회")
    if len_cv < 0.35: sc -= 10; issues.append(f"문장 길이 균일(CV {len_cv:.2f})")
    if fixed_end: sc -= 6; issues.append("고정 마무리")
    if fake_exp >= 3: sc -= 18; issues.append(f"1인칭 경험담 창작 의심 {fake_exp}건")
    elif fake_exp >= 1: sc -= 9; issues.append(f"1인칭 경험담 표현 {fake_exp}건")
    return max(0, sc), issues, len(txt)


# ── 글 수집·채점 ───────────────────────────────────────────────
posts = []
for pg in (1, 2):
    try:
        r = requests.get(f"{site}/wp-json/wp/v2/posts",
                         params={"per_page": 50, "page": pg,
                                 "_fields": "id,title,content,link,modified_gmt"},
                         headers={"User-Agent": "Mozilla/5.0 (PickdamBot)"}, timeout=30)
        if not r.ok: break
        chunk = r.json(); posts += chunk
        if len(chunk) < 50: break
    except Exception as e:
        print(f"[check] 목록 실패: {e}"); break

scored = []
for p in posts:
    sc, issues, ln = score_post(p.get("content", {}).get("rendered", ""))
    scored.append({"id": p["id"], "title": strip_tags(p["title"]["rendered"])[:60],
                   "link": p.get("link", ""), "score": sc, "len": ln, "issues": issues})
fails = [x for x in scored if x["score"] < 60]
avg = round(sum(x["score"] for x in scored) / len(scored)) if scored else 0
print(f"[check] {len(scored)}편 채점 — 평균 {avg}점 · 미달 {len(fails)}편")

# ── 자동 수리 (옵트인, 하루 캡) ─────────────────────────────────
repaired, repair_fail = [], []
if AUTO_REPAIR and fails:
    from llm import chat
    from publisher import update_post_content

    RULES = """[반드시 지킬 것 — 기계로 검사합니다]
1. 실전 신호 3개 이상: 자주 나는 실수·실패 시나리오, 조건 분기("벽이 석고보드라면 A, 콘크리트라면 B"),
   순서를 어기면 생기는 문제, 방법·부품 2가지 장단 비교.
   ⚠️ 겪지 않은 1인칭 경험담을 창작하지 말고, 원문에 있는 것("제가 경험했던"류)은 관찰형으로 바꾸세요.
2. 규격·시간·개수 같은 수치는 원문에 있는 것을 살린다(4개 이상이면 좋다). 원문에 없는 금액·요금·절감액은 지어내지 않는다.
3. 금지 문구: 알아보겠습니다/살펴보겠습니다/이번 글에서는/도움이 되셨기를/마무리하겠습니다.
4. 같은 어미 3문장 연속 금지, 10자 이하 짧은 문장 3개 이상.
5. 완충 표현 마무리 문장은 전체의 1/4 이하.
6. 셋 묶음 나열 금지(2개나 4개로).
7. 마지막 문단을 "결론적으로/요약하자면"으로 시작하지 말 것.
8. 이 글만의 정보 이득 1가지(비교표/실패 시나리오/분기표/실측 범위 중 택1).
9. 분량은 원문 이상(최소 1,300자). 소제목(h2/h3) 구조 유지.
10. 광고 자리(<div class="ad-slot">…</div>), 기존 이미지(<figure>·<img>), 링크(<a href>), HTML 주석(<!-- … -->),
    상품 카드 블록은 글자 하나 바꾸지 말고 원래 자리에 그대로 둘 것. 하나라도 빠지면 이 수정은 버려진다.
[출력] 순수 HTML 본문만. 코드블록 금지. <p>로 시작."""

    # 2026-12-07(코드리뷰 P1): 예전에는 화면용 HTML(content.rendered)을 받아 통째로 다시 쓰고 덮었다.
    # 그러면 워드프레스가 화면용으로 바꿔 넣은 태그가 원문으로 굳고, 다시 쓰는 과정에서
    # 상품 카드·제휴 링크·그림·마커(<!--pcard-->·<!--KOKPICK…-->·<!--imgv2-->)가 빠져도 그대로 올라갔다.
    # 이제 ① 원문(content.raw)을 받고 ② 덮기 전 원문을 남기고 ③ 지켜야 할 것이 전부 남았을 때만 올린다.
    from publisher import _auth_header
    _hdr = _auth_header(wp.get("username", ""), wp.get("app_password", ""))

    def _must_keep(html):
        """다시 쓴 글에도 그대로 있어야 하는 조각들."""
        keep = set(re.findall(r'href="(https?://link\.coupang\.com/[^"]+)"', html))
        keep |= set(re.findall(r'<img[^>]+src="([^"]+)"', html))
        keep |= set(m.strip() for m in re.findall(r"<!--(.{1,60}?)(?:-->|\{)", html, flags=re.S))
        return keep

    def _backup(pid, title, raw):
        path = os.path.join("dashboard", "data", "repair_backup.json")
        try:
            b = json.load(open(path, encoding="utf-8"))
        except Exception:
            b = {"_설명": "자동 수리로 덮기 직전의 원문. 최근 5편만 남긴다. 되돌릴 때 이 raw 를 그대로 다시 올린다.", "items": []}
        b["items"] = ([{"id": pid, "title": title, "at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                        "raw": raw}] + [x for x in b.get("items", []) if x.get("id") != pid])[:5]
        json.dump(b, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    for f in fails[:REPAIR_CAP]:
        try:
            r = requests.get(f"{site}/wp-json/wp/v2/posts/{f['id']}", headers=_hdr, timeout=30,
                             params={"context": "edit", "_fields": "content"})
            orig = (r.json().get("content", {}) or {}).get("raw", "") if r.status_code == 200 else ""
            if not orig:
                repair_fail.append(f"{f['title'][:20]}(원문 조회 {r.status_code})")
                continue
            prompt = (f"아래 한국어 블로그 글 HTML을 '가치 있는 실전 글'로 다시 쓰세요. "
                      f"현재 감점 사유: {', '.join(f['issues'][:5])}\n\n{RULES}\n\n[원문]\n{orig}")
            neo = chat(prompt, cfg["llm"], max_tokens=16000, temperature=0.7)
            neo = re.sub(r"^```html?\s*|\s*```$", "", (neo or "").strip())
            nsc, nis, nlen = score_post(neo)
            lost = sorted(k for k in _must_keep(orig) if k not in neo)
            if lost:
                repair_fail.append(f"{f['title'][:20]}(링크·그림·마커 {len(lost)}개 빠짐)")
                print(f"[repair] #{f['id']} 반영 안 함 — 빠진 것: {lost[:3]}")
                continue
            if nsc >= 70 and nlen >= max(1100, int(f["len"] * 0.85)) and neo.lstrip().startswith("<"):
                _backup(f["id"], f["title"], orig)
                if update_post_content(wp, f["id"], neo):
                    repaired.append(f"{f['title'][:24]} {f['score']}→{nsc}점")
                else:
                    repair_fail.append(f"{f['title'][:20]}(업로드)")
            else:
                repair_fail.append(f"{f['title'][:20]}(검증 {nsc}점)")
        except Exception as e:
            repair_fail.append(f"{f['title'][:20]}({str(e)[:30]})")
    print(f"[repair] 수리 {len(repaired)}편 · 실패 {len(repair_fail)}편")

# ── 인박스 검사 2종 (2026-09-05) ────────────────────────────────
# 왜: 두 문제 다 지금까지는 "사람이 사이트를 직접 열어봐야" 알던 것 — 감지는 앱이 한다는
#     셀프서브 원칙에 따라 매일 서버 점검에 포함하고, 결과를 앱 '오늘 할 일'로 흘려보낸다.
#  ① 기본 글 존재: 워드프레스 설치 기본 콘텐츠(Hello world!·Sample Page)가 살아 있으면
#     구글에 색인돼 사이트 품질 신호를 깎는다(2026-09-05 실측 → cleanup.yml 신설 계기).
#  ② imgv2 미적용: 이미지 v2 규격으로 아직 안 바뀐 발행 글. reimage.yml이 실제로 건너뛰는
#     기준과 똑같이 context=edit의 content.raw에서 <!--imgv2--> 마커를 센다(수치 불일치 방지).
IMGV2_MARK = "<!--imgv2-->"
DEFAULT_SLUGS = {"posts": ["hello-world"], "pages": ["sample-page"]}

_H = {"User-Agent": "Mozilla/5.0 (PickdamBot)"}
try:
    from publisher import _auth_header
    if wp.get("username") and wp.get("app_password"):
        _H.update(_auth_header(wp["username"], wp["app_password"]))
except Exception as e:
    print(f"[check] WP 인증 헤더 없음({e}) — 공개 조회로 진행")


def _title_of(item):
    t = item.get("title") or {}
    return strip_tags(t.get("rendered") or t.get("raw") or "")[:40]


# ① 기본 콘텐츠가 아직 공개 중인가
defaults_found = []
for _kind, _slugs in DEFAULT_SLUGS.items():
    for _slug in _slugs:
        try:
            r = requests.get(f"{site}/wp-json/wp/v2/{_kind}", headers=_H,
                             params={"slug": _slug, "status": "publish",
                                     "_fields": "id,title,link"}, timeout=20)
            for it in (r.json() if r.ok else []):
                defaults_found.append({"kind": _kind, "id": it["id"],
                                       "title": _title_of(it), "link": it.get("link", "")})
        except Exception as e:
            print(f"[check] 기본 글 조회 실패 {_kind}/{_slug}: {e}")

# ② 이미지 v2 마커가 없는 발행 글
noimgv2, imgv2_checked = [], 0
try:
    _pg = 1
    while True:
        r = requests.get(f"{site}/wp-json/wp/v2/posts", headers=_H,
                         params={"per_page": 50, "page": _pg, "status": "publish",
                                 "context": "edit", "_fields": "id,title,content"}, timeout=30)
        if not r.ok:
            raise RuntimeError(f"HTTP {r.status_code}")
        batch = r.json()
        for it in batch:
            imgv2_checked += 1
            c = it.get("content") or {}
            if IMGV2_MARK not in (c.get("raw") or c.get("rendered") or ""):
                noimgv2.append({"id": it["id"], "title": _title_of(it)})
        if len(batch) < 50:
            break
        _pg += 1
except Exception as e:
    # context=edit는 인증이 필요하다 — 막히면 위에서 이미 받아둔 rendered 본문으로 근사한다.
    print(f"[check] imgv2 정밀 조회 실패({e}) — rendered 본문으로 대체")
    imgv2_checked = len(posts)
    noimgv2 = [{"id": p["id"], "title": _title_of(p)}
               for p in posts
               if IMGV2_MARK not in ((p.get("content") or {}).get("rendered") or "")]

print(f"[check] 기본 글 잔존 {len(defaults_found)}건 · imgv2 미적용 {len(noimgv2)}/{imgv2_checked}편")

# ── ③ 라인 격리 감시 (2026-09-09) ──────────────────────────────
# 픽담은 쿠팡 커머스 라인이고 원더랜드는 애드센스 라인이다. 두 앱이 같은 코드에서
# 갈라져 나왔고 같은 오리진을 쓰므로, 한쪽 자산이 다른 쪽 글에 섞여 들어가는 사고가
# 실제로 있었다(내부링크 생성기가 원더랜드를 '내 과거 글'로 착각 — clean_foreign_links.py).
# 규약만으로는 설정 한 줄로 무너지므로 매일 눈으로 확인하는 대신 여기서 세어 알린다.
# 세 가지를 본다: ①타 사이트 링크 ②구 도메인 잔재 ③애드센스 코드(픽담은 미신청)
LINE_PATTERNS = {
    "원더랜드 링크": "wontheland.com",
    "구 도메인": "one2k.mycafe24.com",
    "애드센스 코드": "adsbygoogle",
    "빈 광고자리": "[ 광고 자리 ]",
}
line_leaks = []
try:
    for p_ in posts:
        c_ = (p_.get("content") or {}).get("rendered") or ""
        hit = [k for k, pat in LINE_PATTERNS.items() if pat in c_]
        if hit:
            line_leaks.append({"id": p_["id"], "title": _title_of(p_), "kinds": hit})
except Exception as e:
    print(f"[check] 라인 격리 감시 건너뜀: {e}")
print(f"[check] 라인 격리: 오염 {len(line_leaks)}편"
      + (f" → {[x['id'] for x in line_leaks]}" if line_leaks else " (청정)"))



# ── 상품 링크 미등록 글 (2026-09-07) ────────────────────────────
# 픽담 수익은 글별 쿠팡 상품 링크에서 나온다. 제품은 식별됐는데 링크가 아직
# 대장(data/products.json)에 없는 글을 세어 앱 '오늘 할 일'로 흘려보낸다.
# 링크가 없으면 그 글은 아무리 잘 써도 수익이 0이므로, 이건 품질 문제가 아니라 매출 문제다.
link_missing = []
link_cov, link_fill = {}, {}
pending_products = []
try:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import products as _prod
    _arts = [{"title": strip_tags((p.get("title") or {}).get("rendered", "")),
              "slug": (p.get("link") or "").rstrip("/").rsplit("/", 1)[-1]}
             for p in posts]
    link_missing = _prod.missing(_arts)
    link_cov = _prod.coverage(_arts)
    # 링크는 있는데 그 제품 글이 없는 제품 — 앱 '오늘 할 일'이 그대로 읽는다.
    # 앱에서 따로 계산하게 두면 앱이 가진 글 목록(latest.json=오늘치)만 보고
    # 이미 쓴 제품까지 '대기'로 세는 오판이 난다(2026-09-09 실측). 기준은 여기 하나뿐.
    pending_products = [{"key": _p.get("key"), "name": _p.get("name") or _p.get("key"),
                         "search": _p.get("search", "")}
                        for _p in _prod.pending(_arts)]     # 앱 수익 탭의 '링크 커버리지' 분모
    link_fill = _prod.fill_rate()        # 대장 자체의 적재율
except Exception as e:
    print(f"[check] 상품 링크 점검 건너뜀: {e}")
print(f"[check] 상품 링크 미등록 {len(link_missing)}편 · "
      f"커버리지 {link_cov.get('linked', 0)}/{link_cov.get('of', 0)}편 · "
      f"대장 {link_fill.get('have', 0)}/{link_fill.get('of', 0)}종")

# ── ④ 발행 위생 점검 (2026-09-10) ──────────────────────────────
# 왜: 소급 워크플로(대표이미지·요약·이미지 3장·콕픽 블록)는 **실행한 시점까지의 글만** 고친다.
#     그 뒤에 발행된 글이 같은 항목을 빠뜨리면 아무도 모른다 — 실제로 post 90의 요약이
#     소급 실행 직후 발행돼 비어 있었고, 사람이 눈으로 찾아서야 발견했다(2026-09-10).
#     그래서 '한 번 고친 항목'을 매일 다시 세어, 새 글이 규격에서 벗어나면 그날 알린다.
# 요약(excerpt)만 여기서 바로 채운다 — 비어 있을 때만, 본문에서 가져오므로 새 내용이 없고
# 되돌릴 필요가 없다. 나머지(대표이미지·이미지 장수·콕픽 블록)는 생성 비용이 들어
# 자동 실행하지 않고 '오늘 할 일'로 올려 사람이 워크플로를 누르게 한다.
KOKPICK_RE = re.compile(r"<!--KOKPICK\s.*?KOKPICK-->", re.S)
IMG_TARGET = 3
hyg = {"no_excerpt": [], "no_featured": [], "no_kokpick": [], "few_images": [],
       "excerpt_filled": [], "excerpt_bad": [], "no_product_link": [], "of": 0}


# 고지·면책 문구 판별 — '문장 시작'이 아니라 '문장 어디든' 걸리게 한다.
#   2026-09-16: 요약 복구를 돌리면서 문장 '앞부분'만 걸러 「정확성을 위해 검증 과정을
#   거치지만…」(고지 블록의 두 번째 문장)이 #222·#67·#61의 요약으로 그대로 들어갔다.
#   요약은 검색결과·카드·마크토 핀 설명에 그대로 노출되므로 빈 요약보다 나쁘다.
#   그래서 (1) 뽑을 때 걸러내고 (2) 이미 들어가 있으면 '빈 요약'으로 간주해 다시 채운다.
DISCLAIMER_RE = re.compile(
    r"편집부|최종 업데이트|본 콘텐츠|생성형 AI|검증 과정|공식 출처|쿠팡 파트너스|"
    r"일정액의 수수료|법적 책임|정확성을 위해|참고용|이 포스팅은 쿠팡|이 글은 정보 제공")


def _first_sentence(html, limit=150):
    """카드에 쓸 한 문장. 고지 블록(본문 첫 <h2> 이전)은 통째로 버린다."""
    raw = KOKPICK_RE.sub("", html or "")
    m = re.search(r"<h2", raw, re.I)
    if m:
        raw = raw[m.start():]                      # 고지 블록은 첫 h2 앞에만 있다
    raw = re.sub(r"<(table|ul|ol|script|style|figure|blockquote)[\s\S]*?</\1>", " ", raw, flags=re.I)
    raw = re.sub(r"<h[1-6][^>]*>[\s\S]*?</h[1-6]>", " ", raw, flags=re.I)   # 제목이 문장에 붙는 것 방지
    txt = strip_tags(raw)
    parts = [x.strip() for x in re.split(r"(?<=[.!?])\s+", txt) if x.strip()]
    parts = [x for x in parts if not DISCLAIMER_RE.search(x) and 25 <= len(x) <= limit]
    if not parts:
        return ""
    out = parts[0]
    if len(out) < 40 and len(parts) > 1 and len(out) + len(parts[1]) + 1 <= limit:
        out = out + " " + parts[1]
    return out[:limit].strip()


try:
    _hp, _pg = [], 1
    while True:
        r = requests.get(f"{site}/wp-json/wp/v2/posts", headers=_H,
                         params={"per_page": 50, "page": _pg, "status": "publish",
                                 "context": "edit",
                                 "_fields": "id,title,content,excerpt,featured_media,meta,categories,slug"},
                         timeout=30)
        if not r.ok:
            raise RuntimeError(f"HTTP {r.status_code}")
        b = r.json(); _hp += b
        if len(b) < 50:
            break
        _pg += 1
    hyg["of"] = len(_hp)
    for it in _hp:
        pid, ttl = it["id"], _title_of(it)
        raw = (it.get("content") or {}).get("raw") or ""
        if not it.get("featured_media"):
            hyg["no_featured"].append({"id": pid, "title": ttl})
        figs = len(re.findall(r"<figure\b", raw)) or len(re.findall(r"<img\b", raw))
        if figs < IMG_TARGET:
            hyg["few_images"].append({"id": pid, "title": ttl, "n": figs})
        if not (KOKPICK_RE.search(raw) and ((it.get("meta") or {}).get("kokpick") or "").strip()):
            hyg["no_kokpick"].append({"id": pid, "title": ttl})
        # 제휴 링크가 없는 글 = 수수료 구조상 0원. 2026-09-30 실측에서 32편 중 17편이 그랬고
        # 9/17 이후 새 글 10편은 전부였다. 고치려면 사람이 쿠팡에서 링크를 만들어야 하므로
        # 자동으로 못 붙인다 — 대신 매일 세어서 '무엇의 링크가 없는지' 알린다.
        if "link.coupang.com" not in raw:
            hyg["no_product_link"].append({"id": pid, "title": ttl})
        exc = strip_tags((it.get("excerpt") or {}).get("raw") or "").strip()
        if exc and not DISCLAIMER_RE.search(exc):
            continue
        if exc:                                    # 고지문이 요약에 들어가 있던 글
            hyg["excerpt_bad"].append({"id": pid, "title": ttl})
        _rm = ((it.get("meta") or {}).get("rank_math_description") or "").strip()
        text = ("" if DISCLAIMER_RE.search(_rm) else _rm) or _first_sentence(raw)
        if not text:
            hyg["no_excerpt"].append({"id": pid, "title": ttl})
            continue
        try:
            rr = requests.post(f"{site}/wp-json/wp/v2/posts/{pid}", json={"excerpt": text},
                               headers={**_H, "Content-Type": "application/json"}, timeout=30)
            if rr.status_code in (200, 201):
                hyg["excerpt_filled"].append({"id": pid, "title": ttl})
            else:
                hyg["no_excerpt"].append({"id": pid, "title": ttl})
        except Exception as e:
            print(f"[check] 요약 저장 실패 {pid}: {e}")
            hyg["no_excerpt"].append({"id": pid, "title": ttl})
except Exception as e:
    print(f"[check] 발행 위생 점검 건너뜀: {e}")
print(f"[check] 발행 위생 {hyg['of']}편 — 요약 채움 {len(hyg['excerpt_filled'])} · "
      f"요약 없음 {len(hyg['no_excerpt'])} · 고지문 요약 {len(hyg['excerpt_bad'])} · 대표이미지 없음 {len(hyg['no_featured'])} · "
      f"이미지 {IMG_TARGET}장 미만 {len(hyg['few_images'])} · 콕픽 블록 없음 {len(hyg['no_kokpick'])} · 제휴링크 없음 {len(hyg['no_product_link'])}")


# ── ⑤ 검색결과 노출 위생 (2026-09-16) ──────────────────────────
# 왜: 2026-09-16 실측에서 발행 21편 중 **20편의 제목이 구글 검색결과에서 잘리고**
#     있었다(평균 52자, 구글은 한국어 제목을 35자 부근에서 자른다 — 같은 날 SERP에서
#     경쟁 글들이 35~36자에서 '...'로 끊기는 것을 확인). 잘리는 쪽에 우리가 공들인
#     숫자가 있었다(#67 「…위약금 3」에서 절단). rank_math_title은 21편 전부 비어 있었다.
#     또 21편이 전부 카테고리 하나(생활·주방)에 들어 있어 주제 허브가 없었고,
#     브레드크럼 구조화 데이터가 아예 없었다.
# 무엇을: (1) 하위 카테고리 자동 배정 (2) 브레드크럼(마이크로데이터) 주입
#         (3) rank_math_title 비어 있으면 본문 제목에서 28자로 깎아 채움.
# ⚠️ 함정: 이 호스트의 방화벽은 **요청 본문에 `<script`가 들어가면 연결을 끊는다**
#     (2026-09-16 실측: 같은 본문에 `<script type="application/ld+json">`만 붙이면
#     REST POST가 Failed to fetch). 그래서 브레드크럼은 JSON-LD가 아니라
#     **마이크로데이터**로 넣는다 — 구글은 둘 다 읽는다.
SEO_TITLE_MAX = 28
PARENT_CAT_SLUG = "living-kitchen"
SUB_RULES = [
    (r"음식물\s*처리기|음식물처리|탈취필터", "food-waste-disposer"),
    (r"비데|분기밸브|변기", "bidet-bath"),
    (r"문풍지|뽁뽁이|방풍|외풍|단열|틈막이|난방비", "insulation-heating"),
    (r"정수기|필터\s*교체", "water-purifier"),
    (r"이사|포장이사|입주\s*청소|이사청소", "moving-cleaning"),
]
SUB_DEFAULT = "appliance-buying"
# 허브 글은 특정 주제에 속하지 않는다 — 하위 카테고리를 억지로 붙이지 않는다.
HUB_SLUGS = {"guides"}
seo = {"cat_set": [], "bc_added": [], "title_set": [], "desc_set": [], "romaja_slug": [],
       "cp_notice_added": [], "err": []}


def _short_title(long_title, keyword=""):
    head = re.split(r"[,?·]", long_title or "")[0].strip()
    if keyword and keyword not in head:
        head = (keyword + ", " + head).strip(", ")
    if len(head) > SEO_TITLE_MAX:
        head = head[:SEO_TITLE_MAX].rstrip(" ,·-")
    return head


_ROMAJA_MARK = re.compile(r"(eo|eu|ae|oe|ui|yeo|neun|seu|deu|teu|peu|keu|geu|jeu|ss|jj|kk|tt|pp)")
_EN_OK = set("guide build quick queue cost costs price prices people between clean cleaning "
             "replace replacement review reviews season seasonal feature features "
             "used user users value values level levels".split())


def _looks_romanized(slug):
    """영문처럼 보이지만 한국어를 소리 나는 대로 적은 주소인가(2026-09-30 실측 3편)."""
    words = [w for w in (slug or "").split("-") if re.fullmatch(r"[a-z]{3,}", w)]
    if len(words) < 2:
        return False
    return len([w for w in words if w not in _EN_OK and _ROMAJA_MARK.search(w)]) >= 2


_META_SKIP = re.compile(r"편집부|최종 업데이트|본 콘텐츠|생성형 AI|검증 과정|공식 출처|"
                        r"쿠팡 파트너스|일정액의 수수료|법적 책임|정확성을 위해|참고용")


def _desc_from_html(html):
    """검색결과 설명 한 문장. 숫자가 든 문장을 먼저 고른다(비면 랭크매스가
    도입부를 그대로 써서 숫자도 답도 없는 설명이 나간다 — 2026-09-30 실측 4편)."""
    raw = html or ""
    m = re.search(r"<h2", raw, re.I)
    if m:
        raw = raw[m.start():]
    raw = re.sub(r"<(table|ul|ol|script|style|figure|blockquote)[\s\S]*?</\1>", " ", raw, flags=re.I)
    raw = re.sub(r"<h[1-6][^>]*>[\s\S]*?</h[1-6]>", " ", raw, flags=re.I)
    txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", raw)).strip()
    sents = [x.strip() for x in re.split(r"(?<=[.!?])\s+", txt) if x.strip()]
    sents = [x for x in sents if not _META_SKIP.search(x) and 25 <= len(x) <= 120]
    if not sents:
        return ""
    num = [x for x in sents if re.search(r"\d", x)]
    order = num + [x for x in sents if x not in num]
    out = order[0]
    for nxt in order[1:]:
        if len(out) >= 70 or len(out) + 1 + len(nxt) > 120:
            break
        out = out + " " + nxt
    return out


# 쿠팡 파트너스 고지 — 「경제적 이해관계 미표시」는 반려 1위 사유이고 위치 요건이
# **제목 또는 첫 부분**이다(공식 가이드 9/17판). 2026-10-01 실측에서 32편 중
# 첫 부분에 있는 글이 0편이었다. 새 글이 빠뜨리면 다음 날 스스로 메꾼다.
CP_NOTICE_TEXT = "이 게시물은 쿠팡 파트너스 활동의 일환으로, 이에 따른 일정액의 수수료를 제공받습니다."
CP_NOTICE_HTML = ('<p data-cp-notice="top" style="margin:0 0 14px;padding:9px 12px;'
                  'border-left:3px solid #ff6b35;background:#fff6f2;color:#5b5563;'
                  'font-size:13px;line-height:1.6">' + CP_NOTICE_TEXT + '</p>\n')


def _bc_html(site, sub_slug, sub_name, parent_name):
    def it(pos, name, url, cur=False):
        col = "#7c5cff" if cur else "#98a2b3"
        return (f'<span itemprop="itemListElement" itemscope itemtype="https://schema.org/ListItem">'
                f'<a itemprop="item" href="{url}" style="color:{col};text-decoration:none">'
                f'<span itemprop="name">{name}</span></a>'
                f'<meta itemprop="position" content="{pos}"></span>')
    # 하위 카테고리 주소는 **중첩형**이 정규 주소다(실측 2026-09-16:
    # /category/food-waste-disposer/ 도 200을 주지만 canonical은
    # /category/living-kitchen/food-waste-disposer/ 를 가리킨다).
    home = site.rstrip("/") + "/"
    return ('<nav data-bc="1" itemscope itemtype="https://schema.org/BreadcrumbList" '
            'style="font-size:13px;color:#98a2b3;margin:0 0 12px;line-height:1.7">'
            + it(1, "픽담", home) + " › "
            + it(2, parent_name, home + "category/" + PARENT_CAT_SLUG + "/") + " › "
            + it(3, sub_name, home + "category/" + PARENT_CAT_SLUG + "/" + sub_slug + "/", True)
            + "</nav>\n")


try:
    _cr = requests.get(f"{site}/wp-json/wp/v2/categories",
                       params={"per_page": 100, "_fields": "id,name,slug,parent"}, timeout=30)
    cats = {c["slug"]: c for c in (_cr.json() if _cr.ok else [])}
    parent = cats.get(PARENT_CAT_SLUG)
    if not parent:
        raise RuntimeError(f"상위 카테고리 '{PARENT_CAT_SLUG}' 없음")
    subs = {sl: cats[sl] for _rx, sl in SUB_RULES if sl in cats}
    if SUB_DEFAULT in cats:
        subs[SUB_DEFAULT] = cats[SUB_DEFAULT]
    for it_ in _hp:                                   # ④에서 이미 받아둔 발행 글 목록
        pid, ttl = it_["id"], _title_of(it_)
        if (it_.get("slug") or "") in HUB_SLUGS:
            continue
        raw = (it_.get("content") or {}).get("raw") or ""
        meta = it_.get("meta") or {}
        body = {}
        cur_cats = it_.get("categories") or []
        sub = None
        if not any(c in [v["id"] for v in subs.values()] for c in cur_cats):
            slug = SUB_DEFAULT
            for rx, sl in SUB_RULES:
                if re.search(rx, ttl) and sl in subs:
                    slug = sl
                    break
            if slug in subs:
                sub = subs[slug]
                body["categories"] = sorted(set(cur_cats + [parent["id"], sub["id"]]))
                seo["cat_set"].append({"id": pid, "title": ttl, "cat": sub["name"]})
        else:
            sub = next(v for v in subs.values() if v["id"] in cur_cats)
        _new = raw
        if sub and 'data-bc="1"' not in _new:
            _new = _bc_html(site, sub["slug"], sub["name"], parent["name"]) + _new
            seo["bc_added"].append({"id": pid, "title": ttl})
        if 'data-cp-notice="top"' not in _new:
            m_ = re.match(r"([\s\S]*?</nav>\s*)", _new)      # 브레드크럼 바로 다음
            _new = (m_.group(1) + CP_NOTICE_HTML + _new[len(m_.group(1)):]) if m_ else CP_NOTICE_HTML + _new
            seo["cp_notice_added"].append({"id": pid, "title": ttl})
        if _new != raw:
            body["content"] = _new
        _m = {}
        if not (meta.get("rank_math_title") or "").strip():
            st = _short_title(ttl, meta.get("rank_math_focus_keyword") or "")
            if st:
                _m["rank_math_title"] = st
                seo["title_set"].append({"id": pid, "title": st})
        if not (meta.get("rank_math_description") or "").strip():
            dsc = _desc_from_html(raw)
            if dsc:
                _m["rank_math_description"] = dsc
                seo["desc_set"].append({"id": pid, "title": ttl})
        if _m:
            body["meta"] = _m
        if _looks_romanized(it_.get("slug") or ""):
            # 주소를 자동으로 바꾸지는 않는다(301이 남긴 해도 사람이 볼 판단이다).
            seo["romaja_slug"].append({"id": pid, "title": ttl, "slug": it_.get("slug")})
        if body:
            rr = requests.post(f"{site}/wp-json/wp/v2/posts/{pid}", json=body,
                               headers={**_H, "Content-Type": "application/json"}, timeout=30)
            if rr.status_code not in (200, 201):
                seo["err"].append({"id": pid, "status": rr.status_code})
except Exception as e:
    print(f"[check] 검색결과 노출 위생 건너뜀: {e}")
    seo["err"].append({"reason": str(e)})
print(f"[check] 노출 위생 — 카테고리 배정 {len(seo['cat_set'])} · "
      f"브레드크럼 {len(seo['bc_added'])} · 검색제목 {len(seo['title_set'])} · "
      f"검색설명 {len(seo['desc_set'])} · 로마자주소 {len(seo['romaja_slug'])} · "
      f"쿠팡고지 보충 {len(seo['cp_notice_added'])} · 실패 {len(seo['err'])}")


# ── 결과 저장 + 텔레그램 ───────────────────────────────────────
# ── ⑥ 사이트맵 누락 검사 (2026-10-02 신설, 같은 날 판정 기준 정정) ──
# 실측 계기: post-sitemap.xml 이 16 URL 에서 23일간 멈춰 있었고, 9/10 이후 발행한 18편이
#   사이트맵에 아예 없었다(구글이 #325를 'URL is unknown'으로 본 이유).
# ⚠️ 첫 진단에서 "lastmod 가 전부 동일하다 → 캐시본"이라고 썼는데 틀렸다. 2건만 보고
#   단정한 것이고, 실제로는 15가지 값으로 제각각이었다. 캐시라는 결론 자체는 맞았지만
#   근거가 틀렸으므로 판정 기준을 바꾼다. 실제 결정적 증거는 두 가지였다:
#     ① 발행 글 수와 사이트맵 URL 수가 어긋난다
#     ② 사이트맵에 이미 비공개/404 가 된 URL(#164)이 남아 있다 ← 라이브 생성이면 불가능
#   ③ 보조 신호: 글을 방금 수정했는데 사이트맵 최대 lastmod 가 그보다 과거다
# 조치는 사람만 할 수 있다 — Rank Math 사이트맵 설정의 '값을 실제로 바꿔서' 저장해야
#   캐시가 무효화된다(값 변경 없는 저장·transients 제거·고유주소 저장·슈퍼캐시 삭제는
#   2026-10-02 실측에서 전부 효과가 없었다).
sitemap = {"checked": False}
try:
    _sm_url = f"{site}/post-sitemap.xml"
    _r = requests.get(_sm_url, headers=_H, timeout=20)
    if _r.ok and "<urlset" in _r.text:
        _locs = re.findall(r"<loc>(.*?)</loc>", _r.text)
        _lms = re.findall(r"<lastmod>(.*?)</lastmod>", _r.text)
        _sm_slugs = {u.rstrip("/").rsplit("/", 1)[-1] for u in _locs}
        _missing = []
        # 방금 발행한 글은 사이트맵이 아직 못 따라잡은 게 정상이라 뺀다
        # (10/2 실측: 발행 2분 뒤 점검이 돌아 1편을 '누락'으로 잡았다 — 오탐).
        _fresh_cut = (datetime.datetime.utcnow()
                      - datetime.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S")
        for _p in posts:
            _lnk = _p.get("link") or ""
            if not _lnk:
                continue
            if (_p.get("modified_gmt") or "") > _fresh_cut:
                continue
            if _lnk.rstrip("/").rsplit("/", 1)[-1] not in _sm_slugs:
                _missing.append({"id": _p["id"], "title": _title_of(_p)})
        # 유령 URL: 사이트맵에 있는데 공개 글 목록에 없는 주소(비공개·삭제된 글).
        # 라이브 생성이면 나올 수 없으므로 '캐시본 서빙'의 결정적 증거다.
        _live = {(p.get("link") or "").rstrip("/") for p in posts}
        _ghost = [u for u in _locs
                  if u.rstrip("/") not in _live and u.rstrip("/") != site.rstrip("/")]
        # 보조 신호: 방금 고친 글보다 사이트맵이 과거를 가리키는가
        _mod_max = max([(p.get("modified_gmt") or "") for p in posts] or [""])
        _sm_max = max(_lms) if _lms else ""
        _stale = bool(_sm_max and _mod_max and _sm_max[:19] < _mod_max[:19])
        # 판정 기준 재조정(2026-10-04 실측). 10/2에 오탐을 줄이려고 '3편 이상'으로
        # 올렸더니 10/3~10/4에 2편이 빠진 진짜 캐시 고정을 놓쳤다(경보 안 울림).
        # 갓 발행한 글은 이미 위에서 제외했으므로, 남은 누락 1편도 실제 누락이다.
        # 오탐 방지는 '3시간 창'이 맡고, 여기서는 1편부터 의심한다.
        _cached = bool(_ghost) or (len(_missing) >= 1 and _stale)
        sitemap = {"checked": True, "urls": len(_locs), "posts": len(posts),
                   "missing_n": len(_missing), "missing": _missing[:20],
                   "ghost_urls": _ghost[:10], "cached_suspect": _cached,
                   "lastmod_max": _sm_max, "post_modified_max": _mod_max}
        print(f"[sitemap] URL {len(_locs)}개 · 발행 {len(posts)}편 · 누락 {len(_missing)}편"
              f" · 유령 {len(_ghost)}건"
              f"{' · 캐시본 서빙 의심' if _cached else ''}")
    else:
        sitemap = {"checked": False, "err": f"HTTP {_r.status_code}"}
        print(f"[sitemap] 조회 실패 HTTP {_r.status_code}")
except Exception as e:
    sitemap = {"checked": False, "err": str(e)[:80]}
    print(f"[sitemap] 건너뜀: {e}")

out = {"at": datetime.datetime.now().isoformat()[:19], "n": len(scored), "avg": avg,
       "fails": [{k: x[k] for k in ("id", "title", "score", "issues")} for x in fails],
       "auto_repair": AUTO_REPAIR, "repaired": repaired, "repair_fail": repair_fail,
       "defaults": defaults_found,
       "noimgv2": {"n": len(noimgv2), "of": imgv2_checked, "posts": noimgv2[:20]},
       "link_missing": {"n": len(link_missing), "posts": link_missing[:20]},
       "link_coverage": link_cov, "link_fill": link_fill,
       "pending_products": pending_products,
       "line_leaks": {"n": len(line_leaks), "posts": line_leaks[:20]},
       "hygiene": hyg, "seo": seo, "sitemap": sitemap}
os.makedirs("dashboard/data", exist_ok=True)
json.dump(out, open("dashboard/data/site_check.json", "w", encoding="utf-8"),
          ensure_ascii=False, indent=1)

try:
    import notify
    idx_line, ghost_line = "", ""
    try:
        idx = json.load(open("dashboard/data/index_status.json", encoding="utf-8"))
        pn = len([r for r in idx["results"] if r["url"] != idx["site"] + "/"])
        pp = len([r for r in idx["results"] if r["verdict"] == "PASS" and r["url"] != idx["site"] + "/"])
        idx_line = f"\n🚦 구글 색인 {pp}/{pn}편"
        ghosts = idx.get("ghosts") or []
        if ghosts:
            ghost_line = (f"\n👻 삭제 글 검색 잔재 {len(ghosts)}건 — SC 삭제 도구에서 제거하세요\n"
                          "https://search.google.com/search-console/removals")
    except Exception:
        pass
    # 2026-09-01부터 '무소식 = 정상'도 매일 한 줄로 알린다 — 앱을 안 열어도 아는 상태가 제품의 약속.
    msg = (f"📋 <b>픽토 아침 점검</b>\n"
           f"글 {len(scored)}편 · 평균 {avg}점 · 미달 {len(fails)}편{idx_line}{ghost_line}")
    if defaults_found:
        msg += (f"\n🧹 워드프레스 기본 글 {len(defaults_found)}건이 아직 공개 중 "
                f"({' · '.join(d['title'] for d in defaults_found[:2])}) — 앱 유지관리 > 기본 콘텐츠 정리")
    if noimgv2:
        msg += f"\n🖼️ 이미지 v2 미적용 {len(noimgv2)}/{imgv2_checked}편 — 앱 유지관리 > 이미지 재교체"
    if link_missing:
        _ps = " · ".join(sorted({x["product"] for x in link_missing})[:3])
        msg += (f"\n🔗 쿠팡 링크 없는 글 {len(link_missing)}편 ({_ps}) — 이 글들은 수익 0원입니다. "
                f"앱 픽 탭 > 상품에서 등록하세요")
    if sitemap.get("checked") and (sitemap.get("missing_n") or sitemap.get("ghost_urls")):
        msg += (f"\n🗺️ <b>사이트맵에 빠진 글 {sitemap.get('missing_n', 0)}편</b>"
                f"(사이트맵 {sitemap['urls']}개 / 발행 {sitemap['posts']}편)")
        if sitemap.get("ghost_urls"):
            msg += f" · 이미 내린 글 {len(sitemap['ghost_urls'])}건이 아직 남아 있습니다"
        if sitemap.get("cached_suspect"):
            msg += ("\n→ 캐시본이 서빙되는 상태입니다. Rank Math SEO > 사이트맵 설정에서 "
                    "<b>값을 실제로 하나 바꿔</b> [변경사항 저장] 하세요. 값 변경 없는 저장·"
                    "transients 제거·고유주소 저장·슈퍼캐시 삭제는 2026-10-02 실측에서 "
                    "효과가 없었습니다.")
        else:
            msg += " — 색인이 안 되는 직접 원인입니다."
    if line_leaks:
        _kinds = sorted({k for x in line_leaks for k in x["kinds"]})
        msg += (f"\n🚨 라인 격리 위반 {len(line_leaks)}편 ({' · '.join(_kinds)}) — "
                f"픽담(쿠팡) 글에 다른 라인 자산이 섞였습니다. 글 ID {[x['id'] for x in line_leaks][:5]}")
    if repaired: msg += "\n🔧 자동 수리: " + " / ".join(repaired[:3])
    if repair_fail: msg += "\n⚠️ 수리 실패: " + " / ".join(repair_fail[:3])
    if fails and not AUTO_REPAIR: msg += "\n앱에서 '한 번에 고치기'를 실행하세요 (또는 자동 수리를 켜세요)"
    if not (fails or repaired or repair_fail or defaults_found or noimgv2
            or link_missing or sitemap.get("missing_n") or sitemap.get("ghost_urls")):
        msg += "\n✅ 이상 없음"
    notify.send(cfg, msg)
except Exception as e:
    print(f"[notify] 건너뜀: {e}")
