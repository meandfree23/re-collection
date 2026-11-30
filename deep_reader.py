"""
RE:COLLECTION Deep Reader (free Gemini flash-lite tier, stdlib only)

각 항목의 원문을 실제로 읽고 다음을 만든다.
  - title_ko   : 뜻이 살아있는 한국어 헤드라인
  - summary_ko : 원문 사실에 근거한 한국어 설명 2~3문장
  - lens / why_now / mechanism / sensory / transfer : 큐레이터 인사이트
  - keywords, evidence(원문 인용), kind, depth, grounding
그리고 날짜별로 그날 읽은 항목들을 엮은 '오늘의 편집 노트'를 만든다.

결과는 data/deep_reads.json(항목별, URL 키), data/daily_notes.json(날짜별)에
캐시되며, build_pages.py가 렌더링 시점에 덮어씌운다. 원본 수집 데이터(data/daily/*.json)는
건드리지 않으므로 self_heal_guardian의 중복제거 로직에 영향을 주지 않는다.

환경변수
  GEMINI_API_KEY        (필수, 쉼표로 여러 개 가능)
  DEEP_MAX_ITEMS        한 번 실행에서 새로 읽을 최대 항목 수 (기본 60)
  DEEP_TIME_BUDGET      초 단위 시간 예산 (기본 1500)
  DEEP_CONCURRENCY      동시 요청 수 (기본 4)
  DEEP_MAX_NOTES        한 번 실행에서 만들 최대 날짜 노트 수 (기본 6)
  DEEP_ONLY_DATES       쉼표 구분 날짜만 처리 (테스트용)
"""
import os
import re
import json
import time
import glob
import html
import random
import threading
from html.parser import HTMLParser
from urllib import request, error
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor, as_completed, CancelledError
from datetime import datetime, timezone, timedelta

import research_kit as rk

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
DAILY_DIR = os.path.join(DATA_DIR, "daily")
ARCHIVE_FILE = os.path.join(DATA_DIR, "daily_archive.json")
CACHE_FILE = os.path.join(DATA_DIR, "deep_reads.json")
NOTES_FILE = os.path.join(DATA_DIR, "daily_notes.json")
FAIL_FILE = os.path.join(DATA_DIR, "deep_failures.json")
MAX_FAILS = 3  # 같은 항목이 3번 실패하면(안전 필터 차단 등) 더 이상 재시도하지 않음
DEPTH_VERSION = 2  # 가치 점수 기준 버전 (2 = 2026-09-26 엄격 기준)
MAX_RESCORE = int(os.environ.get("DEEP_MAX_RESCORE", "20"))  # 한 번 실행에서 재채점할 최대 묶음 수(묶음당 20건)

DEPTH_RUBRIC = """가치 점수(depth) 엄격 기준 — 후하게 주지 말 것. 애매하면 낮은 쪽.
5 = 드물다(하루 1~3건, 전체의 10% 안팎). 구체적인 작업(프로젝트·전시·작품·필름·컬렉션)이고, 원문이 충분하며,
    선례와 분명히 다른 기법·재료·구조·연출 발상이 있고, 감독이 내일 콘티에 옮길 수 있는 장치가 선명하다. 셋 다 충족해야 5.
4 = 구체적인 작업이고 원문이 충분하며 눈여겨볼 장치가 하나 이상 있지만, 선례가 뚜렷하거나 적용 범위가 좁다. (약 25%)
3 = 평범한 소개. 정보는 있으나 해석·적용 여지가 적다. 대부분의 기사가 여기. (약 40%)
2 = 제품 출시, 셀럽·부동산 주거 소개, 브랜드 홍보성, 공모·수상자 발표, 행사 공지, 라운드업 중 한두 가지 흥미 요소만 있는 것. (약 20%)
1 = 뉴스레터·팟캐스트 묶음, 광고성, 원문 확인이 거의 안 되는 것. (약 5%)
상한: grounding이 thin이면 최대 2, partial이면 최대 3. 종류가 리스트·라운드업/행사·공모/뉴스·이슈면 최대 3.
제품·오브제/브랜드·캠페인은 기법이 정말 새롭지 않으면 최대 3. '유명한 건축가·브랜드'라는 이유만으로 올리지 않는다.
원문이 짧아도 리서치 자료(공식 페이지·위키백과·과거 기사)로 작업과 맥락이 확인되면 그만큼 인정한다. 반대로 자료가 없으면 해석을 부풀리지 않는다."""

KST = timezone(timedelta(hours=9))
VERSION = 3  # 3 = 2-Hop 공식·About + Wikidata P856 + 한/영 위키 + OpenAlex + 고품질 아카이브
MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.1-flash-lite-preview"]
MODEL_MIN_INTERVAL = 4.3  # 15 RPM 무료 한도 안쪽

MAX_ITEMS = int(os.environ.get("DEEP_MAX_ITEMS", "60"))
TIME_BUDGET = int(os.environ.get("DEEP_TIME_BUDGET", "1500"))
CONCURRENCY = int(os.environ.get("DEEP_CONCURRENCY", "4"))
MAX_NOTES = int(os.environ.get("DEEP_MAX_NOTES", "6"))
REWRITE_NOTES = os.environ.get("DEEP_REWRITE_NOTES", "") == "1"
NOTE_VERSION = 3
ONLY_DATES = [d.strip() for d in os.environ.get("DEEP_ONLY_DATES", "").split(",") if d.strip()]
KEYS = [k.strip() for k in os.environ.get("GEMINI_API_KEY", "").split(",") if k.strip()]

START = time.time()
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")


def log(*a):
    print("[deep]", *a, flush=True)


def time_left():
    return TIME_BUDGET - (time.time() - START)


