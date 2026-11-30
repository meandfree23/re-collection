"""
RE:COLLECTION 리서치 도구 (표준 라이브러리만, 무료)

deep_reader.py가 기사 한 건을 '깊이 읽기' 전에 쓰는 자료 수집 도구.
  1. fetch_page               : 원문 본문 + JSON-LD articleBody + 본문 속 외부 링크 수집 (재시도 포함)
  2. fetch_official_with_about: 공식 페이지가 짧으면 내부 /about·/studio·/info 페이지까지 2-Hop 수집
  3. candidate_links          : 본문 링크 중 작가·스튜디오·기관 공식 페이지 후보만 추리기
  4. wikidata_profile         : Wikidata 무료 API로 공식 홈페이지(P856)·설립연도·설명 조회
  5. wiki_intro               : 위키백과(영/한 폴백) 도입부 요약 (무료 공개 API)
  6. openalex_context         : OpenAlex 무료 API로 학술·비평 맥락 초록 보강
  7. archive_matches          : RE:COLLECTION 과거 기사 중 같은 인물·작업을 다룬 고품질 글 찾기

모델의 '기억'은 자료로 쓰지 않는다(지어내기 방지). 실제로 가져온 텍스트만 자료가 된다.
"""
import json
import re
import time
from html.parser import HTMLParser
from urllib import error, parse, request

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
WIKI_UA = "RE-COLLECTION-research/1.1 (https://meandfree23.github.io/re-collection/)"

BOILER = re.compile(
    r"(newsletter|subscribe|sign up|inbox|cookie|all rights reserved|advertis|"
    r"follow us|share this|related stories|read more|click here|terms of use|"
    r"privacy policy|받은 편지함|뉴스레터|구독)", re.I)

SKIP_LINK_HOSTS = re.compile(
    r"(instagram|facebook|twitter|x\.com|pinterest|linkedin|tiktok|threads\.net|youtube|youtu\.be|vimeo|"
    r"amazon\.|ebay\.|etsy\.|apple\.com/app|play\.google|google\.|bit\.ly|mailchi|substack\.com/subscribe|"
    r"doubleclick|adsttc|disqus|wa\.me|t\.me|spotify|soundcloud|flickr|tumblr|patreon|shop\.|store\.|"
    r"condenast|futureplc|cdn\.|wp-content|\.jpg|\.png|\.pdf)", re.I)

ABOUT_LINK_RE = re.compile(r"/(about|studio|info|biography|bio|profile|practice|manifesto|overview)(?:/|$|\?)", re.I)


