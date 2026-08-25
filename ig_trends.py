# -*- coding: utf-8 -*-
"""인스타그램 릴스 트렌드 수집기 — Playwright + 본인 로그인 세션.

인스타는 비로그인 접근이 전부 로그인 월로 막혀 있어서, 최초 1회 브라우저에서
직접 로그인하면 그 세션을 profile/ 폴더에 저장해 재사용한다.

## 수집 구조 (2단계)
인스타는 검색결과·해시태그 목록에서 조회수를 안 내려준다(view_count=null).
조회수(play_count)는 *프로필의 릴스 탭* GraphQL 응답에만 있다. 그래서:

  1단계(발굴)  : 시드(해시태그/키워드) 페이지 브라우징 → 후보 릴스 수집
                 (좋아요·댓글·업로드일만 존재) → 참여 속도((좋아요+댓글)/경과일)로 작성자 랭킹
  2단계(조회수): 상위 작성자 프로필의 릴스 탭 방문 → 그 계정 릴스 전체의
                 play_count 확보 → 최근 N일 + 최소 조회수 필터 → 트렌드 점수 정렬

페이지 DOM을 파싱하지 않고 XHR JSON 응답을 가로채는 방식이라 UI 개편에 강하다.

'현재 유행'(키워드 없음) 모드는 로그인 계정의 릴스 추천 피드를 스와이프하며
후보를 모은다 — 인스타가 지금 밀어주는 콘텐츠 = 유행. 단, 추천 피드라서
계정의 시청 이력에 따라 개인화된다(마케팅 리서치용 계정이면 오히려 장점).

사용:
  python3 ig_trends.py --login              # 최초 1회: 브라우저 열리면 직접 로그인
  python3 ig_trends.py --feed               # 🔥 현재 유행 (릴스 추천 피드 기반)
  python3 ig_trends.py                      # seeds.json의 instagram 시드로 수집
  python3 ig_trends.py --tag "#마케팅" --profiles 8
  python3 ig_trends.py --days 30 --min-views 100000

주의: 본인 계정 세션 사용. 시드 7개 + 프로필 12개 ≈ 방문 19페이지/회 수준이라
일반 브라우징 범위지만, 하루 1~2회 실행을 권장(과도 반복 시 계정 제한 위험).
"""
import argparse
import asyncio
import json
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

# playwright는 실제 수집(collect)에서만 쓴다. --demo(시연 모드)는 브라우저를 띄우지
# 않으므로, 미설치 환경에서도 데모가 돌아가도록 임포트 실패를 여기서 삼킨다.
# 실제 수집 경로는 collect() 진입 시점에 아래 _require_playwright()로 다시 막는다.
try:
    from playwright.async_api import async_playwright
except ModuleNotFoundError:  # pragma: no cover - 데모 전용 경로
    async_playwright = None


def _require_playwright():
    if async_playwright is None:
        sys.exit("playwright가 설치돼 있지 않습니다 — `python3 -m pip install playwright && "
                 "python3 -m playwright install chromium` 후 다시 실행하세요. "
                 "(설치 없이 화면만 보려면 --demo)")


from common import trend_score, save_report, update_history, mark_reported

HERE = os.path.dirname(os.path.abspath(__file__))
PROFILE_DIR = os.path.join(HERE, "profile")
AUTHORS_PATH = os.path.join(HERE, "authors.json")  # 📌 계정 아카이브 (연동 대시보드에서 관리)

VIEW_KEYS = ("play_count", "ig_play_count", "video_view_count", "view_count")

HANGUL_RE = re.compile(r"[가-힣]")

# (글로벌) 비라틴 문자권 — 키릴·히브리·아랍·태국·데바나가리·타밀·가나·한자·한글.
# 글로벌 수집은 영어 콘텐츠만 담는다 (라틴 문자 비영어는 AI 태깅 en 판정으로 마저 거름)
FOREIGN_RE = re.compile(
    "[\u0400-\u04ff\u0590-\u06ff\u0e00-\u0e7f"
    "\u0900-\u0d7f\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]")

# ── 네트워크 끊김 안전장치 ──────────────────────────────────────
# 맥북이 잠들거나 와이파이가 끊기면 이후 모든 page.goto가 실패하는데, 예전엔
# "실패(무시)"로 넘겨서 캡션 없는 반쪽 리포트가 저장되고 history에 게재 기록까지
# 남았다(= 다시 수집해도 그 릴스는 신규 우선 정책에 걸려 영영 안 잡힘).
# 연속 N회면 수집을 중단해 리포트 저장·history 기록을 아예 하지 않는다.
NET_ERR_RE = re.compile(
    r"ERR_INTERNET_DISCONNECTED|ERR_NAME_NOT_RESOLVED|ERR_NETWORK_CHANGED"
    r"|ERR_CONNECTION_|ERR_ADDRESS_UNREACHABLE|ERR_PROXY_CONNECTION_FAILED"
    r"|ERR_NAME_NOT_RESOLVED|ERR_TIMED_OUT")
NET_FAIL_LIMIT = 5


class NetworkDown(RuntimeError):
    """연속 네트워크 오류 — 수집을 이어가도 의미 없는 상태."""


def is_net_error(e) -> bool:
    return bool(NET_ERR_RE.search(str(e)))


