#!/usr/bin/env python3
"""Weekly must-read picks, built from the week's committed daily digests.

The daily pipeline is not touched. This script reads the daily HTML reports
already in `reports/`, takes the hematology articles that carry an AI summary,
and asks Claude twice:

  1. rank    - from every candidate (journal, title, digest summary), shortlist
               the ones most likely to matter to the reader;
  2. write   - with the PubMed abstract of each shortlisted paper in hand, choose
               the final picks and say, in three short lines each, what was
               found, what it changes, and what to be careful about.

Then it renders one page and a JSON sidecar.

Design rules, all of them the daily script's rules applied here:

  - A pick on the wrong paper is worse than no pick: every model reply echoes
    the first words of its article's title and a mismatch drops the reply.
  - A number the model wrote that is not in the text it was given is flagged on
    the page, not trusted.
  - Unlike the daily digest, this page fails loudly. A week with too few daily
    reports, a report that does not parse, or a model reply that cannot be used
    exits non-zero and writes nothing, so a broken week shows red in GitHub
    Actions instead of publishing a thin page that looks normal.

THE REPO IS PUBLIC and so is this page. The reader profile in the TOML stays at
field level: no patient, no hypothesis, no unpublished design.
"""

import argparse
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path

import generate_digest as gd

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    import tomli as tomllib  # type: ignore

_SCRIPT_DIR = Path(__file__).parent
DEFAULT_REPORTS = _SCRIPT_DIR / "reports"
DEFAULT_OUTPUT = DEFAULT_REPORTS / "weekly"
MANIFEST_FILE = _SCRIPT_DIR / "manifests" / "weekly.json"
DIGEST_BASE = "https://digest.lcchema.cc"

# One or two calls a week, so the default model is the strongest Opus rather
# than the daily script's Sonnet: choosing five papers out of a few hundred is
# the judgement the whole page rests on. Effort is set explicitly because this
# model's default is `medium`.
WEEKLY_MODEL = "claude-opus-5-5"
WEEKLY_LABEL = "Claude Opus 5.5"
WEEKLY_EFFORT = "high"
WEEKLY_MAX_TOKENS = 32000        # streamed, so the non-streaming cap does not apply

DEFAULT_PICKS = 5
DEFAULT_SHORTLIST = 12
DEFAULT_DAYS = 7
MIN_REPORTS = 5                  # of 7; fewer means the daily pipeline was down
ABSTRACT_CHARS = 4000
LATE_SUMMARY_CHARS = 320        # how much of a late abstract the ranking call sees
NO_ABSTRACT_NOTE = "No abstract available"

DEFAULT_FOCUS = [
    "Adult hematology at a Taiwanese medical centre: inpatient service, clinic and consults",
    "Lymphoma, especially T-cell and NK/T-cell lymphoma and large B-cell lymphoma",
    "Acute leukemia, myeloma, MDS and MPN",
    "Allogeneic and autologous stem cell transplantation, CAR-T and bispecific antibodies",
    "Transfusion medicine and benign hematology",
]


# ════════════════════════════════════════════════════════
# Reading the daily reports
# ════════════════════════════════════════════════════════

