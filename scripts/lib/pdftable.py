"""Read tables out of a PDF from the rules the document draws, not from its text layout.

WHY NOT `pdftotext -layout`
The situation reports are Microsoft Word exports. Word draws every table border
as a thin filled rectangle, so the page carries an explicit statement of where
each row and column begins and ends. `pdftotext -layout` discards all of it and
renders the page as a character grid, which loses three things that then have to
be reconstructed by guesswork:

  * A cell taller than one line becomes several text lines. A health zone whose
    name does not fit its column emits the name on one line and its numbers on
    another, so the row no longer looks like a row.
  * An empty cell emits no characters, so splitting a line on whitespace shifts
    every later value one column to the left and a row silently acquires wrong
    values rather than missing ones.
  * Column membership has to be inferred from character offsets, which drift
    within a page, so the inference needs a ruler learnt per page from rows that
    happen to be complete.

Reading the drawn rules removes all three. A cell's row and column are given,
not inferred; a tall cell is one cell; an empty cell is empty.

WHEN THE RULES STOP
A table can rule its heading and then print its rows as bare text in the same
columns (the zone table from sitrep 177). The columns are still the rules';
only the rows are then taken from the printed lines, under tests strict enough
that a caption or a paragraph never qualifies (`_continue_unruled`).

WHAT THIS MODULE KNOWS
Geometry and nothing else -- no French, no epidemiology, no report vocabulary.
It answers "what tables are on this page, and what is in cell (i, j)". Choosing
WHICH table, and what its columns mean, belongs to the caller.

HOW A TABLE IS DELIMITED
A page can carry many tables, so the rules are grouped before they are read: two
rules belong to the same table when they touch. Horizontal and vertical rules
are unioned wherever they intersect, and each connected component becomes one
`Table` with its own column and row edges. This replaces searching the text for
a title and running to a terminator -- the mechanism whose failure elsewhere in
this problem sent a table read on into the next table and returned its figures
as case counts.

TOLERANCES, AND WHY THE TWO AXES DIFFER
`SNAP_X` and `SNAP_Y` collapse the several coordinates that describe one
boundary into a single edge. They are not the same number, and setting them
equal breaks the table in one direction or the other.

Word draws a shared vertical border as three things: the right face of the cell
to its left, the rule itself, and the left face of the cell to its right. Cell
padding puts about 4 pt between the outer two, so a horizontal tolerance below
that reports two column boundaries with a phantom empty column between them and
doubles the apparent column count. Real columns here are about 57 pt apart, so
`SNAP_X` sits comfortably between.

Rows have far less padding and are only about 12 pt apart. Applying the
horizontal tolerance vertically merges adjacent row boundaries -- which in this
corpus fuses the last heading row into the first data row, so a province row
gets read as part of the heading and its counts vanish. `SNAP_Y` is therefore
tight.

`TOUCH` is how near a horizontal and a vertical rule must come to count as
intersecting. Word's borders often stop a hair short of each other at a corner,
so this is deliberately loose.
"""

from __future__ import annotations

import bisect
import math
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Iterator

import logging

import pdfplumber


class _FontBBoxCounter(logging.Filter):
    """Swallow pdfminer's per-font `FontBBox` warning and count it instead.

    What it means. A PDF font descriptor is supposed to carry a `FontBBox`, the
    bounding box of the font's glyphs. Some of these reports embed fonts whose
    descriptor omits it or gives something that is not four numbers, and
    pdfminer falls back to a zero box and logs a warning -- once per font, per
    page, per document, which is twenty lines of noise for one report and
    thousands across a build.

    Why silencing it is safe here. Nothing in this extraction reads a font's
    bounding box. Columns are found from word positions and rules, and every
    table read is checked against the page's own printed arithmetic, so a bad
    glyph box cannot quietly move a number -- it would have to survive that
    check. Suppressing the line is removing noise, not a signal.

    Why it is COUNTED rather than dropped. A warning nobody can see is one
    nobody can notice changing. If a future vintage embeds fonts so broken that
    the count jumps, that is worth knowing, so the total is reported once at the
    end of a run instead of a line at a time.
    """

    def __init__(self) -> None:
        super().__init__()
        self.n = 0

    def filter(self, record: logging.LogRecord) -> bool:
        if "FontBBox" in record.getMessage():
            self.n += 1
            return False
        return True


FONT_BBOX = _FontBBoxCounter()
logging.getLogger("pdfminer").addFilter(FONT_BBOX)
#: pdfminer attaches its handler to the child logger, so the filter has to sit
#: where the record is emitted rather than only on the parent.
logging.getLogger("pdfminer.pdffont").addFilter(FONT_BBOX)

SNAP_X = 6.0
SNAP_Y = 2.5
TOUCH = 3.0
MIN_RULE = 2.0        # a rectangle shorter than this in both axes is not a rule
MIN_COLS = 2
MIN_ROWS = 2


@dataclass(frozen=True)
class Segment:
    """One drawn rule: a line of constant y (horizontal) or constant x (vertical)."""
    pos: float          # y for horizontal, x for vertical
    lo: float           # start along the other axis
    hi: float           # end along the other axis
    horizontal: bool

    def crosses(self, other: "Segment", tol: float = TOUCH) -> bool:
        if self.horizontal == other.horizontal:
            return False
        h, v = (self, other) if self.horizontal else (other, self)
        return (h.lo - tol <= v.pos <= h.hi + tol
                and v.lo - tol <= h.pos <= v.hi + tol)


