import io
import json
import logging
from pathlib import Path

import numpy as np
import pymupdf
import pytest
from PIL import Image, ImageDraw, ImageFont

from autograde.ingest import detect_orientation, ingest_pdf, rotate_page_file

ROOT = Path(__file__).resolve().parent.parent
SAMPLE_PDF = ROOT / "data" / "sample" / "quiz.pdf"
SAMPLE_GT = ROOT / "data" / "sample" / "ground_truth.json"

A4_PX = (827, 1169)  # A4 at 100 dpi


def make_sheet(seed: int = 0, header_right: bool = False, full_page: bool = False,
               edge_line: bool = True) -> Image.Image:
    """Synthetic upright quiz sheet: ID/name near the top, numbered left-aligned answers below."""
    rng = np.random.default_rng(seed)
    w, h = A4_PX
    img = Image.new("RGB", (w, h), "white")
    d = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=28)
    hx = int(w * 0.55) if header_right else int(w * 0.08)
    d.text((hx, int(h * 0.05)), f"2026-{rng.integers(10000, 99999)}  Kim", fill=(40, 40, 40), font=font)
    words = ["asynchronously", "control flow", "tag", "(2)", "integrity", "result", "1"]
    n = 22 if full_page else 4
    y = int(h * 0.12)
    for q in range(1, n + 1):
        ans = " ".join(rng.choice(words, size=rng.integers(1, 4)))
        d.text((int(w * 0.08), y), f"{q}. {ans}", fill=(30, 30, 30), font=font)
        y += int(h * (0.038 if full_page else 0.06))
    if edge_line:  # scanner artifact: dark line along the bottom edge
        d.rectangle([0, h - 6, w, h - 2], fill=(0, 0, 0))
    for _ in range(15):  # dust specks
        x, yy = rng.integers(0, w), rng.integers(0, h)
        d.point((int(x), int(yy)), fill=(90, 90, 90))
    return img


def build_pdf(path: Path, images: list[Image.Image]) -> None:
    doc = pymupdf.open()
    for im in images:
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        page = doc.new_page(width=595, height=842)  # A4 in points
        if im.width > im.height:
            page.set_mediabox(pymupdf.Rect(0, 0, 842, 595))
        page.insert_image(page.rect, stream=buf.getvalue())
    doc.save(str(path))
    doc.close()


# ------------------------------------------------------------------ orientation on images

@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize("header_right", [False, True])
def test_detect_upright_and_flipped(seed, header_right):
    im = make_sheet(seed, header_right=header_right)
    up = detect_orientation(im)
    assert up.rotation == 0 and up.confident
    down = detect_orientation(im.rotate(180))
    assert down.rotation == 180 and down.confident


def test_full_page_uses_secondary_signals():
    # writing covers the whole page, so ink balance alone is weak; alignment/gap must decide
    im = make_sheet(7, full_page=True)
    up, down = detect_orientation(im), detect_orientation(im.rotate(180))
    assert up.rotation == 0 and down.rotation == 180
    assert not up.confident and not down.confident  # signals disagree -> flagged for review


def test_edge_line_on_top_is_ignored():
    im = make_sheet(3).rotate(180)  # writing at bottom, artifact line now at top
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, im.width, 20], fill=(0, 0, 0))  # thick line wider than the margin
    assert detect_orientation(im).rotation == 180


def test_blank_page_is_low_confidence():
    im = Image.new("RGB", A4_PX, "white")
    r = detect_orientation(im)
    assert r.rotation == 0 and not r.confident


@pytest.mark.parametrize("cw", [90, 270])
def test_detect_sideways(cw):
    im = make_sheet(1)
    sideways = im.rotate(cw, expand=True)  # PIL rotates counterclockwise, so this needs cw to undo
    assert detect_orientation(sideways).rotation == cw


# ------------------------------------------------------------------ ingest_pdf