class _DigestParser(HTMLParser):
    """Pull the article cards back out of a daily report.

    Tied to `generate_digest.render_html`: it reads the class names that
    function writes. `test_weekly_picks.py` renders a report with that function
    and parses it back, so a change to the markup fails the test rather than
    silently emptying the weekly page.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.articles: list[dict] = []
        self._journal = ""
        self._in_other = 0          # depth inside <details class="other-block">
        self._details_depth = 0
        self._card: dict | None = None
        self._card_div_depth = 0
        self._field: str | None = None
        self._field_tag: str | None = None
        self._buf: list[str] = []
        self._skip_depth = 0        # inside the ai-box (嘻嘻 / 不嘻嘻), not needed

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = (a.get("class") or "").split()
        if tag == "details":
            self._details_depth += 1
            if "other-block" in cls:
                self._in_other = self._details_depth
        if self._card is None:
            if tag == "span" and "journal-title" in cls:
                self._start_field("journal", tag)
            elif tag == "div" and "article-card" in cls:
                self._card = {"journal": self._journal, "heme": not self._in_other,
                              "title": "", "url": "", "authors": "", "summary": "",
                              "published": "", "radar": [], "no_abstract": False}
                self._card_div_depth = 1
            return
        # inside a card
        if tag == "div":
            self._card_div_depth += 1
            if "ai-box" in cls and not self._skip_depth:
                self._skip_depth = self._card_div_depth
        if self._skip_depth:
            return
        if tag == "span" and "badge" in cls:
            self._start_field("radar" if "radar" in cls else "badge", tag)
        elif tag == "a" and self._field is None and not self._card["title"]:
            self._card["url"] = a.get("href") or ""
            self._start_field("title", tag)
        elif tag == "p" and "article-authors" in cls:
            self._start_field("authors", tag)
        elif tag == "p" and "article-summary" in cls:
            self._start_field("summary", tag)

    def handle_endtag(self, tag):
        if self._field is not None and tag == self._field_tag:
            self._end_field()
        if self._card is not None and tag == "div":
            if self._skip_depth and self._card_div_depth == self._skip_depth:
                self._skip_depth = 0
            self._card_div_depth -= 1
            if self._card_div_depth == 0:
                self.articles.append(self._card)
                self._card = None
        if tag == "details":
            if self._in_other and self._details_depth == self._in_other:
                self._in_other = 0
            self._details_depth -= 1

    def handle_data(self, data):
        if self._field is not None:
            self._buf.append(data)

    def _start_field(self, name: str, tag: str) -> None:
        self._field, self._field_tag, self._buf = name, tag, []

    def _end_field(self) -> None:
        text = " ".join("".join(self._buf).split())
        name, self._field, self._field_tag = self._field, None, None
        if name == "journal":
            self._journal = text
            return
        c = self._card
        if c is None:
            return
        if name == "radar":
            c["radar"].append(text.lstrip("🎯").strip())
        elif name == "badge":
            m = re.search(r"(\d{4}-\d{2}-\d{2})", text)
            if m and text.startswith("📅"):
                c["published"] = m.group(1)
        elif name == "summary":
            if text.startswith(NO_ABSTRACT_NOTE):
                c["no_abstract"] = True
            else:
                c["summary"] = text
        else:
            c[name] = text


def _doi_from_url(url: str) -> str:
    m = re.search(r"doi\.org/(10\.\S+)$", url or "")
    return m.group(1).lower() if m else ""


def parse_report(path: Path) -> list[dict]:
    """Every article card in one daily report. Raises if cards were lost."""
    html = path.read_text(encoding="utf-8")
    p = _DigestParser()
    p.feed(html)
    p.close()
    expected = html.count('<div class="article-card"')
    if len(p.articles) != expected:
        raise ValueError(f"{path.name}: {expected} article cards in the HTML, "
                         f"{len(p.articles)} parsed. The report markup and this "
                         f"parser have drifted apart.")
    m = re.search(r"(\d{4}-\d{2}-\d{2})", path.name)
    for a in p.articles:
        a["digest_date"] = m.group(1) if m else ""
        a["digest_file"] = path.name
        a["doi"] = _doi_from_url(a["url"])
        if not a["title"]:
            raise ValueError(f"{path.name}: a card parsed with no title.")
    return p.articles


def last_saturday(today: date) -> date:
    """The most recent Saturday strictly before `today`.

    The window is tied to the calendar, not to when the job happens to start:
    GitHub starts scheduled jobs hours late, and a window measured back from
    the start time would then overlap one week and skip part of the next.
    """
    return today - timedelta(days=(today.weekday() - 5) % 7 or 7)


_MEETING_ABSTRACT_RE = re.compile(r"^(?:\d{3,5}e?[A-Z]{1,4}|LBA\s?\d+[A-Z]?)\s")


def looks_like_meeting_abstract(title: str) -> bool:
    """Poster and abstract numbering such as '4421P ...' or 'LBA12 ...'.

    Journals deposit a whole meeting supplement at once (899 from one journal on
    2026-12-01). PubMed does not index them, so looking each one up is wasted.
    """
    return bool(_MEETING_ABSTRACT_RE.match(title))


def recover_late_abstracts(articles: list[dict]) -> int:
    """Give a second chance to articles the daily run could not summarise.

    The daily digest skips an article with no abstract, and the articles most
    likely to have none on the day they are indexed are the new ones in the big
    journals. By the end of the week PubMed often has the abstract. Those
    articles join the candidates, carrying the start of the abstract in place
    of a digest summary. They were never screened for relevance.
    """
    todo = [a for a in articles if a["heme"] and not a["summary"] and a["doi"]
            and not looks_like_meeting_abstract(a["title"])]
    if not todo:
        return 0
    found = gd.fetch_pubmed_abstracts([a["doi"] for a in todo], max_chars=ABSTRACT_CHARS)
    n = 0
    for a in todo:
        text = found.get(a["doi"])
        if text:
            a["abstract"] = text
            a["summary"] = text[:LATE_SUMMARY_CHARS] + ("…" if len(text) > LATE_SUMMARY_CHARS else "")
            a["late"] = True
            n += 1
    return n


def collect_week(reports_dir: Path, end: date, days: int) -> tuple[list[dict], list[str]]:
    """Articles from the daily reports dated end-(days-1) .. end, de-duplicated."""
    start = end - timedelta(days=days - 1)
    files = []
    for f in sorted(reports_dir.glob("hema_onc_digest_*.html")):
        m = re.search(r"(\d{4})-(\d{2})-(\d{2})", f.name)
        if not m:
            continue
        d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if start <= d <= end:
            files.append(f)
    seen: set[str] = set()
    articles: list[dict] = []
    for f in files:
        for a in parse_report(f):
            key = a["doi"] or a["url"] or "title:" + a["title"].lower()
            if key in seen:
                continue
            seen.add(key)
            articles.append(a)
    return articles, [f.name for f in files]


# ════════════════════════════════════════════════════════
# The two model calls
# ════════════════════════════════════════════════════════

_LANGUAGE_RULES = """\
LANGUAGE. Write every free-text field in Taiwanese Mandarin (台灣華語) in
Traditional Chinese script, the way a hematologist in Tainan writes to a
colleague: plain, direct, no marketing tone. Keep drug names, trial names, gene
names and standard abbreviations (HR, PFS, OS, CR, MRD, GVHD, CAR-T) in English.
Use Taiwan vocabulary, never Hong Kong or mainland terms (品質 not 質量, 資訊
not 信息, 資料 not 數據, 病人 not 患者). Use full-width punctuation (，。；：).
No exclamation marks, no emoji."""

_READER = """\
The reader is one adult hematologist with almost no reading time. This page
replaces reading the journals article by article, so being selective is the
whole job. His field:
{focus}"""

_RANK_SYSTEM = """\
You are choosing what a busy clinician reads this week.

