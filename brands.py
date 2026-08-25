# -*- coding: utf-8 -*-
"""브랜드 레이더 — 수집에서 만난 계정을 브랜드/개인으로 판별하고 폼 지표를 누적.

'무'에서의 발굴 원리: 트렌디하게 잘하는 브랜드는 콘텐츠가 추천 피드·검색 상위로
뚫고 나온다 → 매일 수집에서 방문하는 계정들을 AI로 판별해 브랜드만 brands.json에
쌓으면 사용자가 몰라도 풀이 자란다.

폼 점수 = 바이럴 배율(최근 릴스 조회수 중앙값 ÷ 팔로워) × (0.5 + 히트율)
- 바이럴 배율이 핵심: 팔로워 적은 기업 계정이 조회수가 터지면 = 알고리즘 픽
- 히트율(10만뷰 또는 팔로워×3 이상 릴스 비율)로 꾸준함 보정

alerts.json: 📌 아카이브 계정의 '새 릴스' (이번 수집에서 처음 봤고 3일 내 업로드)
→ 연동 대시보드 트렌드 탭 상단 배너로 보고.
"""
import json
import os
import re
import time
from datetime import datetime, timezone

import httpx

from ai_tags import _load_key

HERE = os.path.dirname(os.path.abspath(__file__))
BRANDS_PATH = os.path.join(HERE, "brands.json")
ALERTS_PATH = os.path.join(HERE, "alerts.json")

CLASSIFY_PROMPT = """인스타그램 계정들을 분류해줘. username·소개용 캡션·팔로워를 보고 kind를 판정:
- "기업": 회사·기관·제품 브랜드의 공식/마케팅 계정 (예: 현대오토에버, 듀오링고, 디즈니)
- "로컬": 가게·식당·카페·병원 등 지역 사업장 계정
- "미디어": 언론·매거진·커뮤니티·정보큐레이션 계정
- "개인": 개인 크리에이터·인플루언서

입력(JSON): {payload}

출력: [{{"u": "<username 그대로>", "kind": "기업|로컬|미디어|개인", "name": "<브랜드/계정 한글명 추정, 모르면 null>"}}] JSON 배열만."""


_HANGUL = re.compile(r"[가-힣]")
_LATIN = re.compile(r"[A-Za-z]{3,}")


def content_region(stats, default):
    """캡션 언어로 계정의 국내/해외 소속 판정 — 한글 있으면 kr, 영문만이면 global.
    캡션 샘플이 없으면 수집 지역(default)을 따른다."""
    caps = [c for c in (stats.get("caption_samples") or []) if c]
    if not caps:
        return default
    if any(_HANGUL.search(c) for c in caps):
        return "kr"
    if any(_LATIN.search(c) for c in caps):
        return "global"
    return default


def load_brands():
    try:
        return json.load(open(BRANDS_PATH, encoding="utf-8"))
    except Exception:
        return {}


def form_score(stats):
    vr = stats.get("viral_ratio")
    if vr is None:
        return None
    return round(vr * (0.5 + (stats.get("hit_rate") or 0)), 2)


def classify_accounts(author_stats):
    """미분류 계정을 Gemini로 브랜드/개인 판별. {username: {kind, name}} 반환."""
    key = _load_key()
    if not key:
        print("[brands] GEMINI_KEY 없음 — 분류 생략")
        return {}
    payload = [{
        "u": s["username"],
        "captions": s.get("caption_samples") or [],
        "followers": s.get("followers"),
    } for s in author_stats]
    out = {}
    with httpx.Client(timeout=60) as client:
        for i in range(0, len(payload), 25):
            chunk = payload[i:i + 25]
            try:
                r = client.post(
                    "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
                    params={"key": key},
                    json={
                        "contents": [{"parts": [{"text": CLASSIFY_PROMPT.format(payload=json.dumps(chunk, ensure_ascii=False))}]}],
                        "generationConfig": {"response_mime_type": "application/json"},
                    },
                )
                r.raise_for_status()
                text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                for row in json.loads(text):
                    if row.get("u"):
                        out[row["u"]] = {"kind": row.get("kind"), "name": row.get("name")}
            except Exception as e:
                print(f"[brands] 분류 배치 실패(무시): {e}")
    return out


def update_brands(author_stats, region="kr"):
    """이번 수집의 계정 폼 지표를 brands.json에 누적. 신규 계정은 AI 판별.

    region: "kr" | "global" — 이 수집이 국내/해외 어느 탭 소속인지. 신규 계정에만 스탬프
    (기존 계정의 지역은 유지 — 처음 발견된 맥락 기준).
    """
    if not author_stats:
        return 0
    brands = load_brands()
    today = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d")
    unknown = [s for a, s in author_stats.items() if a not in brands]
    kinds = classify_accounts(unknown) if unknown else {}
    n_brand = 0
    for a, s in author_stats.items():
        rec = brands.get(a)
        if rec is None:
            k = kinds.get(a) or {}
            rec = brands[a] = {
                "username": a,
                "name": k.get("name"),
                "kind": k.get("kind") or "개인",
                # 수집 지역이 아니라 콘텐츠 언어 기준 — 글로벌 수집에서 만난 한국 계정은 kr로
                "region": content_region(s, region),
                "first_seen": today,
                "history": [],
            }
        rec["last_seen"] = today
        snap = {
            "d": today,
            "followers": s.get("followers"),
            "viral_ratio": s.get("viral_ratio"),
            "hit_rate": s.get("hit_rate"),
            "median_views": s.get("median_views"),
            "max_views_30d": s.get("max_views_30d"),
            "recent30_count": s.get("recent30_count"),
            "reels_sampled": s.get("reels_sampled"),
        }
        # 같은 날 재수집이면 마지막 스냅샷 교체
        if rec["history"] and rec["history"][-1]["d"] == today:
            rec["history"][-1] = snap
        else:
            rec["history"].append(snap)
        rec["history"] = rec["history"][-30:]
        rec["form_score"] = form_score(s)
        rec["best_recent_url"] = s.get("best_recent_url")
        rec["best_recent_thumb"] = s.get("best_recent_thumb")
        rec["max_views_30d"] = s.get("max_views_30d")
        rec["followers"] = s.get("followers")
        if rec["kind"] in ("기업", "로컬", "미디어"):
            n_brand += 1
    with open(BRANDS_PATH, "w", encoding="utf-8") as f:
        json.dump(brands, f, ensure_ascii=False, indent=1)
    return n_brand


def write_alerts(items, archived):
    """📌 아카이브 계정의 새 릴스 감지 → alerts.json (매 수집 덮어쓰기)."""
    fresh = [it for it in items
             if it.get("author") in archived
             and (it.get("appearances") or 0) <= 1
             and it.get("age_days") is not None and it["age_days"] <= 3]
    fresh.sort(key=lambda x: -x["views"])
    data = {
        "ts": datetime.now(timezone.utc).astimezone().isoformat(),
        "items": [{k: it.get(k) for k in
                   ("author", "url", "title", "views", "age_days", "thumb")} for it in fresh[:10]],
    }
    with open(ALERTS_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    return len(fresh)
