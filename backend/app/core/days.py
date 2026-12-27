"""날짜로 고르는 기간. 두 날짜를 모두 포함한다."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, tzinfo
from typing import Any

from sqlalchemy import ColumnElement


def between(column: Any, start: date | None, end: date | None, tz: tzinfo) -> list[Any]:
    conditions: list[ColumnElement[bool]] = []
    # 달력의 양 끝은 하루를 더하거나 시각대를 옮기면 범위를 벗어난다. 조건이 없는 것과 같다.
    if start and start > date.min:
        conditions.append(column >= datetime.combine(start, time.min, tz))
    if end and end < date.max:
        conditions.append(column < datetime.combine(end + timedelta(days=1), time.min, tz))
    return conditions