{reader}

You get every hematology article from one week of a daily journal digest, one
per line: [n] journal | title | the digest's 1-2 sentence summary | radar tags.
A radar tag means the article bears on one of his research projects. A line
ending in [unscreened] shows the start of the abstract instead of a summary and
was never checked for relevance: it may be solid-tumor oncology or general
medicine, in which case leave it out.

Shortlist the {shortlist} articles most worth his time, best first. Prefer, in
this order:
  1. Results that would change what a hematologist does in clinic or on the
     ward within about a year: randomized phase 3 trials, practice guidelines
     and consensus statements, results that bear on a drug's approved use,
     large definitive cohorts, and safety signals.
  2. Work squarely in his field, listed above.
  3. Strong methods and enough patients to believe the answer.
Usually leave out: case reports, small single-centre retrospective series,
pediatric-only studies, preclinical or basic science unless it resets how a
disease is understood, editorials, commentaries, corrections, trial protocols
with no results. A radar tag is a reason to look twice, not a pass.
Do not fill the list for its own sake: if fewer than {shortlist} deserve it,
return fewer.

Reply with strictly valid JSON, no markdown fences:
  {{"shortlist": [{{"idx": <n>, "title_start": "<first four words of that title, copied exactly>", "why": "<under 20 words, English>"}}, ...]}}"""

_WRITE_SYSTEM = """\
You are writing the weekly must-read page for a busy clinician.

{reader}

