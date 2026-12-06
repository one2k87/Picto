"""
images.py - 글에 들어갈 이미지를 '자동 생성'.

제공자(config.images.provider):
  - "free"     : (권장·무료) 무료 스톡 사진 시도 → 실패 시 코드 썸네일. 비용 0.
  - "stock"    : 무료 스톡 사진만(Pexels/Unsplash). 키 필요(무료 발급).
  - "thumbnail": 코드로 제목 썸네일 생성만. 키 불필요, 항상 성공, 완전 무료.
  - "openai"   : OpenAI 이미지(gpt-image-1). OPENAI 키 필요(유료).
  - "gemini"   : Google Imagen. Gemini 키(이미지 모델 권한) 필요(유료).
  - "none"     : 생성 안 함 → generator가 자리 표시(placeholder)로 대체.

생성된 PNG는 out_dir에 저장하고, 상황에 맞게:
  - WordPress 게시 시: 미디어로 업로드해 URL 사용(publisher.upload_media)
  - 그 외: base64 data URI로 본문에 인라인 삽입(복붙/미리보기에서 바로 보임)
실패해도 파이프라인이 멈추지 않도록 항상 안전하게 None을 반환한다.
"""

import os
import re
import time
import base64


# ── 스타일 프리셋 4종 (2026-09-04 품질 개편) ─────────────────────────
# 옛 방식(모든 이미지 = 납작한 도해 1종)이 저퀄 원인. 글 내용에 맞는 스타일을
# LLM([[IMG:스타일|묘사]] 마커) 또는 휴리스틱으로 고르고, 스타일별 고품질 프롬프트를 쓴다.
# 텍스트 정책: 짧은 한글 라벨 허용 + 생성 후 자동 검수(_check_text)로 깨짐 시 무텍스트 재생성.
STYLE_PRESETS = {
    "photo": (   # 실사 사진 — 생활 장면·공간·작업 모습
        "Ultra-realistic editorial photograph for a Korean lifestyle blog. "
        "Full-frame camera look, 50mm lens at f/2.8, soft natural window light, "
        "shallow depth of field, true-to-life colors and material textures, and the small "
        "imperfections of a real, lived-in ordinary Korean home so it reads as a genuine photo. "
        "If hands appear they look natural; never show a person's face. "
        "No watermark, no brand logos."),
    "object": (  # 정물/제품 — 특정 도구·재료·제품 클로즈업
        "Minimal studio still-life photograph: one hero object centered on a clean neutral "
        "backdrop with a soft gradient, professional softbox lighting, crisp focus, fine detail, "
        "a gentle grounded shadow — premium magazine product-page quality. "
        "No watermark, no brand logos."),
    "diagram": ( # 도해 — 구조·과정·원리·비교
        "Premium isometric infographic-style 3D illustration that explains the concept at a "
        "glance: rounded friendly shapes, a cohesive 3-color palette, soft shadows, clear visual "
        "hierarchy and generous white space — modern tech-blog quality, not a flat clipart. "
        "No watermark, no brand logos."),
    "illust": (  # 일러스트 — 감성·비유·주의 환기
        "Warm editorial illustration in a hand-drawn style with subtle paper grain, muted cozy "
        "color palette, charming friendly mood like a Korean lifestyle magazine spot illustration, "
        "thoughtful composition with breathing room. "
        "No watermark, no brand logos."),
}
_STYLE_ALIASES = {
    "photo": "photo", "실사": "photo", "사진": "photo",
    "object": "object", "정물": "object", "제품": "object",
    "diagram": "diagram", "도해": "diagram", "인포": "diagram",
    "illust": "illust", "일러스트": "illust", "카툰": "illust", "cartoon": "illust",
}


def parse_marker(desc):
    """'스타일|묘사' 형식이면 (style, 묘사), 아니면 (None, 원문)."""
    d = str(desc or "").strip()
    if "|" in d:
        tag, rest = d.split("|", 1)
        s = _STYLE_ALIASES.get(tag.strip().lower())
        if s:
            return s, rest.strip()
    return None, d


def pick_style(desc, category=""):
    """마커가 없을 때의 휴리스틱 — 설명 텍스트로 어울리는 스타일 추정."""
    t = f"{category} {desc}"
    if any(k in t for k in ("구조", "원리", "단계", "과정", "순서", "비교", "흐름", "배치도")):
        return "diagram"
    if any(k in t for k in ("도구", "제품", "재료", "기기", "공구", "클로즈업", "부품")):
        return "object"
    if any(k in t for k in ("느낌", "분위기", "비유", "캐릭터", "주의", "경고")):
        return "illust"
    return "photo"   # 기본은 실사 — 블로그 체감 퀄리티가 가장 높다


