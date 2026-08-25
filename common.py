# -*- coding: utf-8 -*-
"""reels-radar 공통: 트렌드 점수 계산 + 이력 추적 + HTML 리포트 생성.

트렌드 점수 (shortrend.com 산정 방식 참고해 개선):
  score = velocity × 댓글참여 보정 × 최신성 보너스
- velocity: 재관측된 릴스면 **실측 일일 증가량**(스냅샷 간 Δ조회수/일),
  처음 본 릴스면 평균 속도(views/경과일)로 근사
- 댓글 보정: 1 + min(댓글/조회수 × 100, 1.0) — 최대 2배
- 최신성 보너스: 오늘 +20% → 7일 이상 0% 선형 감소 (shortrend 곡선)
"""
import html
import json
import os
import time
from datetime import datetime, timezone

HISTORY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "history.json")


def trend_score(views, comments, age_days, delta_daily=None):
    if not views:
        return 0.0
    if delta_daily is not None and delta_daily > 0:
        velocity = delta_daily
    else:
        velocity = views / max(age_days, 0.5)
    comment_ratio = (comments or 0) / views
    boost = 1.0 + min(comment_ratio * 100, 1.0)
    recency = 1.2 - min(max(age_days, 0) / 7.0, 1.0) * 0.2
    return velocity * boost * recency


def update_history(items):
    """리포트 간 이력 추적 (shortrend식 '증가량' 랭킹의 재료).

    history.json: url → {first_seen, last_seen, appearances, snaps: [{t, v}]}
    각 item에 채워 넣는 필드:
      appearances      — 지금까지 수집에서 등장한 횟수 (2+ = 지속 유행)
      views_delta_daily — 직전 스냅샷 대비 일일 조회수 증가량 (재관측 시에만)
      prev_views       — 직전 스냅샷 조회수
    """
    try:
        hist = json.load(open(HISTORY_PATH, encoding="utf-8"))
    except Exception:
        hist = {}
    now = time.time()
    today = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d")
    for it in items:
        h = hist.get(it["url"])
        if h is None:
            h = {"first_seen": today, "appearances": 0, "snaps": []}
            hist[it["url"]] = h
        # 같은 날 재실행은 등장 횟수로 안 세고 스냅샷만 갱신
        if h.get("last_seen") != today:
            h["appearances"] = h.get("appearances", 0) + 1
        h["last_seen"] = today
        prev = None
        for s in reversed(h["snaps"]):
            if now - s["t"] >= 0.5 * 86400:  # 최소 반나절 간격의 과거 스냅샷만 Δ 계산에 사용
                prev = s
                break
        it["appearances"] = h["appearances"]
        it["previously_reported"] = bool(h.get("reported_at"))  # 과거 리포트에 실렸던 릴스
        it["prev_views"] = prev["v"] if prev else None
        if prev and it.get("views"):
            days = (now - prev["t"]) / 86400
            it["views_delta_daily"] = round((it["views"] - prev["v"]) / days)
        else:
            it["views_delta_daily"] = None
        h["snaps"].append({"t": int(now), "v": it.get("views") or 0})
        h["snaps"] = h["snaps"][-10:]
    with open(HISTORY_PATH, "w", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False)
    return items


def mark_reported(items):
    """리포트에 실린 릴스를 기록 — 다음 수집부터 같은 릴스는 리포트에서 제외."""
    try:
        hist = json.load(open(HISTORY_PATH, encoding="utf-8"))
    except Exception:
        hist = {}
    today = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d")
    for it in items:
        h = hist.setdefault(it["url"], {"first_seen": today, "appearances": 1, "snaps": []})
        h.setdefault("reported_at", today)
    with open(HISTORY_PATH, "w", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False)


def fmt_num(n):
    if n is None:
        return "-"
    if n >= 100_000_000:
        return f"{n/100_000_000:.1f}억"
    if n >= 10_000:
        return f"{n/10_000:.1f}만"
    if n >= 1_000:
        return f"{n/1_000:.1f}천"
    return str(n)


def save_report(items, out_dir, platform, title):
    """items: dicts with url, title, author, views, comments, likes,
    published(iso str or None), age_days, score, seed"""
    os.makedirs(out_dir, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M")
    items = sorted(items, key=lambda x: -x["score"])

    json_path = os.path.join(out_dir, f"{platform}_{ts}.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)

    rows = []
    for i, it in enumerate(items, 1):
        age = f'{it["age_days"]:.1f}일' if it.get("age_days") is not None else "-"
        rows.append(f"""<tr>
<td>{i}</td>
<td class="t"><a href="{html.escape(it['url'])}" target="_blank">{html.escape((it.get('title') or '(제목 없음)')[:80])}</a>
  <div class="a">@{html.escape(it.get('author') or '?')} · <span class="seed">{html.escape(it.get('seed') or '')}</span></div></td>
<td class="n">{fmt_num(it.get('views'))}</td>
<td class="n">{fmt_num(it.get('comments'))}</td>
<td class="n">{fmt_num(it.get('likes'))}</td>
<td class="n">{age}</td>
<td class="n score">{fmt_num(int(it['score']))}</td>
</tr>""")

    html_doc = f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<title>{html.escape(title)}</title>
<style>
body{{font-family:-apple-system,'Apple SD Gothic Neo',sans-serif;margin:24px;background:#fafafa;color:#222}}
h1{{font-size:20px}} .meta{{color:#888;font-size:13px;margin-bottom:16px}}
table{{border-collapse:collapse;width:100%;background:#fff;box-shadow:0 1px 3px rgba(0,0,0,.08)}}
th,td{{padding:8px 10px;border-bottom:1px solid #eee;font-size:14px;text-align:left}}
th{{background:#f0f0f0;position:sticky;top:0}}
td.n{{text-align:right;white-space:nowrap}} td.t a{{color:#1a56db;text-decoration:none}}
.a{{color:#999;font-size:12px;margin-top:2px}} .seed{{color:#b46;}}
.score{{font-weight:700;color:#0a7}}
</style></head><body>
<h1>{html.escape(title)}</h1>
<div class="meta">생성: {datetime.now(timezone.utc).astimezone().strftime('%Y-%m-%d %H:%M')} · 총 {len(items)}건 · 점수 = 일평균 조회수 × 댓글참여 보정(최대 2배)</div>
<table><thead><tr><th>#</th><th>콘텐츠</th><th>조회수</th><th>댓글</th><th>좋아요</th><th>업로드 경과</th><th>트렌드 점수</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table>
</body></html>"""
    html_path = os.path.join(out_dir, f"{platform}_{ts}.html")
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(html_doc)
    return json_path, html_path
