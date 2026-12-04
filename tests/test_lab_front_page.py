"""The front page's national laboratory total (scripts/extract_lab_front_page.py).

Each pinned reading quotes the report it comes from. The archive-wide tests
are the two-printings check the reader exists for, and the tripwire that keeps
this reader from thinning silently the way the section reader did.
"""

from __future__ import annotations

import sys
from pathlib import Path

import polars as pl
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import extract_lab_front_page as F  # noqa: E402

PDFS = ROOT / "data" / "raw" / "sitrep_pdfs"
SERIES = ROOT / "data" / "build" / "series"
STREAMS = ROOT / "data" / "build" / "streams"
needs_pdfs = pytest.mark.skipif(
    not PDFS.is_dir() or not any(PDFS.glob("*.pdf")),
    reason="the PDF archive is not present; run `make fetch`")
needs_series = pytest.mark.skipif(
    not (SERIES / "lab_front_page.csv").exists(),
    reason="the series are not built; run `make build`")


def pdf(n: int) -> Path:
    hits = sorted(PDFS.glob(f"sitrep_{n:03d}_*.pdf"))
    if not hits:
        pytest.skip(f"sitrep {n} is not in the archive")
    return hits[0]


@needs_pdfs
@pytest.mark.parametrize("n, samples, positives, pct", [
    # "Un total de 435 nouveaux échantillons a été analysé dans les
    # laboratoires ayant transmis leurs données ; 56 de ces échantillons se
    # sont révélés positifs au virus Bundibugyo, soit 12,9 % de positivité."
    (185, 435, 56, 12.9),
    # "Pour la journée du 22 septembre 2026, 328 nouveaux échantillons ont été
    # analysés, 47 se sont révélés positifs, soit 14,0 % de positivité." --
    # the date's own integers (22, 2026) sit before the sample count.
    (131, 328, 47, 14.0),
    # "Des 446 nouveaux échantillons analysés, 56 se sont révélés positifs"
    (133, 446, 56, 12.6),
    # "323 nouveaux échantillons a été analysé ; 66 de ces échantillons ..."
    (141, 323, 66, 20.4),
    (190, 625, 39, 6.2),
])
def test_front_page_total(n, samples, positives, pct):
    got, why = F.extract(pdf(n))
    assert why is None
    assert (got["samples"], got["positives"], got["printed_pct"]) == \
        (samples, positives, pct)


@needs_pdfs
@pytest.mark.parametrize("n", [
    # "383 nouveaux échantillons a été analysé ; 81 de ces échantillons se
    # sont révélés positifs ..., soit 21,4 %": 81/383 is 21.1 %, so the page's
    # own arithmetic does not close and neither count can be checked.
    165,
    # From 192 the sentence keeps its shape but the printed rate stops
    # matching its own counts on most days. Each positive count equals the
    # day's new confirmed cases printed just above it, so it is the samples
    # or the rate that is wrong, and the page does not say which.
    # "Un total de 310 nouveaux échantillons a été analysé ... ; 65 de ces
    # échantillons se sont révélés positifs ..., soit 17,1 % de positivité":
    # 65/310 is 21.0 %.
    192,
    # "514 ... ; 66 ... soit 12,4 %": 66/514 is 12.8 %.
    194,
    # "369 ... ; 68 ... soit 13,5 %": 68/369 is 18.4 %.
    195,
    # "750 ... ; 87 ... soit 10,9 %": 87/750 is 11.6 %.
    196,
    # "566 ... ; 78 ... soit 12,1 %": 78/566 is 13.8 %.
    197,
    # "514 ... ; 60 ... soit 12,4 %": 60/514 is 11.7 %. The samples and rate
    # are exactly 194's; only the positive count is new.
    200,
])
def test_a_sentence_whose_rate_does_not_close_is_refused(n):
    got, why = F.extract(pdf(n))
    assert got is None and why == "rate_does_not_close"