def cf_safe_style(style):
    """Cloudflare FLUX 로 그릴 때 안전한 스타일로 바꾼다.

    2026-11-13 실측: 교체 실행에서 `diagram`(인포그래픽) 프리셋이 뽑히자 FLUX 가
    말풍선과 주석을 가득 그렸고, **한글을 못 써서 전부 깨진 글자**가 됐다.
    인포그래픽은 본질적으로 글자가 있어야 성립하는 형식이라, 글자를 금지하면
    빈 말풍선이 되고 허용하면 깨진다 — **CF 에서는 이 스타일을 쓰지 않는다.**
    (프롬프트에 'NO TEXT' 를 넣어도 형식 자체가 글자를 유도해 이기지 못한다.)
    """
    return "illust" if style == "diagram" else style


NO_TEXT_RULE = (
    "TEXT POLICY — ABSOLUTE: render NO written characters anywhere in the image. "
    "No signs, no shop signage, no posters, no banners, no labels, no packaging text, "
    "no screen or UI text, no handwriting, no numbers. Choose a composition that needs none; "
    "leave such surfaces blank. This rule overrides every other instruction.")
LIGHT_TEXT_RULE = (
    "TEXT POLICY: written text is optional and must be minimal — at most one short "
    "Korean label or sign (a few words), rendered large, straight, and perfectly legible. "
    "Never dense paragraphs, receipts, or screens full of writing. "
    "If the text would not be clearly legible, omit it entirely.")


def build_prompt(desc, category, style=None, no_text=False):
    """스타일 프리셋 + 구체 묘사 결합. (구 config.images.style 문자열은 폐기 — 저퀄 원인)
    2026-09-05 강화: '글과 무관한 이미지' 재발 방지 — 묘사를 문자 그대로, 소재 중심으로 그리게 강제."""
    key = style if style in STYLE_PRESETS else pick_style(desc, category)
    subject = (f"Depict this exact subject, literally and specifically: {desc}. "
               "The described subject must be the unmistakable focus of the frame. "
               "Do NOT add unrelated scenery, random people, or generic stock-photo filler; "
               "every element in the image must clearly belong to this subject and to the article's topic. "
               f"Context: an image for a Korean blog post about {category or 'daily life and home'}. "
               # 텍스트 정책(2026-11-13 v3): **글자를 아예 금지**하는 길을 연다.
               # 왜: Cloudflare FLUX 는 한글을 쓰지 못한다. 짧은 라벨을 허용했더니 간판·표지판에
               # 깨진 글자가 박힌 채 3편 9장이 라이브로 나갔다(마크토 제보 2026-11-13, 실물 확인).
               # 생성 후 검수(_check_text)에만 기대지 않고 **프롬프트에서 원천 차단**한다
               # (캐스토 54d0e18 과 같은 방식: 글자가 보이는 장면 자체를 빼게 한다).
               + (NO_TEXT_RULE if no_text else LIGHT_TEXT_RULE))
    return f"{STYLE_PRESETS[key]} {subject}"


# 검수 실패 시 재생성에 덧붙이는 무텍스트 강제문
# 2회차 재생성용 — 같은 구도로 다시 그리면 같은 자리에 같은 글자가 또 들어간다.
REFRAME_RETRY = (" Also change the composition entirely: different camera angle, "
                 "different crop and arrangement from the previous attempt. "
                 "No signage, no labels, no packaging text, no UI text.")
NO_TEXT_RETRY = (" STRICT OVERRIDE: render absolutely NO written characters of any kind — "
                 "no text, letters, numbers, labels, signs, or handwriting; use blank surfaces instead.")


def _check_text(img_bytes, cfg):
    """자동 확대검수 — 생성 이미지 속 글자를 비전 모델이 읽고 깨짐 판정.
    반환: 'none'(글자 없음)/'ok'(정상)/'broken'(깨짐). 검사 자체가 실패하면 None(통과 처리)."""
    try:
        import base64 as _b64
        import requests as _rq
        url = ("https://generativelanguage.googleapis.com/v1beta/models/"
               "gemini-2.5-flash:generateContent")
        body = {"contents": [{"parts": [
            {"inline_data": {"mime_type": "image/png",
                             "data": _b64.b64encode(img_bytes).decode()}},
            {"text": "이미지 안의 글자를 검수한다. 글자(한글·영문·숫자)가 있으면 전부 읽어라. "
                     "왜곡·오탈자·비문·존재하지 않는 글자꼴로 깨져 보이면 broken=true. "
                     '순수 JSON만: {"has_text":true,"broken":false,"read":"…"}'}]}],
            "generationConfig": {"maxOutputTokens": 250, "temperature": 0}}
        # 검수 키: 유료 키가 있으면 그쪽을 먼저 쓴다.
        # 2026-11-13 실측 — 무료 키로 429 가 나면서 응답에 candidates 가 없었고,
        # except 로 떨어져 **"통과 처리"** 됐다. 그래서 깨진 글자가 그대로 발행됐다.
        # 검수가 죽은 줄 모르고 지나가는 게 가장 위험하므로 로그를 ::warning:: 으로 올린다.
        _key = (cfg.get("check_api_key") or cfg.get("api_key_paid") or cfg.get("api_key", ""))
        r = _rq.post(url, json=body, timeout=60,
                     headers={"x-goog-api-key": _key, "Content-Type": "application/json"})
        _j = r.json()
        if "candidates" not in _j:
            raise RuntimeError(f"HTTP {r.status_code} / {str(_j)[:120]}")
        t = _j["candidates"][0]["content"]["parts"][0]["text"]
        import json as _js
        import re as _re
        # 2026-11-20: 모델이 JSON 이 아닌 문장을 돌려주면 search() 가 None 이라
        # .group 에서 터지고 '검수 동작 안 함(통과 처리)' 로 조용히 넘어갔다(11/20 실측).
        _m = _re.search(r"\{.*\}", t, _re.S)
        if not _m:
            raise RuntimeError(f"JSON 아님: {t[:100]}")
        j = _js.loads(_m.group(0))
        if not j.get("has_text"):
            return "none"
        return "broken" if j.get("broken") else "ok"
    except Exception as e:
        print(f"::warning::[images] 글자 검수가 동작하지 않았습니다(통과 처리) — {e}")
        return None