def url_key(u):
    if not u:
        return ""
    try:
        p = urlparse(u.strip())
        path = p.path.rstrip("/")
        return f"{p.netloc.lower().replace('www.', '')}{path}"
    except Exception:
        return u.strip().split("?")[0].rstrip("/")


def hangul_ratio(s):
    s = s or ""
    letters = re.findall(r"[A-Za-z\uac00-\ud7a3]", s)
    if not letters:
        return 0.0
    return len(re.findall(r"[\uac00-\ud7a3]", s)) / len(letters)


# ---------------------------------------------------------------------------
# 1. 원문 읽기 (표준 라이브러리 HTML 파서)
# ---------------------------------------------------------------------------
BOILER = re.compile(
    r"(newsletter|subscribe|sign up|inbox|cookie|all rights reserved|advertis|"
    r"follow us|share this|related stories|read more|click here|terms of use|"
    r"privacy policy|받은 편지함|뉴스레터|구독)", re.I)


class ArticleParser(HTMLParser):
    SKIP = {"script", "style", "noscript", "nav", "footer", "aside", "form", "header", "svg", "button", "figure"}
    BLOCK = {"p", "h2", "h3", "li", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.cur = None
        self.blocks = []
        self.meta = {}

    def handle_starttag(self, tag, attrs):
        if tag == "meta":
            a = dict(attrs)
            k = (a.get("property") or a.get("name") or "").lower()
            if k in ("og:description", "description", "og:title") and a.get("content"):
                self.meta.setdefault(k, a.get("content"))
            return
        if tag in self.SKIP:
            self.skip_depth += 1
            return
        if self.skip_depth == 0 and tag in self.BLOCK:
            self.cur = [tag, []]

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip_depth > 0:
            self.skip_depth -= 1
            return
        if self.cur is not None and tag == self.cur[0]:
            text = re.sub(r"\s+", " ", "".join(self.cur[1])).strip()
            if text:
                self.blocks.append((tag, text))
            self.cur = None

    def handle_data(self, data):
        if self.skip_depth == 0 and self.cur is not None:
            self.cur[1].append(data)


def fetch_article(url, limit=7000):
    try:
        req = request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en,ko;q=0.8"})
        with request.urlopen(req, timeout=20) as r:
            raw = r.read(2_500_000)
            charset = r.headers.get_content_charset() or "utf-8"
        doc = raw.decode(charset, errors="replace")
    except Exception as e:
        return "", {}, f"fetch_error:{type(e).__name__}"
    p = ArticleParser()
    try:
        p.feed(doc)
    except Exception:
        pass
    parts, total = [], 0
    for tag, t in p.blocks:
        if tag == "p" and len(t) < 45:
            continue
        if tag != "p" and len(t) < 12:
            continue
        if BOILER.search(t) and len(t) < 260:
            continue
        line = t if tag == "p" else f"[{tag}] {t}"
        parts.append(line)
        total += len(line)
        if total > limit:
            break
    return "\n".join(parts)[:limit], p.meta, "ok"


# ---------------------------------------------------------------------------
# 2. Gemini 호출 (무료 flash-lite 3종 회전 + 키 회전)
# ---------------------------------------------------------------------------
class Pool:
    def __init__(self):
        self.lock = threading.Lock()
        self.slots = [{"key": k, "model": m, "next": 0.0, "dead": False} for k in KEYS for m in MODELS]
        random.shuffle(self.slots)
        self.calls = 0

    def acquire(self, avoid=None):
        while True:
            with self.lock:
                live = [s for s in self.slots if not s["dead"] and s is not avoid]
                if not live:
                    live = [s for s in self.slots if not s["dead"]]
                if not live:
                    return None
                now = time.time()
                s = min(live, key=lambda x: x["next"])
                wait = s["next"] - now
                if wait <= 0:
                    s["next"] = now + MODEL_MIN_INTERVAL
                    self.calls += 1
                    return s
            time.sleep(min(max(wait, 0.2), 5))

    def penalize(self, slot, seconds=None, dead=False):
        with self.lock:
            if dead:
                slot["dead"] = True
            else:
                slot["next"] = max(slot["next"], time.time() + (seconds or 60))


POOL = None


def gemini_json(system, user, schema, temperature=0.55, tries=4):
    last = None
    avoid = None
    for attempt in range(tries):
        if time_left() < 20:
            raise TimeoutError("time budget exhausted")
        slot = POOL.acquire(avoid)
        if slot is None:
            raise RuntimeError("all model slots exhausted for today")
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {
                "temperature": temperature,
                "responseMimeType": "application/json",
                "responseSchema": schema,
            },
        }
        url = (f"https://generativelanguage.googleapis.com/v1beta/models/{slot['model']}:generateContent"
               f"?key={slot['key']}")
        req = request.Request(url, data=json.dumps(body).encode("utf-8"),
                              headers={"Content-Type": "application/json"}, method="POST")
        try:
            with request.urlopen(req, timeout=90) as r:
                data = json.loads(r.read().decode("utf-8"))
            parts = data["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            return json.loads(text), slot["model"]
        except error.HTTPError as e:
            msg = ""
            try:
                msg = e.read().decode("utf-8", "replace")
            except Exception:
                pass
            last = f"HTTP {e.code} {slot['model']}"
            if e.code == 429:
                if "PerDay" in msg or "per_day" in msg.lower():
                    POOL.penalize(slot, dead=True)
                    log("daily quota exhausted:", slot["model"])
                else:
                    m = re.search(r'"retryDelay":\s*"(\d+)', msg)
                    POOL.penalize(slot, int(m.group(1)) + 2 if m else 60)
            elif e.code == 404:
                POOL.penalize(slot, dead=True)
            elif e.code in (500, 502, 503, 504):
                POOL.penalize(slot, 20)
            else:
                POOL.penalize(slot, 30)
            avoid = slot
        except (ValueError, KeyError, IndexError) as e:
            last = f"parse {type(e).__name__} {slot['model']}"
            avoid = slot
        except Exception as e:
            last = f"{type(e).__name__} {slot['model']}"
            POOL.penalize(slot, 15)
            avoid = slot
    raise RuntimeError(last or "gemini failed")


# ---------------------------------------------------------------------------
# 3. 프롬프트
# ---------------------------------------------------------------------------
ITEM_SYSTEM = """당신은 한국어 데일리 저널 RE:COLLECTION의 수석 큐레이터입니다.
다루는 영역: 공간·건축, 동시대 미술, 미디어 아트·모션, 아방가르드 패션.
독자: 광고·영상 감독, 크리에이티브 디렉터, 공간 디자이너. 이들은 단순 소식이 아니라 '내일의 프로젝트 콘티와 공간 설계에 직결되는 날카로운 감각적 결단'을 원합니다.
우리가 추구하는 4대 리서치 진화 축:
1. [지형·기후 순응]: 건축과 구조물이 척박한 지형, 적설, 바람, 기후를 어떻게 형태적/생태적 장치로 번역했는가.
2. [산업 골조·유산의 전유]: 기존 건물의 뼈대를 박제하거나 해체하여 새로운 기능과 시간의 레이어를 얹는 방식.
3. [물리적 시간과 아날로그 물성]: 산화된 금속, 16mm 필름의 입자, 손으로 빚은 도자, 비정형 석재 등 디지털 피로를 돌파하는 물질의 무게.
4. [문턱의 해체와 사회적 시노그래피]: 계급과 경계를 지우고 관람객과 도시를 공간의 주체로 끌어들이는 공공적 동선 설계.

반드시 지킬 것
1. 사실은 제공된 원문·RSS 요약·[리서치 자료]에서만 가져옵니다. 자료에 없는 수치·이름·연도·장소를 만들지 않습니다. 당신의 기억은 자료가 아닙니다.
   [리서치 자료]는 원문 속 인물·작업과 같은 대상임이 분명할 때만 씁니다(동명이인·다른 작품 주의). 쓴 자료 번호는 sources_used에 넣습니다.
2. 모든 출력은 자연스러운 한국어입니다. 번역투(‘~하는 것이다’, ‘~를 통해’ 남발, ‘~에 있어서’) 금지. 영어 문장을 그대로 두지 않습니다.
   고유명사는 한국어로 적고, 처음 등장할 때만 괄호로 원어를 붙입니다. 예: 장 누벨(Jean Nouvel)
3. 상투어 금지: ‘새로운 영감’, ‘공감각적 경험’, ‘경계를 허문다’, ‘시대정신을 투영’, ‘압도적 몰입감’, ‘깊은 울림’, ‘새로운 지평’.
   대신 구체적인 재료·치수·기법·빛·동선·사람의 행동으로 말합니다.
4. 인사이트는 원문 사실에서 한 걸음 더 나간 해석입니다. 해석마다 근거가 되는 사실을 문장 안에 함께 붙입니다.
5. 원문이 얇거나(뉴스레터 묶음, 목록형, 보도자료, 광고성) 내용 확인이 어려우면 grounding을 'thin'으로 두고 인사이트를 짧고 신중하게 씁니다. 모르는 것은 추측하지 않습니다.
6. 문장은 짧고 단단하게. 한 문장에 하나의 생각.
7. 문체는 모든 필드에서 '~다'로 끝나는 평서체로 통일합니다. '~합니다', '~해야 합니다', '~할 수 있습니다' 금지.
8. lens는 지시문('확인해야 한다', '주목하라')이 아니라 관찰과 해석이 담긴 단언입니다.
   좋은 예: '종이를 강철처럼, 강철을 종이처럼 다뤄 두 재료의 무게감을 맞바꾼다.'
   나쁜 예: '재료의 경계를 허무는 새로운 시도에 주목해야 한다.'
9. transfer는 감독이 내일 콘티에 바로 쓸 수 있을 만큼 구체적으로: 무엇을, 어떤 샷/조명/재료/동선으로.

""" + DEPTH_RUBRIC

ITEM_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "title_ko": {"type": "STRING", "description": "원제의 뜻과 핵심이 살아있는 한국어 헤드라인, 18~42자. 직역 금지."},
        "summary_ko": {"type": "STRING", "description": "무엇을·누가·어디서·어떻게를 담은 사실 설명 2~3문장, 110~220자."},
        "lens": {"type": "STRING", "description": "큐레이터의 시선: 이것을 왜 봐야 하는지 한 문장, 35~75자. 구체적이고 날카롭게."},
        "why_now": {"type": "STRING", "description": "왜 지금인가: 동시대 흐름 속 의미 1~2문장."},
        "mechanism": {"type": "STRING", "description": "작동 방식: 재료·빛·구조·동선·편집 등 구체 장치가 어떻게 효과를 만드는지 1~2문장."},
        "sensory": {"type": "STRING", "description": "감각과 물성: 현장/화면에서 실제로 느껴질 질감·빛·소리·스케일 1~2문장."},
        "transfer": {"type": "STRING", "description": "연출로 가져갈 것: 광고·영상·공간 연출에 옮길 수 있는 구체적 아이디어 1~2문장."},
        "context": {"type": "STRING", "description": "계보·맥락(자료에 적힌 사실만, 추측·일반론 금지): 리서치 자료에 근거해 작가·스튜디오의 이전 작업, 기관 배경, 선례, RE:COLLECTION 과거 기사와의 연결을 2~3문장. 자료가 없으면 원문 범위에서 1문장."},
        "findings": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
            "text": {"type": "STRING", "description": "원문 밖 자료에서 새로 확인한 사실 한 문장(한국어). quote의 내용을 그대로 옮긴 것이어야 하며 숫자·연도·범위를 바꾸지 말 것."},
            "s": {"type": "INTEGER", "description": "근거 자료 번호(S1이면 1)"},
            "quote": {"type": "STRING", "description": "그 자료 본문에서 글자 그대로 복사한 근거 구절(원어, 8~30단어). 번역·요약 금지."}},
            "required": ["text", "s", "quote"]},
            "description": "리서치 노트: 원문 밖 자료에서 확인한 사실 0~4개. [리서치 자료]에 관련 사실(연도·수치·이력·선례·기술)이 있으면 2~4개 추출하고, 자료가 없거나 무관하면 빈 배열."},
        "sources_used": {"type": "ARRAY", "items": {"type": "INTEGER"}, "description": "실제로 사용한 리서치 자료 번호"},
        "keywords": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "한국어 키워드 3~5개, 각 2~8자"},
        "evidence": {"type": "STRING", "description": "원문에서 그대로 옮긴 짧은 구절(원어 그대로, 30단어 이내). 없으면 빈 문자열."},
        "kind": {"type": "STRING", "enum": ["프로젝트", "전시", "작가·인터뷰", "제품·오브제", "브랜드·캠페인", "영상·필름", "런웨이·컬렉션", "뉴스·이슈", "리스트·라운드업", "행사·공모"]},
        "depth": {"type": "INTEGER", "description": "가치 점수 1~5. 시스템 지침의 엄격 기준을 따를 것. 대부분 3, 5는 드물다."},
        "grounding": {"type": "STRING", "enum": ["full", "partial", "thin"]},
        "depth_reason": {"type": "STRING", "description": "왜 그 가치 점수인지 한국어 한 문장(25~60자), 구체적으로, '~다'로 끝냄"},
    },
    "required": ["title_ko", "summary_ko", "lens", "why_now", "mechanism", "sensory", "transfer",
                 "context", "findings", "sources_used", "keywords", "evidence", "kind", "depth", "grounding", "depth_reason"],
}

