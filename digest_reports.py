"""Read the daily digest reports back as data. Standard library only.

Kept apart from `generate_digest.py` (which needs httpx and feedparser) so that
anything that only needs to read the reports can import this alone: the weekly
page, and tools that run outside this repo.

`_DigestParser` is tied to `generate_digest.render_html`: it reads the class
names that function writes. `test_weekly_picks.py` renders a report with that
function and parses it back, so a change to the markup fails the test rather
than silently emptying whatever is built on these reports.
"""

import re
from datetime import date, timedelta
from html.parser import HTMLParser
from pathlib import Path

NO_ABSTRACT_NOTE = "No abstract available"


class _DigestParser(HTMLParser):
    """Pull the article cards back out of a daily report."""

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
            # Only the not-hematology block demotes. The no-abstract block
            # (class "noabs-block") holds articles that were never judged.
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


def parse_report_html(html: str, name: str) -> list[dict]:
    """Every article card in one daily report. Raises if cards were lost."""
    p = _DigestParser()
    p.feed(html)
    p.close()
    expected = html.count('<div class="article-card"')
    if len(p.articles) != expected:
        raise ValueError(f"{name}: {expected} article cards in the HTML, "
                         f"{len(p.articles)} parsed. The report markup and this "
                         f"parser have drifted apart.")
    m = re.search(r"(\d{4}-\d{2}-\d{2})", name)
    for a in p.articles:
        a["digest_date"] = m.group(1) if m else ""
        a["digest_file"] = name
        a["doi"] = _doi_from_url(a["url"])
        if not a["title"]:
            raise ValueError(f"{name}: a card parsed with no title.")
    return p.articles


def parse_report(path: Path) -> list[dict]:
    return parse_report_html(path.read_text(encoding="utf-8"), path.name)


def last_saturday(today: date) -> date:
    """The most recent Saturday strictly before `today`.

    The window is tied to the calendar, not to when the job happens to start:
    GitHub starts scheduled jobs hours late, and a window measured back from
    the start time would then overlap one week and skip part of the next.
    """
    return today - timedelta(days=(today.weekday() - 5) % 7 or 7)


_MEETING_ABSTRACT_RE = re.compile(r"^(?:\d{3,5}e?[A-Z]{1,4}|LBA\s?\d+[A-Z]?)\s")


def looks_like_meeting_abstract(title: str) -> bool:
    """Poster and abstract numbering such as '4421P ...', '4016eP ...' or 'LBA12 ...'.

    A journal sometimes deposits a whole meeting supplement at once (899 from
    one journal on 2026-12-01; three weeks out of the ten before that date had
    such a dump). PubMed does not index them and they have no abstract.
    Deliberately narrow: a false match would hide a real article, a miss only
    leaves a poster in the no-abstract list.
    """
    return bool(_MEETING_ABSTRACT_RE.match(title))


def report_date(name: str) -> date | None:
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", name)
    return date(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def collect_week(reports_dir: Path, end: date, days: int) -> tuple[list[dict], list[str]]:
    """Articles from the daily reports dated end-(days-1) .. end, de-duplicated."""
    start = end - timedelta(days=days - 1)
    files = []
    for f in sorted(reports_dir.glob("hema_onc_digest_*.html")):
        d = report_date(f.name)
        if d and start <= d <= end:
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