def generate_image(desc, cfg_images, out_dir, idx=0, category="", title=""):
    """desc(한국어 설명)로 이미지 1장 생성 → 저장 경로 반환(실패 시 None)."""
    cfg_images = cfg_images or {}
    provider = cfg_images.get("provider", "none")
    if provider in ("none", None, ""):
        return None
    size = cfg_images.get("size", "1024x1024")

    # 스타일 결정: [[IMG:스타일|묘사]] 마커 우선, 없으면 휴리스틱
    style, desc = parse_marker(desc)
    if not style:
        style = pick_style(desc, category)
    globals()["LAST_STYLE"] = style
    globals()["LAST_DESC"] = desc
    globals()["LAST_SOURCE"] = ""            # 최종 그림을 누가 그렸나(집계용). _gemini() 가 성공하면 'gemini'

    data = None
    global LAST_KIND
    LAST_KIND = "photo"
    if provider == "free":
        # 2026-11-09 순서 변경 (famto 지시, 사용자 승인: "최대한 무료").
        #   Pexels 실사 → Cloudflare FLUX → 코드 썸네일 → (허용 시에만) Gemini
        # 왜 바꿨나: 키 분배 뒤 Gemini 이미지는 **유료 키가 먼저**라 장당 돈이 나간다.
        # 그 전까지는 무료 등급이 429 로 막혀 공짜였지만, 그건 절약이 아니라 실패였다
        # (실측: 11/9 실행에서 이미지 3장이 전부 429 → 코드 썸네일로 대체).
        # 이제 무료 경로를 먼저 세우고, Gemini 는 IMAGE_ALLOW_PAID=1 일 때만 쓴다.
        # 2026-11-20 되돌림 (사용자 지시: "픽담 사진들 아주 엉망이네 전부 체크해서 바꿔줘").
        # 실측 근거: 11/10 CF 전환 뒤 발행한 8편(#718~#832) 24장을 전수로 눈으로 확인했더니
        #   · 상품과 무관한 그림 10장 (쌀통 요청에 갈색 달걀, 직수정수기 요청에 빈 받침대)
        #   · 한글이 깨진 일러스트 4장 ("무잠액쿼"·"레시우"·"ALI")
        #   · CF 도 실패해 글자만 남은 코드 썸네일 10장  — 전부 불량이었다.
        # #705 이하 37편 127장(Gemini 시절)은 대체로 멀쩡했다. 즉 무료로 바꾼 것이 원인이다.
        # 못 쓰는 그림은 절약이 아니라 손실이므로 CF 를 기본 경로에서 뺀다.
        #   Pexels 실사 → Gemini → 코드 썸네일.
        # CF 를 다시 쓰고 싶으면 IMAGE_USE_CF=1 로만 되살아난다(기본 꺼짐).
        use_cf = str(cfg_images.get("use_cf")
                     or os.getenv("IMAGE_USE_CF", "")).strip().lower() in ("1", "true", "yes")
        data = _stock(desc, category, cfg_images, size)      # ① 무료 실사(출처 표기 포함)
        if not data and use_cf and _cf_ready(cfg_images):    # ②(기본 꺼짐) 무료 AI
            data = _cloudflare(build_prompt(desc, category, cf_safe_style(style), no_text=True), cfg_images, size)
            if data:
                LAST_KIND = "ai"
        if not data and cfg_images.get("api_key") and _paid_allowed(cfg_images):   # ② Gemini — 키는 LLM 유료 키 재사용
            data = _gemini(build_prompt(desc, category, style), cfg_images)
            if data:
                LAST_KIND = "ai"
        if not data:                                         # ③ 마지막 보루
            data = _thumbnail(title or desc, category, size)
    elif provider in ("stock", "pexels", "unsplash"):
        data = _stock(desc, category, cfg_images, size)
    elif provider in ("thumbnail", "thumb", "code"):
        data = _thumbnail(title or desc, category, size)
    elif provider == "openai":
        data = _openai(build_prompt(desc, category, style), cfg_images, size)
    elif provider in ("gemini", "imagen", "google"):
        # provider 를 직접 gemini 로 지정한 경우는 '의도한 유료'로 본다.
        data = _gemini(build_prompt(desc, category, style), cfg_images)
        if data: LAST_KIND = "ai"
    elif provider in ("cloudflare", "cf", "flux"):
        data = _cloudflare(build_prompt(desc, category, cf_safe_style(style), no_text=True), cfg_images, size)
        if data: LAST_KIND = "ai"
    # 자동 확대검수: AI 생성 이미지 속 글자가 깨졌으면 다시 만든다.
    #
    # 2026-10-13 수정 (스크립토 2026-09-16 제보, 커밋 3ef1dd6 패턴).
    # 옛 코드에는 구멍이 둘 있었다 — 같은 계보라 픽토에도 그대로 있었다:
    #   ① 재생성 결과를 **다시 검수하지 않고** 바로 채택했다. 두 번째도 깨져 있으면
    #      깨진 채로 발행된다.
    #   ② 재생성 자체가 실패하면(d2 falsy) else 가 없어 **깨진 원본을 그대로** 썼다.
    # 그래서: 통과할 때까지 최대 2회 대체하고 매번 재검수한다. 2회차는 구도 자체를
    # 바꾸게 한다. 끝내 깨지면 **이미지를 넣지 않는다** — 깨진 글자가 박힌 그림은
    # 없는 것만 못하고, 호출부는 None 을 이미 정상 경로로 처리한다.
    if data and LAST_KIND == "ai":
        v = _check_text(data, cfg_images)
        for _try in (1, 2):
            if v != "broken":
                break
            extra = NO_TEXT_RETRY if _try == 1 else (NO_TEXT_RETRY + REFRAME_RETRY)
            print(f"[images] 🔍 글자 깨짐 감지 → 재생성 {_try}/2"
                  + (" (구도 변경)" if _try == 2 else ""))
            # 2026-11-20: 재생성도 CF 를 먼저 쓰던 것을 멈춘다. 깨진 글자를 CF 로 다시
            # 그리면 또 깨진 글자가 나온다(11/13~11/19 재발 3회). 바로 Gemini 로 간다.
            _p2 = build_prompt(desc, category, cf_safe_style(style), no_text=True) + extra
            d2 = (_gemini(_p2, cfg_images)
                  if (cfg_images.get("api_key") and _paid_allowed(cfg_images)) else None)
            if not d2:
                print("[images]    재생성 실패 — 다음 시도")
                continue
            v2 = _check_text(d2, cfg_images)      # 재생성본도 반드시 다시 검수한다
            if v2 != "broken":
                data, v = d2, v2
                break
            v = "broken"
        if v == "broken":
            print("[images] ✖ 2회 재생성 뒤에도 글자가 깨짐 — 이미지를 넣지 않습니다")
            data = None

    if not data:
        globals()["LAST_ERR"] = globals().get("LAST_ERR") or f"provider '{provider}' 결과 없음(스톡 키·Pillow 확인)"
        return None

    # 사용량/비용 집계.
    # 2026-12-07(코드리뷰 P0): 예전에는 provider 이름만 보고 셌다. provider 가 'free' 여도 실제로는
    # 유료 키로 Gemini 를 불렀고(재생성 포함), 그게 전부 '무료'로 잡혀 비용이 가려졌다.
    # 이제 Gemini 는 그려질 때마다 _gemini() 안에서 유료로 세고, 여기서는 나머지만 센다.
    try:
        import monitor
        if globals().get("LAST_SOURCE") == "gemini":
            pass                                   # Gemini — 이미 _gemini() 에서 셌다
        else:
            monitor.bump_image(paid=(provider == "openai"))
    except Exception:
        pass

    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"img_{int(time.time()*1000)}_{idx}.png")
    with open(path, "wb") as f:
        f.write(data)
    return path