NOTE_SYSTEM = """당신은 한국어 데일리 저널 RE:COLLECTION의 편집장입니다.
그날 실린 항목들의 큐레이터 메모를 읽고, 서로 다른 기사 사이를 잇는 흐름을 찾아 '오늘의 편집 노트'를 씁니다.
규칙: 제공된 항목 정보 밖의 사실을 지어내지 않습니다. 상투어(‘새로운 영감’, ‘공감각’, ‘경계를 허문다’, ‘시대정신’) 금지.
항목 이름을 구체적으로 부르며 연결합니다. 짧고 단단한 한국어 문장, '~다'로 끝나는 평서체.
깊이 점수가 높은 항목을 중심에 두고, 홍보성·목록형 항목은 흐름의 근거로 쓰지 않습니다.
헤드라인 규칙: 그날 항목에서 나온 구체적인 이미지·사물·장면을 두 개 이상 붙여 씁니다.
  좋은 예(형식만 참고, 단어를 가져오지 말 것): '물에 잠긴 계단과 소금으로 지은 벽'  /  '새벽 세탁소의 형광등, 사막의 거울'
  금지 단어(헤드라인·흐름 이름): 물성, 서사, 공간의, 감각, 재구성, 해체, 변주, 본질, 층위, 지형, 기록, 시선, 실체.
흐름 이름도 추상어 대신 구체적인 공통점으로 짓습니다(예: '버려진 건물의 두 번째 쓰임', '손이 남긴 자국').
편집 노트는 '이번 호는 ~에 주목한다' 같은 상투적 첫 문장 없이, 가장 강한 항목의 구체적 장면으로 바로 시작합니다."""