You get a shortlist. Each entry has the journal, the title and either the
PubMed abstract or, where none was found, only the daily digest's summary
(marked "DIGEST SUMMARY ONLY").

Choose the {picks} he should actually read, best first, by the same test as
before: what would change his practice, in his field, on evidence strong enough
to act on. Aim for a spread: at most two picks on the same disease unless the
week really is dominated by it. If fewer than {picks} deserve it, return fewer.

For each pick write three fields, one or two sentences each:
  "finding" - what the study found, with the main number if the text gives one.
  "impact"  - what it changes for him: who it applies to and what he would do
              differently. If it changes nothing yet, say so plainly.
  "caveat"  - the main reason for caution: design, follow-up, population,
              availability, or what the text does not say.
And one short label:
  "design"  - in English, e.g. "Phase 3 RCT", "Guideline", "Retrospective cohort".

ACCURACY. Use only what the supplied text says. Every number you write must
appear in that entry's text exactly as you write it. Do not add a figure, a
hazard ratio, a sample size or a regulatory status from memory. For an entry
marked DIGEST SUMMARY ONLY you know very little: say what the summary says and
put "只有摘要的摘要，細節需看原文" in "caveat".

Then list up to {also} more from the shortlist that did not make the cut but
are worth knowing exist, one line each.

{language}

