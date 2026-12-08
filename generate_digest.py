#!/usr/bin/env python3
"""
generate_digest.py
==================
Fetches hematology/oncology journal articles from RSS (Nature, NEJM)
and the CrossRef API, filters to a recent lookback window, optionally summarises
each article via Claude API, and renders a mobile-friendly responsive
HTML report. The report is published to digest.lcchema.cc via CF Pages.

Requirements:
    pip install httpx feedparser anthropic tomli   # tomli only if Python < 3.11

Usage:
    python generate_digest.py                      # normal daily run
    python generate_digest.py --demo               # 72-hour window for demo
    python generate_digest.py --no-ai              # skip Claude summaries
    python generate_digest.py --hours 48           # custom lookback window
    python generate_digest.py --output ./reports   # custom output folder
    python generate_digest.py --config path/to.toml
"""

import argparse
import html
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path

# ── TOML loading (stdlib 3.11+, else tomli) ─────────────────────────────────
try:
    import tomllib
except ImportError:
    try:
        import tomli as tomllib  # type: ignore
    except ImportError:
        sys.exit("Python < 3.11 detected and tomli is not installed.\n"
                 "Run: pip install tomli")

# ── HTTP ─────────────────────────────────────────────────────────────────────
try:
    import httpx
except ImportError:
    sys.exit("httpx is not installed.\nRun: pip install httpx")

# ── RSS parsing ──────────────────────────────────────────────────────────────
try:
    import feedparser  # type: ignore
except ImportError:
    sys.exit("feedparser is not installed.\nRun: pip install feedparser")



# ═════════════════════════════════════════════════════════════════════════════
# Constants
# ═════════════════════════════════════════════════════════════════════════════

from digest_reports import looks_like_meeting_abstract

_SCRIPT_DIR     = Path(__file__).parent
# Reports are named and titled by the Taipei date, not the UTC one: the job is
# scheduled for the Taipei morning, and a UTC date would label that morning's
# report with the day before.
TAIPEI          = timezone(timedelta(hours=8))
DEFAULT_CONFIG  = _SCRIPT_DIR / "daily_hema_onc_rss_digest.toml"
DEFAULT_OUTPUT  = _SCRIPT_DIR / "reports"
DEFAULT_HOURS   = 28
DEMO_HOURS      = 72          # wider window so demo has plenty of articles
CROSSREF_BASE   = "https://api.crossref.org/works"
ELSEVIER_BASE   = "https://api.elsevier.com/content/article/doi/"
PUBMED_ESEARCH  = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
PUBMED_EFETCH   = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
PUBMED_BATCH    = 50          # DOIs per esearch query
RSS_TIMEOUT     = 20
CROSSREF_TIMEOUT= 60
ELSEVIER_TIMEOUT= 25
PUBMED_TIMEOUT  = 30
# Claude Sonnet 5.5 since 2026-11-18 (was Haiku 4.5). Thinking is adaptive and
# always on unless `between_tools` is sent; it counts toward max_tokens, so the
# limit has headroom over the ~5k-token JSON a 30-article chunk needs. Effort
# `low` is Anthropic's starting point for classification and short summaries.
CLAUDE_MODEL    = "claude-sonnet-5-5"
CLAUDE_LABEL    = "Claude Sonnet 5.5"       # shown in the log and the report footer
CLAUDE_EFFORT   = "low"
CLAUDE_MAX_TOKENS = 16000                   # non-streaming; the SDK refuses > ~21k
CHUNK_SIZE      = 30                        # articles per Claude call

# CrossRef paging bounds. See fetch_crossref for why paging is needed at all.
CROSSREF_PAGE_ROWS = 200                    # rows=1000 times out on deep paging
CROSSREF_MAX_PAGES = 8                      # safety bound: 1600 works per journal
CROSSREF_PUB_FLOOR = 14                     # days: oldest publication date accepted
CROSSREF_MIN_GAP   = 0.25                   # seconds between CrossRef requests
CROSSREF_RETRIES   = 4                      # retries on 429/503 (waits 2,4,8,16 s)

SEEN_DOIS_FILE  = _SCRIPT_DIR / "manifests" / "seen_dois.json"
SEEN_DOIS_TTL   = 21                        # days to remember a DOI


# ═════════════════════════════════════════════════════════════════════════════
# Fetch helpers
# ═════════════════════════════════════════════════════════════════════════════

_RSS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def fetch_rss_feed(feed: dict, cutoff: datetime) -> list[dict]:
    """Fetch one RSS feed; return articles indexed after *cutoff*."""
    url, name = feed["url"], feed["name"]
    try:
        with httpx.Client(headers=_RSS_HEADERS, follow_redirects=True,
                          timeout=RSS_TIMEOUT) as client:
            resp = client.get(url)
            resp.raise_for_status()
        parsed = feedparser.parse(resp.text)
    except Exception as exc:
        print(f"  [WARN] RSS '{name}': {exc}", file=sys.stderr)
        return []

    if not parsed.entries:
        # HTTP 200 with an empty feed is how a retired feed URL fails. Without
        # this warning the journal just silently stops appearing in the digest.
        print(f"  [WARN] RSS '{name}': feed returned 0 entries "
              f"(HTTP {resp.status_code}) - endpoint may be retired",
              file=sys.stderr)
        return []

    articles = []
    for entry in parsed.entries:
        pub = _entry_datetime(entry)
        if pub < cutoff:
            continue
        articles.append({
            "journal":   name,
            "title":     getattr(entry, "title", "(no title)"),
            "authors":   _rss_authors(entry),
            "abstract":  _clean_html(getattr(entry, "summary", ""))[:600],
            "url":       getattr(entry, "link", ""),
            "doi":       _extract_doi(entry),
            "published": pub.strftime("%Y-%m-%d"),
            "source":    "rss",
        })
    return articles


def _indexed_dt(item: dict):
    """Parse a CrossRef item's index timestamp; None when unavailable."""
    raw = item.get("indexed", {}).get("date-time", "")
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return None


def _crossref_pub_dt(item: dict):
    """Return (datetime, display_string) for a CrossRef item's publication date.

    CrossRef often deposits partial dates. Year+month only is treated as the
    last day of that month so current-month articles are not wrongly excluded
    by the floor check. Returns (None, "") when no usable date is present."""
    dp = item.get("published", {}).get("date-parts", [[]])
    if not dp or not dp[0] or not dp[0][0]:
        return None, ""
    parts = dp[0]
    year  = parts[0]
    month = parts[1] if len(parts) > 1 else 1
    day   = parts[2] if len(parts) > 2 else 1
    try:
        if len(parts) >= 3:
            pub_dt = datetime(year, month, day, tzinfo=timezone.utc)
        else:
            next_m = month % 12 + 1
            next_y = year + (1 if month == 12 else 0)
            pub_dt = datetime(next_y, next_m, 1, tzinfo=timezone.utc) - timedelta(days=1)
    except Exception:
        pub_dt = None
    return pub_dt, "-".join(str(p).zfill(2) for p in parts)


_crossref_last_call = 0.0