NOTE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "headline": {"type": "STRING", "description": "오늘 호를 관통하는 한 줄, 14~34자"},
        "editorial": {"type": "STRING", "description": "편집 노트 3~4문장, 180~320자. 구체 항목을 두세 개 불러 연결."},
        "threads": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "name": {"type": "STRING", "description": "흐름 이름 4~14자"},
                    "note": {"type": "STRING", "description": "이 흐름이 무엇인지 1~2문장"},
                    "refs": {"type": "ARRAY", "items": {"type": "INTEGER"}, "description": "해당 항목 번호 2~5개"},
                },
                "required": ["name", "note", "refs"],
            },
            "description": "2~3개의 흐름",
        },
    },
    "required": ["headline", "editorial", "threads"],
}


PLAN_SYSTEM = """당신은 RE:COLLECTION의 리서처입니다. 기사 본문을 읽고, 더 깊이 이해하려면 무엇을 찾아봐야 할지 정합니다.
- entities: 기사 핵심 인물·스튜디오·브랜드·기관·작품·장소(원어 표기 그대로) 최대 5개.
  wiki에는 영어 위키백과에서 찾을 검색어(정확한 고유명)를 넣되, 문서가 있을 법한 인물·스튜디오·기관·브랜드·작품·특정 건물만.
  도시·국가·지역·일반 개념(Paris, Murano, Brazil, glass 등)은 절대 넣지 말고 빈 문자열.
- primary_links: 아래 링크 후보 중 작가·스튜디오·기관·브랜드의 공식 페이지나 프로젝트 원 출처일 가능성이 높은 번호 최대 3개. 쇼핑·광고·무관한 링크 제외.
- questions: 이 기사를 깊이 이해하기 위해 확인할 질문 2개(한국어)."""