@dataclass(frozen=True)
class Table:
    """A grid of cells recovered from one connected group of drawn rules.

    `xs` and `ys` are the column and row boundaries, so the table has
    `len(xs) - 1` columns and `len(ys) - 1` rows. `cells` maps (row, column) to
    the text found inside that cell, joined by spaces in reading order; a cell
    with no words is absent from the mapping rather than present and empty, so
    the caller can tell "no ink here" from "a cell holding an empty string".

    `rules` is the component this grid was recovered from, kept because the
    edges alone cannot say which of two overlapping tables drew a given
    boundary -- see `subgrid`.
    """
    page: int
    xs: tuple[float, ...]
    ys: tuple[float, ...]
    cells: dict[tuple[int, int], str]
    rules: tuple[Segment, ...] = ()

    @property
    def ncols(self) -> int:
        return len(self.xs) - 1

    @property
    def nrows(self) -> int:
        return len(self.ys) - 1

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        return (self.xs[0], self.ys[0], self.xs[-1], self.ys[-1])

    def row(self, i: int) -> list[str]:
        return [self.cells.get((i, j), "") for j in range(self.ncols)]

    def rows(self) -> Iterator[list[str]]:
        for i in range(self.nrows):
            yield self.row(i)

    @cached_property
    def filled(self) -> int:
        return len(self.cells)

    def subgrid(self, xs: tuple[float, ...], tol: float) -> "Table | None":
        """The sub-table this component draws between the column edges `xs`.

        TWO TABLES THAT OVERLAP ON THE PAGE BECOME ONE COMPONENT. Rules are
        grouped by touching, and touching is the right test for a table drawn
        on its own -- but Word does not guarantee that two tables occupy
        disjoint areas. When a page break leaves a table's last rows at the top
        of the next page, the box of the table that begins that page is laid
        out over them: on sitrep 085 the provincial summary's national `Total`
        row is drawn from y=72 to y=91 and the alerts table's title box from
        y=87 to y=115, so the title box's top rule crosses the summary's
        column borders and the two grids union into a single component. That
        component's outer edges are the union of both tables' edges, so it no
        longer looks like a continuation of anything, and its column
        boundaries are both tables' boundaries interleaved -- `4 209` lands in
        a column whose centre is 17 pt from the summary's own cases column.
        Nothing caught this: the report simply reported five province rows and
        no national total, and the printed 4 209 / 1 916 / 45,5 % / 89 was
        lost.

        The rules say which table drew what, which the edges cannot. A
        horizontal rule running from `xs[0]` to `xs[-1]` was drawn by the table
        those edges describe, so the rows that table occupies here are the ones
        between its own outermost such rules, and its columns are `xs` rather
        than the component's. Cells are re-bucketed into `xs` by their centre,
        the same rule by which words were bucketed into cells in the first
        place.

        WHERE THE TWO TABLES OVERLAP, THE INK IS GENUINELY AMBIGUOUS and this
        cannot resolve it: the band between y=87 and y=102 lies inside both
        boxes, so the alerts title comes back as a row of this sub-table. It
        carries no number in any of the caller's value columns, and a row with
        no values is not a row -- which is the existing rule, not a new one.
        Attributing that ink would need to know what the words say, and this
        module knows only where they are.

        None when this component draws no rule spanning `xs`, which is the
        ordinary case: an unrelated table shares no boundary with the one the
        caller is asking about.
        """
        edges = [s for s in self.rules if s.horizontal
                 and abs(s.lo - xs[0]) <= tol and abs(s.hi - xs[-1]) <= tol]
        if len(edges) < 2:
            return None
        top, bottom = min(s.pos for s in edges), max(s.pos for s in edges)
        band = [i for i in range(self.nrows)
                if top <= (self.ys[i] + self.ys[i + 1]) / 2 <= bottom]
        if not band:
            return None

        return self._rebucket(xs, band[0], band[-1], tuple(edges))

    def within(self, xs: tuple[float, ...], tol: float) -> "Table | None":
        """This component's rows, re-columned onto the edges `xs`.

        `subgrid` for the case where the foreign ink is page furniture rather
        than a second table. Sitreps 154 and 157 draw the zone table's first
        page down onto the coloured footer bars, which run nearly edge to edge,
        so the component takes the bars' extent and gains two columns of empty
        margin. The table's own full-width rules there are only its heading's:
        its zone rows are separated by rules spanning the first four columns,
        so bounding the rows by full-width rules, as `subgrid` does, keeps the
        heading and the province row and drops every zone beneath it. Every row
        is kept instead; cells outside `xs` are dropped, and the bars, which
        carry no number, fall to the rule that a row with no values is not a
        row.

        None when no horizontal rule spans `xs`: the component must itself draw
        a table of that width, not merely overlap one.
        """
        edges = [s for s in self.rules if s.horizontal
                 and abs(s.lo - xs[0]) <= tol and abs(s.hi - xs[-1]) <= tol]
        if not edges:
            return None
        return self._rebucket(xs, 0, self.nrows - 1, tuple(edges))

    def _rebucket(self, xs, first: int, last: int,
                  edges: tuple[Segment, ...]) -> "Table | None":
        """Rows `first..last`, cells re-bucketed into `xs` by their centre --
        the same rule by which words were bucketed into cells originally."""
        cells: dict[tuple[int, int], str] = {}
        for (i, j), text in sorted(self.cells.items()):
            if i < first or i > last or not text.strip():
                continue
            j2 = _bucket(list(xs), (self.xs[j] + self.xs[j + 1]) / 2, SNAP_X)
            if j2 is None:
                continue
            k = (i - first, j2)
            cells[k] = f"{cells[k]} {text}".strip() if k in cells else text
        if not cells:
            return None
        return Table(self.page, tuple(xs),
                     tuple(self.ys[first:last + 2]), cells, rules=edges)

    def header_rows(self, *, max_scan: int = 8) -> int:
        """How many leading rows form the column headings.

        A heading is not reliably one row. `Province / Zone de santé` wraps onto
        a second row, and from 13 July the daily block adds a third in which
        `Décès communautaires` and `Décès confirmés intra-CTE` sit beneath a
        spanning `Décès (n)`. Reading only the first row would see `Cas (n)` and
        `Décès (n)` and miss every sub-heading that distinguishes a cumulative
        column from a daily one -- which is the distinction the caller needs to
        pick the right column.

        So the heading is a BLOCK: leading rows are taken while they carry text
        and no bare number. The first row holding a bare number is data, because
        a heading never is -- that test is the real stop, and `max_scan` only
        bounds a pathological table. It must be generous: the early layout wraps
        `Nbre de décès suspects` over three rows and prints the block over six,
        and a cap of four truncated every heading to `Nbre de` and `Zones de`,
        so no column resolved and the whole vintage was rejected.

        AN EMPTY ROW DOES NOT END THE HEADING. `Province /` and `Zone de santé`
        are two rows of one heading with a blank row between them on sitrep 080,
        because the heading cell is taller than its text. Treating the blank as
        a terminator stopped the block at `Province /`, and the table then
        failed to identify itself for want of the words `zone de santé` -- so a
        report whose grid reads perfectly returned only its province rows.

        TWO NUMBERS END THE HEADING, NOT ONE. A single number in a heading row
        is usually part of the title: from sitrep 083 the table's title is laid
        across the heading, and `Cas et décès confirmés par province et zone de
        santé (situation du 14 août 2026)` puts the bare `14` in a cell of its
        own. Ending the heading at the first number stopped it at row 0, the
        table lost its heading entirely and stopped identifying itself.

        A data row carries at least two numbers -- a count and a count. That is
        what separates it from a heading holding a date fragment, and it still
        terminates on the rows that matter: sitrep 080's `Ituri | 3 317 | 1 382`
        interleaved into its heading block has two.
        """
        n = 0
        for i in range(min(max_scan, self.nrows)):
            cells = [c for c in self.row(i) if c.strip()]
            if sum(1 for c in cells if _numeric(c)) >= 2:
                break
            if cells:
                n = i + 1
        return n

    def header(self, *, look_below: int = 4) -> list[str]:
        """Column headings, with each column's wrapped fragments joined.

        A COLUMN'S HEADING CAN SIT BELOW THE FIRST DATA ROW. Word lays the
        heading block out as a unit, and when a heading wraps onto more lines
        than the block reserves, the overflow is placed after the first data
        row instead of before it. In this corpus that happens whenever the
        first province row is short: the report prints

            Province / Zone de santé | Cas (n) | Décès (n) |    |    |
            Ituri                    | 3 317   | 1 382     |    |    |
                                     |         |           | Létalité | Nouv. cas | ...

        so the five columns of the letality and daily block have no heading in
        the block and would be unidentifiable, while `Ituri`'s counts sit in a
        row that looks like data because it is.

        The scan therefore continues PER COLUMN, and only for columns the
        heading block left empty. A column that already has a heading stops
        immediately, which is what keeps the first data row's name cell from
        being appended to the name column's heading. A column still empty looks
        a few rows further for text that is not a number.
        """
        n = self.header_rows()
        if not n:
            return []
        out: list[str] = []
        for j in range(self.ncols):
            parts = [p for p in (self.cells.get((i, j), "") for i in range(n)) if p]
            if not parts:
                for i in range(n, min(n + look_below, self.nrows)):
                    cell = self.cells.get((i, j), "").strip()
                    if cell and not _numeric(cell):
                        parts.append(cell)
            out.append(" ".join(parts).strip())
        return out

    def header_index(self) -> int | None:
        n = self.header_rows()
        return n - 1 if n else None


