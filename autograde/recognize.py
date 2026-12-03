"""Handwriting readers. A reader never sees the answer key. (stub: owned by recognition agent)"""
from __future__ import annotations
from typing import Protocol
from .models import ExamSpec, SheetImages, SheetReading


class Reader(Protocol):
    name: str
    def read(self, sheet: SheetImages, spec: ExamSpec) -> SheetReading: ...


def build_reader(spec_str: str) -> Reader:
    """'claude:claude-sonnet-5-5' | 'import:path/to/readings.json' -> Reader"""
    raise NotImplementedError