def _crossref_get(client, params: dict, journal_name: str):
    """One CrossRef request, paced and retried on 429/503.

    CrossRef answered 429 for 7-13 journals in every scheduled run from
    2026-11-18 to 2026-11-23, Blood and JCO among them. A single 429 used to
    drop the journal for the day, because paging requests went out back to back
    and nothing retried. Requests are now spaced CROSSREF_MIN_GAP apart and a
    429/503 waits (Retry-After if given, else 2, 4, 8, 16 s) before retrying."""
    global _crossref_last_call
    for attempt in range(CROSSREF_RETRIES + 1):
        gap = CROSSREF_MIN_GAP - (time.monotonic() - _crossref_last_call)
        if gap > 0:
            time.sleep(gap)
        _crossref_last_call = time.monotonic()
        resp = client.get(CROSSREF_BASE, params=params)
        if resp.status_code not in (429, 503) or attempt == CROSSREF_RETRIES:
            resp.raise_for_status()
            return resp
        after = resp.headers.get("Retry-After", "").strip()
        delay = min(float(after) if after.isdigit() else 2.0 ** (attempt + 1), 60.0)
        print(f"  [retry] CrossRef '{journal_name}': HTTP {resp.status_code}, "
              f"waiting {delay:.0f}s (retry {attempt + 1}/{CROSSREF_RETRIES})",
              file=sys.stderr)
        time.sleep(delay)


def _crossref_page(client, filt: str, cutoff: datetime, email: str,
                   journal_name: str) -> tuple[list[dict], bool]:
    """Page a CrossRef filter, index-date descending, until the index date
    drops below *cutoff*. Returns (items, reached_cutoff)."""
    items: list[dict] = []
    cursor = "*"
    reached = False
    for _ in range(CROSSREF_MAX_PAGES):
        params = {
            "filter": filt,
            "rows":   CROSSREF_PAGE_ROWS,
            "sort":   "indexed",
            "order":  "desc",
            "cursor": cursor,
            "mailto": email,
            "select": "DOI,title,author,published,abstract,URL,indexed,type",
        }
        resp = _crossref_get(client, params, journal_name)
        message = resp.json().get("message", {})
        page = message.get("items", [])
        if not page:
            reached = True
            break
        items.extend(page)

        # Sorted by index date descending: once the last item on a page
        # predates the cutoff, every later item does too.
        last_dt = _indexed_dt(page[-1])
        if last_dt is not None and last_dt < cutoff:
            reached = True
            break
        cursor = message.get("next-cursor")
        if not cursor:
            reached = True
            break

    if not reached:
        print(f"  [WARN] CrossRef '{journal_name}': stopped at the "
              f"{CROSSREF_MAX_PAGES}-page bound after {len(items)} works without "
              f"reaching the cutoff; some articles may be missed", file=sys.stderr)
    return items, reached


def fetch_crossref(journal: dict, cutoff: datetime,
                   rows: int, email: str) -> list[dict]:
    """Fetch recent works from CrossRef by ISSN; filter to after *cutoff*.

    Publishers re-index back-catalogue in bulk, so a recent index date is not
    evidence of a recent article: Blood alone had ~4,500 works re-indexed over
    three days, nearly all published years earlier. Taking a single small page
    of the index-date-sorted result set therefore returns only re-indexed
    legacy articles, which the publication-date floor then discards, leaving
    nothing at all for the highest-churn journals.

    Two paths are used. Where the publisher deposits a usable publication date,
    filtering on it server-side shrinks the result set to a handful of works.
    Elsevier and Lippincott titles do not answer that filter (it matches none
    of their recent articles), so for those we page the index-date window and
    apply the floor locally."""
    from_index = (cutoff - timedelta(hours=1)).strftime("%Y-%m-%d")
    pub_date_floor = cutoff - timedelta(days=CROSSREF_PUB_FLOOR)
    from_pub = pub_date_floor.strftime("%Y-%m-%d")
    base = f"issn:{journal['issn']},from-index-date:{from_index},type:journal-article"

    try:
        with httpx.Client(timeout=CROSSREF_TIMEOUT) as client:
            raw_items, _ = _crossref_page(
                client, f"{base},from-pub-date:{from_pub}", cutoff, email, journal["name"])
            if not raw_items:
                # Publisher does not answer the publication-date filter (or has
                # genuinely published nothing). Fall back to the index-date
                # window and filter locally.
                raw_items, _ = _crossref_page(
                    client, base, cutoff, email, journal["name"])
    except Exception as exc:
        print(f"  [WARN] CrossRef '{journal['name']}': {exc}", file=sys.stderr)
        return []

    articles = []
    for item in raw_items:
        # ── Indexed-date filter ───────────────────────────────────────────────
        indexed_dt = _indexed_dt(item)
        if indexed_dt is None:
            indexed_dt = cutoff  # unknown -> treat as borderline, let pub-date decide
        if indexed_dt < cutoff:
            continue

        # ── Type filter (skip journal-issue, book-chapter, etc.) ──────────────
        if item.get("type", "journal-article") != "journal-article":
            continue

        # ── Publication-date filter (guards against re-indexed legacy articles) ─
        pub_dt, pub_str = _crossref_pub_dt(item)
        if pub_dt is not None and pub_dt < pub_date_floor:
            continue
        if not pub_str:
            pub_str = indexed_dt.strftime("%Y-%m-%d")

        title_list = item.get("title", [])
        title = _clean_html(title_list[0]) if title_list else ""
        if not title:
            continue   # issue/volume entries have no title

        authors_raw = item.get("author", [])
        author_parts = [
            f"{a.get('family', '')} {(a.get('given') or '')[:1]}".strip()
            for a in authors_raw[:4]
        ]
        authors = ", ".join(p for p in author_parts if p)
        if len(authors_raw) > 4:
            authors += " et al."

        abstract = _clean_html(item.get("abstract", ""))[:600]
        doi = item.get("DOI", "")
        url = item.get("URL", f"https://doi.org/{doi}" if doi else "")

        articles.append({
            "journal":   journal["name"],
            "title":     title,
            "authors":   authors,
            "abstract":  abstract,
            "url":       url,
            "doi":       doi,
            "published": pub_str,
            "source":    "crossref",
        })
    return articles


# ═════════════════════════════════════════════════════════════════════════════
# Abstract backfill (PubMed primary, Elsevier fallback)
# ═════════════════════════════════════════════════════════════════════════════