@needs_pdfs
def test_a_sentence_with_no_positive_count_is_refused():
    """Sitrep 169: "439 nouveaux échantillons a été analysé, avec une
    positivité de 14,4 %". No positive count is printed, and none is derived
    from the rate."""
    got, why = F.extract(pdf(169))
    assert got is None and why == "no_unique_licensed_count"


def test_only_a_whole_sentence_is_called_a_rate_that_does_not_close():
    """`rate_does_not_close` is what the tripwire below forgives, so it must
    mean that the sentence was found whole: one count beside the samples and
    no larger than them. Two counts, none, or one larger than the samples is
    a sentence this reader does not understand."""
    tail = "se sont révélés positifs, soit 12,4 % de positivité."
    why = lambda body: F.read_sentence(  # noqa: E731
        f"Un total de 514 nouveaux échantillons a été analysé {body} {tail}")
    assert why("; 60 de ces échantillons") == (None, "rate_does_not_close")
    assert why("; 60 sur 3 sites")[1] == "no_unique_licensed_count"
    assert why("; plusieurs")[1] == "no_unique_licensed_count"
    assert why("; 600 de ces échantillons")[1] == "no_unique_licensed_count"
    got, none = why("; 64 de ces échantillons")
    assert none is None and got["positives"] == 64


def test_licence_refuses_ambiguity_and_accepts_truncation():
    assert F.licensed_positives(6, [1], 16.6) == 1      # 16.67 truncated
    assert F.licensed_positives(100, [10, 11], 10.5) is None
    assert F.licensed_positives(100, [120], 12.0) is None


@needs_series
def test_the_two_printings_agree_where_the_section_was_fully_read():
    """The front page's total is the sum of the section's province
    paragraphs. On reports before the denominator widened, every report whose
    province sum reaches the front page's samples must match its positives
    too, and no province sum may exceed the front page by more than report
    174's 5 samples (531 against 526, with every paragraph read)."""
    fp = pl.read_csv(SERIES / "lab_front_page.csv")
    lp = (pl.read_csv(SERIES / "lab_prose.csv").group_by("sitrep")
          .agg(pl.col("samples").sum().alias("ps"),
               pl.col("positives").sum().alias("pp")))
    j = fp.join(lp, on="sitrep").filter(pl.col("sitrep") < F.WIDENED_FROM)
    exact = j.filter(pl.col("ps") == pl.col("samples"))
    assert exact.height >= 13
    assert (exact["pp"] == exact["positives"]).all()
    assert (j["ps"] - j["samples"]).max() <= 5


@needs_series
def test_the_front_page_reader_has_not_gone_quiet():
    """The tripwire for the next change of wording. The sentence has been on
    every report but two since 130, so if it is not found whole on at least
    five of the last seven reports, the reader has stopped matching the page.
    A report whose sentence is whole but whose printed rate is not its two
    counts' ratio counts as found: from 192 that is about every other report,
    it is the source's arithmetic and not its wording, and it is refused all
    the same."""
    st = pl.read_csv(SERIES / "lab_front_page_status.csv").sort("sitrep")
    last = st.tail(7)
    found = last["parsed"] | (last["refused"] == "rate_does_not_close")
    assert found.sum() >= 5, last


@needs_series
def test_every_refusal_quotes_its_sentence():
    st = pl.read_csv(SERIES / "lab_front_page_status.csv")
    refused = st.filter(pl.col("refused").fill_null("") != "")
    assert refused.height > 0
    assert refused["sentence"].str.contains("nouveaux").all()


@needs_series
def test_published_divisor_is_never_empty_or_zero():
    d = pl.read_csv(STREAMS / "lab_front_page_daily_national.tsv",
                    separator="\t", comment_prefix="#", null_values=["NA"])
    assert d["tests_national"].null_count() == 0
    assert d.filter(pl.col("tests_national") == 0).height == 0
    assert set(d["vintage"]) == {"province_sum", "widened"}
