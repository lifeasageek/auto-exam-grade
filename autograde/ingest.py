"""PDF -> upright page images, grouped into one SheetImages per student.

Orientation detection (no ML, no OCR)
-------------------------------------
Quiz sheets are blank paper with handwriting that starts at the top: an ID/name
line near the top edge, then numbered answers below, and mostly empty space
after that. On a page scanned upside down the ink therefore sits in the bottom
half. The detector works on a binarized grayscale copy of the page:

1. Crop a margin (3% per side) to drop scanner artifacts such as a dark line
   along one edge, then blank out any remaining row/column that is mostly ink
   (a thicker edge line that survived the crop).
2. ``vertical``: (ink in top half - ink in bottom half) / total ink, in [-1, 1].
   This is the main signal.
3. ``align``: split the page into text-line bands; answers are left-aligned, so
   the left ends of the lines line up better than the right ends on an upright
   page (and the opposite on a flipped one). Compares the spread (MAD) of the
   left and right line ends, in [-1, 1].
4. ``gap``: writing starts near the top edge but ends anywhere, so the blank
   gap above the first line is smaller than the gap below the last line.
   (bottom gap - top gap) / height, in [-1, 1].

score = vertical + 0.25 * align + 0.25 * gap. Positive means upright, negative
means rotated 180. Confidence is "low" when there is very little ink, the score
is small, or the main signal and a secondary signal clearly disagree.

Pages that render landscape are assumed to be portrait sheets scanned sideways:
both 90-degree turns are tried and the 0/180 test decides between them.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np
import pymupdf
from PIL import Image

from .models import PageImage, SheetImages

log = logging.getLogger(__name__)

MARGIN_FRAC = 0.03  # ignored border on every side
INK_THRESHOLD = 180  # gray level below which a pixel counts as ink
MIN_INK_FRAC = 2e-4  # less ink than this (fraction of area) -> "blank", low confidence
HIGH_SCORE = 0.5  # |score| needed for high confidence
W_ALIGN = 0.25
W_GAP = 0.25


@dataclass
class OrientationResult:
    rotation: int  # clockwise degrees to apply: 0, 90, 180 or 270
    confident: bool
    score: float = 0.0
    vertical: float = 0.0
    align: float = 0.0
    gap: float = 0.0
    ink_frac: float = 0.0


# ------------------------------------------------------------------ helpers

def _rotate_cw(img: Image.Image, degrees: int) -> Image.Image:
    degrees %= 360
    if degrees == 0:
        return img
    # PIL's transpose constants rotate counterclockwise
    op = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180,
          270: Image.Transpose.ROTATE_90}.get(degrees)
    if op is None:
        raise ValueError(f"rotation must be a multiple of 90, got {degrees}")
    return img.transpose(op)


def _ink_mask(gray: np.ndarray) -> np.ndarray:
    """Binarize, crop the margin, and drop rows/columns that are mostly ink (edge lines)."""
    h, w = gray.shape
    my, mx = int(h * MARGIN_FRAC), int(w * MARGIN_FRAC)
    ink = gray[my:h - my, mx:w - mx] < INK_THRESHOLD
    if ink.size == 0:
        return ink
    ink = ink.copy()
    ink[ink.mean(axis=1) > 0.5, :] = False
    ink[:, ink.mean(axis=0) > 0.5] = False
    return ink


def _line_bands(ink: np.ndarray) -> list[tuple[int, int]]:
    """Row ranges of text lines: runs of inked rows, merging gaps smaller than ~1% of height."""
    h = ink.shape[0]
    rows = ink.sum(axis=1)
    min_px = max(2, int(ink.shape[1] * 0.002))
    inked = rows >= min_px
    bands: list[tuple[int, int]] = []
    start = None
    gap_close = max(2, h // 100)
    last = -10**9
    for y in np.flatnonzero(inked):
        if start is None:
            start = y
        elif y - last > gap_close:
            bands.append((start, last + 1))
            start = y
        last = y
    if start is not None:
        bands.append((start, last + 1))
    # keep bands tall enough to be writing, not specks or stray lines
    min_h = max(2, h // 300)
    return [(a, b) for a, b in bands if b - a >= min_h]


def _mad(x: np.ndarray) -> float:
    return float(np.median(np.abs(x - np.median(x))))


def _orientation_signals(ink: np.ndarray) -> tuple[float, float, float, float]:
    """(vertical, align, gap, ink_frac) for an image in its current orientation."""
    h, w = ink.shape
    total = int(ink.sum())
    ink_frac = total / max(1, ink.size)
    if total == 0:
        return 0.0, 0.0, 0.0, 0.0
    top = int(ink[: h // 2].sum())
    bottom = total - top
    vertical = (top - bottom) / total

    align = 0.0
    gap = 0.0
    bands = _line_bands(ink)
    if bands:
        gap = ((h - bands[-1][1]) - bands[0][0]) / h
    if len(bands) >= 3:
        lefts, rights = [], []
        for a, b in bands:
            cols = np.flatnonzero(ink[a:b].any(axis=0))
            lefts.append(cols[0])
            rights.append(cols[-1])
        ml, mr = _mad(np.array(lefts)), _mad(np.array(rights))
        if ml + mr > 0:
            align = (mr - ml) / (mr + ml)
    return vertical, align, gap, ink_frac


def _upright_score(gray: np.ndarray) -> OrientationResult:
    """Score a portrait image: positive score -> already upright, negative -> needs 180."""
    vertical, align, gap, ink_frac = _orientation_signals(_ink_mask(gray))
    score = vertical + W_ALIGN * align + W_GAP * gap
    disagree = (np.sign(vertical) != np.sign(score) and abs(vertical) > 0.2) or (
        abs(align) > 0.5 and np.sign(align) != np.sign(score))
    confident = ink_frac >= MIN_INK_FRAC and abs(score) >= HIGH_SCORE and not disagree
    return OrientationResult(0 if score >= 0 else 180, bool(confident), float(score),
                             float(vertical), float(align), float(gap), float(ink_frac))


def detect_orientation(img: Image.Image) -> OrientationResult:
    """Clockwise rotation (0/90/180/270) that makes a scanned sheet upright."""
    gray = np.asarray(img.convert("L"))
    h, w = gray.shape
    if w <= h:
        return _upright_score(gray)
    # landscape render of a portrait sheet: turn it 90 cw, then decide 0 vs 180 on top of that
    turned = np.rot90(gray, k=-1)  # numpy k=-1 rotates clockwise
    r = _upright_score(turned)
    r.rotation = (90 + r.rotation) % 360
    return r


# ------------------------------------------------------------------ public API

def ingest_pdf(pdf_path: str | Path, out_dir: str | Path, pages_per_student: int = 1,
               dpi: int = 200,
               on_page: Callable[[int, int], None] | None = None) -> list[SheetImages]:
    """Render every PDF page to an upright PNG in out_dir/pages/ and group pages per student.

    on_page(done, total), if given, is called with done=0 before the first page and
    after each rendered page (progress reporting)."""
    if pages_per_student < 1:
        raise ValueError("pages_per_student must be >= 1")
    pages_dir = Path(out_dir) / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)

    pages: list[PageImage] = []
    with pymupdf.open(str(pdf_path)) as doc:
        total = len(doc)
        if on_page:
            on_page(0, total)
        for i, page in enumerate(doc):
            pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csRGB, alpha=False)
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            orient = detect_orientation(img)
            img = _rotate_cw(img, orient.rotation)
            path = pages_dir / f"page-{i:03d}.png"
            img.save(path)
            log.info("page %d: rotation=%d score=%.2f (vertical=%.2f align=%.2f gap=%.2f) %s",
                     i, orient.rotation, orient.score, orient.vertical, orient.align, orient.gap,
                     "high" if orient.confident else "LOW confidence")
            pages.append(PageImage(
                pdf_page=i, path=str(path), rotation=orient.rotation,
                rotation_confidence="high" if orient.confident else "low",
                width=img.width, height=img.height, ink=round(orient.ink_frac, 6),
            ))
            if on_page:
                on_page(i + 1, total)

    if len(pages) % pages_per_student:
        log.warning("%d pages is not a multiple of pages_per_student=%d; last sheet has %d page(s)",
                    len(pages), pages_per_student, len(pages) % pages_per_student)
    return [SheetImages(sheet_index=k, pages=pages[s:s + pages_per_student])
            for k, s in enumerate(range(0, len(pages), pages_per_student))]


def rotate_page_file(path: str | Path, degrees: int) -> None:
    """Rotate an already-ingested page PNG in place by `degrees` clockwise (manual fix from the dashboard)."""
    with Image.open(path) as im:
        im.load()
        out = _rotate_cw(im, degrees)
        if out is im:
            return
    out.save(path)