def _numeric(s: str) -> bool:
    t = s.strip().replace(" ", "").replace(" ", "").replace(" ", "")
    t = t.rstrip("%*†‡").replace(",", ".")
    if not t:
        return False
    try:
        float(t)
    except ValueError:
        return False
    return True


def _snap(values, tol: float) -> list[float]:
    """Collapse near-equal coordinates, keeping the mean of each cluster."""
    out: list[float] = []
    run: list[float] = []
    for v in sorted(values):
        if run and v - run[-1] > tol:
            out.append(sum(run) / len(run))
            run = []
        run.append(v)
    if run:
        out.append(sum(run) / len(run))
    return out


#: How far one filled rectangle may stick out of another and still count as
#: lying inside it. The shading boxes this separates are inset about 5 pt from
#: their cell on every side, so the test needs no slack to speak of; the
#: tolerance is here only for coordinates that agree to within rounding.
NEST_TOL = 0.5


def _nested(boxes: list[tuple[float, float, float, float]],
            tol: float = NEST_TOL) -> set[int]:
    """Indices of the filled rectangles that lie inside a LARGER filled rectangle.

    A filled rectangle is normally a cell body, and its four sides are that
    cell's borders -- which is why they are read as rules. A filled rectangle
    drawn INSIDE another one is not a cell; it is shading laid over part of a
    cell, and its edges are where the paint stops rather than where the table
    divides.

    The distinction is not academic. From sitrep 094 the province rows are
    printed on a coloured band, and Word draws that band as one filled box per
    cell PER PRINTED LINE, inset within the cell body. On a province row whose
    name fits one line every cell has one such box and they all share the same
    top and bottom, so they add two rules that coincide with nothing and change
    nothing. On a province row whose name WRAPS -- `Nord-Kivu` and `Haut-Uélé`,
    the only two names long enough -- the label cell gets two stacked boxes
    while the value cells keep their single vertically-centred one, and the
    value cells' box edges fall in the middle of the row: on sitrep 098 at
    y=168.7 and y=178.1 inside a row running 164.2 to 182.6.

    Those two edges run the width of the table, so they became row boundaries
    and cut the province row in half. `Nord-` kept the counts and `Kivu` was
    left alone in a row of its own, which carries no value and is therefore not
    a row -- so the tail was dropped and the province was published as a health
    zone called `Nord-`. Both provinces' totals left the province level and
    were double-counted at zone level, and sitrep 098's national identity
    failed by exactly their 680 + 165 = 845 cases.

    THE PAGE'S OWN BACKGROUND IS NOT A CONTAINER, and it has to be excluded by
    the caller before this runs. Some producers wash the whole page with a
    filled rectangle -- sitrep 099 carries one at 0,0 to 612.25,792.25 -- and
    it contains every cell on the page, so a containment test that admits it
    calls every cell shading and the grid disappears entirely. Which producer
    does this is not a property we can lean on: sitrep 098, the same vintage
    and the same layout, has no such rectangle.

    A BOX INSIDE A MERGED CELL IS THAT CELL'S ROW STRUCTURE, NOT PAINT, and
    this is the limit of the rule above. Where a label cell is merged down the
    page -- the early layout prints the province once against a cell spanning
    its zones -- the line boxes inside it are the only record of where one
    printed row ends and the next begins. Sitrep 080 draws `Province /`, `Zone
    de santé` and `Ituri` as three line boxes inside ONE cell running y=362.8
    to 413.6, while every other column divides that same span into cells at
    379.8 and 380.8. Suppressing those three boxes merged the heading's second
    line into the first data row, the heading block no longer said `zone de
    santé`, and the report matched no spec at all.

    So the question is not whether a box sits inside another box but whether
    the table has a row boundary THERE. A container that some other column
    divides is a merged cell, and its boxes are kept; a container that spans
    exactly one row of the table is a single cell, and its boxes are paint.
    That is decided from the cell bodies alone -- the boxes with no container
    of their own -- so it does not depend on the answer it is computing.
    """
    order = sorted(range(len(boxes)),
                   key=lambda i: ((boxes[i][2] - boxes[i][0])
                                  * (boxes[i][3] - boxes[i][1])), reverse=True)
    parent: dict[int, int] = {}
    for pos, i in enumerate(order):
        ax0, ay0, ax1, ay1 = boxes[i]
        for j in order[:pos]:                  # strictly larger by area
            bx0, by0, bx1, by1 = boxes[j]
            if (bx0 - tol <= ax0 and ax1 <= bx1 + tol
                    and by0 - tol <= ay0 and ay1 <= by1 + tol):
                parent[i] = j
                break

    # The horizontal edges of every CELL BODY -- a box no other box contains.
    edges = sorted(e for k in range(len(boxes)) if k not in parent
                   for e in (boxes[k][1], boxes[k][3]))
    out: set[int] = set()
    for i, j in parent.items():
        top, bottom = boxes[j][1], boxes[j][3]
        lo = bisect.bisect_right(edges, top + SNAP_Y)
        hi = bisect.bisect_left(edges, bottom - SNAP_Y)
        if lo >= hi:                           # nothing divides the container
            out.add(i)
    return out


#: How far a filled rectangle may fall short of the page and still be a wash
#: over the whole of it.
PAGE_TOL = 2.0


def _covers_page(obj, page, tol: float = PAGE_TOL) -> bool:
    """A filled rectangle spanning the page in both directions: a background wash."""
    x0, top, x1, bottom = page.bbox
    return (obj["x0"] <= x0 + tol and obj["x1"] >= x1 - tol
            and obj["top"] <= top + tol and obj["bottom"] >= bottom - tol)