# (국내) 한글을 뺀 비라틴 문자권 — 일본어 가나·한자·키릴·아랍·태국어 등.
# 라틴 문자가 없어 영문 필터를 피해가는 중국어·일본어 릴스를 국내 리포트에서 거른다.
FOREIGN_NO_KO_RE = re.compile(
    "[\u0400-\u04ff\u0590-\u06ff\u0e00-\u0e7f"
    "\u0900-\u0d7f\u3040-\u30ff\u4e00-\u9fff]")


# '오늘의 유행'의 탐색 폭 확장용 범용 카테고리 (추천 피드의 개인화 편향 보정).
# 매 실행마다 4개씩 로테이션 — rotation.json에 위치 저장.
CATEGORY_SEEDS = [
    # 비즈니스·마케팅 (기업 공식계정·B급 마케팅은 이 태그들에서 발굴됨)
    "#마케팅", "#광고", "#브랜딩", "#트렌드", "#스타트업", "#창업",
    "#팝업스토어", "#이벤트", "#신상", "#핫플",
    # 라이프스타일
    "#뷰티", "#메이크업", "#패션", "#데일리룩", "#요리", "#먹방",
    "#운동", "#홈트", "#여행", "#브이로그", "#유머", "#밈",
    "#인테리어", "#카페", "#육아", "#반려견",
    # 1인 크리에이터 참고용 (루틴·정보성·공감) — 개인 계정 콘텐츠가 모임
    "#자기계발", "#대학생", "#갓생", "#직장인", "#공부자극", "#재테크",
]
ROTATION_PATH = os.path.join(HERE, "rotation.json")

# 이 시드들로만 수집할 때는 '브랜드 게이트' 적용 — AI가 브랜드·마케팅 레퍼런스로
# 가치 없다고 본 단순 유머·연예인 콘텐츠를 리포트에서 제외 (라이프스타일 시드가 섞이면 미적용)
BUSINESS_SEEDS = set(CATEGORY_SEEDS[:10]) | {
    "#startup", "#buildinpublic", "#founder", "#ai", "#tech",
    "#marketing", "#branding", "#entrepreneur",
}


def next_category_seeds(k=4):
    try:
        idx = json.load(open(ROTATION_PATH, encoding="utf-8")).get("idx", 0)
    except Exception:
        idx = 0
    picked = [CATEGORY_SEEDS[(idx + i) % len(CATEGORY_SEEDS)] for i in range(k)]
    with open(ROTATION_PATH, "w", encoding="utf-8") as f:
        json.dump({"idx": (idx + k) % len(CATEGORY_SEEDS)}, f)
    return picked


REGION = "kr"  # main에서 --region으로 설정

# 브라우저 로케일 — Accept-Language 헤더가 인스타의 콘텐츠 언어 선택에 쓰인다.
# 글로벌 수집을 한국어 계정으로 돌리면 추천 피드가 계속 한글로 나와 지역분리에서
# 전량 버려지므로, region=global 이면 브라우저 자체를 영어권으로 위장한다.
# (계정 설정은 건드리지 않는다 — 헤더·타임존만 바꾼다)
LOCALES = {"kr": ("ko-KR", "Asia/Seoul"), "global": ("en-US", "America/Los_Angeles")}


def _ctx_opts(headless):
    loc, tz = LOCALES.get(REGION, LOCALES["kr"])
    return dict(headless=headless, viewport={"width": 1280, "height": 900},
                locale=loc, timezone_id=tz)


def load_archive_authors():
    """계정 아카이브: 저장해둔 작성자는 매 수집 때 2단계에 자동 포함 (snipit 브랜드 아카이브 참고).
    계정마다 region(kr/global)이 있어 이번 수집 지역과 맞는 계정만 포함 — 무신사가 글로벌
    리포트에 올라오는 것 방지. region 없는 옛 항목은 kr로 간주."""
    try:
        data = json.load(open(AUTHORS_PATH, encoding="utf-8"))
        return [a["username"] for a in data.get("authors", [])
                if a.get("username") and a.get("region", "kr") == REGION]
    except Exception:
        return []


def extract_followers(obj, found):
    """응답 어디에 있든 username+follower_count 쌍 수집 (프로필 헤더 XHR 등)."""
    if isinstance(obj, dict):
        if obj.get("username") and obj.get("follower_count") is not None:
            found[obj["username"]] = obj["follower_count"]
        for v in obj.values():
            extract_followers(v, found)
    elif isinstance(obj, list):
        for v in obj:
            extract_followers(v, found)


def extract_medias(obj, found):
    """조회수 키가 있는 미디어 수집 (프로필 릴스 탭 응답용)."""
    if isinstance(obj, dict):
        code = obj.get("code") or obj.get("shortcode")
        views = next((obj[k] for k in VIEW_KEYS if obj.get(k)), None)
        if code and views:
            found[code] = _media_fields(obj, code, int(views))
        for v in obj.values():
            extract_medias(v, found)
    elif isinstance(obj, list):
        for v in obj:
            extract_medias(v, found)


def extract_candidates(obj, found):
    """조회수 없이도 (code + taken_at + 영상) 후보 수집 (검색/해시태그 응답용)."""
    if isinstance(obj, dict):
        code = obj.get("code") or obj.get("shortcode")
        if code and obj.get("taken_at") and obj.get("media_type") == 2:
            found[code] = _media_fields(obj, code, None)
        for v in obj.values():
            extract_candidates(v, found)
    elif isinstance(obj, list):
        for v in obj:
            extract_candidates(v, found)


