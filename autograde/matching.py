"""Assign sheets to roster students. (stub: owned by grading agent)"""
from __future__ import annotations
from .models import MatchResult, RosterEntry, SheetReading


def match_students(sheet_readings: list[list[SheetReading]],
                   roster: list[RosterEntry]) -> list[MatchResult]:
    """sheet_readings[i] = all readers' readings of sheet i. One-to-one assignment."""
    raise NotImplementedError