def fetch_pubmed_abstracts(dois: list[str], max_chars: int = 600) -> dict[str, str]:
    """Map DOI (lowercased) -> abstract via PubMed E-utilities.
    Covers all publishers; no API key required (3 req/sec polite limit).

    Each DOI is quoted in the query. Unquoted, a DOI that contains parentheses
    (most Lancet and many Elsevier DOIs) breaks PubMed's query parser and the
    whole batch of 50 comes back empty; measured 2026-12-08 on one week of
    no-abstract articles, quoting took the PMIDs found from 22 to 104 of 113."""
    if not dois:
        return {}
    results: dict[str, str] = {}
    for i in range(0, len(dois), PUBMED_BATCH):
        chunk = dois[i:i + PUBMED_BATCH]
        term = " OR ".join(f'"{d}"[AID]' for d in chunk)
        try:
            with httpx.Client(timeout=PUBMED_TIMEOUT) as client:
                resp = client.get(PUBMED_ESEARCH, params={
                    "db": "pubmed", "term": term,
                    "retmax": len(chunk) * 2, "retmode": "json",
                })
                resp.raise_for_status()
                pmids = resp.json().get("esearchresult", {}).get("idlist", [])
                if not pmids:
                    time.sleep(0.4)
                    continue
                resp = client.get(PUBMED_EFETCH, params={
                    "db": "pubmed", "id": ",".join(pmids),
                    "rettype": "abstract", "retmode": "xml",
                })
                resp.raise_for_status()
                xml_text = resp.text
        except Exception as exc:
            print(f"  [WARN] PubMed batch {i // PUBMED_BATCH}: {exc}", file=sys.stderr)
            time.sleep(0.4)
            continue

        try:
            root = ET.fromstring(xml_text)
        except Exception as exc:
            print(f"  [WARN] PubMed XML parse: {exc}", file=sys.stderr)
            time.sleep(0.4)
            continue

        for article in root.findall(".//PubmedArticle"):
            doi = None
            for aid in article.findall(".//ArticleIdList/ArticleId"):
                if aid.get("IdType") == "doi" and aid.text:
                    doi = aid.text.strip().lower()
                    break
            if not doi:
                continue
            parts = []
            for ab in article.findall(".//Abstract/AbstractText"):
                label = ab.get("Label", "")
                text = "".join(ab.itertext()).strip()
                if not text:
                    continue
                parts.append(f"{label}: {text}" if label else text)
            if parts:
                results[doi] = _clean_html(" ".join(parts))[:max_chars]
        time.sleep(0.4)   # NCBI fair-use: 3 req/sec without API key
    return results


def backfill_pubmed_abstracts(articles: list[dict]) -> int:
    """Mutates *articles*; fills empty abstracts via PubMed. Returns count filled."""
    targets = [a for a in articles if not a.get("abstract") and a.get("doi")]
    if not targets:
        return 0
    doi_map = fetch_pubmed_abstracts([a["doi"] for a in targets])
    filled = 0
    for a in targets:
        abstract = doi_map.get(a["doi"].strip().lower())
        if abstract:
            a["abstract"] = abstract
            filled += 1
    return filled


def fetch_elsevier_abstract(doi: str, api_key: str) -> str:
    """Fetch abstract for an Elsevier DOI via the Article Retrieval API.
    Returns "" on any failure. Abstracts are public — no subscription needed."""
    url = f"{ELSEVIER_BASE}{doi}"
    headers = {
        "X-ELS-APIKey": api_key,
        "Accept": "application/json",
    }
    try:
        with httpx.Client(timeout=ELSEVIER_TIMEOUT) as client:
            resp = client.get(url, headers=headers)
            if resp.status_code != 200:
                return ""
            data = resp.json()
    except Exception:
        return ""

    coredata = (data.get("full-text-retrieval-response", {})
                    .get("coredata", {}))
    abstract = coredata.get("dc:description", "") or ""
    return _clean_html(abstract)[:600]


def backfill_elsevier_abstracts(articles: list[dict], api_key: str) -> int:
    """Mutates *articles* in place; fills empty abstracts for 10.1016/ DOIs.
    Returns the number of abstracts successfully filled."""
    targets = [a for a in articles
               if not a.get("abstract") and a.get("doi", "").startswith("10.1016/")]
    if not targets:
        return 0
    filled = 0
    for a in targets:
        abstract = fetch_elsevier_abstract(a["doi"], api_key)
        if abstract:
            a["abstract"] = abstract
            filled += 1
        time.sleep(0.3)   # gentle pacing; free tier is 10k/week
    return filled


# ═════════════════════════════════════════════════════════════════════════════
# AI summarisation
# ═════════════════════════════════════════════════════════════════════════════

_SUMMARY_SYSTEM = """\
You are a witty hematology/oncology fellow at a Taiwanese medical centre,
summarising papers for your colleagues.

For EVERY article in the list, produce:
  1. A 1-2 sentence English plain-text summary of the key finding.
  2. 「嘻嘻」- a warm, enthusiastic comment (1 sentence, fun and encouraging).
  3. 「不嘻嘻」- a playfully sarcastic or teasing comment (1 sentence, humorous, not mean).
  4. "heme": true or false - whether the article is relevant to a hematologist.

RELEVANCE ("heme") - READ CAREFULLY:
true  = blood and bone marrow disease of any kind. Leukemia, lymphoma, myeloma,
        MDS/MPN, aplastic anemia, hemoglobinopathies, cytopenias, coagulation
        and thrombosis, transfusion medicine, stem cell transplant, cell
        therapy, benign hematology, normal and malignant hematopoiesis.
false = solid-tumor oncology with no hematologic angle (lung, breast, colorectal,
        prostate, melanoma, glioma and so on), and general medicine, health
        policy, workforce, or news commentary.

When an article touches both, answer true. A CAR-T or bispecific study in a
solid tumor is true, because the platform matters to a hematologist. Chemo-
induced cytopenia, febrile neutropenia and cancer-associated thrombosis are
true even in a solid-tumor population. Immune-checkpoint toxicity is true only
when the toxicity is hematologic. If you are unsure, answer true.

LANGUAGE FOR THE 嘻嘻 / 不嘻嘻 COMMENTS - READ CAREFULLY:
Write them in **Taiwanese Mandarin (台灣華語)**, in Traditional Chinese script.
"Traditional Chinese" alone is NOT specific enough: Taiwan and Hong Kong both
use Traditional characters but different vocabulary, idiom, and particles. You
must write the way a doctor in Taipei or Tainan actually writes, not the way a
doctor in Hong Kong writes.

- NEVER use Cantonese words or particles:
  嘅 啲 咗 唔 係(as "is") 喎 㗎 咩 睇 咁 乜 嘢 冇 畀 諗 攞 好正 勁 抵
- NEVER use Hong Kong or mainland vocabulary. Use the Taiwan term:
  網絡→網路   軟件→軟體   質素/質量→品質   視頻→影片   信息→資訊
  水平→水準   渠道→管道   激光→雷射   程序→程式   計算機→電腦
  搜索→搜尋   打印→列印   缺省→預設   數據庫→資料庫
- DO use natural Taiwanese sentence-final particles where they fit the tone:
  啦 喔 耶 欸 齁 囉 嘛 吧 啊
- Keep the register conversational, the way Taiwanese colleagues actually talk
  in a group chat. Standard medical terms stay as-is (HR、PFS、OS、CR、MRD…).
- Use full-width Chinese punctuation in the comments (，。！？), not the
  half-width , . ! ?

Reply with a valid JSON array, one object per article in the same order:
  [{"idx": <int>, "title_start": "...", "summary": "...", "hehe": "...", "nohehe": "...", "heme": true}, ...]

Rules:
- "idx" is the number in square brackets in front of the article.
- "title_start" is the first four words of that article's title, copied exactly.
- Cover EVERY article; do not skip any.
- No markdown code fences.
- Strictly valid JSON."""


_RADAR_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")