# ── Cloudflare Workers AI (FLUX.1 schnell) — 무료 AI 이미지 ────────
# 2026-11-09 famto 지시(사용자 승인): "최대한 무료". Gemini 이미지는 키 분배 뒤
# 유료 키가 먼저라 장당 돈이 나간다. 무료 축을 둘 둔다 — Pexels 실사와 이 FLUX.
# 계정당 하루 10,000 뉴런(00:00 UTC 리셋), 1024² 4스텝 ≈58~173뉴런.
# 구현은 Scripto images.py 의 _cf_ready/_cloudflare 를 가져와 맞춘 것이다.
def _cf_ready(cfg):
    return bool((cfg.get("cf_account_id") or os.getenv("CF_ACCOUNT_ID"))
                and (cfg.get("cf_api_token") or os.getenv("CF_API_TOKEN")))


def _fit(img_bytes, size):
    """정사각 생성물을 블로그 규격(기본 1200x675)으로 중앙 크롭·확대."""
    try:
        from PIL import Image
        import io as _io
        w, h = (int(x) for x in str(size or "1200x675").lower().split("x"))
        im = Image.open(_io.BytesIO(img_bytes)).convert("RGB")
        sc = max(w / im.width, h / im.height)
        im = im.resize((round(im.width * sc), round(im.height * sc)), Image.LANCZOS)
        l, t = (im.width - w) // 2, (im.height - h) // 2
        out = _io.BytesIO()
        im.crop((l, t, l + w, t + h)).save(out, "PNG", optimize=True)
        return out.getvalue()
    except Exception as e:
        print(f"[images] 크기 맞춤 생략: {e}")
        return img_bytes


