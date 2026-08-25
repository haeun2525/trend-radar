# -*- coding: utf-8 -*-
"""유튜브 쇼츠 트렌드 수집기 — 공식 YouTube Data API v3 사용.

키워드별로 최근 N일 내 업로드된 쇼츠(4분 미만)를 조회수순으로 검색하고,
조회수·댓글수·업로드일을 종합한 트렌드 점수로 정렬해 HTML/JSON 리포트 생성.

사용:
  python3 yt_trends.py                       # seeds.json의 youtube 키워드 사용
  python3 yt_trends.py --q "창업" --q "마케팅"
  python3 yt_trends.py --days 14 --min-views 50000

API 키: YOUTUBE_API_KEY 또는 GOOGLE_API_KEY 환경변수.
같은 폴더의 .env 파일에 적어 두면 그것도 읽는다.
쿼터: search 1회=100유닛(일 10,000유닛 기본) → 키워드 ~90개/일까지 무료.
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import httpx

from common import trend_score, save_report, update_history, mark_reported

HERE = os.path.dirname(os.path.abspath(__file__))
DOTENV = os.path.join(HERE, ".env")


def load_api_key():
    key = os.environ.get("YOUTUBE_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if key:
        return key
    # 환경변수가 없으면 같은 폴더의 .env 를 직접 읽는다 (터미널을 새로 열어도 되게)
    if os.path.exists(DOTENV):
        for line in open(DOTENV, encoding="utf-8"):
            line = line.strip()
            if line.startswith(("YOUTUBE_API_KEY", "GOOGLE_API_KEY")) and "=" in line:
                v = line.split("=", 1)[1].strip().strip('"').strip("'")
                if v:
                    return v
    sys.exit(
        "유튜브 API 키가 없습니다.\n"
        "  1) .env.example 을 복사해서 .env 를 만들고\n"
        "  2) YOUTUBE_API_KEY= 뒤에 발급받은 키를 붙여넣으세요.\n"
        "  발급 방법은 README 의 '5단계'를 보세요."
    )


def iso_duration_seconds(d):
    """PT1M30S → 90"""
    import re
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", d or "")
    if not m:
        return None
    h, mi, s = (int(x) if x else 0 for x in m.groups())
    return h * 3600 + mi * 60 + s


HANGUL_RE = re.compile(r"[가-힣]")

# 비라틴 문자권 스크립트 — 키릴·히브리·아랍·태국·데바나가리·타밀·가나·한자·한글
FOREIGN_RE = re.compile(
    "[\u0400-\u04ff\u0590-\u06ff\u0e00-\u0e7f"
    "\u0900-\u0d7f\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]")


def korean_signal(sn):
    """제목·채널명에 한글이 있거나 기본/오디오 언어가 ko면 한국 콘텐츠로 판정."""
    if HANGUL_RE.search(f"{sn.get('title', '')} {sn.get('channelTitle', '')}"):
        return True
    lang = (sn.get("defaultAudioLanguage") or sn.get("defaultLanguage") or "").lower()
    return lang.startswith("ko")


def english_signal(sn):
    """(글로벌) 영어 콘텐츠 판정 — 명시 언어가 en이 아니거나 제목·채널명에 비라틴
    문자가 있으면 False. 라틴 문자 비영어(스페인어 등)는 AI 태깅(en)에서 마저 거른다."""
    lang = (sn.get("defaultAudioLanguage") or sn.get("defaultLanguage") or "").lower()
    if lang and not lang.startswith("en"):
        return False
    return not FOREIGN_RE.search(f"{sn.get('title', '')} {sn.get('channelTitle', '')}")


# 유튜브 공식 카테고리 ID (연동 대시보드 팝업의 칩과 같은 목록).
# 전체 차트는 한국에서 음악이 24건 중 21건을 차지해 쓸 게 거의 안 남는다
# (2026-07-29 실측) → 카테고리별로 차트를 따로 받아 합치는 쪽이 훨씬 잘 나온다.
YT_CATEGORIES = {
    "23": "코미디", "24": "엔터테인먼트", "26": "노하우·스타일", "22": "인물·블로그",
    "20": "게임", "17": "스포츠", "28": "과학기술", "27": "교육",
    "25": "뉴스·정치", "19": "여행·이벤트", "15": "동물", "2": "자동차",
    "10": "음악", "1": "영화·애니",
}
# 글로벌(US 등) 수집은 카드 시드 라벨도 영어로 — 연동 대시보드 팝업 표기와 맞춘다.
YT_CATEGORIES_EN = {
    "23": "Comedy", "24": "Entertainment", "26": "Howto & Style", "22": "People & Blogs",
    "20": "Gaming", "17": "Sports", "28": "Science & Tech", "27": "Education",
    "25": "News & Politics", "19": "Travel & Events", "15": "Pets & Animals",
    "2": "Autos & Vehicles", "10": "Music", "1": "Film & Animation",
}


def cat_labels(region):
    return YT_CATEGORIES if (region or "KR").upper() == "KR" else YT_CATEGORIES_EN
# 카테고리 미지정 시 기본 묶음 — 마케팅 레퍼런스로 쓸 만한 것들
DEFAULT_YT_CATEGORIES = ["23", "24", "26", "22"]


def trending_shorts(client, key, region, max_sec, category=None):
    """공식 mostPopular 차트에서 쇼츠만 추출 — 키워드 없는 '실시간 바이럴'.
    category(videoCategoryId)를 주면 그 카테고리 차트만 받는다."""
    vids, token = [], None
    for _ in range(3):  # 최대 150편 중 쇼츠만 골라냄
        params = {"part": "snippet,statistics,contentDetails", "chart": "mostPopular",
                  "regionCode": region, "maxResults": 50, "key": key}
        if category:
            params["videoCategoryId"] = category
        if token:
            params["pageToken"] = token
        r = client.get("https://www.googleapis.com/youtube/v3/videos", params=params)
        r.raise_for_status()
        data = r.json()
        vids += data.get("items", [])
        token = data.get("nextPageToken")
        if not token:
            break
    out = {}
    for it in vids:
        dur = iso_duration_seconds(it.get("contentDetails", {}).get("duration"))
        if dur is not None and dur <= max_sec:
            out[it["id"]] = it
    return out


def trending_by_categories(client, key, region, max_sec, categories):
    """카테고리별 차트를 순회해 합친다. 지역·카테고리 조합에 차트가 없으면
    유튜브가 400을 주는데(예: 일부 지역의 특정 카테고리), 그건 건너뛴다."""
    merged = {}
    labels = cat_labels(region)
    for cid in categories:
        label = labels.get(cid, cid)
        try:
            got = trending_shorts(client, key, region, max_sec, category=cid)
        except httpx.HTTPStatusError as e:
            print(f"[trending] {label}({cid}) 차트 없음/실패: {e.response.status_code} — 건너뜀")
            continue
        new = {v: it for v, it in got.items() if v not in merged}
        # 어느 카테고리 차트에서 건졌는지 기록 — 카드 시드 라벨에 쓴다.
        # 영상 자체의 categoryId는 차트 카테고리와 다를 수 있어(스포츠 차트에
        # categoryId=22 영상이 섞임) 사용자가 고른 쪽을 표시해야 헷갈리지 않는다
        for it in new.values():
            it["_chart_cat"] = label
        merged.update(new)
        print(f"[trending] {label}({cid}) 쇼츠 {len(got)}건 (신규 {len(new)}건)")
    return merged


def search_shorts(client, key, q, days, region, max_results):
    published_after = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    r = client.get("https://www.googleapis.com/youtube/v3/search", params={
        "part": "snippet", "q": q, "type": "video",
        "videoDuration": "short",  # 4분 미만 (쇼츠 근사)
        "publishedAfter": published_after,
        "order": "viewCount", "regionCode": region, "relevanceLanguage": "ko" if region == "KR" else "en",
        "maxResults": max_results, "key": key,
    })
    r.raise_for_status()
    return [it["id"]["videoId"] for it in r.json().get("items", [])]


def video_stats(client, key, video_ids):
    out = {}
    for i in range(0, len(video_ids), 50):
        r = client.get("https://www.googleapis.com/youtube/v3/videos", params={
            "part": "snippet,statistics,contentDetails",
            "id": ",".join(video_ids[i:i + 50]), "key": key,
        })
        r.raise_for_status()
        for it in r.json().get("items", []):
            out[it["id"]] = it
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--q", action="append", help="검색 키워드(복수 지정 가능). 미지정 시 seeds.json")
    ap.add_argument("--trending", action="store_true", help="키워드 없이 공식 mostPopular 차트에서 쇼츠 추출")
    ap.add_argument("--category", action="append",
                    help=f"--trending 카테고리 ID (반복 지정). 미지정 시 기본 묶음 "
                         f"{'·'.join(YT_CATEGORIES[c] for c in DEFAULT_YT_CATEGORIES)}. "
                         f"선택 가능: {', '.join(f'{k}={v}' for k, v in YT_CATEGORIES.items())}")
    ap.add_argument("--all-categories", action="store_true",
                    help="--trending에서 카테고리 구분 없이 통합 차트 (음악·애니 제외 필터 적용)")
    ap.add_argument("--days", type=int, default=14, help="업로드 최근 N일 (기본 14)")
    ap.add_argument("--min-views", type=int, default=50000, help="최소 조회수 (기본 5만)")
    ap.add_argument("--max-per-q", type=int, default=25, help="키워드당 검색 수 (기본 25)")
    ap.add_argument("--region", default="KR")
    ap.add_argument("--max-sec", type=int, default=180, help="영상 최대 길이 초 (기본 180=쇼츠)")
    ap.add_argument("--top", type=int, default=30,
                    help="리포트에 담을 최대 건수 (트렌드 점수 상위, 기본 30, 0=무제한)")
    ap.add_argument("--no-ai", action="store_true", help="Gemini 포맷 태깅 생략")
    ap.add_argument("--allow-repeats", action="store_true", help="이전 리포트에 실렸던 영상도 다시 포함")
    ap.add_argument("--demo", action="store_true",
                    help="시연용 오프라인 모드 — API 키 없이 합성 데이터로 파이프라인 전체를 실행")
    ap.add_argument("--out", default=os.path.join(HERE, "reports"))
    args = ap.parse_args()

    queries = args.q
    if not queries and not args.trending:
        seeds_path = os.path.join(HERE, "seeds.json")
        queries = json.load(open(seeds_path, encoding="utf-8"))["youtube"]

    # 시연 모드 — 유튜브 API 호출만 합성 수집기로 대체하고, 이후 점수·이력·리포트
    # 단계는 아래 실제 파이프라인을 그대로 탄다 (--no-ai 강제: Gemini 키 불필요).
    if args.demo:
        from demo_data import collect_youtube
        print(f"[demo] 시연 모드 — API 호출 없이 합성 데이터로 수집합니다 (region={args.region})")
        cat_names = [cat_labels(args.region).get(c, c) for c in (args.category or [])]
        demo_items = collect_youtube(
            queries or [], args.region, args.days, args.min_views,
            args.trending, cat_names)
        _finish(demo_items, args, queries, no_ai=True)
        return

    key = load_api_key()
    items, seen = [], set()

    def add_item(vid, it, seed_label, skip_days=False):
        sn, st = it["snippet"], it.get("statistics", {})
        dur = iso_duration_seconds(it.get("contentDetails", {}).get("duration"))
        if dur is not None and dur > args.max_sec:
            return False
        views = int(st.get("viewCount", 0))
        if views < args.min_views:
            return False
        pub = datetime.fromisoformat(sn["publishedAt"].replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - pub).total_seconds() / 86400
        if skip_days is False and age > args.days:
            return False
        items.append({
            "platform": "youtube", "seed": seed_label,
            "url": f"https://www.youtube.com/shorts/{vid}",
            "title": sn["title"], "author": sn["channelTitle"],
            "thumb": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
            "views": views,
            "comments": int(st.get("commentCount", 0)),
            "likes": int(st.get("likeCount", 0)) if st.get("likeCount") else None,
            "published": sn["publishedAt"], "age_days": round(age, 1),
            "duration_sec": dur,
            "score": round(trend_score(views, int(st.get("commentCount", 0)), age), 1),
        })
        return True

    with httpx.Client(timeout=30) as client:
        if args.trending:
            # 공식 차트 = 이미 '실시간 인기' 검증된 풀이라 날짜 필터는 안 건다
            # 카테고리를 골랐으면 그 차트들만 합치고, '전체'면 예전처럼 통합 차트를 받는다
            cats = [c for c in (args.category or []) if c]
            whole_chart = "all" in cats or not cats and args.all_categories
            if whole_chart:
                chart = trending_shorts(client, key, args.region, args.max_sec)
            else:
                chart = trending_by_categories(
                    client, key, args.region, args.max_sec, cats or DEFAULT_YT_CATEGORIES)
            # 유튜브 차트는 지역 코드와 무관하게 글로벌 영상이 섞여 내려옴 →
            # KR 차트는 한국 콘텐츠만, 그 외 지역 차트는 영어 콘텐츠만 남긴다.
            # 음악·애니 제외는 '전체 차트'일 때만 — 사용자가 그 카테고리를 직접 고른
            # 경우엔 원하는 걸 빼버리면 안 된다
            kept, dropped, music = {}, 0, 0
            for vid, it in chart.items():
                if whole_chart and it["snippet"].get("categoryId") in ("10", "1"):
                    music += 1
                elif korean_signal(it["snippet"]) if args.region == "KR" else english_signal(it["snippet"]):
                    kept[vid] = it
                else:
                    dropped += 1
            picked = "전체" if whole_chart else ", ".join(
                cat_labels(args.region).get(c, c) for c in (cats or DEFAULT_YT_CATEGORIES))
            # 시드 라벨에 카테고리를 남긴다 — 카드에서 어느 차트에서 왔는지 보이게
            n = 0
            for vid, it in kept.items():
                cat = it.get("_chart_cat")
                seed_label = f"🔥{args.region} {cat} 차트" if cat else f"🔥{args.region} 실시간차트"
                if add_item(vid, it, seed_label, skip_days=True):
                    n += 1
            print(f"[trending] {args.region} mostPopular({picked}) → 쇼츠 {len(chart)}건, "
                  f"음악·애니 {music}건 + 언어 불일치 {dropped}건 제외, 필터 통과 {n}건")
        for q in (queries or []):
            try:
                ids = search_shorts(client, key, q, args.days, args.region, args.max_per_q)
            except httpx.HTTPStatusError as e:
                print(f"[!] '{q}' 검색 실패: {e.response.status_code} {e.response.text[:200]}")
                continue
            stats = video_stats(client, key, [v for v in ids if v not in seen])
            fresh = 0
            for vid, it in stats.items():
                seen.add(vid)
                sn, st = it["snippet"], it.get("statistics", {})
                # 언어 필터 — 검색은 relevanceLanguage를 줘도 타 언어권 영상이 잔뜩 섞인다.
                # KR = 한국 콘텐츠만(제목·채널에 한글 또는 명시 언어 ko),
                # 그 외 = 영어만(비라틴 문자·en 아닌 명시 언어 제외).
                # 2026-07-30: KR엔 필터가 없어 '마케팅' 검색 30건 중 19건이 힌디·스페인어·
                # 태국어·아랍어 영상이었다 → 차트 경로(korean_signal)와 기준을 맞춤.
                if args.region.upper() == "KR":
                    if not korean_signal(sn):
                        continue
                elif not english_signal(sn):
                    continue
                dur = iso_duration_seconds(it.get("contentDetails", {}).get("duration"))
                if dur is not None and dur > args.max_sec:
                    continue
                views = int(st.get("viewCount", 0))
                if views < args.min_views:
                    continue
                comments = int(st.get("commentCount", 0))
                likes = int(st.get("likeCount", 0)) if st.get("likeCount") else None
                pub = datetime.fromisoformat(sn["publishedAt"].replace("Z", "+00:00"))
                age = (datetime.now(timezone.utc) - pub).total_seconds() / 86400
                items.append({
                    "platform": "youtube", "seed": q,
                    "url": f"https://www.youtube.com/shorts/{vid}",
                    "title": sn["title"], "author": sn["channelTitle"],
                    "thumb": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
                    "views": views, "comments": comments, "likes": likes,
                    "published": sn["publishedAt"], "age_days": round(age, 1),
                    "duration_sec": dur,
                    "score": round(trend_score(views, comments, age), 1),
                })
                fresh += 1
            print(f"[+] '{q}': 검색 {len(ids)}건 → 필터 통과 {fresh}건")

    _finish(items, args, queries)


def _finish(items, args, queries, no_ai=False):
    """수집 이후 공통 마무리 — 이력 반영 → 상한 컷 → AI 태깅 → 리포트 저장.
    실제 수집(main)과 시연 모드(--demo)가 같은 코드를 타도록 분리."""
    if not items:
        sys.exit("결과 없음 — --min-views를 낮추거나 --days를 늘려보세요.")
    # 이력 반영: 재관측 영상은 실측 Δ조회수로 점수 재계산
    update_history(items)
    for it in items:
        it["score"] = round(trend_score(it["views"], it["comments"], it["age_days"],
                                        it["views_delta_daily"]), 1)
    if not args.allow_repeats:
        before_n = len(items)
        items = [it for it in items if not it.get("previously_reported")]
        if before_n != len(items):
            print(f"[신규정책] 이전 리포트에 실렸던 영상 {before_n - len(items)}건 제외")
    if not items:
        sys.exit("결과 없음 — 전부 이전 리포트에 실렸던 영상이에요. --allow-repeats로 다시 볼 수 있어요.")
    # 카테고리별 차트는 풀이 커서(KR 기본 묶음 = 5만뷰 기준 363건, 100만뷰로 올려도 138건)
    # 조회수 문턱으로는 안 줄어든다 → 트렌드 점수 상위만 남긴다. AI 태깅 앞에 둬서
    # 버릴 영상에 Gemini 호출을 낭비하지 않는다.
    if args.top and len(items) > args.top:
        items.sort(key=lambda x: -x["score"])
        qset = set(queries or [])
        keep, taken = [], set()
        # 차트와 키워드 검색을 같이 돌린 수집(연동 대시보드 '내가 추가한 카테고리')에서는
        # 차트 항목의 조회수가 압도적이라 점수 상위만 자르면 검색분이 통째로 밀려난다
        # → 키워드당 최소 몫을 먼저 확보하고 남은 자리를 점수순으로 채운다
        if qset and args.trending:
            per_q = max(1, args.top // (len(qset) + 2))
            for q in qset:
                for it in [x for x in items if x["seed"] == q][:per_q]:
                    keep.append(it)
                    taken.add(id(it))
            if keep:
                print(f"[상한] 검색 키워드 {len(qset)}개에 각 최대 {per_q}건 우선 배정 ({len(keep)}건)")
        # 카테고리 차트를 여러 개 돌리면 코미디·엔터의 조회수 속도가 압도적이라
        # 점수순으로만 자르면 상위 30건을 그 둘이 독식한다(실측 26/30).
        # 노하우·교육처럼 느리게 도는 카테고리도 볼 수 있게 카테고리별 몫을 먼저 준다.
        cats = [c for c in dict.fromkeys(x.get("seed") for x in items) if c]
        if args.trending and len(cats) > 1:
            per_c = max(1, (args.top - len(keep)) // len(cats))
            for c in cats:
                for it in [x for x in items if x.get("seed") == c and id(x) not in taken][:per_c]:
                    keep.append(it)
                    taken.add(id(it))
            print(f"[상한] 카테고리 {len(cats)}개에 각 최대 {per_c}건 배분 ({len(keep)}건)")
        for it in items:
            if len(keep) >= args.top:
                break
            if id(it) not in taken:
                keep.append(it)
                taken.add(id(it))
        print(f"[상한] 트렌드 점수 상위 {args.top}건만 리포트 (후보 {len(items)}건에서 컷)")
        items = sorted(keep, key=lambda x: -x["score"])[:args.top]
    if not (args.no_ai or no_ai):
        from ai_tags import ai_tag_items
        # 검색어를 주제로 넘겨 관련성(rel) 판정 → 주제 무관 바이럴 제외.
        # 2026-07-30: 국내(KR)도 켰다. '창업'으로 검색하면 창업과 무관한 인기 쇼츠가
        # 그대로 들어오던 문제. 단 영어 판정(en)은 글로벌 전용 — KR에 걸면 한국어
        # 영상이 전부 떨어진다(아래 gate_en).
        topics = queries or None
        n = ai_tag_items(items, topics=topics)
        if n:
            print(f"[ai] 포맷·후킹·주제 태그 {n}건")
        if topics:
            before_n = len(items)
            # 주제 게이트는 키워드 검색으로 담은 것만 (seed == 검색어). 공식 차트 항목은
            # 검색어와 무관하게 뽑힌 거라 관련성으로 떨어뜨리면 차트가 통째로 날아간다
            # — 연동 대시보드 팝업에서 '내가 추가한 카테고리'를 차트와 같이 고를 때 발생
            qset = set(queries or [])
            gate_en = args.region.upper() != "KR"  # 영어 게이트는 글로벌만
            items = [it for it in items
                     if it["seed"] not in qset
                     or ((it.get("tags") or {}).get("rel") is not False
                         and (not gate_en or (it.get("tags") or {}).get("en") is not False))]
            if before_n != len(items):
                print(f"[주제게이트] 주제 무관{'·비영어' if gate_en else ''} 영상 "
                      f"{before_n - len(items)}건 제외")
            if not items:
                sys.exit("결과 없음 — 주제와 맞는 영상이 없었어요. 검색어를 바꿔보세요.")
    jp, hp = save_report(items, args.out, "youtube",
                         f"유튜브 쇼츠 트렌드 (최근 {args.days}일, {args.min_views:,}뷰 이상)")
    mark_reported(items)
    print(f"\n완료: {len(items)}건\n  {hp}\n  {jp}")


if __name__ == "__main__":
    main()