def _segments(page) -> list[Segment]:
    """Every drawn rule on the page, from rectangles, lines and straight curves.

    Word emits borders as filled rectangles; `ilovepdf` re-encodes some of them
    as lines; a few pages carry them as two-point curves. All three are the same
    thing geometrically and all three appear in this corpus, so all three are
    read rather than assuming one producer.
    """
    objs = [*page.rects, *page.lines, *page.curves]
    bodies = [i for i, o in enumerate(objs)
              if o["x1"] - o["x0"] >= MIN_RULE and o["bottom"] - o["top"] >= MIN_RULE
              and not _covers_page(o, page)]
    shading = {bodies[k] for k in _nested(
        [(objs[i]["x0"], objs[i]["top"], objs[i]["x1"], objs[i]["bottom"])
         for i in bodies])}

    segs: list[Segment] = []
    for idx, obj in enumerate(objs):
        x0, x1 = obj["x0"], obj["x1"]
        y0, y1 = obj["top"], obj["bottom"]
        w, h = x1 - x0, y1 - y0
        if h < MIN_RULE <= w:
            segs.append(Segment((y0 + y1) / 2, x0, x1, True))
        elif w < MIN_RULE <= h:
            segs.append(Segment((x0 + x1) / 2, y0, y1, False))
        elif w >= MIN_RULE and h >= MIN_RULE:
            if idx in shading:
                continue          # paint inside a cell, not a cell of its own
            # A filled cell body: its four sides are rules.
            segs.append(Segment(y0, x0, x1, True))
            segs.append(Segment(y1, x0, x1, True))
            segs.append(Segment(x0, y0, y1, False))
            segs.append(Segment(x1, y0, y1, False))
        else:
            # A DOT. Too small to have a direction of its own, so it is emitted
            # on both axes and left for coalescing to resolve: a dot in a
            # horizontal run joins a horizontal rule, one in a vertical run
            # joins a vertical rule, and one in neither is dropped afterwards
            # for being too short to be a rule. This is what makes the
            # dot-stippled re-encodes readable at all -- sitrep 026 draws every
            # border as 8,419 squares of half a point.
            segs.append(Segment((y0 + y1) / 2, x0, x1, True))
            segs.append(Segment((x0 + x1) / 2, y0, y1, False))
    return segs


#: How large a gap along a rule still counts as the same rule. A rule is
#: routinely drawn in pieces, and the two ways it happens here are far apart in
#: scale but identical in kind:
#:
#:   * The macOS Quartz re-encoder stipples every rule into a run of 0.5 pt
#:     squares -- sitrep 026 carries 8,419 of them on one page -- with
#:     essentially no gap between the pieces.
#:   * A banded table draws its column rules only where a row is shaded, so the
#:     rule exists inside each banner row and stops across the unshaded data
#:     rows between them. On sitrep 018 that leaves the table's own borders in
#:     94 disconnected islands, none more than six rows tall.
#:
#: In both cases the drawn pieces lie on one line at one position, and treating
#: them as separate rules is what prevents the table from forming. The gap must
#: therefore exceed a data row's height (about 16 pt here) and stay well below
#: the distance between genuinely separate tables. Measured end to end: at 30 pt
#: a DOUBLE-height row -- one whose name wraps, such as `Autres ZS (données non
#: ventilées)` -- is 32 pt tall and falls in the gap between two components,
#: taking its 94 unallocated Ituri cases with it. 36 pt bridges it.
COALESCE_GAP = 36.0

#: How far two pieces' positions may differ and still be pieces of ONE drawn
#: rule, for the purpose of joining them END TO END across a gap.
#:
#: TWO DIFFERENT CLAIMS SHARE ONE TOLERANCE BELOW, AND THEY MUST NOT. Pieces
#: are grouped at `SNAP_X` (down the page) because Word draws a shared vertical
#: border as three objects a few points apart -- the right face of the cell to
#: its left, the rule itself, and the left face of the cell to its right. Those
#: three lie SIDE BY SIDE over the same rows: they overlap along the rule, and
#: absorbing that offset is exactly what `SNAP_X` is for.
#:
#: Joining pieces END TO END asserts something else -- that a rule the page drew
#: in pieces is one rule -- and the pieces of one drawn line sit at ONE
#: coordinate. Permitting both at once lets a rule run `COALESCE_GAP` past its
#: own end and adopt an unrelated rule that merely passes within `SNAP_X`.
#:
#: Sitrep 102 page 2 is that case. The zone table's column rule at x=401.45
#: stops at y=740.86; the page-footer bar's cell side at x=404.80 starts at
#: y=775.55. They are 3.35 pt apart across the page and 34.69 pt apart down it,
#: inside both tolerances, so they merged into one rule running to y=779.05 --
#: which then crossed the footer's two horizontal bars and unioned the FOOTER
#: into the table's component. That component's extent became the full text
#: width, [16.95, 599.30] instead of the table's own [83.79, 528.46]. `select`
#: chains a continuation page by comparing extents, page 3 matched neither the
#: blown-out extent nor any rule of that width, and the report was published
#: from page 2 alone: 25 rows ending at Nizi, no national row, identity
#: `not_checkable`, and Ituri short by 1,108 of its own cases.
#:
#: SITREP 101 IS THE SAME VINTAGE, THE SAME LAYOUT AND THE SAME FOOTER, and does
#: not do this only because its page-2 table ends 6.9 pt higher, at y=733.99,
#: leaving the footer 41.6 pt away and outside `COALESCE_GAP`. Where a table
#: happens to stop is not a property anything can be keyed on, so the rule is
#: about the two pieces themselves: a gap is bridged only along one line.
#:
#: The value is loose next to what it separates. Within one drawn rule the
#: pieces here repeat a coordinate exactly (sitrep 102's column pieces are all
#: at x=401.45); the offsets this must reject start at the ~3 pt of a cell face
#: and run to `SNAP_X`. A point of slack covers re-encoder jitter without
#: reaching either.
BRIDGE_TOL = 1.0


def _coalesce(segs: list[Segment], gap: float = COALESCE_GAP) -> list[Segment]:
    """Merge collinear pieces that lie on one line into single rules."""
    out: list[Segment] = []
    for horizontal in (True, False):
        axis = [s for s in segs if s.horizontal is horizontal]
        if not axis:
            continue
        axis.sort(key=lambda s: (s.pos, s.lo))
        # MEASURED FROM THE CLUSTER'S ANCHOR, NOT ITS LAST MEMBER. Comparing
        # against the previous element chains: on a dot-stippled page the
        # positions are dense enough that each is within tolerance of the next,
        # so every rule on the page collapses into one cluster spanning it.
        # Sitrep 083's Table 2 page carries 2,233 dots and 5,206 raw segments,
        # of which exactly 13 survived -- the table did not form at all and the
        # report read as having no zone table.
        cluster: list[Segment] = []
        anchor = 0.0
        tol = SNAP_Y if horizontal else SNAP_X
        for s in axis:
            if cluster and s.pos - anchor > tol:
                out.extend(_merge_run(cluster, horizontal, gap))
                cluster = []
            if not cluster:
                anchor = s.pos
            cluster.append(s)
        if cluster:
            out.extend(_merge_run(cluster, horizontal, gap))
    return out