PLAN_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "entities": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
            "name": {"type": "STRING"},
            "type": {"type": "STRING", "enum": ["인물", "스튜디오", "브랜드", "기관", "작품", "장소", "기타"]},
            "wiki": {"type": "STRING"}}, "required": ["name", "type", "wiki"]}},
        "primary_links": {"type": "ARRAY", "items": {"type": "INTEGER"}},
        "questions": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": ["entities", "primary_links", "questions"],
}

ARCHIVE_SNAPSHOT = {}


def gather_research(item, body, meta, links):
    """계획 → 공식 페이지(2-Hop)·Wikidata P856·위키백과(영/한)·과거 아카이브·OpenAlex 수집."""
    cands = rk.candidate_links(item.get("url", ""), links)
    link_lines = "\n".join(f"{i}. {c['text'] or '(텍스트 없음)'} — {c['url']}" for i, c in enumerate(cands, 1)) or "(없음)"
    plan_prompt = (f"원제: {item.get('original_title', '')}\n출처: {item.get('source_name', '')}\n"
                   f"본문(앞부분):\n{(body or meta.get('og:description', '') or item.get('snippet', ''))[:3500]}\n\n"
                   f"[본문 속 링크 후보]\n{link_lines}")
    try:
        plan, _ = gemini_json(PLAN_SYSTEM, plan_prompt, PLAN_SCHEMA, temperature=0.2)
    except TimeoutError:
        raise
    except Exception:
        plan = {"entities": [], "primary_links": [], "questions": []}
    ents = [e for e in plan.get("entities", []) if isinstance(e, dict) and e.get("name")][:5]
    for e in ents:
        if e.get("type") in ("장소", "기타") and not re.search(r"(museum|gallery|house|tower|building|pavilion|church|hall|centre|center|palace|station)", e.get("wiki", ""), re.I):
            e["wiki"] = ""
    sources = []
    seen_roots = set()

    # 1) 공식 페이지 / 1차 출처 (본문 링크 + 2-Hop /about·/studio)
    for n in (plan.get("primary_links") or [])[:3]:
        if isinstance(n, int) and 1 <= n <= len(cands):
            c = cands[n - 1]
            txt, m2, st = rk.fetch_official_with_about(c["url"], limit=2600)
            if st == "ok" and len(txt) >= 150:
                sources.append({"type": "공식·1차", "title": (m2.get("og:title") or c["text"] or c["host"])[:90],
                                "url": c["url"], "text": txt[:2600]})
                seen_roots.add(rk._root(rk._host(c["url"])))

    # 2) Wikidata 프로필 + 공식 웹사이트(P856) 자동 발굴
    specific_ents = [e for e in ents if e.get("type") in ("인물", "스튜디오", "브랜드", "기관", "작품")]
    for e in specific_ents[:2]:
        wd = rk.wikidata_profile(e["name"])
        if not wd:
            continue
        off_u = wd.get("official_url") or ""
        if off_u and rk._root(rk._host(off_u)) not in seen_roots and len(sources) < 5:
            txt, m2, st = rk.fetch_official_with_about(off_u, limit=2400)
            if st == "ok" and len(txt) >= 150:
                sources.append({"type": "공식·1차", "title": (m2.get("og:title") or wd["title"])[:90],
                                "url": off_u, "text": txt[:2400]})
                seen_roots.add(rk._root(rk._host(off_u)))
        if not any(s_["url"] == wd["url"] for s_ in sources):
            sources.append({"type": "Wikidata", "title": wd["title"], "url": wd["url"], "text": wd["text"]})

    # 3) 위키백과 (영어 우선, 한국어 폴백)
    wiki_done = 0
    for e in ents:
        if wiki_done >= 2:
            break
        q = (e.get("wiki") or "").strip()
        if not q:
            continue
        w = rk.wiki_intro(q)
        if w and not any(s_["url"] == w["url"] for s_ in sources):
            sources.append({"type": "위키백과", "title": w["title"], "url": w["url"], "text": w["text"]})
            wiki_done += 1

    # 4) RE:COLLECTION 과거 기사 (깊이·최신순)
    names = [e["name"] for e in ents]
    specific = [e["name"] for e in specific_ents]
    for mtc in rk.archive_matches(specific, ARCHIVE_SNAPSHOT, url_key(item.get("url", "")), url_key):
        why = f" / 왜 지금: {mtc['why_now']}" if mtc.get("why_now") else ""
        sources.append({"type": "RE:COLLECTION 과거 기사", "title": mtc["title"], "url": mtc["url"],
                        "text": f"{mtc['summary']} / 큐레이터의 시선: {mtc['lens']}{why} (공통 대상: {mtc['match']})"})

    # 5) OpenAlex 학술·비평 맥락 (외부 자료가 부족하거나 미디어아트/현대미술인 경우)
    ext_cnt = sum(1 for s_ in sources if s_["type"] in ("공식·1차", "위키백과", "Wikidata"))
    if (ext_cnt < 2 or item.get("genre") in ("MEDIA FACADE & 3D", "CONTEMPORARY ART")) and specific:
        for oa in rk.openalex_context(specific[0], max_n=1):
            if not any(s_["url"] == oa["url"] for s_ in sources):
                sources.append({"type": "학술·비평", "title": oa["title"][:90], "url": oa["url"], "text": oa["text"]})

    return sources, names, [q for q in plan.get("questions", []) if isinstance(q, str)][:2]