Reply with strictly valid JSON, no markdown fences:
  {{"picks": [{{"idx": <n>, "title_start": "<first four words of that title, copied exactly>", "design": "...", "finding": "...", "impact": "...", "caveat": "..."}}, ...],
   "also": [{{"idx": <n>, "title_start": "...", "note": "<one sentence>"}}, ...]}}"""


def _reader_block(focus: list[str]) -> str:
    return _READER.format(focus="\n".join(f"  - {f}" for f in focus))


class ModelReplyError(RuntimeError):
    """The model answered, but not with something this script can publish."""


def _call_json(client, system: str, user: str, what: str) -> dict:
    """One streamed call, returned as parsed JSON. Raises ModelReplyError."""
    # Beta endpoint only for the server-side refusal fallback, as in the daily
    # script: a classifier false positive is retried on another model inside
    # the same call. Streamed because the input is a whole week of articles.
    with client.beta.messages.stream(
        model=WEEKLY_MODEL,
        max_tokens=WEEKLY_MAX_TOKENS,
        output_config={"effort": WEEKLY_EFFORT},
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        system=system,
        messages=[{"role": "user", "content": user}],
    ) as stream:
        resp = stream.get_final_message()
    if resp.stop_reason == "refusal":
        cat = getattr(getattr(resp, "stop_details", None), "category", None)
        raise ModelReplyError(f"{what}: the model declined (category={cat!r}).")
    if resp.stop_reason == "max_tokens":
        raise ModelReplyError(f"{what}: hit max_tokens ({WEEKLY_MAX_TOKENS}); "
                              f"the JSON is cut off.")
    raw = "".join(getattr(b, "text", "") for b in resp.content
                  if getattr(b, "type", None) == "text").strip()
    raw = re.sub(r"^```[a-z]*\n?", "", raw)
    raw = re.sub(r"\n?```$", "", raw)
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ModelReplyError(f"{what}: reply is not valid JSON ({exc}).") from exc
    if not isinstance(parsed, dict):
        raise ModelReplyError(f"{what}: reply is JSON but not an object.")
    u = resp.usage
    print(f"  {what}: {u.input_tokens} in / {u.output_tokens} out tokens "
          f"(served by {resp.model})")
    return parsed


def _resolve(entries, pool: list[dict], what: str) -> list[tuple[dict, dict]]:
    """Match reply entries back to articles by number and echoed title.

    `pool` is the numbered list the model saw (1-based). Returns
    (article, entry) pairs in reply order, each article at most once.
    """
    out, used, dropped = [], set(), 0
    for e in entries if isinstance(entries, list) else []:
        n = e.get("idx") if isinstance(e, dict) else None
        if isinstance(n, str) and n.strip().isdigit():
            n = int(n)
        if not isinstance(n, int) or not 1 <= n <= len(pool) or n in used:
            dropped += 1
            continue
        art = pool[n - 1]
        if not gd._title_matches(e.get("title_start", ""), art["title"]):
            dropped += 1
            continue
        used.add(n)
        out.append((art, e))
    if dropped:
        print(f"  [WARN] {what}: {dropped} repl{'y' if dropped == 1 else 'ies'} "
              f"dropped (number out of range, repeated, or title_start did not "
              f"match).", file=sys.stderr)
    return out


def _candidate_line(n: int, a: dict) -> str:
    radar = (" | radar: " + ", ".join(a["radar"])) if a["radar"] else ""
    late = " [unscreened]" if a.get("late") else ""
    return f"[{n}] {a['journal']} | {a['title']} | {a['summary']}{radar}{late}"


def rank(client, candidates: list[dict], focus: list[str], shortlist: int) -> list[dict]:
    system = _RANK_SYSTEM.format(reader=_reader_block(focus), shortlist=shortlist)
    user = "\n".join(_candidate_line(n, a) for n, a in enumerate(candidates, 1))
    reply = _call_json(client, system, user, "rank")
    pairs = _resolve(reply.get("shortlist"), candidates, "rank")
    return [a for a, _ in pairs][:shortlist]


def _source_text(a: dict) -> str:
    return a.get("abstract") or a["summary"]


def write_up(client, shortlisted: list[dict], focus: list[str],
             picks: int, also: int) -> tuple[list[dict], list[dict]]:
    system = _WRITE_SYSTEM.format(reader=_reader_block(focus), picks=picks,
                                  also=also, language=_LANGUAGE_RULES)
    blocks = []
    for n, a in enumerate(shortlisted, 1):
        if a.get("abstract"):
            body = "Abstract: " + a["abstract"][:ABSTRACT_CHARS]
        else:
            body = "DIGEST SUMMARY ONLY: " + a["summary"]
        blocks.append(f"[{n}] {a['journal']} | {a['title']}\n{body}")
    reply = _call_json(client, system, "\n\n".join(blocks), "write")

    out_picks = []
    pick_pairs = _resolve(reply.get("picks"), shortlisted, "write/picks")[:picks]
    for art, e in pick_pairs:
        fields = {k: " ".join(str(e.get(k) or "").split())
                  for k in ("design", "finding", "impact", "caveat")}
        if not fields["finding"] or not fields["impact"]:
            print(f"  [WARN] write: pick dropped, empty finding or impact: "
                  f"{art['title'][:60]}", file=sys.stderr)
            continue
        out_picks.append({**art, **fields,
                          "unverified_numbers": unverified_numbers(
                              " ".join(fields[k] for k in ("finding", "impact", "caveat")),
                              art["title"] + " " + _source_text(art))})
    chosen = {id(art) for art, _ in pick_pairs}
    out_also = []
    for art, e in _resolve(reply.get("also"), shortlisted, "write/also")[:also]:
        if id(art) in chosen:
            continue
        out_also.append({**art, "note": " ".join(str(e.get("note") or "").split())})
    return out_picks, out_also


_NUM_RE = re.compile(r"\d+(?:[.,]\d+)*")


def _numbers(text: str) -> set[str]:
    """Number tokens, thousands separators removed: '1,234' and '1234' agree.

    The Lancet journals print the decimal point as a middle dot ('15·7'), so
    that is read as a point; otherwise every Lancet figure would be flagged.
    """
    out = set()
    for m in _NUM_RE.finditer(text.replace("·", ".")):
        tok = m.group(0)
        if re.fullmatch(r"\d{1,3}(?:,\d{3})+", tok):
            tok = tok.replace(",", "")
        out.add(tok.rstrip(".,"))
    return out


def unverified_numbers(written: str, source: str) -> list[str]:
    """Numbers in the model's text that the source text does not contain.

    Single digits are let through: "phase 3" is "phase III" in half the
    abstracts, and a count that small is not what this guard is for.
    """
    have = _numbers(source)
    return sorted(n for n in _numbers(written)
                  if n not in have and not re.fullmatch(r"\d", n))


def no_ai_picks(candidates: list[dict], picks: int, also: int):
    """Deterministic stand-in for the two calls: exercises the page, picks nothing."""
    ordered = sorted(candidates, key=lambda a: (not a["radar"],))
    out = [{**a, "design": "TEST", "finding": a["summary"],
            "impact": "（測試頁，未經 AI 挑選）", "caveat": "（測試頁）",
            "unverified_numbers": []} for a in ordered[:picks]]
    extra = [{**a, "note": a["summary"]} for a in ordered[picks:picks + also]]
    return out, extra


# ════════════════════════════════════════════════════════
# Rendering
# ════════════════════════════════════════════════════════

_WEEKLY_CSS = """
.pick{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);
  padding:1.1rem 1.2rem;margin-bottom:1rem;box-shadow:var(--shadow-sm)}
