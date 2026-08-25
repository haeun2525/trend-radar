# -*- coding: utf-8 -*-
"""수집된 릴스/쇼츠에 AI 태그 부착 — snipit의 '의미 기반 검색' 축소판.

Gemini(flash)로 각 콘텐츠의 포맷·후킹 방식·주제를 태깅해서
키워드가 아니라 "포맷이 밈인 것", "후킹이 질문형인 것"처럼 걸러볼 수 있게 한다.
캡션이 있는 항목만 태깅한다(캡션 없으면 판단 근거가 없음).

키: GEMINI_KEY(또는 GEMINI_API_KEY) 환경변수. 없으면 태깅만 건너뛴다.
실패해도 수집 결과에는 영향 없음 (태그만 빠짐).
"""
import json
import os

import httpx

# 예전에는 다른 프로젝트의 .env 를 대신 읽었는데, 남의 컴퓨터에선 있을 리 없는
# 경로라 지웠다. 이제 환경변수(.env)에만 의존한다.
OUTREACH_ENV = os.environ.get("GEMINI_ENV_FILE", "")

FORMATS = ["밈·유머", "정보·팁", "운동시연", "브이로그", "비포애프터", "인터뷰·토크", "제품홍보", "챌린지", "기타"]
HOOKS = ["질문", "충격사실", "공감", "금지·경고", "숫자리스트", "비교", "없음"]

PROMPT = """숏폼 마케터를 위해 릴스/쇼츠를 분류해줘. 각 항목의 캡션을 보고:
- format: {formats} 중 하나
- hook: 캡션 첫 문장의 후킹 방식. {hooks} 중 하나
- topic: 주제를 한국어 2어절 이내로 (예: "브랜드 마케팅", "직장 밈")
- biz: 브랜드·기업 마케팅 레퍼런스로 참고할 가치가 있으면 true.
  브랜드·제품·서비스와 무관한 단순 유머 클립, 연예인(아이돌·배우·팬덤) 콘텐츠,
  드라마·예능 클립, 셀럽 일상이면 false. 단, 계정명(author)이 기업·브랜드·스타트업으로
  보이면 유머·밈 콘텐츠라도 브랜드 마케팅이므로 true.
{rel_rule}
입력(JSON): {payload}

출력: [{{"i": <입력의 i 그대로>, "format": "...", "hook": "...", "topic": "...", "biz": true{rel_out}}}] JSON 배열만."""

# topics가 주어진 수집(글로벌 주제 게이트용)에만 붙는 추가 판정 규칙
REL_RULE = """- rel: 이번 수집 주제({topics})와 '내용'이 관련된 콘텐츠면 true.
  주제와 무관한 동물·캐릭터·일상·연예인·챌린지 등 단순 바이럴이면 false.
  계정이 브랜드여도 내용이 주제와 무관하면 false — 예: 주제가 ai·startup·marketing일 때
  AI 툴 시연·창업 조언·광고 캠페인은 true, 캐릭터 애니메이션·고양이 클립은 false.
- en: 캡션이 영어 콘텐츠면 true. 러시아어·스페인어·포르투갈어·인도네시아어·힌디어 등
  다른 언어가 주가 되면 false. 캡션이 해시태그·이모지뿐이라 판별이 어려우면 true."""


def _load_key():
    key = os.environ.get("GEMINI_KEY") or os.environ.get("GEMINI_API_KEY")
    if key:
        return key
    try:
        for line in open(OUTREACH_ENV, encoding="utf-8"):
            if line.strip().startswith("GEMINI_KEY"):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return None


def ai_tag_items(items, batch_size=30, topics=None):
    """items를 제자리에서 태깅. 태그된 개수를 반환.
    topics(이번 수집의 주제 목록/문자열)를 주면 주제 관련성(rel)도 함께 판정한다
    — 글로벌 수집의 '주제 게이트'용. 미지정 시 기존과 동일하게 동작."""
    key = _load_key()
    if not key:
        print("[ai] GEMINI_KEY 없음 — 태깅 생략")
        return 0
    targets = [(i, it) for i, it in enumerate(items) if (it.get("title") or "").strip()]
    if not targets:
        return 0
    if isinstance(topics, (list, tuple)):
        topics = ", ".join(t for t in topics if t)
    rel_rule = REL_RULE.format(topics=topics) if topics else ""
    rel_out = ', "rel": true, "en": true' if topics else ""
    tagged = 0
    with httpx.Client(timeout=60) as client:
        for start in range(0, len(targets), batch_size):
            chunk = targets[start:start + batch_size]
            payload = [{"i": i, "author": it.get("author"), "caption": it["title"][:150]} for i, it in chunk]
            prompt = PROMPT.format(formats="/".join(FORMATS), hooks="/".join(HOOKS),
                                   payload=json.dumps(payload, ensure_ascii=False),
                                   rel_rule=rel_rule, rel_out=rel_out)
            try:
                r = client.post(
                    "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
                    params={"key": key},
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {"response_mime_type": "application/json"},
                    },
                )
                r.raise_for_status()
                text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                for row in json.loads(text):
                    idx = row.get("i")
                    if isinstance(idx, int) and 0 <= idx < len(items):
                        tags = {
                            "format": row.get("format"),
                            "hook": row.get("hook"),
                            "topic": row.get("topic"),
                            "biz": row.get("biz"),
                        }
                        if topics:
                            tags["rel"] = row.get("rel")
                            tags["en"] = row.get("en")
                        items[idx]["tags"] = tags
                        tagged += 1
            except Exception as e:
                print(f"[ai] 태깅 배치 실패(무시): {e}")
    return tagged
