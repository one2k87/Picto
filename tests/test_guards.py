# -*- coding: utf-8 -*-
"""돈과 중복 발행을 막는 장치가 살아 있는지 (2026-12-07 신설 — 코드리뷰 P0·P1 후속).

네트워크를 쓰지 않는다. requests 와 LLM 호출은 가짜로 바꿔 끼운다.
  · llm      모든 키가 소진 표시면 다시 두드리지 않고 바로 멈춘다 / 한 키가 막히면 다음 키로 넘어간다
  · images   키는 URL 이 아니라 헤더로 간다 / 오류 문구에 키가 남지 않는다 / 끄는 스위치·호출 상한이 듣는다
  · publisher 같은 주소의 글이 있으면 새로 올리지 않는다
  · main     발행 기록은 같은 글을 두 줄로 적지 않는다
실행: pytest tests/  또는  python tests/test_guards.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

FAKE_KEY = "AIzaFAKE-KEY-FOR-TEST-0000000000"


class _Resp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code, self._p, self.text = status, payload if payload is not None else {}, text

    def json(self):
        return self._p


# ── llm ────────────────────────────────────────────────────────────
def test_llm_stops_when_everything_is_exhausted():
    import llm
    cfg = {"provider": "gemini", "api_key": "free-key", "api_key_paid": "paid-key", "model": "m-lite",
           "fallback_models": []}
    calls = []
    orig_call, orig_ex = llm._call, set(llm._exhausted)
    try:
        llm._call = lambda *a, **k: calls.append(1) or "OK"
        llm._exhausted.clear()
        for m in llm._models(cfg):
            for k in llm._keys(cfg, m):
                llm._mark_exhausted(m, k)
        try:
            llm.chat("hi", cfg)
            assert False, "소진 상태인데 예외가 나지 않았다"
        except RuntimeError as e:
            assert "per day" in str(e)
        assert calls == [], "소진 표시뿐인데 API 를 다시 불렀다"
        assert llm._exhausted, "소진 표시를 비워 버렸다"
    finally:
        llm._call = orig_call
        llm._exhausted.clear(); llm._exhausted.update(orig_ex)


def test_llm_falls_back_to_next_key():
    import llm
    cfg = {"provider": "gemini", "api_key": "free-key", "api_key_paid": "paid-key", "model": "m-lite",
           "fallback_models": []}
    seen = []
    orig_call, orig_ex = llm._call, set(llm._exhausted)

    def fake(provider, prompt, c, model, system, max_tokens, temperature):
        seen.append(c["api_key"])
        if c["api_key"] == "free-key":
            raise Exception("429 quota: generate_content_free_tier_requests per day")
        return "OK"
    try:
        llm._call = fake
        llm._exhausted.clear()
        assert llm.chat("hi", cfg) == "OK"
        assert seen == ["free-key", "paid-key"]
        assert ("m-lite", "free-key") in llm._exhausted
    finally:
        llm._call = orig_call
        llm._exhausted.clear(); llm._exhausted.update(orig_ex)


# ── images ─────────────────────────────────────────────────────────
def _patch_requests_post(fn):
    import requests
    orig = requests.post
    requests.post = fn
    return orig


def test_gemini_key_goes_in_header_not_url():
    import images
    import requests
    got = {}

    def fake_post(url, **kw):
        got["url"], got["headers"] = url, kw.get("headers") or {}
        return _Resp(500, {"error": {"message": f"boom key={FAKE_KEY}"}})
    orig = _patch_requests_post(fake_post)
    n0 = images.GEMINI_CALLS["n"]
    try:
        assert images._gemini("p", {"api_key": FAKE_KEY, "max_gemini_calls": 999}) is None
    finally:
        requests.post = orig
        images.GEMINI_CALLS["n"] = n0
    assert FAKE_KEY not in got["url"] and "key=" not in got["url"]
    assert got["headers"].get("x-goog-api-key") == FAKE_KEY
    assert FAKE_KEY not in images.LAST_ERR, "오류 문구에 키가 남았다"


def test_gemini_exception_text_is_redacted():
    import images
    import requests

    def fake_post(url, **kw):
        raise RuntimeError(f"HTTPSConnectionPool: Max retries exceeded with url: /v1beta/x?key={FAKE_KEY}")
    orig = _patch_requests_post(fake_post)
    n0 = images.GEMINI_CALLS["n"]
    try:
        assert images._gemini("p", {"api_key": FAKE_KEY, "max_gemini_calls": 999}) is None
    finally:
        requests.post = orig
        images.GEMINI_CALLS["n"] = n0
    assert FAKE_KEY not in images.LAST_ERR and "AIzaFAKE" not in images.LAST_ERR


def test_gemini_call_cap():
    import images
    import requests
    hit = []
    orig = _patch_requests_post(lambda url, **kw: hit.append(1) or _Resp(500, {"error": {"message": "x"}}))
    n0 = images.GEMINI_CALLS["n"]
    try:
        images.GEMINI_CALLS["n"] = 0
        cfg = {"api_key": FAKE_KEY, "max_gemini_calls": 2}
        for _ in range(5):
            images._gemini("p", cfg)
    finally:
        requests.post = orig
        images.GEMINI_CALLS["n"] = n0
    assert len(hit) == 2, f"상한 2회인데 {len(hit)}회 불렀다"


def test_paid_switch():
    import images
    assert images._paid_allowed({}) is True                    # 비어 있으면 허용(11/20 결정)
    assert images._paid_allowed({"allow_paid": "0"}) is True   # 옛 값은 보지 않는다
    for on in ("1", "true", "yes", "on", "TRUE"):
        assert images._paid_allowed({"paid_off": on}) is False


def test_free_path_skips_gemini_when_switched_off(tmp_path=None):
    import images
    import tempfile
    called = []
    orig_g, orig_s, orig_t = images._gemini, images._stock, images._thumbnail
    try:
        images._stock = lambda *a, **k: None
        images._gemini = lambda *a, **k: called.append(1) or None
        images._thumbnail = lambda *a, **k: b"PNGDATA"
        out = tempfile.mkdtemp()
        p = images.generate_image("object|머그컵", {"provider": "free", "api_key": FAKE_KEY, "paid_off": "1"}, out)
        assert p and os.path.exists(p)
        assert called == [], "꺼 뒀는데 Gemini 를 불렀다"
    finally:
        images._gemini, images._stock, images._thumbnail = orig_g, orig_s, orig_t


# ── publisher ──────────────────────────────────────────────────────
def test_publish_skips_when_slug_exists():
    import publisher
    import requests
    posted = []
    orig_get, orig_post = requests.get, requests.post
    try:
        requests.get = lambda url, **kw: _Resp(200, [{"id": 77, "link": "https://ex.test/a-b/", "status": "publish",
                                                       "slug": "a-b", "title": {"raw": "T — 제목!"}}])
        requests.post = lambda url, **kw: posted.append(url) or _Resp(201, {"id": 99, "link": "x"})
        art = {"title": "t 제목", "html": "<p>x</p>", "slug": "a-b"}
        url = publisher.publish_to_wordpress(art, {"site_url": "https://ex.test", "username": "u",
                                                   "app_password": "p", "status": "publish"})
    finally:
        requests.get, requests.post = orig_get, orig_post
    assert url == "https://ex.test/a-b/" and art["post_id"] == 77
    assert posted == [], "같은 주소의 글이 있는데 새로 올렸다"


def test_publish_goes_ahead_when_only_slug_collides():
    import publisher
    import requests
    posted = []
    orig_get, orig_post = requests.get, requests.post
    try:
        requests.get = lambda url, **kw: _Resp(200, [{"id": 77, "link": "https://ex.test/a-b/", "status": "publish",
                                                       "slug": "a-b", "title": {"raw": "전혀 다른 글"}}])
        requests.post = lambda url, **kw: posted.append(url) or _Resp(201, {"id": 99, "link": "https://ex.test/a-b-2/",
                                                                              "featured_media": 1})
        art = {"title": "새로 쓴 글", "html": "<p>x</p>", "slug": "a-b"}
        url = publisher.publish_to_wordpress(art, {"site_url": "https://ex.test", "username": "u",
                                                   "app_password": "p", "status": "publish"})
    finally:
        requests.get, requests.post = orig_get, orig_post
    assert len(posted) == 1 and url == "https://ex.test/a-b-2/" and art["post_id"] == 99


def test_find_existing_post_is_quiet_on_failure():
    import publisher
    import requests
    orig_get = requests.get
    try:
        requests.get = lambda url, **kw: (_ for _ in ()).throw(RuntimeError("down"))
        assert publisher.find_existing_post("https://ex.test", {}, "a-b") is None
        requests.get = lambda url, **kw: _Resp(200, [{"id": 5, "slug": "other", "link": "l"}])
        assert publisher.find_existing_post("https://ex.test", {}, "a-b") is None
    finally:
        requests.get = orig_get


# ── main ───────────────────────────────────────────────────────────
def test_history_same_post_is_one_row():
    import main
    hist = {"articles": [{"post_id": 1, "title": "old"}]}
    a = {"title": "새 글", "slug": "s", "post_url": "u", "post_id": 42, "status": "게시됨",
         "kind": "long", "keyword": "k", "intent": "info"}
    main._record_history(hist, a, "2026-12-07")
    a["status"] = "게시됨(점검 끝)"
    main._record_history(hist, a, "2026-12-07")
    rows = [x for x in hist["articles"] if x.get("post_id") == 42]
    assert len(rows) == 1 and rows[0]["status"] == "게시됨(점검 끝)"
    b = dict(a, post_id=None, title="글번호 없는 글")
    main._record_history(hist, b, "2026-12-07")
    main._record_history(hist, b, "2026-12-07")
    assert len(hist["articles"]) == 4            # 글번호가 없으면 합치지 않는다


# ── 주간 유행템 리포트 ──────────────────────────────────────────────
def test_trend_report_skips_instead_of_failing_when_links_short():
    """링크가 하한에 못 미친 주는 발행하지 않되, 실패(exit 4)가 아니라 정상 종료한다(12/12 결정)."""
    import tempfile
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
    import weekly_trend_report as w
    rows = [{"name": f"품목{i}", "keyword": f"검색어{i}", "channels": 2, "videos": 3, "views": 1000,
             "rise": None, "price_band": "", "link": ("https://link.example/a" if i == 0 else "")}
            for i in range(5)]
    sent, published = [], []
    saved = {k: getattr(w, k) for k in ("load_config", "load_daily", "from_daily", "eligible", "rank",
                                         "enrich", "build", "PREVIEW", "PICK")}
    import notify, publisher
    o_send, o_pub = notify.send, publisher.publish_to_wordpress
    tmp = tempfile.mkdtemp()
    o_argv, o_cwd, o_sum = sys.argv, os.getcwd(), os.environ.get("GITHUB_STEP_SUMMARY")
    try:
        w.load_config = lambda: {"wordpress": {"enabled": True, "site_url": ""}}
        w.load_daily = lambda: {"date": "2026-12-12"}
        w.from_daily = lambda d: rows
        w.eligible = w.rank = lambda r: r
        w.enrich = lambda r, cfg: r
        w.build = lambda src, r, n: {"title": "t", "html": "<p>x</p>",
                                     "_linked": sum(1 for x in r if x.get("link"))}
        w.PREVIEW, w.PICK = os.path.join(tmp, "p.html"), os.path.join(tmp, "pick.json")
        notify.send = lambda cfg, text: sent.append(text) or True
        publisher.publish_to_wordpress = lambda *a, **k: published.append(1)
        os.environ["GITHUB_STEP_SUMMARY"] = os.path.join(tmp, "summary.md")
        os.chdir(tmp)
        sys.argv = ["weekly_trend_report.py", "--publish"]
        rc = w.main()
        assert rc == 0, rc                                   # 빨간 실패가 아니다
        assert not published                                 # 그래도 발행은 하지 않는다
        assert sent and "품목1" in sent[0] and "품목0" not in sent[0]   # 링크 없는 품목만 알린다
        body = open(os.environ["GITHUB_STEP_SUMMARY"], encoding="utf-8").read()
        assert "건너뜀" in body and "품목4" in body
    finally:
        sys.argv = o_argv; os.chdir(o_cwd)
        if o_sum is None:
            os.environ.pop("GITHUB_STEP_SUMMARY", None)
        else:
            os.environ["GITHUB_STEP_SUMMARY"] = o_sum
        notify.send, publisher.publish_to_wordpress = o_send, o_pub
        for k, v in saved.items():
            setattr(w, k, v)


# ── 제목 금액 차단 ─────────────────────────────────────────────────
def test_title_money_guard_is_off_by_default_and_blocks_when_on():
    """기본은 꺼져 있어 발행 흐름이 그대로다. 켜면 제목의 금액이 보류 사유가 된다(12/28)."""
    import quality
    assert quality.title_money("현관 센서등 무선, 24시간 작동 시 월 500원 전기료 vs 3개월마다 건전지 교체") == "500원"
    assert quality.title_money("3만 원으로 해결하는 무선물걸레청소기 배터리 수명") == "3만 원"
    assert quality.title_money("전기료 월 500원가량 드는 센서등") == "500원"
    for t in ("원룸 3단 분리수거함 가로폭 25cm vs 35cm", "세탁기 소음 3 원인과 해결",
              "드럼세탁기 19kg 방문설치 전, 배수관 규격 재는 법", "2026년 9월 4인 가족 기준 설치 전략"):
        assert quality.title_money(t) == "", t
    art = {"title": "미니 건조기, 초기 40만 원 더 주고 히트펌프식 사는 이유", "keyword": "미니 건조기",
           "html": "<p>" + "본문 " * 50 + "</p>"}
    saved = os.environ.pop("TITLE_MONEY_GUARD", None)
    try:
        ok, reason = quality.check(dict(art), [], {})
        assert "제목금액" not in reason                      # 기본: 꺼짐
        ok, reason = quality.check(dict(art), [], {"block_title_money": True})
        assert not ok and "제목금액(40만 원)" in reason      # 설정으로 켬
        os.environ["TITLE_MONEY_GUARD"] = "1"
        ok, reason = quality.check(dict(art), [], {})
        assert "제목금액(40만 원)" in reason                 # 환경변수로 켬
        ok, reason = quality.check(dict(art, title="미니 건조기 히트펌프식, 설치 공간 60cm부터 재야 하는 이유"), [], {})
        assert "제목금액" not in reason                      # 켜도 금액 없는 제목은 통과
    finally:
        os.environ.pop("TITLE_MONEY_GUARD", None)
        if saved is not None:
            os.environ["TITLE_MONEY_GUARD"] = saved


if __name__ == "__main__":
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn(); print("PASS", name)
            except Exception as e:
                fails += 1; print("FAIL", name, "—", type(e).__name__, e)
    sys.exit(1 if fails else 0)