IG_EPOCH_MS = 1314220021721  # 인스타 미디어 pk의 스노우플레이크 epoch


def _media_fields(obj, code, views):
    user = obj.get("user") or obj.get("owner") or {}
    caption = obj.get("caption")
    if isinstance(caption, dict):
        caption = caption.get("text")
    taken = obj.get("taken_at") or obj.get("taken_at_timestamp")
    if not taken:
        # 프로필 릴스 그리드 응답엔 taken_at이 없음 → pk 상위비트에서 복원 (오차 ~2분)
        try:
            pk = int(str(obj.get("pk") or obj.get("id") or "").split("_")[0])
            if pk > (1 << 40):
                taken = ((pk >> 23) + IG_EPOCH_MS) // 1000
        except ValueError:
            pass
    thumb = None
    cands = (obj.get("image_versions2") or {}).get("candidates") or []
    if cands:
        thumb = min(cands, key=lambda c: c.get("width", 9999)).get("url")
    return {
        "code": code, "views": views,
        "comments": obj.get("comment_count"),
        "likes": obj.get("like_count"),
        "taken_at": int(taken) if taken else None,
        "caption": (caption or "").strip()[:120],
        "author": user.get("username"),
        "thumb": thumb,
    }


async def login_mode():
    _require_playwright()
    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            PROFILE_DIR, **_ctx_opts(False))
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto("https://www.instagram.com/", wait_until="domcontentloaded")
        print("브라우저에서 인스타그램에 로그인하세요.")
        print("로그인 완료 후(피드가 보이면) 자동으로 감지하고 종료합니다. (최대 5분 대기)")
        for _ in range(150):
            await page.wait_for_timeout(2000)
            if "accounts/login" not in page.url and await page.locator('svg[aria-label="홈"], svg[aria-label="Home"]').count():
                print("로그인 세션 저장 완료. 이제 ig_trends.py를 인자 없이 실행하면 됩니다.")
                break
        await ctx.close()


async def _browse(page, url, scrolls, wait_first=4500, wait_scroll=2500):
    await page.goto(url, wait_until="domcontentloaded", timeout=30000)
    await page.wait_for_timeout(wait_first)
    if "accounts/login" in page.url:
        raise SystemExit("로그인 세션이 없거나 만료됨 → 먼저 실행:  python3 ig_trends.py --login")
    for _ in range(scrolls):
        await page.mouse.wheel(0, 2200)
        await page.wait_for_timeout(wait_scroll)