.pick-rank{display:inline-block;min-width:1.7rem;height:1.7rem;line-height:1.7rem;
  text-align:center;border-radius:50%;background:var(--accent);color:#fff;font-weight:700;
  font-size:.9rem;margin-right:.5rem}
.pick-title{font-size:1.05rem;font-weight:650;line-height:1.4}
.pick-meta{font-size:.82rem;color:var(--muted);margin:.35rem 0 .7rem}
.pick dl{margin:0;display:grid;grid-template-columns:5.2em 1fr;gap:.35rem .7rem}
.pick dt{font-weight:650;color:var(--accent);font-size:.9rem}
.pick dd{margin:0;font-size:.95rem;line-height:1.65}
.pick-warn{margin-top:.7rem;font-size:.82rem;padding:.45rem .7rem;border-radius:6px;
  border:1px dashed var(--border);color:var(--muted)}
.also{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);
  padding:.9rem 1.2rem;margin-top:1.4rem}
.also ul{margin:.5rem 0 0 1.1rem;padding:0}
.also li{margin:.45rem 0;font-size:.92rem;line-height:1.55}
.also .j{color:var(--muted);font-size:.82rem}
.weekly-note{font-size:.85rem;color:var(--muted);margin:0 0 1.2rem}
.test-banner{background:#7a1f1f;color:#fff;padding:.6rem 1rem;border-radius:6px;
  margin-bottom:1rem;font-weight:650}
@media (max-width:520px){.pick dl{grid-template-columns:1fr}.pick dt{margin-top:.3rem}}
"""


def render_weekly(picks: list[dict], also: list[dict], stats: dict,
                  start: date, end: date, ai: bool) -> str:
    e = gd._e

    def pick_card(rank_no: int, p: dict) -> str:
        badges = "".join(f'<span class="badge radar">🎯 {e(r)}</span> ' for r in p["radar"])
        basis = ("PubMed 摘要" if p.get("abstract") else "每日摘要的兩句話（未取得原始摘要）")
        warn = ""
        if p["unverified_numbers"]:
            warn = (f'<div class="pick-warn">⚠ 以下數字未在所依據的文字中找到，請對照原文：'
                    f'{e("、".join(p["unverified_numbers"]))}</div>')
        meta = " · ".join(x for x in (p["journal"], p["published"], p["design"]) if x)
        return f"""
<article class="pick" id="pick-{rank_no}">
  <div class="pick-title"><span class="pick-rank">{rank_no}</span>
    <a href="{e(p["url"])}" target="_blank" rel="noopener">{e(p["title"])}</a></div>
  <div class="pick-meta">{badges}{e(meta)} · 依據：{basis}</div>
  <dl>
    <dt>發現</dt><dd>{e(p["finding"])}</dd>
    <dt>臨床意義</dt><dd>{e(p["impact"])}</dd>
    <dt>注意</dt><dd>{e(p["caveat"])}</dd>
  </dl>{warn}
</article>"""

    cards = "".join(pick_card(i, p) for i, p in enumerate(picks, 1))
    also_html = ""
    if also:
        items = "".join(
            f'<li><a href="{e(a["url"])}" target="_blank" rel="noopener">{e(a["title"])}</a> '
            f'<span class="j">· {e(a["journal"])}</span><br>{e(a["note"])}</li>'
            for a in also)
        also_html = (f'<section class="also"><div class="toc-title">也值得知道</div>'
                     f'<ul>{items}</ul></section>')
    banner = "" if ai else '<div class="test-banner">測試頁：未呼叫 AI，以下不是挑選結果</div>'
    span = f"{start.isoformat()} – {end.isoformat()}"
    days = "".join(f'<a href="../{e(f)}">{e(f[16:26])}</a> ' for f in stats["files"])
    gen = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    model = f"AI 挑選與撰寫：{WEEKLY_LABEL}" if ai else "未使用 AI"
    return f"""<!DOCTYPE html>
