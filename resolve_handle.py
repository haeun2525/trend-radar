# -*- coding: utf-8 -*-
"""브랜드명 → 인스타 계정 후보 해석 (topsearch API, 로그인 세션 사용).

사용: python3 resolve_handle.py "현대제철"
출력(stdout): {"candidates": [{"username", "full_name", "verified"}]} JSON 한 줄
연동 대시보드 트렌드 탭의 '계정 직접 추가'가 shell-out으로 호출한다.

주의: 수집(ig_trends)이 도는 동안엔 같은 브라우저 프로필을 못 열어 실패할 수 있음
→ {"error": "..."} 반환.
"""
import asyncio
import json
import sys

from playwright.async_api import async_playwright

from ig_trends import PROFILE_DIR


async def resolve(query):
    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            PROFILE_DIR, headless=True, viewport={"width": 1280, "height": 900}, locale="ko-KR",
        )
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto("https://www.instagram.com/", wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(2500)
        if "accounts/login" in page.url:
            await ctx.close()
            return {"error": "로그인 세션 만료 — ig_trends.py --login 필요"}
        body = await page.evaluate(
            """async (q) => {
                const r = await fetch('/api/v1/web/search/topsearch/?context=blended&query=' + encodeURIComponent(q),
                                      {headers: {'x-ig-app-id': '936619743392459141'}});
                return await r.text();
            }""", query)
        await ctx.close()
    data = json.loads(body)
    cands = []
    for u in (data.get("users") or [])[:6]:
        uu = u.get("user", {})
        if uu.get("username"):
            cands.append({
                "username": uu["username"],
                "full_name": uu.get("full_name"),
                "verified": bool(uu.get("is_verified")),
            })
    return {"candidates": cands}


def main():
    if len(sys.argv) < 2 or not sys.argv[1].strip():
        print(json.dumps({"error": "검색어가 없습니다"}, ensure_ascii=False))
        return
    try:
        out = asyncio.run(resolve(sys.argv[1].strip()))
    except Exception as e:
        out = {"error": f"검색 실패: {e}"}
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