def _cloudflare(prompt, cfg, size=None):
    """Cloudflare Workers AI — FLUX.1 schnell. 키가 없으면 호출 자체를 안 한다."""
    try:
        import base64 as _b64m
        import requests as _rq
        acc = cfg.get("cf_account_id") or os.getenv("CF_ACCOUNT_ID")
        tok = cfg.get("cf_api_token") or os.getenv("CF_API_TOKEN")
        model = (cfg.get("cf_model") or os.getenv("CF_IMAGE_MODEL")
                 or "@cf/black-forest-labs/flux-1-schnell")
        r = _rq.post(f"https://api.cloudflare.com/client/v4/accounts/{acc}/ai/run/{model}",
                     headers={"Authorization": f"Bearer {tok}"},
                     json={"prompt": prompt[:2048], "steps": 4}, timeout=120)
        if r.status_code != 200:
            globals()["LAST_ERR"] = f"cloudflare HTTP {r.status_code}: {r.text[:150]}"
            print(f"[images] {globals()['LAST_ERR']}")
            return None
        if r.headers.get("content-type", "").startswith("image/"):
            raw = r.content
        else:
            b64 = ((r.json() or {}).get("result") or {}).get("image")
            if not b64:
                print("[images] cloudflare 응답에 이미지 없음")
                return None
            raw = _b64m.b64decode(b64)
        print("[images] Cloudflare FLUX 생성 성공(무료)")
        return _fit(raw, size)
    except Exception as e:
        globals()["LAST_ERR"] = f"cloudflare 예외: {str(e)[:150]}"
        print(f"[images] cloudflare 생성 실패: {e}")
    return None


# ── 무료 스톡 사진 (Pexels / Unsplash) ─────────────────────────────
_STOCK_KW = {
    "금융": "finance money savings", "재테크": "finance investment savings",
    "건강": "health wellness lifestyle", "생활": "daily life home",
    "경제": "economy business chart", "IT": "technology laptop office",
    "부동산": "real estate house", "대출": "money loan finance",
    "보험": "insurance protection", "투자": "investment stock market",
    "다이어트": "diet healthy food", "여행": "travel trip",
    "인테리어": "home interior renovation", "수리": "home repair tools",
    "시공": "home improvement work", "집": "house interior",
    "요리": "cooking kitchen", "육아": "parenting baby", "반려": "pet dog cat",
}


def _stock_query(desc, category):
    """한국어 desc/카테고리 → 스톡 검색용 영어 키워드.
    매칭이 없으면 None — 주제와 무관한 사진(옛 'business abstract')은 심사관에게
    '내용과 이미지 불일치' 신호라, 차라리 중립 썸네일로 폴백한다(2026-09-01)."""
    text = f"{category} {desc}"
    for k, v in _STOCK_KW.items():
        if k in text:
            return v
    return None


def _http_get(url, headers=None, params=None, timeout=15):
    import requests
    return requests.get(url, headers=headers or {}, params=params or {}, timeout=timeout)


# Pexels API 약관: 쓴 사진마다 **작가 이름과 사진 페이지 링크**, 그리고
# "Photos provided by Pexels" 를 보이게 둬야 한다. 바이트만 받아 오면 그 정보가
# 사라지므로 여기서 같이 들고 나온다(2026-11-09 famto 지시 ③).
LAST_ATTRIB = None          # {"src":"pexels","author":str,"url":str} | None