async def collect(seeds, days, min_views, scrolls, profiles_n, headless, feed_swipes=0, enrich_n=20,
                  extra_authors=None):
    _require_playwright()
    now = time.time()
    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            PROFILE_DIR, **_ctx_opts(headless))
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()

        candidates = {}   # 1단계: code -> media (views 없음)
        with_views = {}   # 2단계: code -> media (views 있음)
        followers = {}    # username -> follower_count (기회 수집)
        mode = ["candidates"]
        current_seed = [""]
        current_author = [None]
        seed_of = {}      # code -> seed, author -> seed

        async def on_response(resp):
            if "instagram.com" not in resp.url:
                return
            ct = resp.headers.get("content-type", "")
            if "json" not in ct and "javascript" not in ct:
                return
            try:
                data = await resp.json()
            except Exception:
                return
            extract_followers(data, followers)
            found = {}
            if mode[0] == "candidates":
                extract_candidates(data, found)
                for code, m in found.items():
                    seed_of[code] = current_seed[0]
                    if m["author"]:
                        seed_of.setdefault(m["author"], current_seed[0])
                    candidates.setdefault(code, m)
            else:
                extract_medias(data, found)
                for code, m in found.items():
                    # 프로필 그리드 스텁엔 username이 없음 → 방문 중인 프로필로 채움
                    m["author"] = m["author"] or current_author[0]
                    with_views.setdefault(code, m)

        page.on("response", on_response)

        # ── 1단계a: 릴스 추천 피드 스와이프 ('현재 유행' 모드)
        if feed_swipes:
            current_seed[0] = "🔥피드"
            try:
                await page.goto("https://www.instagram.com/reels/",
                                wait_until="domcontentloaded", timeout=30000)
                await page.wait_for_timeout(5000)
                if "accounts/login" in page.url:
                    raise SystemExit("로그인 세션이 없거나 만료됨 → 먼저 실행:  python3 ig_trends.py --login")
                # 첫 릴스에 포커스(키 입력이 피드에 전달되도록) 후 스와이프.
                # ArrowDown이 안 먹으면(URL 그대로) 휠로 폴백.
                await page.mouse.click(640, 450)
                await page.wait_for_timeout(1500)
                for i in range(feed_swipes):
                    before_url = page.url
                    await page.keyboard.press("ArrowDown")
                    await page.wait_for_timeout(1800)
                    if page.url == before_url:
                        await page.mouse.wheel(0, 800)
                        await page.wait_for_timeout(1500)
            except SystemExit:
                raise
            except Exception as e:
                print(f"[!] 릴스 피드 실패: {e}")
            print(f"[1단계] 릴스 피드 {feed_swipes}스와이프: 후보 {len(candidates)}건")

        # ── 1단계b: 시드 브라우징으로 후보·작성자 발굴
        for seed in seeds:
            current_seed[0] = seed
            if seed.startswith("#"):
                url = f"https://www.instagram.com/explore/tags/{urllib.parse.quote(seed[1:])}/"
            else:
                url = f"https://www.instagram.com/explore/search/keyword/?q={urllib.parse.quote(seed)}"
            before = len(candidates)
            try:
                await _browse(page, url, scrolls)
            except SystemExit:
                raise
            except Exception as e:
                print(f"[!] '{seed}' 이동 실패: {e}")
                continue
            print(f"[1단계] '{seed}': 후보 릴스 {len(candidates) - before}건")

        # (글로벌) 비영어 콘텐츠 원천 차단 — 캡션에 한글 등 비라틴 문자가 있는 후보는
        # 프로필 방문 전에 제외한다. 글로벌 리서치 계정도 한국 IP라 피드에 한국 릴스가
        # 섞여 들어오는데, 이들이 2단계 방문 슬롯을 잡아먹고 리포트까지 새는 것을 막는다.
        if REGION == "global":
            ko_codes = [c for c, m in candidates.items() if FOREIGN_RE.search(m.get("caption") or "")]
            for c in ko_codes:
                candidates.pop(c)
            if ko_codes:
                print(f"[지역필터] 비라틴 문자 캡션 후보 {len(ko_codes)}건 제외 (프로필 방문 전)")

        # 작성자 랭킹: 그 작성자 후보 중 최고 참여속도((좋아요+댓글)/경과일)
        author_score = {}
        for m in candidates.values():
            if not m["author"] or not m["taken_at"]:
                continue
            age = max((now - m["taken_at"]) / 86400, 0.5)
            eng = ((m["likes"] or 0) + (m["comments"] or 0) * 5) / age
            author_score[m["author"]] = max(author_score.get(m["author"], 0), eng)
        # 풀 확장 정책: 최근 2일 내 이미 방문한 계정은 건너뛰고 새 계정을 우선 방문
        # (같은 계정을 또 방문하면 같은 릴스만 다시 나오므로 — 📌 아카이브는 예외로 항상 방문)
        from brands import load_brands
        cutoff = (datetime.now(timezone.utc).astimezone() - timedelta(days=2)).strftime("%Y-%m-%d")
        recently = {u for u, r in load_brands().items() if (r.get("last_seen") or "") >= cutoff}
        ranked = sorted(author_score, key=lambda a: -author_score[a])
        # (글로벌) 이전 수집에서 이미 국내(kr) 계정으로 판별된 작성자는 방문하지 않음
        # — 캡션 없는 후보(연예인·일상 릴스)는 위 한글 필터를 피해가므로 계정 단위로 차단
        if REGION == "global":
            _known = load_brands()
            before_rank = len(ranked)
            ranked = [a for a in ranked if (_known.get(a) or {}).get("region") != "kr"]
            if before_rank != len(ranked):
                print(f"[지역필터] 국내(kr) 판별 계정 {before_rank - len(ranked)}명 방문 제외")
        top_authors = [a for a in ranked if a not in recently][:profiles_n]
        skipped = len(ranked) - len([a for a in ranked if a not in recently])
        if len(top_authors) < profiles_n:  # 새 계정이 부족하면 최근 방문 계정으로 채움
            top_authors += [a for a in ranked if a in recently][:profiles_n - len(top_authors)]
        archived = load_archive_authors()
        # 기업 모드 등에서 강제 방문할 추가 계정 (아카이브와 같은 대우로 항상 방문)
        forced = list(archived) + [a for a in (extra_authors or []) if a not in archived]
        for a in forced:
            if a not in top_authors:
                top_authors.append(a)
        print(f"[1단계] 총 후보 {len(candidates)}건, 작성자 {len(author_score)}명 "
              f"(최근 방문 {skipped}명 건너뜀) → 신규 우선 {min(profiles_n, len(top_authors))}명 "
              f"+ 📌아카이브 {len(forced)}명 프로필 방문")

        # ── 2단계: 상위 작성자 프로필 릴스 탭에서 조회수 확보
        mode[0] = "views"
        prof_net_fail = 0
        for author in top_authors:
            current_author[0] = author
            before = len(with_views)
            try:
                await _browse(page, f"https://www.instagram.com/{author}/reels/", 1,
                              wait_first=4000, wait_scroll=2000)
                prof_net_fail = 0
            except SystemExit:
                raise
            except Exception as e:
                print(f"[!] @{author} 프로필 실패: {e}")
                if is_net_error(e):
                    prof_net_fail += 1
                if prof_net_fail >= NET_FAIL_LIMIT:
                    await ctx.close()
                    raise NetworkDown(f"프로필 방문 중 네트워크 오류 {prof_net_fail}회 연속")
                continue
            print(f"[2단계] @{author}: 조회수 확보 릴스 {len(with_views) - before}건")

        # ── 필터 + 점수
        items = []
        for code, m in with_views.items():
            # 1단계 후보에 있던 릴스면 거기서 캡션·날짜·작성자 보강
            c = candidates.get(code)
            if c:
                m["caption"] = m["caption"] or c["caption"]
                m["taken_at"] = m["taken_at"] or c["taken_at"]
                m["author"] = m["author"] or c["author"]
                m["thumb"] = m["thumb"] or c["thumb"]
        for m in with_views.values():
            age = (now - m["taken_at"]) / 86400 if m["taken_at"] else None
            if days and age is not None and age > days:
                continue
            if m["views"] < min_views:
                continue
            author = m["author"] or ""
            origin = seed_of.get(m["code"]) or seed_of.get(author)
            if not origin and author in archived:
                origin = "📌아카이브"
            items.append({
                "platform": "instagram",
                "seed": f"{origin} → @{author}" if origin else f"@{author}",
                "url": f"https://www.instagram.com/reel/{m['code']}/",
                "title": m["caption"] or None, "author": author,
                "thumb": m.get("thumb"),
                "followers": followers.get(author),
                "views": m["views"], "comments": m["comments"], "likes": m["likes"],
                "published": datetime.fromtimestamp(m["taken_at"], tz=timezone.utc).isoformat() if m["taken_at"] else None,
                "age_days": round(age, 1) if age is not None else None,
                "score": round(trend_score(m["views"], m["comments"], age if age is not None else 365), 1),
            })

        # ── 3단계: 캡션 보강 — 프로필 그리드에서만 발견된 릴스는 캡션이 없음.
        # 개별 릴스 페이지의 og 메타에서 캡션·썸네일을 가져온다.
        # 우선순위: ① 📌 계정 새 릴스(배너 후보, 3일 내) ② 📌 계정당 상위 2개
        #           ③ 나머지 점수 상위 — 배너·즐겨찾기 카드가 '(캡션 없음)'으로 뜨는 것 방지
        capless = sorted([it for it in items if not it["title"]], key=lambda x: -x["score"])
        arch_alert = [it for it in capless
                      if it["author"] in archived and (it["age_days"] or 99) <= 3]
        arch_top, _cnt = [], {}
        for it in capless:
            if it["author"] in archived and _cnt.get(it["author"], 0) < 2:
                _cnt[it["author"]] = _cnt.get(it["author"], 0) + 1
                arch_top.append(it)
        targets, _seen = [], set()
        for it in arch_alert + arch_top + capless:
            if it["url"] not in _seen:
                _seen.add(it["url"])
                targets.append(it)
        targets = targets[:enrich_n + 10]
        net_fail = 0
        for i, it in enumerate(targets, 1):
            try:
                await page.goto(it["url"], wait_until="domcontentloaded", timeout=20000)
                await page.wait_for_timeout(2200)
                og_title = await page.locator('meta[property="og:title"]').get_attribute("content")
                og_image = await page.locator('meta[property="og:image"]').get_attribute("content")
                import re as _re
                m2 = _re.search(r'"(.+)"', og_title or "", _re.S)
                if m2:
                    it["title"] = m2.group(1).strip()[:120]
                if og_image and not it["thumb"]:
                    it["thumb"] = og_image
                net_fail = 0
            except Exception as e:
                print(f"[3단계] {it['url']} 보강 실패(무시): {e}")
                # 성공했을 때만 0으로 — 다른 오류가 섞여도 연속 카운트가 리셋되지 않게
                if is_net_error(e):
                    net_fail += 1
                if net_fail >= NET_FAIL_LIMIT:
                    await ctx.close()
                    raise NetworkDown(f"캡션 보강 중 네트워크 오류 {net_fail}회 연속")
        if targets:
            filled = sum(1 for t in targets if t["title"])
            print(f"[3단계] 캡션 보강 {filled}/{len(targets)}건")

        await ctx.close()

    # ── 계정 폼 지표 집계 (브랜드 레이더 재료) — 필터 전 전체 릴스 기준
    author_stats = {}
    by_author = {}
    for m in with_views.values():
        if m["author"]:
            by_author.setdefault(m["author"], []).append(m)
    for a, ms in by_author.items():
        vs = sorted(m["views"] for m in ms)
        median_views = vs[len(vs) // 2]
        fol = followers.get(a)
        recent30 = [m for m in ms if m["taken_at"] and (now - m["taken_at"]) / 86400 <= 30]
        # 히트 = 10만뷰 이상 또는 팔로워×3 이상 (팔로워 대비 알고리즘 픽)
        hits = [m for m in ms if m["views"] >= max(100_000, (fol or 0) * 3)]
        best30 = max(recent30, key=lambda m: m["views"], default=None)
        captions = [m["caption"] for m in ms if m["caption"]][:3]
        author_stats[a] = {
            "username": a,
            "followers": fol,
            "reels_sampled": len(ms),
            "median_views": median_views,
            "viral_ratio": round(median_views / fol, 2) if fol else None,
            "hit_rate": round(len(hits) / len(ms), 2),
            "recent30_count": len(recent30),
            "max_views_30d": best30["views"] if best30 else None,
            "best_recent_url": f"https://www.instagram.com/reel/{best30['code']}/" if best30 else None,
            "best_recent_thumb": best30.get("thumb") if best30 else None,
            "caption_samples": captions,
        }
    return items, author_stats


async def enrich_final(items, headless=True):
    """2차 캡션 보강 — 최종 리포트에 확정된 릴스 중 캡션 없는 것만 다시 방문.
    1차 보강(30건 한도)은 필터·게이트 이전 순위 기준이라, 최종 상위권에
    보강 안 된 릴스가 남을 수 있다. 확정본은 몇 건 안 돼 부담이 적다."""
    import re as _re
    _require_playwright()
    filled = 0
    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            PROFILE_DIR, **_ctx_opts(headless))
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        net_fail = 0
        for it in items:
            try:
                await page.goto(it["url"], wait_until="domcontentloaded", timeout=20000)
                await page.wait_for_timeout(2200)
                og_title = await page.locator('meta[property="og:title"]').get_attribute("content")
                og_image = await page.locator('meta[property="og:image"]').get_attribute("content")
                m2 = _re.search(r'"(.+)"', og_title or "", _re.S)
                if m2:
                    it["title"] = m2.group(1).strip()[:120]
                    filled += 1
                if og_image and not it.get("thumb"):
                    it["thumb"] = og_image
                net_fail = 0
            except Exception as e:
                print(f"[2차보강] {it['url']} 실패(무시): {e}")
                # 성공했을 때만 0으로 — 다른 오류가 섞여도 연속 카운트가 리셋되지 않게
                if is_net_error(e):
                    net_fail += 1
                if net_fail >= NET_FAIL_LIMIT:
                    await ctx.close()
                    raise NetworkDown(f"2차 캡션 보강 중 네트워크 오류 {net_fail}회 연속")
        await ctx.close()
    return filled