def _merge_run(cluster: list[Segment], horizontal: bool, gap: float,
               bridge: float = BRIDGE_TOL) -> list[Segment]:
    """Join the pieces of one rule: those that overlap, and those that continue it.

    A piece that OVERLAPS the run always joins it. That is the shared border
    arriving as its rule and the two cell faces beside it, and collapsing those
    is what the grouping tolerance exists for.

    A piece separated from the run by a GAP joins only if the run already holds
    a piece at its own position, within `BRIDGE_TOL` -- because bridging a gap
    claims the two are one drawn line, and one drawn line has one coordinate.
    Without that test a rule reaches `COALESCE_GAP` beyond its end and adopts
    whatever passes within the grouping tolerance, which on sitrep 102 welded
    the page footer to the zone table.

    A run that splits therefore yields several rules at their own positions
    rather than one at the cluster's mean; `_snap` in `tables` still collapses
    them into a single table edge where they belong to one.
    """
    spans = sorted((s.lo, s.hi, s.pos) for s in cluster)
    out: list[Segment] = []
    lo, hi, poss = spans[0][0], spans[0][1], [spans[0][2]]
    for a, b, p in spans[1:]:
        joins = (a - hi <= 0
                 or (a - hi <= gap
                     and any(abs(p - q) <= bridge for q in poss)))
        if joins:
            hi = max(hi, b)
            poss.append(p)
        else:
            out.append(Segment(sum(poss) / len(poss), lo, hi, horizontal))
            lo, hi, poss = a, b, [p]
    out.append(Segment(sum(poss) / len(poss), lo, hi, horizontal))
    return out


def _components(segs: list[Segment]) -> list[list[Segment]]:
    """Group rules into tables: two rules are connected when they intersect."""
    parent = list(range(len(segs)))

    def find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    horiz = [i for i, s in enumerate(segs) if s.horizontal]
    vert = [i for i, s in enumerate(segs) if not s.horizontal]
    for i in horiz:
        for j in vert:
            if segs[i].crosses(segs[j]):
                union(i, j)

    groups: dict[int, list[Segment]] = {}
    for i, s in enumerate(segs):
        groups.setdefault(find(i), []).append(s)
    return list(groups.values())


#: A coalesced rule shorter than this is not a rule. Applied AFTER coalescing,
#: so it removes the isolated dots and stray marks that survive as degenerate
#: segments while leaving every run that actually forms a border.
MIN_RUN = 10.0

#: A vertical piece shorter than this is not a cell's side. A dot is half a
#: point and a stippled page carries thousands of them; a cell side is a row
#: tall, twelve points or so here.
MIN_SIDE = 5.0

#: How many COLUMNS must stop their rule at one y before that y is taken for a
#: row boundary the page never drew. Two would be met by the two sides of a
#: single cell; three means the agreement crosses the table.
MIN_SIDE_SUPPORT = 3


def _implied_rows(segs: list[Segment], tol: float = SNAP_Y) -> list[float]:
    """Row boundaries the page states only by where its column rules stop.

    A ROW BOUNDARY IS NOT ALWAYS DRAWN. Word emits a cell's left border as its
    own object, so a column rule arrives as one piece per row, and `_coalesce`
    joins the pieces into the single rule the reader sees. That is right for
    the rule -- but the joins it dissolves are the only record of the row
    divisions on a page that draws no horizontal border between two rows.

    Sitreps 099 and 100 both end that way. Bas-Uélé's two health zones, Buta
    and Viadana, are separated by no horizontal rule at all; nine column rules
    stop and restart together at y=633.1 and nothing else marks it. The two
    rows fused, and the damage was not a missing row but a WRONG NUMBER: the
    fused cell reads `1 1`, and because a space is this source's thousands
    separator, `to_int` returned ELEVEN. Bas-Uélé's two cases were published as
    eleven and its province total missed by nine, on both reports.

    So the endpoints are kept where several columns agree on them. One column
    stopping proves nothing -- a rule is drawn in pieces for its own reasons --
    but three columns stopping at one y is the table dividing. Pieces shorter
    than `MIN_SIDE` are excluded so that a stippled page, whose every rule is a
    run of half-point dots, does not propose a row boundary every half point.
    """
    seen: list[tuple[float, float]] = []          # (y, x) of each piece's ends
    for s in segs:
        if s.horizontal or s.hi - s.lo < MIN_SIDE:
            continue
        seen.append((s.lo, s.pos))
        seen.append((s.hi, s.pos))
    if not seen:
        return []
    out: list[float] = []
    for y in _snap([y for y, _ in seen], tol):
        xs = {round(x / SNAP_X) for yy, x in seen if abs(yy - y) <= tol}
        if len(xs) >= MIN_SIDE_SUPPORT:
            out.append(y)
    return out


def tables(page, *, min_cols: int = MIN_COLS, min_rows: int = MIN_ROWS,
           gap: float = COALESCE_GAP) -> list[Table]:
    """Every table on one page, as a cell grid."""
    raw = _segments(page)
    implied = _implied_rows(raw)
    segs = [s for s in _coalesce(raw, gap) if s.hi - s.lo >= MIN_RUN]
    comps = _components(segs)
    words = page.extract_words()
    out: list[Table] = []

    for comp in comps:
        xs = _snap([s.pos for s in comp if not s.horizontal]
                   + [s.lo for s in comp if s.horizontal]
                   + [s.hi for s in comp if s.horizontal], SNAP_X)
        ys = _snap([s.pos for s in comp if s.horizontal]
                   + [s.lo for s in comp if not s.horizontal]
                   + [s.hi for s in comp if not s.horizontal], SNAP_Y)
        if len(xs) - 1 < min_cols or len(ys) - 1 < min_rows:
            continue
        # Row boundaries this component states only by where its column rules
        # stop (see `_implied_rows`). Added INSIDE the component's own extent
        # only, and re-snapped, so one that coincides with a drawn rule merges
        # into it instead of splitting a row in two.
        inside = [y for y in implied if ys[0] + SNAP_Y < y < ys[-1] - SNAP_Y]
        if inside:
            ys = _snap(ys + inside, SNAP_Y)

        cells: dict[tuple[int, int], list[tuple[float, float, str]]] = {}
        for w in words:
            mx = (w["x0"] + w["x1"]) / 2
            my = (w["top"] + w["bottom"]) / 2
            if not (xs[0] - SNAP_X <= mx <= xs[-1] + SNAP_X
                    and ys[0] - SNAP_Y <= my <= ys[-1] + SNAP_Y):
                continue
            j = _bucket(xs, mx, SNAP_X)
            i = _bucket(ys, my, SNAP_Y)
            if i is None or j is None:
                continue
            cells.setdefault((i, j), []).append((w["top"], w["x0"], w["text"]))

        joined = {k: _join(v) for k, v in cells.items()}
        out.append(Table(page.page_number, tuple(xs), tuple(ys), joined,
                         rules=tuple(comp)))

    out.sort(key=lambda t: (t.ys[0], t.xs[0]))
    return _continue_unruled(out, words)