def _norm(t):
    t = (t or "").lower()
    t = re.sub(r"[\u2018\u2019\u201c\u201d\"'`]", "", t)
    t = re.sub(r"[^\w\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def quote_found(quote, text):
    q = _norm(quote)
    if len(q) < 25:
        return False
    tn = _norm(text)
    if q in tn:
        return True
    words = q.split()
    # 앞뒤가 조금 잘려도 인정: 8단어 연속 일치
    for i in range(0, max(1, len(words) - 7)):
        if " ".join(words[i:i + 8]) in tn:
            return True
    return False


def build_item_prompt(item, body, meta, status):
    return f"""[메타]
출처: {item.get('source_name', '')}
분류: {item.get('genre', '')}
원제: {item.get('original_title', '')}
기계번역 제목(참고만, 오역 가능): {item.get('title', '')}
RSS 요약(기계번역일 수 있음): {item.get('snippet', '')}
og:description: {meta.get('og:description', meta.get('description', ''))}
원문 수집 상태: {status}, 본문 길이 {len(body)}자

[원문 본문]
{body if body else '(본문을 가져오지 못함. 메타 정보만으로 신중하게 작성)'}
"""


BANNED = ["새로운 영감", "공감각적 경험", "경계를 허", "시대정신을 투영", "압도적 몰입", "깊은 울림", "새로운 지평"]


def valid_item(d):
    for k in ("title_ko", "summary_ko", "lens", "transfer"):
        if not isinstance(d.get(k), str) or len(d[k].strip()) < 8:
            return f"missing {k}"
    if hangul_ratio(d["title_ko"]) < 0.35 and not re.search(r"[\uac00-\ud7a3]{2,}", d["title_ko"]):
        return "title not korean"
    if hangul_ratio(d["summary_ko"]) < 0.55:
        return "summary not korean"
    if hangul_ratio(d["lens"]) < 0.5:
        return "lens not korean"
    return None


def clean_item(d):
    for k in ("title_ko", "summary_ko", "lens", "why_now", "mechanism", "sensory", "transfer", "evidence", "depth_reason"):
        v = d.get(k, "")
        v = re.sub(r"\s+", " ", str(v)).strip()
        d[k] = v
    d["keywords"] = [re.sub(r"\s+", " ", str(k)).strip().lstrip("#") for k in (d.get("keywords") or []) if str(k).strip()][:5]
    try:
        d["depth"] = max(1, min(5, int(d.get("depth", 3))))
    except Exception:
        d["depth"] = 3
    return d


CAP3_KINDS = {"리스트·라운드업", "행사·공모", "뉴스·이슈"}
CAP3_SOFT_KINDS = {"제품·오브제", "브랜드·캠페인"}


def cap_depth(d, soft_ok=False):
    """모델이 준 점수에 기계적 상한을 적용한다."""
    try:
        v = max(1, min(5, int(d.get("depth", 3))))
    except Exception:
        v = 3
    g = d.get("grounding")
    if g == "thin":
        v = min(v, 2)
    elif g == "partial":
        v = min(v, 3)
    if d.get("kind") in CAP3_KINDS:
        v = min(v, 3)
    if d.get("kind") in CAP3_SOFT_KINDS and not soft_ok:
        v = min(v, 3)
    research_chars = ((d.get("research") or {}).get("chars") or 0) if (d.get("research") or {}).get("used") else 0
    if d.get("source_chars", 9999) + research_chars < 600:
        v = min(v, 2)
    if d.get("cliche_hits"):
        v = min(v, 4)
    return v


def read_one(item):
    body, meta, links, status = rk.fetch_page(item.get("url", ""))
    sources, entities, questions = gather_research(item, body, meta, links)
    prompt = build_item_prompt(item, body, meta, status)
    if sources:
        blocks = [f"[S{i}] ({s_['type']}) {s_['title']} — {s_['url']}\n{s_['text']}" for i, s_ in enumerate(sources, 1)]
        prompt += "\n[리서치 자료]\n" + "\n\n".join(blocks)
    else:
        prompt += "\n[리서치 자료]\n(추가 자료를 찾지 못함. context는 원문 범위에서만 짧게, findings는 빈 배열)"
    if questions:
        prompt += "\n\n[리서처가 던진 질문 — 자료로 답할 수 있는 만큼만 반영]\n- " + "\n- ".join(questions)
    last_err = None
    for _ in range(2):
        d, model = gemini_json(ITEM_SYSTEM, prompt, ITEM_SCHEMA)
        d = clean_item(d)
        err = valid_item(d)
        if not err:
            hits = [b for b in BANNED if b in json.dumps(d, ensure_ascii=False)]
            d.update({
                "v": VERSION,
                "url": item.get("url", ""),
                "original_title": item.get("original_title", ""),
                "model": model,
                "source_chars": len(body),
                "fetch": status,
                "cliche_hits": hits,
                "read_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"),
            })
            used = sorted({n for n in (d.get("sources_used") or []) if isinstance(n, int) and 1 <= n <= len(sources)}
                          | {f.get("s") for f in (d.get("findings") or []) if isinstance(f, dict) and isinstance(f.get("s"), int) and 1 <= f.get("s") <= len(sources)})
            verified = []
            for f in (d.get("findings") or []):
                if not (isinstance(f, dict) and f.get("text") and isinstance(f.get("s"), int) and 1 <= f.get("s") <= len(sources)):
                    continue
                if not quote_found(f.get("quote", ""), sources[f["s"] - 1]["text"]):
                    continue  # 근거 구절이 자료에 실제로 없으면 버린다
                verified.append({"text": re.sub(r"\s+", " ", str(f.get("text", ""))).strip(), "s": f["s"],
                                 "quote": re.sub(r"\s+", " ", str(f.get("quote", ""))).strip()[:220]})
            d["findings"] = verified[:4]
            d["context"] = re.sub(r"\s+", " ", str(d.get("context", ""))).strip()
            d["research"] = {
                "entities": entities,
                "questions": questions,
                "sources": [{"n": i, "type": s_["type"], "title": s_["title"], "url": s_["url"]} for i, s_ in enumerate(sources, 1)],
                "used": used,
                "chars": sum(len(s_["text"]) for s_ in sources),
            }
            d.pop("sources_used", None)
            d["depth_raw"] = d.get("depth")
            d["depth"] = cap_depth(d)
            d["depth_v"] = DEPTH_VERSION
            return d
        last_err = err
        prompt += f"\n\n[이전 출력 문제: {err}. 모든 필드를 자연스러운 한국어로 다시 작성하세요.]"
    raise RuntimeError(f"invalid output: {last_err}")


