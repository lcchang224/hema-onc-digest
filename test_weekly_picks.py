#!/usr/bin/env python3
"""Checks for weekly_picks.py that need no network and no API key.

Run:  python test_weekly_picks.py        (exits non-zero on any failure)

The first test is the one that matters most: weekly_picks reads the HTML that
generate_digest.render_html writes, so the two can drift apart. It renders a
report with the real function and parses it back.
"""
import sys
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

import generate_digest as gd
import weekly_picks as wp

FAILS = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(("  ok    " if cond else "  FAIL  ") + name + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def _articles():
    return [
        {"title": "Azacitidine plus venetoclax in AML: a phase 3 trial", "journal": "Blood",
         "doi": "10.1182/blood.2026000001", "url": "", "authors": "Lin A, Wu B",
         "published": "2026-12-01", "source": "crossref", "abstract": "x"},
        {"title": "Checkpoint inhibitors in lung cancer & <b>beyond</b>", "journal": "JCO",
         "doi": "10.1200/jco.26.00002", "url": "", "authors": "",
         "published": "2026-12-02", "source": "rss", "abstract": "x"},
        {"title": "A paper with no abstract at all", "journal": "Blood",
         "doi": "10.1182/blood.2026000003", "url": "", "authors": "Chen C",
         "published": "", "source": "crossref", "abstract": ""},
        {"title": "NK/T-cell lymphoma outcomes with asparaginase regimens", "journal": "Haematologica",
         "doi": "10.3324/haematol.2026.000004", "url": "", "authors": "Kim D",
         "published": "2026-12-03", "source": "crossref", "abstract": "x"},
    ]


def _summaries():
    return {
        0: {"summary": "Aza-ven improved OS (HR 0.66).", "hehe": "讚", "nohehe": "嗯", "heme": True, "radar": []},
        1: {"summary": "Solid tumor trial.", "hehe": "好", "nohehe": "喔", "heme": False, "radar": []},
        3: {"summary": "Asparaginase regimens gave 5-year OS 61.2%.", "hehe": "好", "nohehe": "喔",
            "heme": True, "radar": ["t-cell-lymphoma"]},
    }


TOPICS = [{"key": "t-cell-lymphoma", "label": "T-cell lymphoma", "description": "x"}]


def test_roundtrip(tmp: Path) -> None:
    html = gd.render_html(_articles(), _summaries(),
                          datetime(2026, 12, 3, tzinfo=timezone.utc), 28, TOPICS)
    f = tmp / "hema_onc_digest_2026-12-03.html"
    f.write_text(html, encoding="utf-8")
    got = {a["title"]: a for a in wp.parse_report(f)}
    check("roundtrip: all four cards parsed", len(got) == 4, str(len(got)))
    a = got.get("Azacitidine plus venetoclax in AML: a phase 3 trial", {})
    check("roundtrip: journal, summary, doi, date", (a.get("journal"), a.get("summary"),
          a.get("doi"), a.get("published")) == ("Blood", "Aza-ven improved OS (HR 0.66).",
          "10.1182/blood.2026000001", "2026-12-01"), str(a))
    check("roundtrip: heme article is in the main section", a.get("heme") is True)
    b = got.get("Checkpoint inhibitors in lung cancer & <b>beyond</b>", {})
    check("roundtrip: escaped title survives", bool(b))
    check("roundtrip: non-heme article is marked from the set-aside block", b.get("heme") is False)
    c = got.get("A paper with no abstract at all", {})
    check("roundtrip: no-abstract card has no summary", c.get("summary") == "" and c.get("no_abstract") is True)
    d = got.get("NK/T-cell lymphoma outcomes with asparaginase regimens", {})
    check("roundtrip: radar label read", d.get("radar") == ["T-cell lymphoma"], str(d.get("radar")))
    check("roundtrip: 嘻嘻 text does not leak into the summary", "好" not in d.get("summary", "讚"))


def test_daily_page_groups() -> None:
    run = datetime(2026, 12, 8, 23, 17, tzinfo=timezone.utc)      # 07:17 on the 9th in Taipei
    html = gd.render_html(_articles(), _summaries(), run, 28, TOPICS, n_meeting=7)
    main, rest = html.split('<details class="other-block">', 1)
    other, noabs = rest.split('<details class="noabs-block">', 1)
    check("daily page: summarised hematology article is in the main section",
          "Azacitidine plus venetoclax" in main)
    check("daily page: the no-abstract article is out of the main section",
          "A paper with no abstract at all" not in main and "A paper with no abstract at all" in noabs)
    check("daily page: the not-hematology article stays in its own block",
          "Checkpoint inhibitors in lung cancer" in other and "Checkpoint inhibitors" not in noabs)
    check("daily page: counts shown", "<b>1</b> no abstract" in html
          and "<b>7</b> meeting abstracts not shown" in html)
    check("daily page: titled by the Taipei date", "Heme/Onc Digest · 2026-12-09" in html)
    plain = gd.render_html(_articles(), {}, run, 28, TOPICS)
    check("daily page: without AI nothing is collapsed as no-abstract",
          'class="noabs-block"' not in plain and "A paper with no abstract at all" in plain)


def test_drift_is_loud(tmp: Path) -> None:
    f = tmp / "hema_onc_digest_2026-12-04.html"
    f.write_text('<div class="article-card" id="a-0"><div class="article-title">'
                 '<a href="https://doi.org/10.1/x">T</a></div></div>'
                 '<div class="article-card" id="a-1">', encoding="utf-8")
    try:
        wp.parse_report(f)
        check("drift: a card that does not parse raises", False)
    except ValueError:
        check("drift: a card that does not parse raises", True)


def test_window() -> None:
    check("window: Sunday -> the day before", wp.last_saturday(date(2026, 12, 6)) == date(2026, 12, 5))
    check("window: Saturday -> the previous Saturday", wp.last_saturday(date(2026, 12, 5)) == date(2026, 11, 28))
    check("window: Tuesday -> last Saturday", wp.last_saturday(date(2026, 12, 8)) == date(2026, 12, 5))


def test_collect(tmp: Path) -> None:
    d = tmp / "week"
    d.mkdir()
    for day in ("2026-11-28", "2026-11-29", "2026-12-05", "2026-12-06"):
        html = gd.render_html(_articles(), _summaries(),
                              datetime.fromisoformat(day).replace(tzinfo=timezone.utc), 28, TOPICS)
        (d / f"hema_onc_digest_{day}.html").write_text(html, encoding="utf-8")
    arts, files = wp.collect_week(d, date(2026, 12, 5), 7)
    check("collect: only files inside the window", files ==
          ["hema_onc_digest_2026-11-29.html", "hema_onc_digest_2026-12-05.html"], str(files))
    check("collect: the same DOI on two days counts once", len(arts) == 4, str(len(arts)))


def test_numbers() -> None:
    src = "Among 1,234 patients, 5-year OS was 61.2% (HR 0.66; 95% CI 0.51-0.85)."
    check("numbers: figures present in the source pass",
          wp.unverified_numbers("1234 位病人，5 年 OS 61.2%，HR 0.66", src) == [])
    check("numbers: an invented figure is flagged",
          wp.unverified_numbers("HR 0.56，ORR 72%", src) == ["0.56", "72"])
    check("numbers: a Lancet middle-dot decimal matches a point",
          wp.unverified_numbers("中位追蹤 15.7 個月，41%", "median follow-up 15·7 months; 41% (85 of 207)") == [])
    check("numbers: single digits are let through",
          wp.unverified_numbers("第 3 期試驗", src) == [])


def test_meeting_abstracts() -> None:
    yes = ["4421P Systemic inflammation and IL-1 signalling", "4016eP Understanding how people use AI",
           "LBA12 A late-breaking trial"]
    no = ["Thanks to Referees 2026", "2026 ELN recommendations for AML", "3D genome folding in ALL",
          "18F FDG-PET after two cycles", "5 year follow-up of a trial",
          "100th anniversary of the journal"]
    check("meeting abstracts: poster numbering is recognised",
          all(wp.looks_like_meeting_abstract(t) for t in yes))
    check("meeting abstracts: ordinary titles that start with a number are kept",
          not any(wp.looks_like_meeting_abstract(t) for t in no))


def test_resolve() -> None:
    pool = [{"title": "Azacitidine plus venetoclax in AML"}, {"title": "Ruxolitinib for chronic GVHD after transplant"}]
    reply = [{"idx": 2, "title_start": "Ruxolitinib for chronic GVHD"},
             {"idx": 1, "title_start": "Ruxolitinib for chronic GVHD"},   # wrong paper
             {"idx": 2, "title_start": "Ruxolitinib for chronic GVHD"},   # repeat
             {"idx": 9, "title_start": "x"}, "junk"]
    got = wp._resolve(reply, pool, "test")
    check("resolve: only the matching, in-range, first entry survives",
          [a["title"] for a, _ in got] == ["Ruxolitinib for chronic GVHD after transplant"], str(got))


def test_render() -> None:
    art = wp.parse_report  # noqa: F841  (keeps the import used when run piecemeal)
    p = {"title": "T <x>", "url": "https://doi.org/10.1/x", "doi": "10.1/x", "journal": "Blood",
         "published": "2026-12-01", "radar": ["T-cell lymphoma"], "digest_date": "2026-12-02",
         "design": "Phase 3 RCT", "finding": "發現", "impact": "意義", "caveat": "注意",
         "unverified_numbers": ["72"], "abstract": "a"}
    stats = {"files": ["hema_onc_digest_2026-12-02.html"], "n_files": 1, "n_candidates": 9,
             "n_no_summary": 2, "n_journals": 3, "n_late": 4, "n_meeting": 5}
    html = wp.render_weekly([p], [{**p, "note": "值得知道"}], stats,
                            date(2026, 11, 29), date(2026, 12, 5), ai=True)
    check("render: title is escaped", "T &lt;x&gt;" in html and "T <x>" not in html)
    check("render: the unverified-number warning is shown", "72" in html and "pick-warn" in html)
    check("render: links back to the daily report", '../hema_onc_digest_2026-12-02.html' in html)
    check("render: no test banner on an AI page", "test-banner\">" not in html)


def main() -> int:
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        test_roundtrip(tmp)
        test_daily_page_groups()
        test_drift_is_loud(tmp)
        test_window()
        test_collect(tmp)
        test_numbers()
        test_meeting_abstracts()
        test_resolve()
        test_render()
    print(f"\n{len(FAILS)} FAIL" if FAILS else "\nall passed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