#: How far apart two printed lines may be and still be consecutive rows of one
#: table, measured top to top -- and how far the first such line may sit from
#: the ruled edge it continues. Rows were 10-13 pt apart to sitrep 191; a
#: wrapped name adds one line inside a row.
#:
#: THE PITCH IS THE SOURCE'S TYPESETTING, AND IT CHANGES. Sitrep 192 re-sets
#: the zone table with rows 15.4-16.1 pt apart, the wrapped `Boma` / `Mangbetu`
#: row leaves 18 pt on either side of its value line, and page 4 sets its rows
#: taller again: `Tshopo` sits 21.6 pt above the rule it continues, and
#: `Wanie-Rukula` to `Sud-Kivu` is 22.8 pt. At 16.0 the walk stopped at the
#: first 16.1 pt step (Damas to Drodro, Goma to Kalunguta): 41 rows were lost
#: and, with Haut-U\u00e9l\u00e9's own row among them, its seven zones were filed under
#: Nord-Kivu.
#:
#: What keeps a caption or a paragraph out is the shape of the line
#: (`_is_value`, `_is_name`), not this distance: the zone table of every report
#: to 190 reads byte-identically at 16, 20, 24 and 30. So the limit only needs
#: to clear the tallest row the tables print, and is kept no wider than that,
#: because a limit too tight costs rows -- which the province totals then catch
#: -- while one too wide could admit a line that is not the table's.
UNRULED_PITCH = 24.0

#: How far a word may overhang its column's edge and still be that column's.
CELL_SLACK = 2.0

#: Marks a data cell prints for "not reported" or "not applicable". Geometry
#: needs only to know they are not running text.
#:
#: `#DIV/0!` is the spreadsheet's division-by-zero error, printed from sitrep
#: 191 in the `A ventiler` row's letality cell (0 cases, 493 deaths) where 190
#: printed `NA`. It is the same statement -- a ratio with no denominator -- and
#: unrecognised it ended the unruled walk at that row, dropping it and the four
#: Ituri zones above it on 191 (1,509 cases).
UNREPORTED = {"NA", "ND", "N/A", "N/D", "-", "\u2013", "\u2014", "*", "#DIV/0!"}


def _lines(words: list[dict]) -> list[list[dict]]:
    """Words grouped into printed lines by their tops, top to bottom."""
    out: list[list[dict]] = []
    for w in sorted(words, key=lambda w: (w["top"], w["x0"])):
        if out and w["top"] - out[-1][0]["top"] <= LINE_TOL:
            out[-1].append(w)
        else:
            out.append([w])
    return out


def _continue_unruled(tabs: list[Table], words: list[dict]) -> list[Table]:
    """Rows a table prints beyond its last drawn rule, read from the text lines.

    A TABLE CAN STOP DRAWING ITS RULES AND KEEP PRINTING ROWS. From sitrep 177
    the zone table is restyled without gridlines: its heading and first rows
    are ruled, every row after them is bare text set in the same columns, and
    the shaded province rows on the next page form small ruled islands in the
    bare text. Read by rules alone, the ruled rows were kept and everything
    between them was lost, or -- where a lost row fell inside an island's
    bounds -- fused into its neighbour: three health zones read as one row of
    1,269,180 cases.

    The rules still say where the COLUMNS are, so only the rows are taken from
    the text. A printed line continues a table when it sits within one pitch
    of the table's ruled edge or of a line already taken, every word on it
    lies within the table's columns, and it prints a number in a column other
    than the first -- which is what keeps a caption above or a paragraph below
    out. A line printing only in the first column is a name too long for it,
    and joins the adjacent value line whose first column is empty, as one
    tall cell would. Each line becomes one row; columns come from the table.

    Islands the text has rejoined into one block are then one table again:
    two tables on a page with the same column edges whose rows now meet are
    merged.

    Nothing changes on a page whose tables are fully ruled: the words beside
    such a table are not inside its columns, or carry no number, or are
    already its cells.
    """
    if not tabs:
        return tabs
    def inside(w: dict, t: Table) -> bool:
        mx, my = (w["x0"] + w["x1"]) / 2, (w["top"] + w["bottom"]) / 2
        return (t.xs[0] - SNAP_X <= mx <= t.xs[-1] + SNAP_X
                and t.ys[0] - SNAP_Y <= my <= t.ys[-1] + SNAP_Y)
    free = [w for w in words if not any(inside(w, t) for t in tabs)]
    lines = _lines(free)
    taken: set[int] = set()
    grown: list[tuple[Table, bool]] = []

    for t in tabs:
        def walk(start: int, step: int, edge: float) -> list[int]:
            xs = _band_edges(t, edge)

            def is_value(k: int) -> bool:
                return _is_value(lines[k], xs)

            def is_name(k: int) -> bool:
                return _is_name(lines[k], xs)

            got: list[int] = []
            k, ref = start, edge
            while 0 <= k < len(lines) and k not in taken:
                top = lines[k][0]["top"]
                if abs(top - ref) > UNRULED_PITCH:
                    break
                if is_value(k):
                    got.append(k)
                elif is_name(k) and 0 <= k + step < len(lines) and is_value(k + step) \
                        and abs(lines[k + step][0]["top"] - top) <= UNRULED_PITCH:
                    got.append(k)
                elif is_name(k) and got and is_value(got[-1]):
                    got.append(k)
                else:
                    break
                ref = top
                k += step
            return got

        below = next((k for k, l in enumerate(lines) if l[0]["top"] > t.ys[-1]), None)
        above = max((k for k, l in enumerate(lines) if l[0]["bottom"] < t.ys[0]),
                    default=None)
        down = walk(below, 1, t.ys[-1]) if below is not None else []
        up = walk(above, -1, t.ys[0]) if above is not None else []
        if not down and not up:
            grown.append((t, False))
            continue
        taken.update(down + up)
        grown.append((_with_lines(t, sorted(up), down, lines,
                                  up_xs=_band_edges(t, t.ys[0]),
                                  down_xs=_band_edges(t, t.ys[-1])), True))

    return [_split_fused(t, words) for t, _ in _merge_meeting(grown)]


#: How far apart two stretches of a table's column rules may be, down the page,
#: and still be one band of ruled rows. Within one table the column rules
#: overlap or meet end to end; a box merely laid against the table leaves a gap.
BAND_TOL = 1.0