RESCORE_SYSTEM = """당신은 RE:COLLECTION의 편집장입니다. 이미 읽고 정리한 기사 카드들을 보고 가치 점수를 다시 매깁니다.
같은 날 실린 카드들이므로 서로 비교해 상대적으로도 판단하되, 아래 절대 기준을 반드시 지킵니다.
""" + DEPTH_RUBRIC + """
reason은 왜 그 점수인지 한국어 한 문장(25~60자), 구체적으로. '~다'로 끝냅니다. 카드 번호('5번 카드')는 쓰지 말고 필요하면 작업 이름으로 부릅니다."""

RESCORE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "scores": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "i": {"type": "INTEGER"},
                    "depth": {"type": "INTEGER"},
                    "reason": {"type": "STRING"},
                    "novel_device": {"type": "BOOLEAN", "description": "제품·브랜드라도 기법이 정말 새로우면 true"},
                },
                "required": ["i", "depth", "reason", "novel_device"],
            },
        }
    },
    "required": ["scores"],
}


def rescore_pass(cache, by_date):
    """depth_v가 낮은 캐시 항목을 날짜별 20건 묶음으로 엄격 기준 재채점."""
    batches = 0
    changed = 0
    for d, items in by_date:
        if batches >= MAX_RESCORE or time_left() < 60:
            break
        keys = []
        for it in items:
            k = url_key(it.get("url", ""))
            c = cache.get(k)
            if c and (c.get("depth_v", 1) < DEPTH_VERSION or not c.get("depth_reason")) and k not in keys:
                keys.append(k)
        for start in range(0, len(keys), 20):
            if batches >= MAX_RESCORE or time_left() < 60:
                break
            chunk = keys[start:start + 20]
            lines = []
            for n, k in enumerate(chunk, 1):
                c = cache[k]
                lines.append(
                    f"{n}. [{c.get('kind', '')}·원문{c.get('source_chars', 0)}자·{c.get('grounding', '')}] {c.get('title_ko', '')}\n"
                    f"   설명: {c.get('summary_ko', '')}\n   시선: {c.get('lens', '')}\n   작동: {c.get('mechanism', '')}\n   적용: {c.get('transfer', '')}")
            prompt = f"날짜: {d}\n카드 {len(chunk)}개:\n" + "\n".join(lines)
            try:
                res, model = gemini_json(RESCORE_SYSTEM, prompt, RESCORE_SCHEMA, temperature=0.2)
            except TimeoutError:
                return batches, changed
            except Exception as e:
                log(f"RESCORE FAIL {d}: {str(e)[:90]}")
                if "exhausted" in str(e):
                    return batches, changed
                continue
            batches += 1
            got = {s.get("i"): s for s in res.get("scores", []) if isinstance(s, dict)}
            for n, k in enumerate(chunk, 1):
                s2 = got.get(n)
                if not s2:
                    continue
                c = cache[k]
                old = c.get("depth")
                c["depth_raw"] = s2.get("depth")
                c["depth"] = cap_depth({**c, "depth": s2.get("depth", 3)}, soft_ok=bool(s2.get("novel_device")))
                c["depth_reason"] = re.sub(r"\s+", " ", str(s2.get("reason", ""))).strip()
                c["depth_v"] = DEPTH_VERSION
                if c["depth"] != old:
                    changed += 1
            log(f"RESCORE {d} +{len(chunk)} ({model})")
    return batches, changed


# ---------------------------------------------------------------------------
# 4. 저장 유틸
# ---------------------------------------------------------------------------
def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def collect_items():
    """최신 날짜부터, 날짜별 항목 목록."""
    by_date = []
    for fp in sorted(glob.glob(os.path.join(DAILY_DIR, "*.json")), reverse=True):
        d = os.path.basename(fp)[:-5]
        if ONLY_DATES and d not in ONLY_DATES:
            continue
        items = load_json(fp, [])
        if isinstance(items, list) and items:
            by_date.append((d, items))
    return by_date


# ---------------------------------------------------------------------------
# 5. 날짜별 편집 노트
# ---------------------------------------------------------------------------
def make_note(date, items, cache, recent_headlines=None):
    rows = []
    for it in items:
        d = cache.get(url_key(it.get("url", "")))
        if d:
            rows.append((it, d))
    rows.sort(key=lambda r: -r[1].get("depth", 3))
    rows = rows[:24]
    lines = []
    for i, (it, d) in enumerate(rows, 1):
        lines.append(f"{i}. [{d.get('kind', '')}·깊이{d.get('depth', 3)}] {d['title_ko']} — {d['lens']} (키워드: {', '.join(d.get('keywords', []))})")
    prompt = f"날짜: {date}\n오늘 실린 항목 {len(rows)}개:\n" + "\n".join(lines)
    if recent_headlines:
        prompt += "\n\n최근 다른 날의 헤드라인(표현을 반복하지 말 것):\n- " + "\n- ".join(recent_headlines[:8])
    note, model = gemini_json(NOTE_SYSTEM, prompt, NOTE_SCHEMA, temperature=0.75)
    threads = []
    for t in note.get("threads", [])[:3]:
        refs = [r for r in (t.get("refs") or []) if isinstance(r, int) and 1 <= r <= len(rows)]
        threads.append({
            "name": str(t.get("name", "")).strip(),
            "note": re.sub(r"\s+", " ", str(t.get("note", ""))).strip(),
            "items": [{"title": rows[r - 1][1]["title_ko"], "url": rows[r - 1][0].get("url", "")} for r in refs[:5]],
        })
    return {
        "date": date,
        "headline": re.sub(r"\s+", " ", note.get("headline", "")).strip(),
        "editorial": re.sub(r"\s+", " ", note.get("editorial", "")).strip(),
        "threads": threads,
        "based_on": len(rows),
        "v": NOTE_VERSION,
        "model": model,
        "written_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"),
    }


