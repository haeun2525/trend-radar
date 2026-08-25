# -*- coding: utf-8 -*-
"""데모(오프라인) 수집기 — API 키·인스타 로그인 없이 파이프라인 전체를 돌린다.

`--demo` 플래그로 켜지며, 실제 수집 단계만 합성 데이터로 대체한다.
점수 계산·이력 추적(history.json)·리포트 저장(save_report)은 실제 코드를 그대로 탄다.
따라서 나오는 JSON·HTML 리포트는 실제 수집물과 형식이 완전히 같다.

진행 로그도 실제와 같은 마커([1단계]/[2단계]/총 후보/[3단계]/[ai])를 같은 순서로
출력하므로, 연동 대시보드 /trends의 진행률 표시가 그대로 동작한다.
"""
import random
import sys
import time
from datetime import datetime, timedelta, timezone

# ── 합성 소재 ────────────────────────────────────────────────
YT_KR = [
    ("돈 없이 시작한 브랜드가 1년 만에 한 일", "브랜드노트"),
    ("마케터가 매일 아침 30분 하는 것", "그로스일기"),
    ("첫 고객 10명 만드는 가장 빠른 방법", "스타트업메모"),
    ("인스타 팔로워보다 중요한 지표 하나", "콘텐츠랩"),
    ("사업계획서, 이 한 장이면 됩니다", "창업의정석"),
    ("퇴사 전에 반드시 해봐야 할 3가지", "직장인연구소"),
    ("광고비 0원으로 만든 첫 매출", "무자본창업"),
    ("팔리는 상세페이지의 공통점", "커머스노트"),
    ("회의를 30분으로 줄인 방법", "일잘러기록"),
    ("브랜드 이름 짓기, 이렇게 하면 망합니다", "네이밍랩"),
    ("주니어가 3개월 만에 신뢰 얻는 법", "커리어노트"),
    ("고객 인터뷰에서 절대 묻지 말아야 할 질문", "리서치일기"),
    ("숏폼 조회수가 안 나오는 진짜 이유", "숏폼연구소"),
    ("하루 3시간 아끼는 자동화 세팅", "자동화노트"),
    ("돈 되는 아이디어와 아닌 것의 차이", "아이디어랩"),
    ("협업 제안 메일, 답장 오는 문장", "아웃리치노트"),
    ("작게 시작해서 크게 키우는 순서", "성장기록"),
    ("혼자 일하는 사람의 시간 관리", "1인기업노트"),
    ("데이터 안 보고도 알 수 있는 신호", "지표읽기"),
    ("첫 직원 뽑기 전에 정해야 할 것", "조직만들기"),
    ("리브랜딩이 실패하는 흔한 패턴", "브랜드전략"),
    ("무료 도구만으로 만든 업무 시스템", "툴박스"),
    ("발표 5분 전에 하면 좋은 준비", "스피치노트"),
    ("가격 올릴 때 고객이 떠나지 않는 법", "가격전략"),
    ("매일 쓰는 기록이 만든 변화", "기록의힘"),
]

YT_EN = [
    ("How we got our first 100 customers with zero ads", "GrowthNotes"),
    ("The morning routine every marketer should steal", "BrandLab"),
    ("Why your landing page isn't converting", "CommerceDaily"),
    ("Naming a brand: what actually works", "NamingLab"),
    ("The metric that matters more than followers", "ContentScience"),
    ("Automating 3 hours out of my day", "AutomationDiary"),
    ("What to fix before hiring your first employee", "TeamNotes"),
    ("Cold emails that actually get replies", "OutreachLab"),
    ("Raising prices without losing customers", "PricingNotes"),
    ("The pitch deck slide investors read first", "StartupMemo"),
    ("Short-form views: the real reason yours stall", "ShortformLab"),
    ("Customer interviews: the question to never ask", "ResearchDiary"),
]