def _band_edges(t: Table, at: float) -> list[float]:
    """The column edges of `t` that the ruled rows nearest `at` actually draw.

    A BOX TOUCHING A TABLE IS NOT ONE OF ITS COLUMNS. From sitrep 185 the zone
    table's caption, `Tableau 2. Répartition des cas et décès confirmés par
    province et zone`, sits in a filled banner at x 79.3-530.0 whose bottom is
    3.0 pt above the table's top rule -- within `TOUCH`, so the banner joins the
    table's component and its two sides become column edges. Where every row is
    ruled that is harmless: a word is placed by its midpoint. But on sitreps
    186-189 the rules stop after the first zone row and the rest print as bare
    text, and a bare line is admitted only if no word crosses a column edge
    (`_cols`). Every zone name starts at x=72.7, left of the banner's side at
    79.3, so all 22 of Ituri's remaining page-2 zones were taken for running
    text and dropped -- Ituri summed to 1,504 of the 7,911 its own row prints.

    The banner's sides span only the banner. So the component's vertical rules
    are split into bands that share no extent down the page, and a line beyond
    the table is tested against the edges drawn by the band beside it. A table
    whose column rules form one band -- every table without such a box -- gets
    its own edges back unchanged.
    """
    xs = list(t.xs)
    verts = sorted((s for s in t.rules if not s.horizontal), key=lambda s: s.lo)
    bands: list[list[Segment]] = []
    for s in verts:
        if bands and s.lo <= max(v.hi for v in bands[-1]) + BAND_TOL:
            bands[-1].append(s)
        else:
            bands.append([s])
    if len(bands) < 2:
        return xs

    def reach(b: list[Segment]) -> tuple[float, float]:
        return min(v.lo for v in b), max(v.hi for v in b)

    def distance(b: list[Segment]) -> float:
        lo, hi = reach(b)
        return max(lo - at, at - hi, 0.0)

    band = min(bands, key=distance)
    lo, hi = reach(band)
    drawn = [v.pos for v in band] + [
        e for h in t.rules
        if h.horizontal and lo - BAND_TOL <= h.pos <= hi + BAND_TOL
        for e in (h.lo, h.hi)]
    kept = [x for x in xs if any(abs(x - d) <= SNAP_X for d in drawn)]
    return kept if len(kept) - 1 >= MIN_COLS else xs


def _cols(line: list[dict], xs: list[float]) -> list[int] | None:
    """Each word's column, or None if any word crosses a column edge.

    Running text crosses the edges; a table's cells do not.
    """
    js = []
    for w in line:
        j = _bucket(xs, (w["x0"] + w["x1"]) / 2, SNAP_X)
        if (j is None or w["x0"] < xs[j] - CELL_SLACK
                or w["x1"] > xs[j + 1] + CELL_SLACK):
            return None
        js.append(j)
    return js


def _is_value(line: list[dict], xs: list[float]) -> bool:
    """A data row: past the first column nothing but numbers and not-reported
    marks, and at least two numbers -- not a caption, and not a sentence that
    happens to contain a date."""
    js = _cols(line, xs)
    if js is None:
        return False
    rest = [w["text"] for w, j in zip(line, js) if j > 0]
    return (sum(_numeric(t) for t in rest) >= 2
            and all(_numeric(t) or t in UNREPORTED for t in rest))


def _is_name(line: list[dict], xs: list[float]) -> bool:
    """A label too long for its column, wrapped onto a line of its own."""
    js = _cols(line, xs)
    return js is not None and all(j == 0 for j in js) and len(line) <= 3


def _split_fused(t: Table, words: list[dict]) -> Table:
    """`t` with each row that holds several printed data lines split into one
    row per line.

    A shaded province row is drawn as a small ruled box, and on a page that
    rules nothing else the box's extent can take in the bare rows printed
    beside it as a single row -- sitrep 178's `Wapinda 5 1` and `Yakoma 4 0`
    were read as one zone `Wapinda Yakoma` with 54 cases, because a space is
    this source's thousands separator.

    Only a row band made of data lines alone is split. A band that also holds
    a name-only line is one tall row whose label wrapped (sitrep 080's
    `Boma` / `13 4` / `Mangbetu`), and is left as the rules drew it.
    """
    xs = list(t.xs)
    ys = list(t.ys)
    new_ys: list[float] = [ys[0]]
    for i in range(t.nrows):
        band = [w for w in words
                if t.xs[0] - SNAP_X <= (w["x0"] + w["x1"]) / 2 <= t.xs[-1] + SNAP_X
                and ys[i] <= (w["top"] + w["bottom"]) / 2 < ys[i + 1]]
        lines = _lines(band)
        # Only a band of data lines and nothing else is fused rows. A band
        # that also holds a name-only line is one tall row whose label
        # wrapped, and splitting it would cut the name from its values.
        vals = lines if all(_is_value(l, xs) for l in lines) else []
        for a, b in zip(vals, vals[1:]):
            new_ys.append((max(w["bottom"] for w in a) + min(w["top"] for w in b)) / 2)
        new_ys.append(ys[i + 1])
    if len(new_ys) == len(ys):
        return t
    cells: dict[tuple[int, int], list[tuple[float, float, str]]] = {}
    for w in words:
        mx, my = (w["x0"] + w["x1"]) / 2, (w["top"] + w["bottom"]) / 2
        if not (xs[0] - SNAP_X <= mx <= xs[-1] + SNAP_X
                and new_ys[0] <= my < new_ys[-1]):
            continue
        i, j = _bucket(new_ys, my, 0.0), _bucket(xs, mx, SNAP_X)
        if i is None or j is None:
            continue
        cells.setdefault((i, j), []).append((w["top"], w["x0"], w["text"]))
    return Table(t.page, t.xs, tuple(new_ys),
                 {k: _join(v) for k, v in cells.items()}, rules=t.rules)