class PageParser(HTMLParser):
    SKIP = {"script", "style", "noscript", "nav", "footer", "aside", "form", "header", "svg", "button"}
    BLOCK = {"p", "h2", "h3", "li", "blockquote", "dd", "figcaption"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.cur = None
        self.blocks = []
        self.meta = {}
        self.ld = []
        self._ld_buf = None
        self.links = []
        self._a = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            k = (a.get("property") or a.get("name") or "").lower()
            if k in ("og:description", "description", "og:title", "og:site_name") and a.get("content"):
                self.meta.setdefault(k, a.get("content"))
            return
        if tag == "script" and "ld+json" in (a.get("type") or ""):
            self._ld_buf = []
            self.skip_depth += 1
            return
        if tag in self.SKIP:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if tag in self.BLOCK:
            self.cur = [tag, []]
        if tag == "a" and a.get("href"):
            self._a = [a.get("href"), []]

    def handle_endtag(self, tag):
        if tag == "script" and self._ld_buf is not None:
            self.ld.append("".join(self._ld_buf))
            self._ld_buf = None
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if tag in self.SKIP and self.skip_depth > 0:
            self.skip_depth -= 1
            return
        if tag == "a" and self._a is not None:
            txt = re.sub(r"\s+", " ", "".join(self._a[1])).strip()
            self.links.append((self._a[0], txt))
            self._a = None
        if self.cur is not None and tag == self.cur[0]:
            text = re.sub(r"\s+", " ", "".join(self.cur[1])).strip()
            if text:
                self.blocks.append((tag, text))
            self.cur = None

    def handle_data(self, data):
        if self._ld_buf is not None:
            self._ld_buf.append(data)
            return
        if self.skip_depth == 0:
            if self.cur is not None:
                self.cur[1].append(data)
            if self._a is not None:
                self._a[1].append(data)


def _get(url, timeout=18, ua=UA, maxbytes=2_500_000, retries=1):
    headers = {
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,ko;q=0.8",
    }
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = request.Request(url, headers=headers)
            with request.urlopen(req, timeout=timeout) as r:
                raw = r.read(maxbytes)
                charset = r.headers.get_content_charset() or "utf-8"
                final = r.geturl()
            return raw.decode(charset, errors="replace"), final
        except error.HTTPError as e:
            last_err = e
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(0.6)
                continue
            raise
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(0.6)
                continue
            raise
    raise last_err


def _ld_body(ld_list):
    best = ""
    for raw in ld_list:
        try:
            data = json.loads(raw.strip())
        except Exception:
            continue
        stack = [data]
        while stack:
            x = stack.pop()
            if isinstance(x, list):
                stack.extend(x)
            elif isinstance(x, dict):
                for k in ("articleBody", "text"):
                    v = x.get(k)
                    if isinstance(v, str) and len(v) > len(best):
                        best = v
                if "@graph" in x:
                    stack.append(x["@graph"])
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", best)).strip()


def fetch_page(url, limit=9000):
    """반환: (본문 텍스트, meta dict, [(절대URL, 앵커텍스트)], 상태)"""
    try:
        doc, final = _get(url)
    except Exception as e:
        return "", {}, [], f"fetch_error:{type(e).__name__}"
    p = PageParser()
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
    body = "\n".join(parts)
    ld = _ld_body(p.ld)
    if len(ld) > len(body) * 1.3 and len(ld) > 400:
        body = ld
    links = []
    for href, txt in p.links:
        try:
            absu = parse.urljoin(final, href)
        except Exception:
            continue
        if absu.startswith("http"):
            links.append((absu.split("#")[0], txt))
    return body[:limit], p.meta, links, "ok"


def _host(u):
    try:
        h = parse.urlparse(u).netloc.lower()
        return h[4:] if h.startswith("www.") else h
    except Exception:
        return ""


def _root(h):
    parts = h.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else h


def fetch_official_with_about(url, limit=2600):
    """공식 페이지 본문을 읽고, 본문이 짧으면 같은 도메인 내 /about·/studio 페이지까지 1회 더 추적."""
    txt, meta, links, st = fetch_page(url, limit=limit)
    txt = txt or meta.get("og:description", "")
    if st != "ok":
        return "", meta, st
    if len(txt) < 900 and links:
        base_root = _root(_host(url))
        seen = {url.rstrip("/")}
        for lu, ltxt in links:
            if _root(_host(lu)) != base_root or lu.rstrip("/") in seen:
                continue
            if ABOUT_LINK_RE.search(lu) or re.search(r"\b(about|studio|info|biography|profile)\b", ltxt or "", re.I):
                t2, m2, _, st2 = fetch_page(lu, limit=1800)
                t2 = t2 or m2.get("og:description", "")
                if st2 == "ok" and len(t2) >= 150:
                    txt = (txt + "\n[About / Studio] " + t2).strip()[:limit]
                break
    return txt[:limit], meta, st


def candidate_links(article_url, links, max_n=30):
    """기사 본문 속 외부 링크 중 1차 자료 후보(작가·스튜디오·기관 페이지)만."""
    src_root = _root(_host(article_url))
    seen, out = set(), []
    for u, txt in links:
        h = _host(u)
        if not h or _root(h) == src_root:
            continue
        if SKIP_LINK_HOSTS.search(u):
            continue
        key = u.rstrip("/")
        if key in seen:
            continue
        seen.add(key)
        out.append({"url": u, "text": (txt or "")[:80], "host": h})
        if len(out) >= max_n:
            break
    return out


def wikidata_profile(query):
    """Wikidata 무료 공개 API로 작가·스튜디오·기관의 공식 웹사이트(P856)와 기본 사실 조회."""
    if not query or len(query.strip()) < 3:
        return None
    try:
        q = parse.quote(query.strip())
        s, _ = _get(
            f"https://www.wikidata.org/w/api.php?action=wbsearchentities&search={q}"
            f"&language=en&uselang=en&type=item&limit=6&format=json",
            timeout=10, ua=WIKI_UA, maxbytes=200_000, retries=0,
        )
        hits = json.loads(s).get("search", [])
        if not hits:
            return None
        q_low = query.strip().lower()
        stop = {"the", "and", "studio", "studios", "design", "architects", "museum", "gallery", "foundation"}
        qt = [w for w in re.findall(r"[a-z0-9]+", q_low) if len(w) >= 3 and w not in stop]
        picked = None
        best_score = -1
        for h in hits:
            lbl = (h.get("label") or "").strip().lower()
            desc = (h.get("description") or "").lower()
            if "wikimedia" in desc or "disambiguation" in desc:
                continue
            if qt and not any(w in lbl for w in qt):
                continue
            sc = 0
            if lbl == q_low:
                sc += 10
            elif all(w in lbl for w in qt):
                sc += 4
            if desc:
                sc += 1
            if sc > best_score:
                best_score = sc
                picked = h
        if not picked:
            return None
        qid = picked["id"]
        s2, _ = _get(
            f"https://www.wikidata.org/w/api.php?action=wbgetentities&ids={qid}"
            f"&props=labels|descriptions|claims&languages=en|ko&format=json",
            timeout=10, ua=WIKI_UA, maxbytes=300_000, retries=0,
        )
        ent = json.loads(s2).get("entities", {}).get(qid, {})
        claims = ent.get("claims", {})
        official_url = ""
        for c in claims.get("P856", []):
            val = ((c.get("mainsnak") or {}).get("datavalue") or {}).get("value")
            if isinstance(val, str) and val.startswith("http"):
                official_url = val
                break
        inception = ""
        for p_code in ("P571", "P569"):
            for c in claims.get(p_code, []):
                tval = (((c.get("mainsnak") or {}).get("datavalue") or {}).get("value") or {}).get("time", "")
                m = re.match(r"^[+-]?(\d{4})", tval)
                if m:
                    inception = m.group(1)
                    break
            if inception:
                break
        en_lbl = (ent.get("labels", {}).get("en") or {}).get("value") or picked.get("label", query)
        ko_lbl = (ent.get("labels", {}).get("ko") or {}).get("value") or ""
        en_desc = (ent.get("descriptions", {}).get("en") or {}).get("value") or picked.get("description", "")
        ko_desc = (ent.get("descriptions", {}).get("ko") or {}).get("value") or ""
        parts = [en_lbl + (f" ({ko_lbl})" if ko_lbl and ko_lbl != en_lbl else "")]
        if en_desc:
            parts.append(en_desc)
        if ko_desc:
            parts.append(ko_desc)
        if inception:
            parts.append(f"Year/Founded: {inception}")
        if official_url:
            parts.append(f"Official website: {official_url}")
        text = ". ".join(parts)
        if len(text) < 25:
            return None
        return {
            "title": en_lbl,
            "url": f"https://www.wikidata.org/wiki/{qid}",
            "official_url": official_url,
            "text": text[:1000],
        }
    except Exception:
        return None


def _wiki_lookup(query, lang="en", max_chars=1400):
    if not query or len(query) < 3:
        return None
    try:
        q = parse.quote(query)
        s, _ = _get(f"https://{lang}.wikipedia.org/w/api.php?action=query&list=search&srsearch={q}"
                    f"&srlimit=2&format=json", timeout=12, ua=WIKI_UA, maxbytes=300_000, retries=0)
        hits = json.loads(s).get("query", {}).get("search", [])
        if not hits:
            return None
        stop = {"the", "and", "studio", "studios", "design", "architects", "museum", "gallery", "foundation"}
        qt = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) >= 4 and w not in stop]
        title = None
        for h in hits:
            tt = h["title"].lower()
            if not qt or all(w in tt for w in qt) or (len(qt) >= 2 and sum(1 for w in qt if w in tt) >= len(qt) - 1):
                title = h["title"]
                break
        if not title:
            return None
        t = parse.quote(title)
        s2, _ = _get(f"https://{lang}.wikipedia.org/w/api.php?action=query&prop=extracts&exintro=1"
                     f"&explaintext=1&redirects=1&titles={t}&format=json", timeout=12, ua=WIKI_UA, maxbytes=600_000, retries=0)
        pages = json.loads(s2).get("query", {}).get("pages", {})
        for pg in pages.values():
            ext = re.sub(r"\s+", " ", pg.get("extract", "") or "").strip()
            if len(ext) < 80 or "may refer to" in ext[:200]:
                return None
            return {"title": title, "url": f"https://{lang}.wikipedia.org/wiki/{t}", "text": ext[:max_chars]}
    except Exception:
        return None
    return None


