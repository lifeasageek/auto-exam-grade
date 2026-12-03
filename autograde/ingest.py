"""PDF -> upright page images, grouped into one SheetImages per student. (stub: owned by ingest agent)"""
from __future__ import annotations
from pathlib import Path
from .models import SheetImages


def ingest_pdf(pdf_path: str | Path, out_dir: str | Path, pages_per_student: int = 1,
               dpi: int = 200) -> list[SheetImages]:
    raise NotImplementedError


def rotate_page_file(path: str | Path, degrees: int) -> None:
    """Rotate an already-ingested page PNG in place by `degrees` clockwise (manual fix from the dashboard)."""
    raise NotImplementedError