IG_KR = [
    ("#창업", "돈 없이 시작한 첫 달 기록", "founder.diary.demo"),
    ("#마케팅", "광고비 0원으로 만든 첫 매출", "growth.notes.demo"),
    ("#브랜딩", "브랜드 이름 짓는 순서", "brand.lab.demo"),
    ("#스타트업", "첫 고객 10명 만든 방법", "startup.memo.demo"),
    ("#자기계발", "새벽 5시에 일어나서 한 일", "morning.log.demo"),
    ("#마케팅", "인스타 도달이 떨어질 때 보는 것", "reach.notes.demo"),
    ("#창업", "사업자등록 첫날 한 일 전부", "biz.start.demo"),
    ("#브랜딩", "로고보다 먼저 정해야 하는 것", "identity.demo"),
    ("#스타트업", "혼자 일하는 사람의 하루", "solo.work.demo"),
    ("#자기계발", "기록 100일이 만든 변화", "record.100.demo"),
    ("#마케팅", "팔리는 상세페이지의 공통점", "commerce.notes.demo"),
    ("#창업", "월 매출 1000만원까지의 순서", "revenue.log.demo"),
    ("#브랜딩", "리브랜딩 전후 비교", "rebrand.demo"),
    ("#스타트업", "투자 미팅 전에 준비한 것", "pitch.diary.demo"),
    ("#자기계발", "퇴사 전 3개월 준비 목록", "quit.plan.demo"),
    ("#마케팅", "숏폼 훅 문장 만드는 법", "hook.lab.demo"),
    ("#창업", "첫 협업 제안 메일 공개", "outreach.demo"),
    ("#브랜딩", "색 하나 바꿨을 뿐인데", "color.notes.demo"),
]

FORMATS = ["정보·팁", "운동시연", "밈·유머", "비포애프터", "인터뷰"]
HOOKS = ["질문", "충격사실", "공감", "숫자제시", "반전"]
TOPICS = ["창업", "마케팅", "브랜딩", "자기계발", "커리어", "생산성", "커머스"]


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mk(platform, seed, title, author, rnd, days_max, min_views, base_views, tag_ai=True):
    """실제 수집 항목과 동일한 dict 구조로 한 건 생성."""
    age = round(rnd.uniform(0.3, max(1.0, days_max * 0.9)), 1)
    views = int(base_views * rnd.uniform(0.5, 6.0) * (1.6 if age < 3 else 1.0))
    views = max(views, min_views + rnd.randint(1000, 50000))
    comments = int(views * rnd.uniform(0.0008, 0.006))
    likes = int(views * rnd.uniform(0.02, 0.09))
    pub = datetime.now(timezone.utc) - timedelta(days=age)
    vid = "".join(rnd.choice("abcdefghijklmnopqrstuvwxyz0123456789_-") for _ in range(11))
    # 썸네일: 실제 수집이면 i.ytimg.com / 인스타 CDN URL이 들어오지만, 합성 항목은
    # 존재하지 않는 영상이라 그 주소가 깨진다(카드가 회색 빈칸으로 보임).
    # 시연 화면이 채워지도록 자리표시 이미지로 대체한다 — 세로형(9:16) 비율.
    thumb = f"https://picsum.photos/seed/{vid}/360/640"
    if platform == "youtube":
        url = f"https://www.youtube.com/shorts/{vid}"
    else:
        url = f"https://www.instagram.com/reel/{vid}/"
    item = {
        "platform": platform,
        "seed": seed,
        "url": url,
        "title": title,
        "author": author,
        "thumb": thumb,
        "views": views,
        "comments": comments,
        "likes": likes,
        "published": _iso(pub),
        "age_days": age,
        "duration_sec": rnd.randint(15, 59),
        "score": 0.0,  # 아래 파이프라인에서 trend_score로 재계산됨
    }
    if platform == "instagram":
        item["followers"] = rnd.choice([8200, 15400, 32100, 47800, 91200, 148000, 233000])
    if tag_ai:
        item["tags"] = {
            "format": rnd.choice(FORMATS),
            "hook": rnd.choice(HOOKS),
            "topic": rnd.choice(TOPICS),
            "rel": True,
            "en": platform == "youtube" and title[0].isascii(),
        }
    return item