# ---------------------------------------------------------------------------
def main():
    global POOL
    if not KEYS:
        log("GEMINI_API_KEY 없음 → 건너뜀 (사이트는 기존 기계번역으로 계속 빌드됨)")
        return
    POOL = Pool()
    cache = load_json(CACHE_FILE, {})
    ARCHIVE_SNAPSHOT.update({k: dict(v) for k, v in cache.items() if isinstance(v, dict)})
    notes = load_json(NOTES_FILE, {})
    fails = load_json(FAIL_FILE, {})
    by_date = collect_items()

    todo, seen = [], set()
    for d, items in by_date:
        for it in items:
            k = url_key(it.get("url", ""))
            if not k or k in seen:
                continue
            seen.add(k)
            c = cache.get(k)
            if c and c.get("v", 0) >= VERSION:
                continue
            if fails.get(k, {}).get("n", 0) >= MAX_FAILS:
                continue
            todo.append(it)
    todo.sort(key=lambda it: 0 if url_key(it.get("url", "")) not in cache else 1)  # 안정 정렬: 날짜 순서 유지
    log(f"대기 {len(todo)}건(미정독 {sum(1 for it in todo if url_key(it.get('url', '')) not in cache)}) / 캐시 {len(cache)}건 / 이번 실행 최대 {MAX_ITEMS}건")
    todo = todo[:MAX_ITEMS]

    done = fail = 0
    stop = False
    with ThreadPoolExecutor(max_workers=CONCURRENCY) as ex:
        futs = {ex.submit(read_one, it): it for it in todo}
        for f in as_completed(futs):
            it = futs[f]
            try:
                d = f.result()
                cache[url_key(it.get("url", ""))] = d
                done += 1
                log(f"OK d{d['depth']} {d['grounding']:7s} {d['title_ko'][:40]}")
                if done % 8 == 0:
                    save_json(CACHE_FILE, cache)
            except TimeoutError:
                stop = True
            except CancelledError:
                # 한도 소진·시간 초과로 취소된 작업은 실패가 아니다(다음 실행에서 다시 읽음)
                continue
            except Exception as e:
                fail += 1
                log(f"FAIL {str(e)[:90]} :: {it.get('original_title', '')[:60]}")
                msg = str(e) or type(e).__name__
                if msg and not any(x in msg for x in ("exhausted", "budget", "HTTP 429", "HTTP 5", "Timeout", "timed out", "Cancelled")):
                    fk = url_key(it.get("url", ""))
                    fails[fk] = {"n": fails.get(fk, {}).get("n", 0) + 1, "last": msg[:120]}
                if "exhausted" in str(e):
                    stop = True
            if stop:
                for g in futs:
                    g.cancel()
    save_json(CACHE_FILE, cache)
    save_json(FAIL_FILE, fails)
    log(f"항목 읽기 완료: 성공 {done}, 실패 {fail}, 호출 {POOL.calls}")

    # 가치 점수 재채점 (엄격 기준 v2)
    if MAX_RESCORE > 0 and time_left() > 90:
        b, ch = rescore_pass(cache, by_date)
        save_json(CACHE_FILE, cache)
        left = sum(1 for v in cache.values() if v.get("depth_v", 1) < DEPTH_VERSION or not v.get("depth_reason"))
        log(f"재채점 묶음 {b}개, 점수 변경 {ch}건, 남은 재채점 대상 {left}건")

    # 날짜 노트: 오늘은 새 항목이 3개 이상 늘면 다시 쓰고, 과거 날짜는 없을 때만 쓴다.
    today = datetime.now(KST).strftime("%Y-%m-%d")
    made = 0
    for d, items in by_date:
        if made >= MAX_NOTES or time_left() < 60:
            break
        read_n = sum(1 for it in items if url_key(it.get("url", "")) in cache)
        if read_n < 3:
            continue
        old = notes.get(d)
        if old and REWRITE_NOTES and old.get("v", 0) < NOTE_VERSION:
            old = None
        if old and old.get("v", 0) < NOTE_VERSION:
            ks = [url_key(it.get("url", "")) for it in items]
            v2 = sum(1 for k in ks if (cache.get(k) or {}).get("v", 0) >= VERSION)
            if ks and v2 / len(ks) >= 0.8:
                old = None
        if old:
            grown = min(read_n, 24) - old.get("based_on", 0)
            if d != today or grown < 3:
                continue
        try:
            recent = [notes[x]["headline"] for x in sorted(notes, reverse=True) if x != d and notes[x].get("headline")]
            notes[d] = make_note(d, items, cache, recent)
            made += 1
            log(f"NOTE {d}: {notes[d]['headline']}")
            save_json(NOTES_FILE, notes)
        except Exception as e:
            log(f"NOTE FAIL {d}: {str(e)[:100]}")
    save_json(NOTES_FILE, notes)
    log(f"편집 노트 {made}건 작성. 총 소요 {int(time.time() - START)}초")


if __name__ == "__main__":
    main()