def load_radar_topics(cfg: dict) -> list[dict]:
    """Project-radar topics from the TOML `[radar] topics` list ([] = radar off)."""
    topics = []
    for t in cfg.get("radar", {}).get("topics", []):
        key, label, desc = (str(t.get(k, "")).strip() for k in ("key", "label", "description"))
        if not (_RADAR_KEY_RE.match(key) and label and desc):
            sys.exit(f"Bad [radar] topic in config (need key/label/description): {t!r}")
        if any(x["key"] == key for x in topics):
            sys.exit(f"Duplicate [radar] topic key: {key}")
        topics.append({"key": key, "label": label, "description": desc})
    return topics


def summary_system(topics: list[dict]) -> str:
    """The system prompt, with the project-radar field added when topics exist."""
    if not topics:
        return _SUMMARY_SYSTEM
    listing = "\n".join(f"  - {t['key']}: {t['description']}" for t in topics)
    return _SUMMARY_SYSTEM + f"""

PROJECT RADAR - add one more field to every object:
  "radar": a list of topic keys from the list below, usually [].

Topics:
{listing}

Put a key in "radar" only when someone working on exactly that topic would
want to read this article for that work: the topic is the article's main
subject, or its main finding changes how the topic is studied, diagnosed or
treated. Sharing a disease, a drug class or a technique is not enough. Most
articles get []. Use only the keys listed above."""


def _norm_words(s: str) -> list[str]:
    s = re.sub(r"<[^>]+>", " ", html.unescape(str(s)))   # CrossRef titles carry <i>, <sup>
    return re.findall(r"[a-z0-9]+", s.lower())


def _title_matches(echo: str, title: str) -> bool:
    """Whether the model's title_start echo belongs to this title.

    Guards against summaries attached to the wrong article. On 2026-11-18 a
    Sonnet 5.5 test run renumbered the articles 0..n instead of using the
    bracketed numbers and shifted every summary after a gap by one; Haiku 4.5
    had produced no such shift in 60 days of reports (1,471 summaries)."""
    e, t = _norm_words(echo)[:3], _norm_words(title)[:3]
    return bool(e) and e == t[:len(e)]


def ai_summarize(articles: list[dict], api_key: str,
                 topics: list[dict] | None = None) -> dict[int, dict]:
    """Return {global_idx: {summary, hehe, nohehe, heme, radar}} using CLAUDE_MODEL.
    Articles without abstracts are skipped entirely. `radar` (a list of topic
    keys) is present only when radar topics are configured."""
    topics = topics or []
    topic_keys = {t["key"] for t in topics}
    system_prompt = summary_system(topics)
    radar_fields_seen = 0
    try:
        import anthropic  # type: ignore
    except ImportError:
        print("  [WARN] anthropic package not installed — skipping AI summaries.\n"
              "         Run: pip install anthropic", file=sys.stderr)
        return {}

    client = anthropic.Anthropic(api_key=api_key)
    results: dict[int, dict] = {}

    # Only articles with abstracts get summarised
    indexed = [(gidx, a) for gidx, a in enumerate(articles) if a.get("abstract")]
    chunks = [indexed[i:i + CHUNK_SIZE] for i in range(0, len(indexed), CHUNK_SIZE)]

    unmatched = 0
    for chunk_no, chunk in enumerate(chunks):
        # Number the chunk 1..n with no gaps, so the model's own count and the
        # labels agree, and map each reply back through the chunk position.
        lines = []
        for n, (gidx, a) in enumerate(chunk, start=1):
            lines.append(f"[{n}] {a['journal']} — {a['title']}")
            lines.append(f"    Abstract: {a['abstract'][:350]}")
        for attempt in range(3):
            try:
                # Beta endpoint only for the server-side refusal fallback: a
                # classifier false positive is retried on another model instead
                # of costing the chunk its summaries.
                resp = client.beta.messages.create(
                    model=CLAUDE_MODEL,
                    max_tokens=CLAUDE_MAX_TOKENS,
                    output_config={"effort": CLAUDE_EFFORT},
                    betas=["server-side-fallback-2026-07-01"],
                    fallbacks="default",
                    system=system_prompt,
                    messages=[{"role": "user", "content": "\n".join(lines)}],
                )
                if resp.stop_reason == "refusal":
                    cat = getattr(getattr(resp, "stop_details", None), "category", None)
                    print(f"  [WARN] AI summary chunk {chunk_no}: declined "
                          f"(category={cat!r}); these articles keep no verdict.",
                          file=sys.stderr)
                    break
                if resp.stop_reason == "max_tokens":
                    print(f"  [WARN] AI summary chunk {chunk_no}: hit max_tokens "
                          f"({CLAUDE_MAX_TOKENS}); the JSON is cut off.", file=sys.stderr)
                # A response can open with thinking blocks (and, after a
                # fallback, a `fallback` block), so read text by block type.
                raw = "".join(getattr(b, "text", "") for b in resp.content
                              if getattr(b, "type", None) == "text").strip()
                raw = re.sub(r"^```[a-z]*\n?", "", raw)
                raw = re.sub(r"\n?```$", "", raw)
                parsed = json.loads(raw)
                for entry in parsed:
                    n = entry.get("idx") if isinstance(entry, dict) else None
                    if isinstance(n, str) and n.strip().isdigit():
                        n = int(n)
                    if not isinstance(n, int) or not 1 <= n <= len(chunk):
                        unmatched += 1
                        continue
                    gidx, a = chunk[n - 1]
                    # A summary on the wrong paper is worse than none: drop it.
                    if not _title_matches(entry.get("title_start", ""), a["title"]):
                        unmatched += 1
                        continue
                    if topics:
                        # Additive and fail-quiet: anything but a list of
                        # known keys leaves the article untagged.
                        r = entry.get("radar")
                        if isinstance(r, list):
                            radar_fields_seen += 1
                        entry["radar"] = ([k for k in dict.fromkeys(
                                               x for x in r if isinstance(x, str))
                                           if k in topic_keys]
                                          if isinstance(r, list) else [])
                    results[gidx] = entry
                break
            except Exception as exc:
                if "429" in str(exc) or "overloaded" in str(exc).lower() or "rate" in str(exc).lower():
                    wait = 60 * (attempt + 1)
                    print(f"  [WARN] Rate limited (chunk {chunk_no}), retrying in {wait}s…",
                          file=sys.stderr)
                    time.sleep(wait)
                else:
                    print(f"  [WARN] AI summary chunk {chunk_no}: {exc}", file=sys.stderr)
                    break
        time.sleep(2)

    if unmatched:
        print(f"  [WARN] {unmatched} AI repl{'y' if unmatched == 1 else 'ies'} dropped: "
              f"number out of range or title_start did not match the article.",
              file=sys.stderr)
    if topics and results:
        if not radar_fields_seen:
            # Zero hits is a normal day; zero radar *fields* means the reply
            # shape broke and the radar is silently off.
            print("  [WARN] Radar: no reply carried a 'radar' list; radar did not run.",
                  file=sys.stderr)
        else:
            hits = defaultdict(int)
            for e in results.values():
                for k in e.get("radar", []):
                    hits[k] += 1
            print(f"  Radar: {sum(1 for e in results.values() if e.get('radar'))} "
                  f"article(s) tagged {dict(hits) or ''}")
    return results