def _with_lines(t: Table, up: list[int], down: list[int],
                lines: list[list[dict]], *,
                up_xs: list[float] | None = None,
                down_xs: list[float] | None = None) -> Table:
    """`t` with the printed lines `up` (above it) and `down` (below) as rows.

    A first-column-only line is part of the row of the value line beside it
    whose first column is empty, so the two print as one tall cell would.
    "First column" is judged on the edges the lines were admitted under
    (`up_xs`, `down_xs`; see `_band_edges`), and the words are then placed in
    the table's own columns, so continued rows index exactly as ruled ones do.
    """
    xs = list(t.xs)

    def rows_of(ks: list[int], edges: list[float]) -> list[list[dict]]:
        def col(w: dict) -> int | None:
            return _bucket(edges, (w["x0"] + w["x1"]) / 2, SNAP_X)

        # Each group is one row: a value line plus any name-only lines that
        # wrap above or below it, joined only where its own first cell is empty.
        groups: list[list[dict]] = []
        open_name: list[bool] = []      # the value line printed no name
        pending: list[dict] = []
        for n, k in enumerate(ks):
            line = lines[k]
            if all(col(w) == 0 for w in line):
                nxt = lines[ks[n + 1]] if n + 1 < len(ks) else None
                if nxt is not None and not any(col(w) == 0 for w in nxt):
                    pending.extend(line)            # wraps above its values
                elif groups and open_name[-1]:
                    groups[-1].extend(line)         # wraps below its values
                    open_name[-1] = False
                else:
                    groups.append(line)             # a label with no values
                    open_name.append(False)
                continue
            open_name.append(not any(col(w) == 0 for w in line))
            groups.append(pending + line)
            pending = []
        if pending:
            groups.append(pending)
            open_name.append(False)
        return groups

    def as_rows(groups: list[list[dict]]) -> tuple[list[float], dict]:
        bounds = [min(w["top"] for w in g) - 1.0 for g in groups]
        bounds.append(max(w["bottom"] for w in groups[-1]) + 1.0)
        cells: dict[tuple[int, int], list[tuple[float, float, str]]] = {}
        for i, g in enumerate(groups):
            for w in g:
                j = _bucket(xs, (w["x0"] + w["x1"]) / 2, SNAP_X)
                cells.setdefault((i, j), []).append((w["top"], w["x0"], w["text"]))
        return bounds, cells

    ys = list(t.ys)
    cells = dict(t.cells)
    if up:
        b, c = as_rows(rows_of(up, up_xs or xs))
        b[-1] = min(b[-1], ys[0])
        n = len(b) - 1
        cells = {(i + n, j): v for (i, j), v in cells.items()}
        cells.update({k: _join(v) for k, v in c.items()})
        ys = b[:-1] + ys
    if down:
        b, c = as_rows(rows_of(down, down_xs or xs))
        n = len(ys) - 1
        cells.update({(i + n, j): _join(v) for (i, j), v in c.items()})
        ys = ys + b[1:]
    return Table(t.page, t.xs, tuple(ys), cells, rules=t.rules)


def _merge_meeting(tabs: list[tuple[Table, bool]]) -> list[tuple[Table, bool]]:
    """Tables on one page with the same column edges whose rows now meet, as one.

    Only where unruled lines were taken into at least one of the two: two fully
    ruled tables that happen to share edges stay exactly as the rules drew them.

    The same columns, not the same number of edges. A caption banner laid
    against the heading joins the heading's component and gives the table an
    edge its rows never use (`_band_edges`). On sitrep 208 the banner's right
    side, at x=546.8, is a tenth edge on the page-2 table, whose rows end at
    x=477.1. The last three rows of that page -- `Nord-Kivu 3716 2116`,
    `Beni 1279 836`, `Biena 34 14` -- are drawn as a ruled block of nine edges
    directly beneath the bare-text rows, every one of them an edge of the
    table above. Ten edges are not nine, the block stayed a table of its own,
    nothing chained it, and Nord-Kivu's sixteen other zones were summed
    under Ituri: 10,894 against a printed 8,491.

    So the test is that one table's edges are a contiguous run of the
    other's. The merged table keeps the wider set, and the narrower one's
    cells move by the offset of the run, so each stays in the column it was
    printed in. Two tables with equal edges are the run at offset zero.
    """
    out: list[tuple[Table, bool]] = []
    for t, grew in sorted(tabs, key=lambda p: (p[0].ys[0], p[0].xs[0])):
        if out:
            prev, pgrew = out[-1]
            wide, narrow = ((prev, t) if len(prev.xs) >= len(t.xs) else (t, prev))
            k = (_run_offset(wide.xs, narrow.xs)
                 if ((grew or pgrew)
                     and -SNAP_Y <= t.ys[0] - prev.ys[-1] <= UNRULED_PITCH)
                 else None)
            if k is not None:
                # The band between them, if any, is a row with no ink.
                ys = (prev.ys + t.ys[1:] if abs(t.ys[0] - prev.ys[-1]) <= SNAP_Y
                      else prev.ys + t.ys)
                n = len(ys) - len(t.ys)
                kp, kt = (0, k) if wide is prev else (k, 0)
                cells = {(i, j + kp): v for (i, j), v in prev.cells.items()}
                cells.update({(i + n, j + kt): v for (i, j), v in t.cells.items()})
                out[-1] = (Table(prev.page, wide.xs, ys, cells,
                                 rules=prev.rules + t.rules), True)
                continue
        out.append((t, grew))
    return out


def _run_offset(wide: tuple[float, ...], narrow: tuple[float, ...]) -> int | None:
    """Where `narrow`'s column edges sit as a contiguous run of `wide`'s, as
    the index of the first; None if they are not such a run."""
    for k in range(len(wide) - len(narrow) + 1):
        if all(abs(a - b) <= SNAP_X for a, b in zip(wide[k:], narrow)):
            return k
    return None


#: How far two words' tops may differ and still be on one printed line. Lines
#: within a cell here are 9-12 pt apart, so this separates them with room to
#: spare while tolerating the sub-point jitter within a line.
LINE_TOL = 4.0


def _join(words: list[tuple[float, float, str]]) -> str:
    """A cell's words in reading order, rejoining a name broken at a line end.

    A NAME BROKEN ACROSS TWO LINES AT ITS HYPHEN MUST NOT GAIN A SPACE. Word
    wraps a label too long for its column, and it wraps at a hyphen the name
    already contains: `Nord-Kivu` prints as `Nord-` above `Kivu`,
    `Makiso-Kisangani` as `Makiso-` above `Kisangani`. Joining every fragment
    with a space published those as `Nord- Kivu` and `Makiso- Kisangani` --
    spellings the page does not print.

    For the health zones that was a transcription error carried into the panel
    (`zone_reported` is the name AS PRINTED, and it was not). For the provinces
    it changed the reading of the table: `Nord- Kivu` matches no province, so
    `level_of` filed Nord-Kivu and Haut-Uélé as health zones.

    `pdftotext` reading the content stream directly -- an independent extraction
    that never sees our geometry -- returns `NordKivu` and `MakisoKisangani`:
    one word, no space. That is the confirmation that the break is typography
    rather than content.

    The hyphen must end a LINE, not merely a word. Within one line a lone `-`
    is a "not reported" sentinel and a hyphen between words is a real one, and
    closing either gap would fuse text the source kept apart.
    """
    out: list[str] = []
    prev_top: float | None = None
    for top, _x, text in sorted(words):
        wrapped = (out and prev_top is not None
                   and top - prev_top > LINE_TOL and out[-1].endswith("-"))
        if wrapped:
            out[-1] += text
        else:
            out.append(text)
        prev_top = top
    return " ".join(out)


def _bucket(edges: list[float], v: float, tol: float) -> int | None:
    """Index of the interval of `edges` containing `v`, or None if outside."""
    if v < edges[0] - tol or v > edges[-1] + tol:
        return None
    lo, hi = 0, len(edges) - 1
    while lo < hi - 1:
        mid = (lo + hi) // 2
        if v < edges[mid]:
            hi = mid
        else:
            lo = mid
    return min(lo, len(edges) - 2)


def read(pdf: Path, **kw) -> list[Table]:
    """Every table in a document, in page then reading order."""
    out: list[Table] = []
    with pdfplumber.open(str(pdf)) as doc:
        for page in doc.pages:
            out.extend(tables(page, **kw))
    return out