# ── 유튜브 데모 수집 ─────────────────────────────────────────
def collect_youtube(queries, region, days, min_views, trending, categories, log=print):
    """yt_trends.py --demo 의 수집 단계 대체. 실제와 같은 진행 로그를 낸다."""
    # 매 실행마다 새 시드 — 촬영 중 재시도해도 항상 새 영상이 잡히게 한다.
    # (고정 시드면 history.json의 '이전 리포트 게재' 정책에 걸려 두 번째 실행이 빈다)
    rnd = random.Random(f"yt-{region}-{','.join(queries or [])}-{time.time()}")
    pool = YT_KR if str(region).upper() == "KR" else YT_EN
    items = []

    if trending:
        cats = categories or ["코미디", "엔터테인먼트", "노하우·스타일", "인물·블로그"]
        for cat in cats:
            time.sleep(rnd.uniform(0.7, 1.4))
            picked = rnd.sample(pool, k=min(len(pool), rnd.randint(5, 8)))
            for title, author in picked:
                items.append(_mk("youtube", str(cat), title, author, rnd, days,
                                 min_views, 180_000))
            log(f"[+] 차트 '{cat}': 쇼츠 {len(picked)}건 수집")

    for q in (queries or []):
        time.sleep(rnd.uniform(0.6, 1.2))
        picked = rnd.sample(pool, k=min(len(pool), rnd.randint(4, 7)))
        for title, author in picked:
            items.append(_mk("youtube", q, title, author, rnd, days, min_views, 90_000))
        log(f"[+] '{q}': 검색 {rnd.randint(20, 25)}건 → 필터 통과 {len(picked)}건")

    if not items:
        picked = rnd.sample(pool, k=min(len(pool), 12))
        for title, author in picked:
            items.append(_mk("youtube", "전체 차트", title, author, rnd, days,
                             min_views, 180_000))
        log(f"[+] 차트 '전체': 쇼츠 {len(picked)}건 수집")

    # url 중복 제거 (실제 수집에도 있는 단계)
    seen, uniq = set(), []
    for it in items:
        if it["url"] in seen:
            continue
        seen.add(it["url"])
        uniq.append(it)
    return uniq


# ── 인스타 데모 수집 ─────────────────────────────────────────
def collect_instagram(tags, region, days, min_views, profiles, log=print):
    """ig_trends.py --demo 의 2단계 수집 대체. 1/2/3단계 마커를 순서대로 낸다."""
    rnd = random.Random(f"ig-{region}-{','.join(tags or [])}-{time.time()}")
    seeds = tags or [s for s, _, _ in IG_KR][:6]
    seeds = list(dict.fromkeys(seeds))

    # 1단계 — 시드 브라우징
    cand = 0
    for s in seeds:
        time.sleep(rnd.uniform(0.8, 1.6))
        n = rnd.randint(18, 34)
        cand += n
        log(f"[1단계] '{s}': 후보 {n}건")
    log(f"총 후보 {cand}건 → 작성자 랭킹")

    authors = list(dict.fromkeys([a for _, _, a in IG_KR]))
    n_new = min(profiles, len(authors))
    log(f"[2단계] 방문 대상: 신규 우선 {n_new}명 + 📌아카이브 0명")

    items = []
    for i, author in enumerate(authors[:n_new], 1):
        time.sleep(rnd.uniform(0.5, 1.1))
        mine = [(s, t, a) for s, t, a in IG_KR if a == author] or [(seeds[0], "릴스", author)]
        for seed, title, _ in mine:
            items.append(_mk("instagram", seed, title, author, rnd, days,
                             min_views, 120_000))
        log(f"[2단계] @{author} 릴스 {len(mine)}건 ({i}/{n_new})")

    time.sleep(1.0)
    log(f"[3단계] 캡션 보강 {min(20, len(items))}건 완료")
    return items