# ═════════════════════════════════════════════════════════════════════════════
# HTML rendering
# ═════════════════════════════════════════════════════════════════════════════

_CSS = """
/* ── Reset ──────────────────────────────────── */
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }

/* ── Design tokens ──────────────────────────── */
:root {
  --bg: #fbf6f1;
  --surface: #ffffff;
  --border: #e7d3c0;
  --accent: #a04a1c;
  --accent2: #bf6433;
  --accent-light: #f5e8dc;
  --text: #3b2618;
  --muted: #a8856a;
  --hehe-bg: #ecfdf5;
  --hehe-bdr: #059669;
  --nohehe-bg: #fff7ed;
  --nohehe-bdr: #d97706;
  --tag: #f0e3d4;
  --shadow-sm: 0 1px 3px rgba(0,0,0,.07);
  --radius: 10px;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #1f140c;
    --surface: #2c1d12;
    --border: #5e3a22;
    --accent: #d49374;
    --accent2: #bf8362;
    --accent-light: #2e1d12;
    --text: #e8d4be;
    --muted: #a8856a;
    --hehe-bg: #03260f;
    --hehe-bdr: #16a34a;
    --nohehe-bg: #1a0e02;
    --nohehe-bdr: #ca8a04;
    --tag: #3a2818;
    --shadow-sm: 0 1px 3px rgba(0,0,0,.3);
  }
}

/* ── Base ───────────────────────────────────── */
html { scroll-behavior: smooth; }
body {
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto,
               Helvetica, Arial, sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.65;
  font-size: 16px;
}
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }

/* ── Header ─────────────────────────────────── */
.site-header {
  background: linear-gradient(135deg, #a04a1c 0%, #bf6433 100%);
  color: #fff;
  padding: 1.1rem 1.5rem;
  position: sticky; top: 0; z-index: 100;
  display: flex; align-items: center; gap: 1rem;
  box-shadow: 0 2px 8px rgba(160,74,28,.3);
}
@media (prefers-color-scheme: dark) {
  .site-header { background: linear-gradient(135deg, #5e3a22 0%, #7a4a2c 100%); }
}
.site-header h1 {
  font-size: 1.05rem; font-weight: 700; flex: 1;
  letter-spacing: -.01em;
}
.header-meta { font-size: .78rem; opacity: .88; white-space: nowrap; }

/* ── Stats bar ──────────────────────────────── */
.stats-bar {
  background: var(--accent-light);
  border-bottom: 1px solid var(--border);
  padding: .55rem 1.5rem;
  display: flex; gap: 1.25rem; flex-wrap: wrap;
  font-size: .82rem; color: var(--accent2);
  font-weight: 500;
}
.stats-bar b { font-weight: 700; }

/* ── Layout ─────────────────────────────────── */
.container {
  max-width: 900px; margin: 0 auto;
  padding: 1.5rem 1rem 3rem;
}

/* ── TOC / journal nav ──────────────────────── */
.toc {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 1rem 1.25rem;
  margin-bottom: 1.75rem;
  box-shadow: var(--shadow-sm);
}
.toc-title {
  font-weight: 700; font-size: .82rem; text-transform: uppercase;
  letter-spacing: .07em; color: var(--muted);
  margin-bottom: .6rem;
}
.toc-links {
  display: flex; flex-wrap: wrap; gap: .4rem;
}
.toc-links a {
  background: var(--tag);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: .22rem .65rem;
  font-size: .78rem;
  font-weight: 500;
  transition: background .15s;
}
.toc-links a:hover {
  background: var(--accent-light);
  color: var(--accent2);
  text-decoration: none;
  border-color: var(--accent2);
}

/* ── Journal section ────────────────────────── */
.journal-section { margin-bottom: 2rem; }
.journal-header {
  display: flex; align-items: center; gap: .65rem;
  padding: .65rem .9rem;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius) var(--radius) 0 0;
  border-bottom: 2px solid var(--accent);
}
.journal-icon { font-size: 1.15rem; line-height: 1; }
.journal-title { font-weight: 700; font-size: .96rem; }
.journal-count {
  margin-left: auto;
  background: var(--accent);
  color: #fff;
  font-size: .7rem; font-weight: 700;
  padding: .15rem .5rem;
  border-radius: 999px;
  min-width: 1.4rem; text-align: center;
}

/* ── Article card ───────────────────────────── */
.article-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-top: none;
  padding: .95rem 1rem .9rem;
  transition: box-shadow .15s;
}
.article-card:last-child { border-radius: 0 0 var(--radius) var(--radius); }
.article-card:hover { box-shadow: var(--shadow-sm); }
.article-card + .article-card { border-top: 1px solid var(--border); }

.article-meta {
  display: flex; flex-wrap: wrap; gap: .35rem;
  font-size: .72rem; color: var(--muted);
  margin-bottom: .35rem;
}
.badge {
  background: var(--tag);
  border: 1px solid var(--border);
  border-radius: 4px;
  padding: .08rem .38rem;
  white-space: nowrap;
}

.badge.radar {
  background: var(--accent-light);
  border-color: var(--accent2);
  color: var(--accent);
  font-weight: 600;
}

/* ── Project radar ──────────────────────────── */
.radar {
  background: var(--surface);
  border: 1px solid var(--accent2);
  border-left: 4px solid var(--accent);
  border-radius: var(--radius);
  padding: 1rem 1.25rem;
  margin-bottom: 1.75rem;
  box-shadow: var(--shadow-sm);
}
.radar ul { list-style: none; display: grid; gap: .5rem; }
.radar li { font-size: .9rem; line-height: 1.45; }
.radar li a { color: var(--text); font-weight: 600; }
.radar .radar-journal { color: var(--muted); font-size: .8rem; }
.radar .radar-none { color: var(--muted); font-size: .85rem; }

.article-title {
  font-weight: 600; font-size: .95rem;
  line-height: 1.45; margin-bottom: .25rem;
}
.article-title a { color: var(--text); }
.article-title a:hover { color: var(--accent); }

.article-authors {
  font-size: .8rem; color: var(--muted);
  margin-bottom: .55rem;
}

/* ── Summary block ──────────────────────────── */
.article-summary {
  font-size: .84rem; color: var(--muted);
  border-left: 2.5px solid var(--border);
  padding-left: .6rem;
  margin: .45rem 0 .65rem;
  line-height: 1.5;
}

/* ── 嘻嘻 / 不嘻嘻 ─────────────────────────── */
.ai-box {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: .5rem;
  margin-top: .6rem;
}
@media (max-width: 540px) { .ai-box { grid-template-columns: 1fr; } }

.comment-card {
  border-radius: 7px;
  padding: .55rem .7rem;
  font-size: .81rem; line-height: 1.5;
}
.comment-card.hehe {
  background: var(--hehe-bg);
  border-left: 3px solid var(--hehe-bdr);
}
.comment-card.nohehe {
  background: var(--nohehe-bg);
  border-left: 3px solid var(--nohehe-bdr);
}
.comment-label {
  display: block; font-weight: 700; font-size: .72rem;
  margin-bottom: .18rem; letter-spacing: .03em;
}
.comment-card.hehe .comment-label { color: var(--hehe-bdr); }
.comment-card.nohehe .comment-label { color: var(--nohehe-bdr); }

/* ── Collapsed non-heme tail ────────────────── */
.other-block, .noabs-block {
  margin-top: 2.5rem;
  border-top: 1px dashed var(--border);
  padding-top: 1.25rem;
}
.other-block > summary, .noabs-block > summary {
  cursor: pointer;
  font-size: .84rem;
  color: var(--muted);
  padding: .55rem .8rem;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  list-style-position: inside;
}
.other-block > summary:hover, .noabs-block > summary:hover { color: var(--accent2); border-color: var(--accent2); }
.other-block > summary b, .noabs-block > summary b { color: var(--accent2); }
.other-block[open] > summary, .noabs-block[open] > summary { margin-bottom: 1.25rem; }

/* ── Empty state ────────────────────────────── */
.empty-state {
  text-align: center; padding: 4rem 1rem;
  color: var(--muted); font-size: 1rem;
}

/* ── Footer ─────────────────────────────────── */
.site-footer {
  text-align: center;
  padding: 1.5rem 1rem;
  font-size: .76rem; color: var(--muted);
  border-top: 1px solid var(--border);
  margin-top: 2rem;
}

/* ── Responsive tweaks ──────────────────────── */
@media (max-width: 600px) {
  .site-header { padding: .85rem 1rem; }
  .site-header h1 { font-size: .97rem; }
  .stats-bar { padding: .5rem 1rem; gap: .85rem; }
  .container { padding: 1rem .75rem 2.5rem; }
  .article-card { padding: .8rem .75rem; }
  .journal-header { padding: .55rem .75rem; }
}
"""