def abort_run(e):
    """네트워크가 끊긴 채로 만든 반쪽 결과는 버린다 — 리포트도, history 기록도 남기지 않아야
    네트워크 복구 후 다시 돌렸을 때 같은 릴스를 온전한 상태로 잡을 수 있다.
    마지막 세 줄이 연동 대시보드 실패 메시지로 노출되므로 사람이 읽을 문장으로 끝낸다."""
    print(f"\n[중단] {e}")
    print("리포트를 저장하지 않았고 history에도 기록하지 않았습니다.")
    print("네트워크 끊김(맥북 잠자기·와이파이 끊김)으로 수집을 중단했어요. 연결 확인 후 다시 시작해주세요.")
    sys.exit(2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--login", action="store_true", help="최초 1회 수동 로그인")
    ap.add_argument("--feed", action="store_true", help="🔥 현재 유행 모드: 릴스 추천 피드 기반 (키워드 불필요)")
    ap.add_argument("--swipes", type=int, default=None,
                    help="--feed 시 피드 스와이프 횟수 (기본: 국내 40 / 글로벌 10)")
    ap.add_argument("--tag", action="append", help="시드(해시태그는 #, 키워드는 그냥). 미지정 시 seeds.json")
    ap.add_argument("--days", type=int, default=14, help="업로드 최근 N일 (기본 14, 0=무제한)")
    ap.add_argument("--min-views", type=int, default=50000, help="최소 조회수 (기본 5만)")
    ap.add_argument("--scrolls", type=int, default=None,
                    help="시드당 스크롤 횟수 (기본: 국내 4 / 글로벌 8)")
    ap.add_argument("--profiles", type=int, default=24, help="2단계에서 방문할 작성자 프로필 수 (기본 24)")
    ap.add_argument("--enrich", type=int, default=20, help="3단계 캡션 보강할 상위 릴스 수 (기본 20, 0=끔)")
    ap.add_argument("--per-author", type=int, default=1, help="리포트에 계정당 최대 릴스 수 (기본 1)")
    ap.add_argument("--allow-repeats", action="store_true", help="이전 리포트에 실렸던 릴스도 다시 포함")
    ap.add_argument("--corporate", action="store_true",
                    help="🏢 기업 모드: brands.json의 기업 계정 풀을 항상 방문하고, 리포트도 기업 계정 콘텐츠만")
    ap.add_argument("--region", choices=["kr", "global"], default="kr",
                    help="이 수집의 지역 태그 (계정 뷰 분류용, 기본 kr)")
    ap.add_argument("--profile", default="profile",
                    help="브라우저 프로필 폴더명 (기본 profile). 글로벌 리서치 계정은 profile_global 등 별도 지정")
    ap.add_argument("--headless", action="store_true", help="창 안 띄우고 실행")
    ap.add_argument("--no-ai", action="store_true", help="Gemini 포맷 태깅 생략")
    ap.add_argument("--demo", action="store_true",
                    help="시연용 오프라인 모드 — 인스타 로그인·API 없이 합성 데이터로 파이프라인 실행")
    ap.add_argument("--out", default=os.path.join(HERE, "reports"))
    args = ap.parse_args()

    global PROFILE_DIR, REGION
    PROFILE_DIR = os.path.join(HERE, args.profile)
    REGION = args.region

    # 수집 예산을 지역에 맞게 배분한다.
    #   1단계a 릴스 추천 피드(/reels/) = 로그인 계정 기준으로 개인화됨
    #   1단계b explore/tags/<해시태그>  = 개인화 안 됨 (계정 언어와 무관)
    # 글로벌을 한국어 계정으로 돌리면 1단계a 수확물이 캡션 언어 필터에서 전량
    # 버려진다 → 피드는 얕게(10) 훑고 영문 해시태그를 깊게(8) 판다.
    if args.swipes is None:
        args.swipes = 10 if args.region == "global" else 40
    if args.scrolls is None:
        args.scrolls = 8 if args.region == "global" else 4

    if args.login:
        asyncio.run(login_mode())
        return

    seeds = args.tag
    if not seeds:
        if args.corporate:
            # 기업 모드 기본 시드 = 비즈니스 태그 (로테이션의 라이프스타일 시드는 기업 발굴에 무의미)
            seeds = ["#마케팅", "#광고", "#브랜딩", "#트렌드"]
        elif args.feed:
            # 피드(개인화) + 범용 카테고리 4개 로테이션 → 시청 이력에 없는 분야(뷰티 등)도 탐색
            seeds = next_category_seeds(4)
            print(f"[카테고리 로테이션] 이번 실행: {', '.join(seeds)}")
        else:
            seeds = json.load(open(os.path.join(HERE, "seeds.json"), encoding="utf-8"))["instagram"]

    # 기업 모드: 지금까지 발굴된 기업 계정 풀(폼 점수순 상위 15)을 항상 방문
    extra_authors = None
    if args.corporate:
        from brands import load_brands
        corp_pool = [r for r in load_brands().values()
                     if r.get("kind") == "기업" and r.get("region", "kr") == args.region]
        corp_pool.sort(key=lambda r: -(r.get("form_score") or 0))
        extra_authors = [r["username"] for r in corp_pool[:15]]
        print(f"[기업모드] 기존 기업 계정 {len(extra_authors)}개 방문 목록에 추가")

    if args.demo:
        # 시연 모드 — 브라우저 수집만 합성 수집기로 대체. 이후 점수·이력·지역분리·
        # 리포트 저장은 아래 실제 파이프라인을 그대로 탄다.
        from demo_data import collect_instagram
        print(f"[demo] 시연 모드 — 인스타 로그인 없이 합성 데이터로 수집합니다 (region={args.region})")
        items = collect_instagram(seeds, args.region, args.days, args.min_views, args.profiles)
        author_stats = {}
        args.no_ai = True  # Gemini 키 불필요 (태그는 합성 단계에서 이미 부착)
    else:
        try:
            items, author_stats = asyncio.run(collect(seeds, args.days, args.min_views, args.scrolls,
                                                      args.profiles, args.headless,
                                                      feed_swipes=args.swipes if args.feed else 0,
                                                      enrich_n=args.enrich,
                                                      extra_authors=extra_authors))
        except NetworkDown as e:
            abort_run(e)
    # 브랜드 레이더: 방문한 계정 판별·폼 누적 (리포트가 비어도 계정 축적은 수행)
    from brands import update_brands, write_alerts
    n_brand = update_brands(author_stats, region=args.region)
    if n_brand:
        print(f"[brands] 브랜드성 계정 누적 {n_brand}개 (brands.json)")
    if not items:
        sys.exit("결과 없음 — --min-views/--days 조건을 완화하거나 --profiles/--scrolls를 늘려보세요.")
    # 기업 모드: 리포트를 기업 계정 콘텐츠로 한정 (이번 수집에서 새로 판별된 기업도 포함)
    if args.corporate:
        corp = {u for u, r in load_brands().items() if r.get("kind") == "기업"}
        before_n = len(items)
        items = [it for it in items if it.get("author") in corp]
        print(f"[기업모드] 기업 계정 콘텐츠 {len(items)}건 (비기업 {before_n - len(items)}건 제외)")
        if not items:
            sys.exit("결과 없음 — 기업 계정 릴스가 조건을 못 넘었어요. --min-views를 낮춰보세요.")
    # 이력 반영: 재관측 릴스는 실측 Δ조회수로 점수 재계산 (shortrend식)
    update_history(items)
    for it in items:
        it["score"] = round(trend_score(
            it["views"], it["comments"],
            it["age_days"] if it["age_days"] is not None else 365,
            it["views_delta_daily"]), 1)
    # 📌 아카이브 계정 새 릴스 알림 — 계정당 캡 적용 전, 전체 릴스 기준으로 감지
    n_alert = write_alerts(items, set(load_archive_authors()))
    if n_alert:
        print(f"[alerts] 📌 계정 새 릴스 {n_alert}건 감지")
    # 지역분리: 캡션 언어로 국내/해외 콘텐츠를 갈라낸다 (캡션 없는 건 판별 불가 → 통과)
    #   global 수집 = 한글 캡션 제외 / kr 수집 = 한글 없이 영문만 있는 캡션 제외
    import re as _re
    _hang = _re.compile(r"[가-힣]")
    _lat = _re.compile(r"[A-Za-z]{3,}")
    before_n = len(items)
    if args.region == "global":
        # 캡션 + 계정 지역 이중 필터 — 글로벌은 영어 콘텐츠만: 비라틴 문자 캡션 제외,
        # 캡션이 없어도 brands.json에서 kr로 판별된 계정이면 제외 (연예인·일상 릴스 방지)
        from brands import load_brands as _lb
        _breg = _lb()
        items = [it for it in items
                 if not FOREIGN_RE.search(it.get("title") or "")
                 and (_breg.get(it.get("author") or "") or {}).get("region") != "kr"]
    else:
        # 국내 수집: 한글이 하나도 없으면서 영문(3자+)이거나 일본어·중국어 등
        # 비라틴 외국 문자가 섞인 캡션 제외 (한자만 있는 중화권 릴스가 새던 구멍)
        items = [it for it in items
                 if not ((cap := it.get("title") or "") and not _hang.search(cap)
                         and (_lat.search(cap) or FOREIGN_NO_KO_RE.search(cap)))]
    if before_n != len(items):
        what = "비영어 캡션·국내계정" if args.region == "global" else "외국어 캡션"
        print(f"[지역분리] {what} 릴스 {before_n - len(items)}건 제외")
    # 신규 우선 정책: 과거 리포트에 실렸던 릴스는 다시 싣지 않음 (--allow-repeats로 해제)
    if not args.allow_repeats:
        before_n = len(items)
        items = [it for it in items if not it.get("previously_reported")]
        if before_n != len(items):
            print(f"[신규정책] 이전 리포트에 실렸던 릴스 {before_n - len(items)}건 제외")
    # AI 태깅은 계정당 캡 이전에 — 브랜드 게이트로 걸러낸 자리를 다음 순위가 채우도록
    # (글로벌) 이번 수집의 시드를 주제로 넘겨 주제 관련성(rel)도 판정 → 주제 게이트 재료
    topics = [s.lstrip("#") for s in seeds if s] if args.region == "global" and seeds else None
    if not args.no_ai:
        from ai_tags import ai_tag_items
        n = ai_tag_items(items, topics=topics)
        if n:
            print(f"[ai] 포맷·후킹·주제 태그 {n}건")
        # 브랜드 게이트: 비즈니스 시드로만 돌린 수집이면 유머·연예인성 콘텐츠 제외
        # (캡션 없어서 판정 못 한 항목은 통과 — 확실한 것만 거른다)
        # 📌 고정 계정·이미 기업/로컬/미디어로 판별된 계정은 면제 (브랜드의 유머 콘텐츠 보호)
        if seeds and all(s in BUSINESS_SEEDS for s in seeds):
            from brands import load_brands
            trusted = set(load_archive_authors()) | {
                u for u, r in load_brands().items() if r.get("kind") in ("기업", "로컬", "미디어")}
            before_n = len(items)
            items = [it for it in items
                     if it.get("author") in trusted or (it.get("tags") or {}).get("biz") is not False]
            if before_n != len(items):
                print(f"[브랜드게이트] 단순 유머·연예인 콘텐츠 {before_n - len(items)}건 제외")
        # (글로벌) 주제 게이트: 이번 수집 주제와 내용이 무관한 단순 바이럴(동물·캐릭터 등)
        # 및 비영어(스페인어·포르투갈어 등 라틴 문자권) 콘텐츠 제외.
        # 판정 못 한 항목(캡션 없음)은 통과, 📌 고정 계정은 사용자가 고른 것이라 면제.
        if topics:
            arch = set(load_archive_authors())
            before_n = len(items)
            items = [it for it in items
                     if it.get("author") in arch
                     or ((it.get("tags") or {}).get("rel") is not False
                         and (it.get("tags") or {}).get("en") is not False)]
            if before_n != len(items):
                print(f"[주제게이트] 주제 무관·비영어 콘텐츠 {before_n - len(items)}건 제외")
    # 계정당 상위 N개만 리포트에 (한 계정이 24개씩 도배하는 것 방지 — 특히 📌 계정).
    # 계정 전체 지표는 author_stats/brands.json에 이미 반영돼 있어 손실 없음.
    items.sort(key=lambda x: -x["score"])
    per_author = {}
    capped = []
    for it in items:
        a = it["author"] or it["url"]
        per_author[a] = per_author.get(a, 0) + 1
        if per_author[a] <= args.per_author:
            capped.append(it)
    if len(capped) < len(items):
        print(f"[중복정리] 계정당 최대 {args.per_author}개 → {len(items)}건에서 {len(capped)}건으로")
    items = capped
    # 2차 캡션 보강: 최종 확정본에 '(캡션 없음)'이 남지 않게 — 스크래핑 차단이 아니라
    # 1차 보강 한도(30건) 밖이었던 릴스들. 새로 채운 캡션엔 AI 태그도 붙인다.
    capless_final = [it for it in items if not it.get("title")]
    if capless_final and args.enrich > 0:
        try:
            n = asyncio.run(enrich_final(capless_final, headless=args.headless))
        except NetworkDown as e:
            abort_run(e)
        print(f"[2차보강] 리포트 확정본 캡션 {n}/{len(capless_final)}건 채움")
        if n and not args.no_ai:
            from ai_tags import ai_tag_items
            ai_tag_items(capless_final, topics=topics)
    # (글로벌) 보강으로 캡션이 새로 생긴 항목 재검증 — 지역분리·주제 게이트는 캡션 없는
    # 항목을 '판별 불가'로 통과시켰으므로, 채워진 캡션 기준으로 언어·주제 판정을 확정한다
    if args.region == "global":
        arch = set(load_archive_authors())
        before_n = len(items)
        items = [it for it in items
                 if not FOREIGN_RE.search(it.get("title") or "")
                 and (it.get("author") in arch
                      or ((it.get("tags") or {}).get("rel") is not False
                          and (it.get("tags") or {}).get("en") is not False))]
        if before_n != len(items):
            print(f"[글로벌확정] 보강 캡션 기준 비영어·주제무관 콘텐츠 {before_n - len(items)}건 제외")
    label = "현재 유행 릴스" if args.feed else "인스타 릴스 트렌드"
    jp, hp = save_report(items, args.out, "instagram",
                         f"{label} (최근 {args.days}일, {args.min_views:,}뷰 이상)")
    mark_reported(items)
    print(f"\n완료: {len(items)}건\n  {hp}\n  {jp}")


if __name__ == "__main__":
    main()