<html lang="zh-Hant"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>本週必讀 · {end.isoformat()}</title>
<style>{gd._CSS}{_WEEKLY_CSS}</style></head><body>
<header class="site-header">
  <h1>本週必讀 {len(picks)} 篇</h1>
  <div class="header-meta">{span} · NCKUH Hematology</div>
</header>
<div class="container">
{banner}
<p class="weekly-note">從 {stats["n_files"]} 天的每日摘要、{stats["n_journals"]} 本期刊的
{stats["n_candidates"]} 篇文章中挑出，其中 {stats["n_late"]} 篇是事後才向 PubMed 補到摘要的。
另有 {stats["n_meeting"]} 篇研討會摘要與 {stats["n_no_summary"]} 篇查不到摘要的文章沒有納入評估。
挑選依據是「會不會改變臨床做法」，不是期刊排名。</p>
{cards}
{also_html}
<section class="also"><div class="toc-title">本週的每日摘要</div><p style="margin-top:.5rem">{days}</p></section>
</div>
<footer class="site-footer">
  Generated {gen} · {model}<br>
  三行說明只依據摘要寫成，不能取代閱讀原文
</footer>
</body></html>"""


def write_manifest(output_dir: Path) -> None:
    items = []
    for f in sorted(output_dir.glob("hema_onc_weekly_*.html"), reverse=True)[:5]:
        m = re.search(r"(\d{4}-\d{2}-\d{2})", f.name)
        if m:
            items.append({"date": m.group(1), "url": f"{DIGEST_BASE}/weekly/{f.name}"})
    MANIFEST_FILE.parent.mkdir(exist_ok=True)
    MANIFEST_FILE.write_text(json.dumps(
        {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
         "items": items}, ensure_ascii=False, indent=2), encoding="utf-8")


# ════════════════════════════════════════════════════════
# Main
# ════════════════════════════════════════════════════════

def main() -> int:
    ap = argparse.ArgumentParser(description="Weekly must-read picks from the daily digests")
    ap.add_argument("--config", default=str(gd.DEFAULT_CONFIG))
    ap.add_argument("--reports", default=str(DEFAULT_REPORTS),
                    help="folder holding the daily hema_onc_digest_*.html reports")
    ap.add_argument("--output", default=str(DEFAULT_OUTPUT))
    ap.add_argument("--end", default=None,
                    help="last report date of the window, YYYY-MM-DD "
                         "(default: the most recent Saturday before today, UTC)")
    ap.add_argument("--days", type=int, default=DEFAULT_DAYS)
    ap.add_argument("--min-reports", type=int, default=MIN_REPORTS)
    ap.add_argument("--no-ai", action="store_true",
                    help="render a test page without calling the model")
    ap.add_argument("--no-late-abstracts", action="store_true",
                    help="skip the PubMed second look at articles with no summary")
    ap.add_argument("--no-manifest", action="store_true",
                    help="do not write manifests/weekly.json (test runs)")
    args = ap.parse_args()

    with open(args.config, "rb") as fh:
        cfg = tomllib.load(fh)
    w = cfg.get("weekly", {})
    n_picks = int(w.get("picks", DEFAULT_PICKS))
    n_short = int(w.get("shortlist", DEFAULT_SHORTLIST))
    focus = [f for f in w.get("focus", []) if isinstance(f, str) and f.strip()] or DEFAULT_FOCUS

    end = (date.fromisoformat(args.end) if args.end
           else last_saturday(datetime.now(timezone.utc).date()))
    start = end - timedelta(days=args.days - 1)
    print(f"Weekly picks for {start} .. {end}")

    try:
        articles, files = collect_week(Path(args.reports), end, args.days)
    except ValueError as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1
    if len(files) < args.min_reports:
        print(f"[FAIL] only {len(files)} daily report(s) in the window, fewer than "
              f"{args.min_reports}. The daily pipeline was down for part of the week; "
              f"not publishing a page built on a partial week.", file=sys.stderr)
        return 1
    n_late = 0 if args.no_late_abstracts else recover_late_abstracts(articles)
    heme = [a for a in articles if a["heme"]]
    candidates = [a for a in heme if a["summary"]]
    n_meeting = sum(1 for a in heme if not a["summary"]
                    and looks_like_meeting_abstract(a["title"]))
    stats = {"files": files, "n_files": len(files), "n_candidates": len(candidates),
             "n_late": n_late, "n_meeting": n_meeting,
             "n_no_summary": len(heme) - len(candidates) - n_meeting,
             "n_journals": len({a["journal"] for a in candidates})}
    print(f"  {len(files)} reports, {len(articles)} articles, {len(candidates)} candidates "
          f"({n_late} with an abstract recovered from PubMed), "
          f"{n_meeting} meeting abstracts and {stats['n_no_summary']} others left out")
    if len(candidates) < n_picks:
        print(f"[FAIL] only {len(candidates)} candidate article(s); the daily AI "
              f"summaries were probably missing this week.", file=sys.stderr)
        return 1

    if args.no_ai:
        picks, also = no_ai_picks(candidates, n_picks, 5)
    else:
        try:
            import anthropic
        except ImportError:
            print("[FAIL] the anthropic package is not installed.", file=sys.stderr)
            return 1
        # Credentials come from the environment (ANTHROPIC_API_KEY in Actions).
        client = anthropic.Anthropic(max_retries=4)
        try:
            shortlisted = rank(client, candidates, focus, n_short)
            if len(shortlisted) < min(n_picks, 3):
                raise ModelReplyError(f"rank: only {len(shortlisted)} usable shortlist "
                                      f"entries came back.")
            need = [a for a in shortlisted if a["doi"] and not a.get("abstract")]
            abstracts = gd.fetch_pubmed_abstracts([a["doi"] for a in need],
                                                  max_chars=ABSTRACT_CHARS)
            for a in shortlisted:
                a["abstract"] = a.get("abstract") or abstracts.get(a["doi"], "")
            print(f"  shortlist {len(shortlisted)}, PubMed abstracts for "
                  f"{sum(1 for a in shortlisted if a['abstract'])}")
            picks, also = write_up(client, shortlisted, focus, n_picks, 5)
        except ModelReplyError as exc:
            print(f"[FAIL] {exc}", file=sys.stderr)
            return 1
        except anthropic.RateLimitError as exc:
            print(f"[FAIL] rate limited after retries: {exc}", file=sys.stderr)
            return 1
        except anthropic.APIStatusError as exc:
            print(f"[FAIL] API error {exc.status_code}: {exc.message}", file=sys.stderr)
            return 1
        except anthropic.APIConnectionError as exc:
            print(f"[FAIL] could not reach the API: {exc}", file=sys.stderr)
            return 1
        if not picks:
            print("[FAIL] the model returned no usable pick.", file=sys.stderr)
            return 1

    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"hema_onc_weekly_{end.isoformat()}"
    (out_dir / f"{stem}.html").write_text(
        render_weekly(picks, also, stats, start, end, ai=not args.no_ai), encoding="utf-8")
    keep = ("title", "url", "doi", "journal", "published", "radar", "digest_date")
    sidecar = {
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "stats": {k: v for k, v in stats.items() if k != "files"},
        "picks": [{**{k: p[k] for k in keep},
                   **{k: p[k] for k in ("design", "finding", "impact", "caveat",
                                        "unverified_numbers")},
                   "basis": "abstract" if p.get("abstract") else "digest-summary"}
                  for p in picks],
        "also": [{**{k: a[k] for k in keep}, "note": a["note"]} for a in also],
    }
    (out_dir / f"{stem}.json").write_text(
        json.dumps(sidecar, ensure_ascii=False, indent=2), encoding="utf-8")
    if not args.no_manifest:
        write_manifest(out_dir)
    flagged = sum(1 for p in picks if p["unverified_numbers"])
    print(f"  wrote {out_dir / (stem + '.html')}: {len(picks)} picks, {len(also)} also"
          + (f", {flagged} pick(s) with an unverified number" if flagged else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