def _e(s: str) -> str:
    """Minimal HTML-escape."""
    return (
        (s or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def render_html(articles: list[dict], summaries: dict[int, dict],
                run_at: datetime, hours: int,
                topics: list[dict] | None = None, n_meeting: int = 0) -> str:
    topics = topics or []
    topic_label = {t["key"]: t["label"] for t in topics}

    def _radar_keys(idx: int) -> list[str]:
        return [k for k in summaries.get(idx, {}).get("radar", []) if k in topic_label]

    def _is_heme(idx: int) -> bool:
        """Whether an article belongs in the main section.

        Defaults to True, and every uncertain case resolves to True. An article
        the model never saw (no abstract, so it was never sent) or one whose AI
        chunk failed has no verdict at all, and must stay in the main section
        rather than disappear into the collapsed one. Only an unambiguous
        negative demotes, so the worst failure is a filter that does nothing
        rather than one that hides papers.

        Both a real boolean and a stringified one are accepted, since the model
        is not schema-constrained and occasionally quotes its booleans."""
        v = summaries.get(idx, {}).get("heme", True)
        if isinstance(v, str):
            return v.strip().lower() not in ("false", "no", "0")
        return v is not False

    # Three groups. An article with no abstract was never sent to the model, so
    # it has neither a verdict nor a summary; it goes to its own collapsed list
    # of titles instead of filling the main section (Richard, 2026-12-09: on an
    # ordinary week about a third of the cards were such, and on 2026-12-01 it
    # was 924 of 955). Only when the AI ran: with no summaries at all, every
    # article would qualify and the page would be one collapsed block.
    _noabs = ({i for i, a in enumerate(articles)
               if not a.get("abstract") and not summaries.get(i, {}).get("summary")}
              if summaries else set())
    noabs_pairs = [(i, a) for i, a in enumerate(articles) if i in _noabs]
    main_pairs  = [(i, a) for i, a in enumerate(articles)
                   if _is_heme(i) and i not in _noabs]
    other_pairs = [(i, a) for i, a in enumerate(articles)
                   if not _is_heme(i) and i not in _noabs]

    has_ai = bool(summaries)
    run_str = run_at.strftime("%Y-%m-%d %H:%M UTC")

    def _card(i: int, a: dict) -> str:
        s = summaries.get(i, {})

        pub_badge = (
            f'<span class="badge">📅 {_e(a["published"][:10])}</span>'
            if a.get("published") else ""
        )
        doi_badge = (
            f'<span class="badge">DOI: {_e(a["doi"][:22])}</span>'
            if a.get("doi") else ""
        )
        src_badge = (
            '<span class="badge">RSS</span>'
            if a["source"] == "rss"
            else '<span class="badge">CrossRef</span>'
        )
        radar_badges = "".join(
            f'<span class="badge radar">🎯 {_e(topic_label[k])}</span>'
            for k in _radar_keys(i)
        )

        authors_html = (
            f'<p class="article-authors">{_e(a["authors"])}</p>'
            if a.get("authors") else ""
        )

        if s.get("summary"):
            summary_html = f'<p class="article-summary">{_e(s["summary"])}</p>'
        elif not a.get("abstract"):
            summary_html = ('<p class="article-summary" style="font-style:italic;opacity:.55">'
                            'No abstract available — AI summary skipped.</p>')
        else:
            summary_html = ""

        ai_html = ""
        if s.get("hehe") or s.get("nohehe"):
            hh = (f'<div class="comment-card hehe">'
                  f'<span class="comment-label">嘻嘻 😄</span>{_e(s["hehe"])}</div>'
                  if s.get("hehe") else "")
            nh = (f'<div class="comment-card nohehe">'
                  f'<span class="comment-label">不嘻嘻 🙄</span>{_e(s["nohehe"])}</div>'
                  if s.get("nohehe") else "")
            ai_html = f'<div class="ai-box">{hh}{nh}</div>'

        url = a.get("url") or (f"https://doi.org/{a['doi']}" if a.get("doi") else "#")

        return f"""
<div class="article-card" id="a-{i}">
  <div class="article-meta">{radar_badges}{pub_badge}{doi_badge}{src_badge}</div>
  <div class="article-title">
    <a href="{_e(url)}" target="_blank" rel="noopener">{_e(a["title"])}</a>
  </div>
  {authors_html}
  {summary_html}
  {ai_html}
</div>"""

    def _group(pairs: list, prefix: str):
        by_journal: dict[str, list] = defaultdict(list)
        for i, a in pairs:
            by_journal[a["journal"]].append((i, a))
        sections = []
        for journal, items in sorted(by_journal.items()):
            cards = "".join(_card(i, a) for i, a in items)
            sections.append(f"""
<div class="journal-section" id="{prefix}-{_slug(journal)}">
  <div class="journal-header">
    <span class="journal-icon">📋</span>
    <span class="journal-title">{_e(journal)}</span>
    <span class="journal-count">{len(items)}</span>
  </div>
  {cards}
</div>""")
        return "".join(sections), by_journal

    main_html, main_journals = _group(main_pairs, "j")
    other_html, other_journals = _group(other_pairs, "o")
    noabs_html, _noabs_journals = _group(noabs_pairs, "n")
    n_journals = len(main_journals)

    # TOC covers the main section only.
    toc_links = "".join(
        f'<a href="#j-{_slug(j)}">{_e(j)} <span style="opacity:.6">({len(items)})</span></a>'
        for j, items in sorted(main_journals.items())
    )
    toc_html = f"""
<div class="toc">
  <div class="toc-title">📚 Journals in this digest</div>
  <div class="toc-links">{toc_links}</div>
</div>""" if toc_links else ""

    # Solid-tumor and non-hematology items, collapsed rather than dropped.
    other_block = f"""
<details class="other-block">
  <summary><b>{len(other_pairs)}</b> more, judged not hematology-related (solid-tumor
    oncology, general medicine, policy and news)</summary>
  {other_html}
</details>""" if other_pairs else ""

    # Project radar: shown whenever topics are configured and the AI ran, so an
    # empty day reads "no hits" rather than looking like the radar is off.
    radar_html = ""
    if topics and has_ai:
        def _chips(i: int) -> str:
            return "".join(f'<span class="badge radar">🎯 {_e(topic_label[k])}</span> '
                           for k in _radar_keys(i))
        hits = [(i, a) for i, a in enumerate(articles) if _radar_keys(i)]
        if hits:
            items = "".join(
                f'<li>{_chips(i)}<a href="#a-{i}">{_e(a["title"])}</a> '
                f'<span class="radar-journal">· {_e(a["journal"])}'
                f'{" · in the set-aside list below" if not _is_heme(i) else ""}</span></li>'
                for i, a in hits
            )
            body = f"<ul>{items}</ul>"
        else:
            body = '<p class="radar-none">No article today bears directly on a radar topic.</p>'
        radar_html = f"""
<section class="radar">
  <div class="toc-title">🎯 Project radar</div>
  {body}
</section>"""

    # Class "noabs-block", not "other-block": digest_reports reads "other-block"
    # as "judged not hematology", and these were never judged.
    noabs_block = f"""
<details class="noabs-block">
  <summary><b>{len(noabs_pairs)}</b> with no abstract, so no summary (letters, editorials,
    corrections and some early articles): titles only</summary>
  {noabs_html}
</details>""" if noabs_pairs else ""

    content = (
        radar_html + toc_html + main_html + other_block + noabs_block
        if (main_html or other_block or noabs_block)
        else '<div class="empty-state">🔍 No new articles found in the past '
             + str(hours) + ' hours.</div>'
    )

    ai_note = f" · AI summaries by {CLAUDE_LABEL}" if has_ai else " · (no AI summaries)"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta name="color-scheme" content="light dark">
  <title>Heme/Onc Digest · {run_at.astimezone(TAIPEI).strftime('%Y-%m-%d')}</title>
  <style>{_CSS}</style>
</head>
<body>
<header class="site-header">
  <h1>🩸 Hematology &amp; Oncology Daily Digest</h1>
  <span class="header-meta">{run_str}</span>
</header>

<div class="stats-bar">
  <span>📰 <b>{len(main_pairs)}</b> articles</span>
  <span>📚 <b>{n_journals}</b> journals</span>
  <span>⏱ Past <b>{hours}h</b></span>
  {f"<span>📉 <b>{len(other_pairs)}</b> set aside</span>" if other_pairs else ""}
  {f"<span>📄 <b>{len(noabs_pairs)}</b> no abstract</span>" if noabs_pairs else ""}
  {f"<span>🎪 <b>{n_meeting}</b> meeting abstracts not shown</span>" if n_meeting else ""}
  {"<span>🤖 AI-summarized</span>" if has_ai else ""}
</div>

<main class="container">
{content}
</main>

<footer class="site-footer">
  Generated {run_str}{ai_note}<br>
  Sources: Nature RSS · NEJM RSS · CrossRef API
</footer>
</body>
</html>"""


# ═════════════════════════════════════════════════════════════════════════════
# Helpers
# ═════════════════════════════════════════════════════════════════════════════

def _entry_datetime(entry) -> datetime:
    for field in ("published_parsed", "updated_parsed", "created_parsed"):
        t = getattr(entry, field, None)
        if t:
            try:
                return datetime(*t[:6], tzinfo=timezone.utc)
            except Exception:
                pass
    return datetime.now(timezone.utc)  # unknown → include


def _rss_authors(entry) -> str:
    names = []
    for a in getattr(entry, "authors", [])[:4]:
        n = getattr(a, "name", "")
        if n:
            names.append(n)
    if not names and hasattr(entry, "author"):
        names = [entry.author]
    if len(getattr(entry, "authors", [])) > 4:
        names.append("et al.")
    return ", ".join(names)


def _clean_html(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", "", text)
    for old, new in [("&nbsp;", " "), ("&amp;", "&"), ("&lt;", "<"),
                     ("&gt;", ">"), ("&quot;", '"'), ("&#039;", "'"),
                     ("&#8203;", "")]:
        text = text.replace(old, new)
    return re.sub(r"\s+", " ", text).strip()


def _extract_doi(entry) -> str:
    for tag in getattr(entry, "tags", []):
        t = getattr(tag, "term", "")
        if t.startswith("10."):
            return t
    for src in (getattr(entry, "link", ""), getattr(entry, "id", "")):
        m = re.search(r"10\.\d{4,}/[^\s\"'<>]+", src)
        if m:
            return m.group(0).rstrip(".")
    return ""


def _article_key(a: dict) -> str:
    """Stable identity for cross-run deduplication."""
    doi = (a.get("doi") or "").strip().lower()
    return doi if doi else "title:" + _slug(a.get("title", ""))[:120]


def load_seen_dois() -> dict:
    """Load the cross-run ledger of article keys already sent.

    The lookback window overlaps consecutive runs on purpose, so without this
    an article near the boundary is reported two days running."""
    try:
        with open(SEEN_DOIS_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        print(f"  [WARN] could not read {SEEN_DOIS_FILE.name}: {exc} - "
              f"starting a fresh ledger", file=sys.stderr)
        return {}


def save_seen_dois(seen: dict, articles: list[dict], today: datetime) -> None:
    """Record this run's keys and drop entries older than SEEN_DOIS_TTL days."""
    stamp = today.strftime("%Y-%m-%d")
    for a in articles:
        seen[_article_key(a)] = stamp
    floor = (today - timedelta(days=SEEN_DOIS_TTL)).strftime("%Y-%m-%d")
    pruned = {k: v for k, v in seen.items() if v >= floor}
    try:
        SEEN_DOIS_FILE.parent.mkdir(parents=True, exist_ok=True)
        SEEN_DOIS_FILE.write_text(
            json.dumps(pruned, indent=0, sort_keys=True), encoding="utf-8")
    except Exception as exc:
        print(f"  [WARN] could not write {SEEN_DOIS_FILE.name}: {exc}", file=sys.stderr)


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


# ═════════════════════════════════════════════════════════════════════════════
# Entry point
# ═════════════════════════════════════════════════════════════════════════════

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Daily Heme/Onc RSS + CrossRef digest generator"
    )
    parser.add_argument("--config",  default=str(DEFAULT_CONFIG),
                        help=f"TOML config path (default: {DEFAULT_CONFIG})")
    parser.add_argument("--output",  default=str(DEFAULT_OUTPUT),
                        help=f"Output directory (default: {DEFAULT_OUTPUT})")
    parser.add_argument("--hours",   type=int, default=None,
                        help=f"Lookback window in hours "
                             f"(default: config value, else {DEFAULT_HOURS})")
    parser.add_argument("--no-ai",   action="store_true",
                        help="Skip Claude AI summaries")
    parser.add_argument("--demo",    action="store_true",
                        help=f"Use {DEMO_HOURS}h window to ensure articles for demo")
    parser.add_argument("--no-ledger", action="store_true",
                        help="Ignore and do not update the cross-run seen-DOI ledger")
    args = parser.parse_args()

    # ── Load config ──────────────────────────────────────────────────────────
    cfg_path = Path(args.config)
    if not cfg_path.exists():
        sys.exit(f"Config not found: {cfg_path}")
    with open(cfg_path, "rb") as fh:
        cfg = tomllib.load(fh)
    radar_topics = load_radar_topics(cfg)

    # Honour TOML's filter_window_hours if --hours wasn't explicitly passed
    toml_hours = (cfg.get("rss", {})
                     .get("content_rules", {})
                     .get("filter_window_hours", DEFAULT_HOURS))
    hours = DEMO_HOURS if args.demo else (args.hours if args.hours is not None else toml_hours)
    run_at = datetime.now(timezone.utc)
    cutoff = run_at - timedelta(hours=hours)
    print(f"\n{'='*60}")
    print(f"  Heme/Onc Daily Digest")
    print(f"  Run at : {run_at.strftime('%Y-%m-%d %H:%M:%S')} UTC")
    print(f"  Window : past {hours} hours  (cutoff: {cutoff.strftime('%Y-%m-%dT%H:%M')} UTC)")
    print(f"{'='*60}\n")

    # ── RSS feeds ─────────────────────────────────────────────────────────────
    rss_feeds = cfg.get("rss", {}).get("feeds", [])
    all_articles: list[dict] = []

    print(f"── RSS feeds ({len(rss_feeds)}) ──────────────────────────────────")
    for feed in rss_feeds:
        arts = fetch_rss_feed(feed, cutoff)
        print(f"  {feed['name']}: {len(arts)}")
        all_articles.extend(arts)
        time.sleep(0.3)

    # ── CrossRef ──────────────────────────────────────────────────────────────
    crossref_cfg = cfg.get("crossref", {})
    journals     = crossref_cfg.get("journals", [])
    email        = crossref_cfg.get("polite_email", "anonymous@example.com")
    rows         = crossref_cfg.get("rows", 20)

    # Safety net: don't send literal placeholder to CrossRef
    if email in ("your@email.com", "", None):
        email = "anonymous@example.com"

    print(f"\n── CrossRef journals ({len(journals)}) ──────────────────────────")
    for journal in journals:
        arts = fetch_crossref(journal, cutoff, rows, email)
        print(f"  {journal['name']}: {len(arts)}")
        all_articles.extend(arts)
        time.sleep(0.5)   # polite rate-limit

    # ── Deduplicate by DOI (RSS + CrossRef can overlap) ──────────────────────
    seen: set[str] = set()
    deduped: list[dict] = []
    for a in all_articles:
        key = a.get("doi") or a["title"]
        if key not in seen:
            seen.add(key)
            deduped.append(a)
    if len(deduped) < len(all_articles):
        print(f"  Deduplicated: {len(all_articles)} → {len(deduped)} articles")
    all_articles = deduped

    # ── Cross-run dedup: drop what a previous run already reported ───────────
    seen_ledger: dict = {} if args.no_ledger else load_seen_dois()
    if seen_ledger:
        before = len(all_articles)
        all_articles = [a for a in all_articles
                        if _article_key(a) not in seen_ledger]
        if len(all_articles) < before:
            print(f"  Already reported in a previous run: "
                  f"{before - len(all_articles)} dropped")

    # ── Meeting abstracts: counted, remembered, not shown ────────────────────
    meeting = [a for a in all_articles if looks_like_meeting_abstract(a["title"])]
    if meeting:
        all_articles = [a for a in all_articles
                        if not looks_like_meeting_abstract(a["title"])]
        print(f"  Meeting abstracts set aside, not shown: {len(meeting)}")

    print(f"\n  Total articles collected: {len(all_articles)}")

    # ── Abstract backfill: PubMed first (all publishers), Elsevier fallback ──
    missing_total = sum(1 for a in all_articles if not a.get("abstract") and a.get("doi"))
    if missing_total:
        print(f"\n── PubMed abstract backfill ────────────────────────")
        print(f"  Querying PubMed for {missing_total} articles missing abstracts…")
        filled_pm = backfill_pubmed_abstracts(all_articles)
        print(f"  Filled {filled_pm}/{missing_total} abstracts via PubMed")

    elsevier_key = os.environ.get("ELSEVIER_API_KEY", "")
    still_missing = sum(1 for a in all_articles
                        if not a.get("abstract") and a.get("doi", "").startswith("10.1016/"))
    if still_missing and elsevier_key:
        print(f"\n── Elsevier abstract backfill (fallback) ───────────")
        print(f"  Querying Elsevier API for {still_missing} remaining Elsevier articles…")
        filled_el = backfill_elsevier_abstracts(all_articles, elsevier_key)
        print(f"  Filled {filled_el}/{still_missing} abstracts via Elsevier API")
    elif still_missing and not elsevier_key:
        print(f"\n[INFO] {still_missing} Elsevier articles still missing abstracts; "
              f"set ELSEVIER_API_KEY to enable fallback.")

    # ── AI summaries ──────────────────────────────────────────────────────────
    summaries: dict[int, dict] = {}
    if not args.no_ai and all_articles:
        anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "")
        if not anthropic_key:
            print("\n[INFO] ANTHROPIC_API_KEY not set — skipping AI summaries.")
        else:
            with_abstract = sum(1 for a in all_articles if a.get("abstract"))
            print(f"\n── AI summaries ({CLAUDE_LABEL}) ──────────────────────")
            print(f"  {with_abstract}/{len(all_articles)} articles have abstracts")
            summaries = ai_summarize(all_articles, anthropic_key, radar_topics)
            print(f"  Summarised {len(summaries)}/{with_abstract} articles")

    # ── Render & save ─────────────────────────────────────────────────────────
    page = render_html(all_articles, summaries, run_at, hours, radar_topics,
                       n_meeting=len(meeting))

    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)
    day      = run_at.astimezone(TAIPEI).strftime('%Y-%m-%d')
    out_path = out_dir / f"hema_onc_digest_{day}.html"
    if out_path.exists() and not args.no_ledger:
        # Two runs landed on one date (GitHub started one of them many hours
        # late). Overwriting would lose the earlier run's articles for good,
        # because the ledger already holds them and they are never collected
        # again. Keep both.
        n = 2
        while (out_dir / f"hema_onc_digest_{day}_{n}.html").exists():
            n += 1
        out_path = out_dir / f"hema_onc_digest_{day}_{n}.html"
    out_path.write_text(page, encoding="utf-8")

    if not args.no_ledger:
        save_seen_dois(seen_ledger, all_articles + meeting, run_at)

    print(f"\n✓ Report saved → {out_path}")
    print(f"  Articles: {len(all_articles)}  |  Journals: {len(set(a['journal'] for a in all_articles))}")
    if summaries:
        print(f"  AI summaries: {len(summaries)}")


if __name__ == "__main__":
    main()