def wiki_intro(query, lang="en", max_chars=1400):
    """위키백과 검색(영어 우선, 없으면 한국어 폴백)."""
    res = _wiki_lookup(query, lang=lang, max_chars=max_chars)
    if res:
        return res
    if lang == "en":
        return _wiki_lookup(query, lang="ko", max_chars=max_chars)
    return None


def openalex_context(query, max_n=2):
    """OpenAlex 무료 공개 API로 작업/기법 관련 학술·비평 초록 조회."""
    if not query or len(query.strip()) < 4:
        return []
    try:
        q = parse.quote(query.strip())
        s, _ = _get(
            f"https://api.openalex.org/works?search={q}&per-page={max_n + 2}"
            f"&select=id,title,publication_year,doi,abstract_inverted_index",
            timeout=10, ua=WIKI_UA, maxbytes=400_000, retries=0,
        )
        results = json.loads(s).get("results", [])
        out = []
        for w in results:
            inv = w.get("abstract_inverted_index")
            if not isinstance(inv, dict) or not inv:
                continue
            words = {}
            for tok, positions in inv.items():
                for pos in positions:
                    words[pos] = tok
            abstract = " ".join(words[i] for i in sorted(words))
            abstract = re.sub(r"\s+", " ", abstract).strip()
            if len(abstract) < 120:
                continue
            title = w.get("title") or "OpenAlex Paper"
            yr = w.get("publication_year") or ""
            url = w.get("doi") or w.get("id") or ""
            if url:
                out.append({
                    "title": f"{title} ({yr})" if yr else title,
                    "url": url,
                    "text": abstract[:1100],
                })
            if len(out) >= max_n:
                break
        return out
    except Exception:
        return []


def archive_matches(entities, cache, self_key, key_fn, max_n=4):
    """RE:COLLECTION 캐시에서 같은 인물·작업을 다룬 고품질 과거 기사."""
    names = [e for e in entities if isinstance(e, str) and len(e) >= 5]
    if not names:
        return []
    scored = []
    for k, v in cache.items():
        if k == self_key or not isinstance(v, dict):
            continue
        hay = " ".join([v.get("original_title", ""), v.get("title_ko", ""), v.get("summary_ko", ""),
                        " ".join((v.get("research") or {}).get("entities", []))]).lower()
        hit = [n for n in names if n.lower() in hay]
        if hit:
            scored.append((
                int(v.get("depth", 3)),
                v.get("read_at", ""),
                {
                    "title": v.get("title_ko", ""),
                    "url": v.get("url", ""),
                    "summary": v.get("summary_ko", ""),
                    "lens": v.get("lens", ""),
                    "why_now": v.get("why_now", ""),
                    "match": hit[0],
                    "date": v.get("read_at", "")[:10],
                },
            ))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [x[2] for x in scored[:max_n]]