def _ink_top_fraction(path: str) -> float:
    a = np.asarray(Image.open(path).convert("L"))
    h, w = a.shape
    a = a[int(h * 0.03):h - int(h * 0.03), int(w * 0.03):w - int(w * 0.03)]
    ink = a < 180
    return ink[: ink.shape[0] // 2].sum() / max(1, ink.sum())


def test_ingest_single_pages(tmp_path):
    sheets_up = [make_sheet(s) for s in range(4)]
    flips = [False, True, True, False]
    pdf = tmp_path / "quiz.pdf"
    build_pdf(pdf, [im.rotate(180) if f else im for im, f in zip(sheets_up, flips)])

    out = tmp_path / "out"
    sheets = ingest_pdf(pdf, out, dpi=100)
    assert [s.sheet_index for s in sheets] == [0, 1, 2, 3]
    for s, f in zip(sheets, flips):
        assert len(s.pages) == 1
        p = s.pages[0]
        assert p.rotation == (180 if f else 0)
        assert p.rotation_confidence == "high"
        assert Path(p.path) == out / "pages" / f"page-{p.pdf_page:03d}.png"
        assert Path(p.path).exists()
        with Image.open(p.path) as im:
            assert (im.width, im.height) == (p.width, p.height)
        assert p.height > p.width
        assert _ink_top_fraction(p.path) > 0.9  # saved image is upright


def test_ingest_dpi(tmp_path):
    pdf = tmp_path / "q.pdf"
    build_pdf(pdf, [make_sheet(0)])
    p = ingest_pdf(pdf, tmp_path / "o", dpi=72)[0].pages[0]
    assert abs(p.width - 595) <= 1 and abs(p.height - 842) <= 1


def test_ingest_grouping(tmp_path):
    pdf = tmp_path / "exam.pdf"
    build_pdf(pdf, [make_sheet(s) for s in range(6)])
    sheets = ingest_pdf(pdf, tmp_path / "out", pages_per_student=2, dpi=72)
    assert len(sheets) == 3
    assert [[p.pdf_page for p in s.pages] for s in sheets] == [[0, 1], [2, 3], [4, 5]]


def test_ingest_grouping_leftover_warns(tmp_path, caplog):
    pdf = tmp_path / "exam.pdf"
    build_pdf(pdf, [make_sheet(s) for s in range(5)])
    with caplog.at_level(logging.WARNING, logger="autograde.ingest"):
        sheets = ingest_pdf(pdf, tmp_path / "out", pages_per_student=2, dpi=72)
    assert [[p.pdf_page for p in s.pages] for s in sheets] == [[0, 1], [2, 3], [4]]
    assert any("not a multiple" in r.message for r in caplog.records)


def test_ingest_landscape_page(tmp_path):
    pdf = tmp_path / "side.pdf"
    build_pdf(pdf, [make_sheet(2).rotate(90, expand=True)])  # turned 90 ccw
    p = ingest_pdf(pdf, tmp_path / "out", dpi=72)[0].pages[0]
    assert p.rotation == 90
    assert p.height > p.width
    assert _ink_top_fraction(p.path) > 0.9


# ------------------------------------------------------------------ rotate_page_file

def test_rotate_page_file(tmp_path):
    path = tmp_path / "p.png"
    im = Image.new("RGB", (40, 20), "white")
    im.putpixel((0, 0), (255, 0, 0))  # red marker at top-left
    im.save(path)

    rotate_page_file(path, 90)  # clockwise: top-left -> top-right
    with Image.open(path) as r:
        assert r.size == (20, 40)
        assert r.getpixel((19, 0)) == (255, 0, 0)

    rotate_page_file(path, 180)  # now top-right -> bottom-left
    with Image.open(path) as r:
        assert r.getpixel((0, 39)) == (255, 0, 0)

    rotate_page_file(path, -90)  # same as 270 cw (90 ccw): bottom-left -> bottom-right
    with Image.open(path) as r:
        assert r.size == (40, 20)
        assert r.getpixel((39, 19)) == (255, 0, 0)

    rotate_page_file(path, 0)
    with pytest.raises(ValueError):
        rotate_page_file(path, 45)


# ------------------------------------------------------------------ real sample (not in git)

@pytest.mark.skipif(not (SAMPLE_PDF.exists() and SAMPLE_GT.exists()),
                    reason="data/sample (real student scans) not present")
def test_real_sample_rotations(tmp_path):
    gt = [s["rotation"] for s in json.loads(SAMPLE_GT.read_text())["sheets"]]
    sheets = ingest_pdf(SAMPLE_PDF, tmp_path, pages_per_student=1, dpi=100)
    assert len(sheets) == len(gt) == 9
    assert [s.pages[0].rotation for s in sheets] == gt
    assert all(s.pages[0].rotation_confidence == "high" for s in sheets)