def _stock(desc, category, cfg, size):
    """무료 스톡 사진 1장의 바이트를 반환(실패 시 None). 출처는 LAST_ATTRIB 에."""
    globals()["LAST_ATTRIB"] = None
    query = _stock_query(desc, category)
    if not query:          # 주제 매칭 실패 → 무관한 사진 대신 썸네일 폴백에 맡긴다
        return None
    pexels = cfg.get("pexels_key") or os.getenv("PEXELS_API_KEY")
    unsplash = cfg.get("unsplash_key") or os.getenv("UNSPLASH_ACCESS_KEY")
    try:
        if pexels:
            r = _http_get("https://api.pexels.com/v1/search",
                          headers={"Authorization": pexels},
                          params={"query": query, "per_page": 1, "orientation": "landscape"})
            if r.status_code == 200:
                photos = r.json().get("photos", [])
                if photos:
                    p0 = photos[0]
                    src = p0["src"].get("large") or p0["src"].get("original")
                    img = _http_get(src)
                    if img.status_code == 200:
                        globals()["LAST_ATTRIB"] = {
                            "src": "pexels",
                            "author": str(p0.get("photographer") or "")[:60],
                            "url": str(p0.get("url") or ""),
                        }
                        print(f"[images] 무료 스톡(Pexels) 사용: {query}"
                              f" · 작가 {globals()['LAST_ATTRIB']['author']}")
                        return _fit(img.content, size)
            else:
                print(f"[images] Pexels 응답 {r.status_code}")
        if unsplash:
            r = _http_get("https://api.unsplash.com/search/photos",
                          headers={"Authorization": f"Client-ID {unsplash}"},
                          params={"query": query, "per_page": 1, "orientation": "landscape"})
            if r.status_code == 200:
                res = r.json().get("results", [])
                if res:
                    r0 = res[0]
                    src = r0["urls"].get("regular")
                    img = _http_get(src)
                    if img.status_code == 200:
                        globals()["LAST_ATTRIB"] = {
                            "src": "unsplash",
                            "author": str((r0.get("user") or {}).get("name") or "")[:60],
                            "url": str((r0.get("links") or {}).get("html") or ""),
                        }
                        print(f"[images] 무료 스톡(Unsplash) 사용: {query}")
                        return _fit(img.content, size)
    except Exception as e:
        print(f"[images] 스톡 사진 실패(무시): {e}")
    return None


# ── 코드 썸네일 (Pillow, 완전 무료·키 불필요) ────────────────────────
_CAT_COLOR = {
    "금융": (124, 92, 255), "재테크": (124, 92, 255),
    # 픽담 브랜드 그린 #2E9E6B — 사이트 팔레트와 같은 값이라야 홈 카드가 한 세트로 보인다
    "주방": (46, 158, 107), "생활": (46, 158, 107), "건강": (46, 179, 127),
    "경제": (255, 138, 76), "IT": (74, 144, 226),
}

# 썸네일 하단 워드마크. 예전에는 "Scripto"가 박혀 있어 픽담 글에 남의 브랜드가 찍혔다
# (2026-09-09 발견). 저장소마다 다르므로 환경변수로 덮어쓸 수 있게 둔다.
BRAND_NAME = os.getenv("BRAND_NAME") or "픽담"


def _find_kr_font():
    """시스템에서 한글 지원 폰트 경로를 찾는다(없으면 None)."""
    candidates = [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf",
        "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
        "/Library/Fonts/AppleSDGothicNeo.ttc",
        "/System/Library/Fonts/AppleSDGothicNeo.ttc",
        "C:\\Windows\\Fonts\\malgunbd.ttf",
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return None


def _short_title(desc, limit=34):
    """썸네일에 얹을 짧은 제목.

    ⚠️ 예전에는 `t[:40]` 으로 **글자 중간을 뚝 잘랐다.** 그래서 코드 썸네일에
    "창문 단열 뽁뽁이 4mm 기본형 롤과 8mm 3중 구조 롤의 단면 및 공" 처럼
    묘사문이 어중간하게 끊긴 채 라이브로 나갔다(마크토 제보 2026-11-13, 실물 확인).
    이제 **어절 단위로 끊고 말줄임표**를 붙인다. 쉼표·중점이 먼저 나오면 거기서 끊는다.
    """
    t = re.sub(r"\s+", " ", str(desc or "")).strip()
    t = re.sub(r"[\"'“”‘’]", "", t)
    if not t:
        return ""
    # 첫 구절이 충분히 길면 거기까지만 — 묘사문의 수식어 꼬리를 떼어 낸다
    head = re.split(r"[,·]", t)[0].strip()
    if 8 <= len(head) <= limit:
        t = head
    if len(t) <= limit:
        return t
    out = ""
    for w in t.split(" "):
        if len(out) + len(w) + 1 > limit:
            break
        out = (out + " " + w).strip()
    return (out + "…") if out else (t[:limit] + "…")


def _thumbnail(desc, category, size):
    """제목을 얹은 브랜드 썸네일 이미지 바이트 생성(완전 무료)."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception as e:
        print(f"[images] Pillow 없음(썸네일 건너뜀): {e}")
        return None
    try:
        w, h = (int(x) for x in str(size).lower().split("x"))
    except Exception:
        w, h = 1024, 1024
    base = next((c for k, c in _CAT_COLOR.items() if k in f"{category}"), (124, 92, 255))
    # 세로 그라데이션 배경
    img = Image.new("RGB", (w, h), base)
    top = tuple(min(255, int(v * 0.55)) for v in base)   # 위는 진하게
    for y in range(h):
        t = y / max(1, h - 1)
        row = tuple(int(top[i] + (base[i] - top[i]) * t) for i in range(3))
        for x in range(0, w, w):  # 한 줄씩
            pass
        img.paste(Image.new("RGB", (w, 1), row), (0, y))
    draw = ImageDraw.Draw(img)

    font_path = _find_kr_font()
    title = _short_title(desc)
    if not font_path:
        # ⚠️ 2026-11-13: 폰트가 없으면 **글자를 그리지 않고 배경만** 반환했다. 그래서
        #    한글 폰트가 없는 러너(내가 만든 fix-broken-images 워크플로)에서 돌았을 때
        #    의미 없는 보라색 사각형이 본문에 들어갔다. 빈 배경은 깨진 글자만큼 나쁘다.
        #    이제 **실패로 돌려** 호출부가 다른 경로를 쓰거나 건너뛰게 한다.
        print("::warning::[images] 한글 폰트를 찾지 못해 코드 썸네일을 만들지 않습니다 "
              "(러너에 fonts-noto-cjk 설치 필요)")
        return None
    if font_path:
        # 제목 폰트 크기: 이미지 폭에 맞춰 조정
        fsize = max(28, int(w / 12))
        try:
            font = ImageFont.truetype(font_path, fsize)
            small = ImageFont.truetype(font_path, max(16, int(w / 34)))
        except Exception:
            font = ImageFont.load_default(); small = font
        # 제목 줄바꿈(폭 기준)
        lines, cur = [], ""
        for ch in title:
            test = cur + ch
            if draw.textlength(test, font=font) > w * 0.82 and cur:
                lines.append(cur); cur = ch
            else:
                cur = test
        if cur:
            lines.append(cur)
        lines = lines[:4]
        line_h = fsize + int(fsize * 0.35)
        total_h = line_h * len(lines)
        y = (h - total_h) // 2
        for ln in lines:
            tw = draw.textlength(ln, font=font)
            x = (w - tw) // 2
            draw.text((x + 2, y + 2), ln, font=font, fill=(0, 0, 0))       # 그림자
            draw.text((x, y), ln, font=font, fill=(255, 255, 255))
            y += line_h
        # 상단 카테고리 태그
        tag = f"{category}".strip() or BRAND_NAME
        draw.text((int(w * 0.06), int(h * 0.06)), tag, font=small, fill=(255, 255, 255))
        # 하단 브랜드
        draw.text((int(w * 0.06), int(h * 0.90)), BRAND_NAME, font=small, fill=(255, 255, 255))
    else:
        print("[images] 한글 폰트 없음 → 글자 없는 배경 썸네일 생성")

    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    print(f"[images] 코드 썸네일 생성: {title[:20]}")
    return buf.getvalue()


def to_data_uri(path):
    with open(path, "rb") as f:
        return "data:image/png;base64," + base64.b64encode(f.read()).decode()


LAST_KIND = "photo"   # generate_image가 갱신: "ai"(생성 도해) / "photo"(스톡·썸네일)
LAST_STYLE = "photo"  # generate_image가 갱신: photo/object/diagram/illust
LAST_DESC = ""        # 마커 태그를 뗀 순수 묘사(alt/캡션용)
LAST_ERR = ""         # 마지막 실패 사유(관측용) — status.json에 실린다

def figure_html(src, alt, note=None):
    a = (alt or "").replace('"', "'")
    return (f'<figure style="margin:22px 0;text-align:center">'
            f'<img src="{src}" alt="{a}" loading="lazy" '
            f'style="max-width:100%;height:auto;border-radius:10px">'
            f'<figcaption style="font-size:13px;color:#98a2b3;margin-top:6px">{a}{(" — "+note) if note else ""}</figcaption>'
            f'</figure>')


def _openai(prompt, cfg, size):
    try:
        from openai import OpenAI
        client = OpenAI(api_key=cfg.get("api_key") or os.getenv("OPENAI_API_KEY"))
        r = client.images.generate(model=cfg.get("model", "gpt-image-1"),
                                    prompt=prompt, size=size, n=1)
        return base64.b64decode(r.data[0].b64_json)
    except Exception as e:
        print(f"[images] openai 생성 실패: {e}")
        return None


def _gemini(prompt, cfg):
    """Gemini 이미지 생성 — REST 직접 호출.
    옛 코드는 google-generativeai SDK의 ImageGenerationModel을 썼는데 그런 API가 없어
    항상 예외로 죽었다(대시보드에서 잘 도는 REST 방식으로 교체, 2026-08-30).
    무료 등급 키로 동작(gemini-*-flash-image 계열)."""
    try:
        import requests as _rq
        model = cfg.get("model") or "gemini-3.1-flash-image"
        if model.startswith("imagen"):          # 옛 기본값이 시크릿에 남아 있어도 동작하게
            model = "gemini-3.1-flash-image"
        key = cfg.get("api_key", "")
        # 2026-12-07(코드리뷰 P0): 키를 URL(?key=)에 붙이지 않는다. requests 예외 문구에는 요청 URL 이
        # 그대로 들어가고, 그 문구가 LAST_ERR → status.json 으로 공개 레포에 커밋된다. 헤더로만 보낸다.
        url = ("https://generativelanguage.googleapis.com/v1beta/models/"
               f"{model}:generateContent")
        # 실행 1회당 Gemini 이미지 호출 상한 — 재생성까지 포함해 센다(장당 과금).
        cap = _gemini_cap(cfg)
        if GEMINI_CALLS["n"] >= cap:
            globals()["LAST_ERR"] = f"gemini 호출 상한 도달({cap}회/실행) — 더 그리지 않음"
            print(f"[images] {globals()['LAST_ERR']}")
            return None
        GEMINI_CALLS["n"] += 1
        r = _rq.post(url, json={"contents": [{"parts": [{"text": prompt}]}]}, timeout=90,
                     headers={"x-goog-api-key": key, "Content-Type": "application/json"})
        j = r.json()
        if r.status_code != 200:
            global LAST_ERR
            LAST_ERR = _redact(f"gemini HTTP {r.status_code}: {str(j.get('error',{}).get('message',''))[:150]}", key)
            print(f"[images] {LAST_ERR}")
            return None
        for part in (j.get("candidates") or [{}])[0].get("content", {}).get("parts", []):
            blob = part.get("inlineData") or part.get("inline_data") or {}
            if blob.get("data"):
                _count_paid()                      # 그려진 장수만큼 유료로 센다(버린 재생성본 포함)
                globals()["LAST_SOURCE"] = "gemini"
                return base64.b64decode(blob["data"])
        print("[images] gemini 응답에 이미지 없음")
    except Exception as e:
        # 예외 문구는 종류와 가린 요약만 남긴다(URL·키가 섞여 나올 수 있다).
        globals()["LAST_ERR"] = _redact(f"gemini 예외: {type(e).__name__}: {str(e)[:120]}", cfg.get("api_key", ""))
        print(f"[images] gemini 생성 실패: {globals()['LAST_ERR']}")
    return None


GEMINI_CALLS = {"n": 0}      # 이 프로세스에서 Gemini 이미지 API 를 부른 횟수(성공·실패 모두)


def _gemini_cap(cfg):
    """실행 1회당 Gemini 이미지 호출 상한. 기본은 images.max_per_run(20)의 두 배 —
    정상 실행(글 1편 × 3장 + 재생성)은 10회를 넘지 않는다."""
    try:
        v = int((cfg or {}).get("max_gemini_calls") or os.getenv("IMAGE_MAX_GEMINI_CALLS") or 0)
    except Exception:
        v = 0
    if v > 0:
        return v
    try:
        return max(6, int((cfg or {}).get("max_per_run") or 20) * 2)
    except Exception:
        return 40


def _count_paid():
    try:
        import monitor
        monitor.bump_image(paid=True)
    except Exception:
        pass


def _redact(text, *secrets):
    """오류 문구에서 키와 key= 쿼리를 가린다. status.json 이 공개 레포에 올라가기 때문이다."""
    t = str(text or "")
    for sec in secrets:
        if sec and len(str(sec)) >= 6:
            t = t.replace(str(sec), "***")
    t = re.sub(r"([?&]key=)[^&\s'\"]+", r"\1***", t)
    t = re.sub(r"AIza[0-9A-Za-z_\-]{10,}", "AIza***", t)
    return t


def _paid_allowed(cfg):
    """'free' 경로에서 Gemini(유료 키)를 써도 되는가.

    2026-11-20 사용자 결정으로 free 경로의 2순위가 Gemini 다(CF 그림이 전부 불량이었다). 기본은 허용.
    끄려면 images.paid_off(환경변수 IMAGE_PAID_OFF)를 1/true/yes/on 으로 둔다.
    옛 IMAGE_ALLOW_PAID 는 보지 않는다 — 11/9 에 "1 일 때만 연다"는 뜻으로 만든 값이라, 그 값을 끄는
    스위치로 다시 쓰면 시크릿에 남아 있는 옛 값 때문에 그림이 조용히 코드 썸네일로 돌아갈 수 있다.
    """
    v = str((cfg or {}).get("paid_off", "")).strip().lower()
    return v not in ("1", "true", "yes", "on")
