"""Structured parser for Japanese and Chinese business hours and Asia/Tokyo open-now evaluator."""

from __future__ import annotations

from datetime import datetime
import json
import re
from typing import Any
import unicodedata
from zoneinfo import ZoneInfo


SCHEMA_VERSION = 1
TOKYO_TZ = ZoneInfo("Asia/Tokyo")
ALL_WEEKDAYS: tuple[int, ...] = (0, 1, 2, 3, 4, 5, 6)
MINUTES_PER_DAY = 1440
MAX_INTERVAL_MINUTE = 2880

_JA_DAY_MAP: dict[str, int] = {
    "月": 0,
    "火": 1,
    "水": 2,
    "木": 3,
    "金": 4,
    "土": 5,
    "日": 6,
}

_ZH_DAY_MAP: dict[str, int] = {
    "一": 0,
    "二": 1,
    "三": 2,
    "四": 3,
    "五": 4,
    "六": 5,
    "日": 6,
    "天": 6,
}

_GROUP_DAY_MAP: dict[str, tuple[int, ...]] = {
    "平日": (0, 1, 2, 3, 4),
    "週末": (5, 6),
    "周末": (5, 6),
    "毎日": ALL_WEEKDAYS,
    "每日": ALL_WEEKDAYS,
    "全日": ALL_WEEKDAYS,
}

_RANGE_SEP_RE = re.compile(r"[〜～~–—−―－]")
_PROLONGED_RANGE_RE = re.compile(
    r"(?<=[0-9月火水木金土日祝])\s*ー\s*(?=[0-9翌月火水木金土日祝週周星期])"
)
_JI_TIME_FULL_RE = re.compile(r"(?<!\d)(\d{1,2})時(\d{2})分?")
_JI_TIME_HOUR_RE = re.compile(r"(?<!\d)(\d{1,2})時(?![\d間])")

_LO_MARKER_RE = re.compile(
    r"(?:(?<![A-Za-z])L\.?O\.?(?![A-Za-z])|ラストオーダー|最後點餐|最后点餐)", re.I
)
_PAREN_GROUP_RE = re.compile(r"\(([^()]*)\)")
_INLINE_LO_RE = re.compile(
    r"(?<![-~])(?:(?:料理|フード|お食事|食事|ドリンク|飲み物)[ \t]*)?"
    r"(?:(?<![A-Za-z])L\.?O\.?(?![A-Za-z])|ラストオーダー|最後點餐|最后点餐)[ \t]*:?[ \t]*"
    r"(?:(?:(?:料理|フード|お食事|食事|ドリンク|飲み物)[ \t]*)?"
    r"(?:翌(?:日|朝)?[ \t]*)?\d{1,2}:\d{2}(?![ \t]*-[ \t]*(?:翌(?:日|朝)?[ \t]*)?\d{1,2}:\d{2})"
    r"(?:[ \t]*[/,・][ \t]*|[ \t]+)?)*",
    re.I,
)
_RANGE_LO_LABEL_RE = re.compile(
    r"(?<=-[ \t])(?:(?:料理|フード|お食事|食事|ドリンク|飲み物)[ \t]*)?"
    r"(?:(?<![A-Za-z])L\.?O\.?(?![A-Za-z])|ラストオーダー|最後點餐|最后点餐)[ \t]*:?[ \t]*",
    re.I,
)
_RANGE_LO_LABEL_TIGHT_RE = re.compile(
    r"(?<=-)(?:(?:料理|フード|お食事|食事|ドリンク|飲み物)[ \t]*)?"
    r"(?:(?<![A-Za-z])L\.?O\.?(?![A-Za-z])|ラストオーダー|最後點餐|最后点餐)[ \t]*:?[ \t]*",
    re.I,
)

_TIME_RANGE_OR_24H_RE = re.compile(
    r"(?P<full24>24時間(?:営業)?)"
    r"|(?<!\d)(?P<oh>\d{1,2}):(?P<om>\d{2})\s*-\s*"
    r"(?P<next>翌(?:日|朝)?\s*)?(?P<ch>\d{1,2}):(?P<cm>\d{2})(?!\d)"
)

_ORDINAL_HOLIDAY_RE = re.compile(
    r"(?:第[1-5一二三四五](?:[・,、/第\s]*[1-5一二三四五])*|隔週)"
    r"\s*[月火水木金土日](?:曜日|曜)?"
)

_DAY_TOKEN_RE = re.compile(
    r"(?P<group>平日|週末|周末|毎日|每日|全日)"
    r"|(?P<holiday>国民の祝日|祝前日|祝後日|祝日|祭日|祝|祭)"
    r"|(?P<zh_pref>(?:星期|週|周|禮拜|礼拜)(?:一|二|三|四|五|六|日|天))"
    r"|(?P<ja_day>[月火水木金土日](?:曜日|曜)?)"
    r"|(?P<zh_bare>[一二三四五六天])"
    r"|(?P<range>-|至|到|から|ー)"
    r"|(?P<sep>[・,、/&＆\s]+|および|及び|と)"
)

_CLOSED_LABEL_PREFIX_RE = re.compile(
    r"(?:定休日|公休日|公休|店休日|店休|休業日)\s*(?::\s*|\s+)"
)
_CLOSED_TAIL_STOP_RE = re.compile(
    r"(?:/\s*)?(?:営業時間|ランチ|ディナー|日曜営業|24時間(?:営業)?|(?<!\d)\d{1,2}:\d{2}\s*-)"
)
_CLOSED_SUFFIX_RE = re.compile(
    r"(?P<colon>\s*:?\s*)(?P<marker>定休日|定休|休業日|休業|公休日|公休|店休日|店休|お休み|休み)"
    r"(?=$|[\s,、/・)\]}】])"
)
_STANDALONE_CLOSED_LABEL_RE = re.compile(
    r"^[\s\[\]【】()]*?(?:定休日|定休|休業日|休業|公休日|公休|店休日|店休|お休み|休み)[\s\[\]【】():]*$"
)
_CONDITIONAL_NOTE_RE = re.compile(
    r"\([^)]*(?:場合|営業|変更|振替|確認|SNS|HP|公式|問い合わせ|除く|以外)[^)]*\)"
)

_NO_HOLIDAY_RE = re.compile(r"(?:年中)?無休")
_IRREGULAR_HOLIDAY_RE = re.compile(r"不定(?:期)?休")
_SUNDAY_OPEN_RE = re.compile(r"日曜営業")
_SHIFT_LABEL_RE = re.compile(
    r"(?:営業時間|ランチ|ディナー|モーニング|ブレックファースト|朝食|昼食|夕食|昼|夜|午前|午後|通常|通常営業|Lunch|Dinner|Morning|Open)\s*:?",
    re.I,
)


def _empty_schedule() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "has_hours": False,
        "weekdays": {str(day): [] for day in ALL_WEEKDAYS},
        "closed_weekdays": [],
        "irregular_holiday": False,
        "sunday_open_hint": False,
    }


def _normalize_text(raw_text: str) -> str:
    text = unicodedata.normalize("NFKC", raw_text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("、", ",")
    text = _JI_TIME_FULL_RE.sub(r"\1:\2", text)
    text = _JI_TIME_HOUR_RE.sub(r"\1:00", text)
    text = _RANGE_SEP_RE.sub("-", text)
    text = _PROLONGED_RANGE_RE.sub("-", text)
    return text


def _strip_last_order_paren(match: re.Match[str]) -> str:
    inner = match.group(1)
    lo_match = _LO_MARKER_RE.search(inner)
    if lo_match is None:
        return match.group(0)
    before_lo = inner[: lo_match.start()]
    if _TIME_RANGE_OR_24H_RE.search(before_lo):
        cleaned_before = re.sub(
            r"(?:料理|フード|お食事|食事|ドリンク|飲み物)\s*$", "", before_lo
        ).strip()
        return f"({cleaned_before})" if cleaned_before else " "
    return " "


def _strip_last_order(text: str) -> str:
    cleaned = _PAREN_GROUP_RE.sub(_strip_last_order_paren, text)
    cleaned = _RANGE_LO_LABEL_RE.sub("", cleaned)
    cleaned = _RANGE_LO_LABEL_TIGHT_RE.sub("", cleaned)
    cleaned = _INLINE_LO_RE.sub(" ", cleaned)
    return cleaned


def _strip_ordinal_holidays(text: str) -> tuple[str, bool]:
    stripped, count = _ORDINAL_HOLIDAY_RE.subn(" ", text)
    return stripped, count > 0


def _expand_day_range(start_day: int, end_day: int) -> list[int]:
    days: list[int] = []
    current = start_day
    while True:
        days.append(current)
        if current == end_day:
            break
        current = (current + 1) % 7
    return days


def _parse_day_expression(expr: str) -> list[int] | None:
    """Parse a weekday expression into sorted weekday ints (0=Mon..6=Sun).

    Returns ``[]`` for valid holiday-only or ordinal-only expressions so callers
    can distinguish them from unrelated text, and ``None`` for non-day text.
    """
    cleaned = expr.strip()
    while cleaned and cleaned[0] in "([【:・,/- ":
        cleaned = cleaned[1:].strip()
    while cleaned and cleaned[-1] in ")]】:・,/- ":
        cleaned = cleaned[:-1].strip()
    cleaned = re.sub(r"^(?:毎週|每周|每週)\s*", "", cleaned)
    if not cleaned:
        return None

    cleaned, had_ordinal = _strip_ordinal_holidays(cleaned)
    cleaned = cleaned.strip(" ・,/-:")
    if not cleaned:
        return [] if had_ordinal else None

    tokens: list[tuple[str, Any]] = []
    pos = 0
    zh_context = False
    while pos < len(cleaned):
        match = _DAY_TOKEN_RE.match(cleaned, pos)
        if not match:
            return None
        pos = match.end()
        kind = match.lastgroup
        value = match.group(0)
        if kind == "sep":
            continue
        if kind == "group":
            tokens.append(("group", _GROUP_DAY_MAP[value]))
            zh_context = False
        elif kind == "holiday":
            tokens.append(("holiday", ()))
        elif kind == "zh_pref":
            tokens.append(("day", _ZH_DAY_MAP[value[-1]]))
            zh_context = True
        elif kind == "ja_day":
            tokens.append(("day", _JA_DAY_MAP[value[0]]))
            if value[0] != "日":
                zh_context = False
        elif kind == "zh_bare":
            if not zh_context:
                return None
            tokens.append(("day", _ZH_DAY_MAP[value]))
        elif kind == "range":
            tokens.append(("range", None))

    if not tokens:
        return [] if had_ordinal else None

    result: set[int] = set()
    saw_day_or_holiday = had_ordinal
    idx = 0
    while idx < len(tokens):
        kind, payload = tokens[idx]
        if kind == "group":
            result.update(payload)
            saw_day_or_holiday = True
            idx += 1
        elif kind == "holiday":
            saw_day_or_holiday = True
            idx += 1
        elif kind == "day":
            saw_day_or_holiday = True
            if (
                idx + 2 < len(tokens)
                and tokens[idx + 1][0] == "range"
                and tokens[idx + 2][0] == "day"
            ):
                result.update(_expand_day_range(payload, tokens[idx + 2][1]))
                idx += 3
            elif (
                idx + 2 < len(tokens)
                and tokens[idx + 1][0] == "range"
                and tokens[idx + 2][0] == "holiday"
            ):
                result.add(payload)
                idx += 3
            else:
                result.add(payload)
                idx += 1
        else:
            return None

    return sorted(result) if saw_day_or_holiday else None


def _parse_closed_clause(clause: str) -> tuple[set[int], bool]:
    """Parse closed weekday indices and irregular_holiday flag from a closed-day clause."""
    irregular = bool(_IRREGULAR_HOLIDAY_RE.search(clause))
    cleaned = _CONDITIONAL_NOTE_RE.sub(" ", clause)
    cleaned = _NO_HOLIDAY_RE.sub(" ", cleaned)
    cleaned = _IRREGULAR_HOLIDAY_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\b(?:なし|無し|無)\b|なし|無し", " ", cleaned).strip()
    if not cleaned:
        return set(), irregular

    parsed = _parse_day_expression(cleaned)
    if parsed is not None:
        return set(parsed), irregular

    closed: set[int] = set()
    for part in re.split(r"[,/・\s]+", cleaned):
        part_days = _parse_day_expression(part)
        if part_days:
            closed.update(part_days)
    return closed, irregular


def _slice_closed_clause_end(tail: str, inside_paren: bool) -> int:
    end = len(tail)
    stop = _CLOSED_TAIL_STOP_RE.search(tail)
    if stop:
        end = min(end, stop.start())
    if inside_paren:
        depth = 1
        for idx, ch in enumerate(tail[:end]):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return idx
    return end


def _extract_labeled_closed_from_line(line: str) -> tuple[str, set[int], bool]:
    closed: set[int] = set()
    irregular = False
    out_parts: list[str] = []
    cursor = 0

    for match in _CLOSED_LABEL_PREFIX_RE.finditer(line):
        if match.start() < cursor:
            continue
        before_prefix = line[cursor : match.start()]
        inside_paren = before_prefix.rstrip().endswith("(")
        out_parts.append(before_prefix)
        tail = line[match.end() :]
        clause_end = _slice_closed_clause_end(tail, inside_paren)
        clause = tail[:clause_end]
        consumed_end = match.end() + clause_end
        if inside_paren and consumed_end < len(line) and line[consumed_end] == ")":
            if out_parts and out_parts[-1].rstrip().endswith("("):
                out_parts[-1] = out_parts[-1].rstrip()[:-1]
            consumed_end += 1
        clause_closed, clause_irregular = _parse_closed_clause(clause)
        closed.update(clause_closed)
        irregular = irregular or clause_irregular
        cursor = consumed_end

    out_parts.append(line[cursor:])
    return " ".join(part for part in out_parts if part).strip(), closed, irregular


def _extract_suffix_closed_from_line(line: str) -> tuple[str, set[int]]:
    closed: set[int] = set()
    working = line
    while True:
        matched_span: tuple[int, int] | None = None
        for match in _CLOSED_SUFFIX_RE.finditer(working):
            before = working[: match.start()]
            if not before.strip():
                continue
            candidate_starts = [0]
            for sep_match in re.finditer(r"[\s(\[【/,:]+", before):
                candidate_starts.append(sep_match.end())
            for start in candidate_starts:
                candidate = before[start:].strip()
                if not candidate:
                    continue
                parsed = _parse_day_expression(candidate)
                if parsed is not None:
                    closed.update(parsed)
                    matched_span = (start, match.end())
                    break
            if matched_span is not None:
                break
        if matched_span is None:
            break
        start, end = matched_span
        working = f"{working[:start]} {working[end:]}".strip()
    return working, closed


def _extract_markers_and_closed_days(
    text: str,
) -> tuple[list[str], set[int], bool, bool]:
    sunday_open_hint = bool(_SUNDAY_OPEN_RE.search(text))
    irregular_holiday = bool(_IRREGULAR_HOLIDAY_RE.search(text))

    working = _SUNDAY_OPEN_RE.sub(" ", text)
    working = _IRREGULAR_HOLIDAY_RE.sub(" ", working)
    working = _NO_HOLIDAY_RE.sub(" ", working)

    closed_weekdays: set[int] = set()
    cleaned_lines: list[str] = []
    for raw_line in working.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        line, labeled_closed, labeled_irregular = _extract_labeled_closed_from_line(line)
        closed_weekdays.update(labeled_closed)
        irregular_holiday = irregular_holiday or labeled_irregular

        if line and not _STANDALONE_CLOSED_LABEL_RE.match(line):
            line, suffix_closed = _extract_suffix_closed_from_line(line)
            closed_weekdays.update(suffix_closed)

        line = re.sub(r"\(\s*\)|\[\s*\]", " ", line).strip()
        if line:
            cleaned_lines.append(line)

    return cleaned_lines, closed_weekdays, irregular_holiday, sunday_open_hint


def _parse_time_interval(match: re.Match[str]) -> list[int] | None:
    if match.group("full24"):
        return [0, MINUTES_PER_DAY]

    open_h = int(match.group("oh"))
    open_m = int(match.group("om"))
    close_h = int(match.group("ch"))
    close_m = int(match.group("cm"))
    if open_m > 59 or close_m > 59 or open_h > 23 or close_h > 36:
        return None

    open_min = open_h * 60 + open_m
    close_min = close_h * 60 + close_m
    if match.group("next") and close_min < MINUTES_PER_DAY:
        close_min += MINUTES_PER_DAY
    if close_min <= open_min:
        close_min += MINUTES_PER_DAY
    if close_min - open_min > MINUTES_PER_DAY or close_min > MAX_INTERVAL_MINUTE:
        return None
    return [open_min, close_min]


def _clean_day_prefix(prefix: str) -> str:
    cleaned = _SHIFT_LABEL_RE.sub(" ", prefix)
    return cleaned.strip(" /|,;:・()[]【】")


def _merge_intervals(intervals: list[list[int]]) -> list[list[int]]:
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda pair: (pair[0], pair[1]))
    merged: list[list[int]] = [ordered[0][:]]
    for open_min, close_min in ordered[1:]:
        if open_min <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], close_min)
        else:
            merged.append([open_min, close_min])
    return merged


def parse_business_hours(raw_text: str | None) -> dict[str, Any]:
    """Parse Japanese/Chinese business hours text into a schema-v1 dict."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        return _empty_schedule()

    normalized = _normalize_text(raw_text)
    stripped = _strip_last_order(normalized)
    lines, closed_weekdays, irregular_holiday, sunday_open_hint = (
        _extract_markers_and_closed_days(stripped)
    )

    day_intervals: dict[int, list[list[int]]] = {day: [] for day in ALL_WEEKDAYS}
    active_days: list[int] | None = None
    active_days_used = False
    pending_closed_label = False

    for line in lines:
        if _STANDALONE_CLOSED_LABEL_RE.match(line):
            if active_days is not None and not active_days_used:
                closed_weekdays.update(active_days)
                active_days = None
            else:
                pending_closed_label = True
                active_days = None
            continue

        matches = list(_TIME_RANGE_OR_24H_RE.finditer(line))
        if not matches:
            candidate_days = _parse_day_expression(_clean_day_prefix(line))
            if candidate_days is not None:
                if pending_closed_label:
                    closed_weekdays.update(candidate_days)
                    pending_closed_label = False
                else:
                    active_days = candidate_days
                    active_days_used = False
            continue

        pending_closed_label = False
        line_had_explicit_days = False
        line_intervals: list[list[int]] = []
        cursor = 0
        for match in matches:
            prefix = _clean_day_prefix(line[cursor : match.start()])
            cursor = match.end()
            if prefix:
                prefix_days = _parse_day_expression(prefix)
                if prefix_days is not None:
                    active_days = prefix_days
                    active_days_used = False
                    line_had_explicit_days = True

            interval = _parse_time_interval(match)
            if interval is None:
                continue
            line_intervals.append(interval)
            if active_days is not None:
                for day in active_days:
                    day_intervals[day].append(interval)
                active_days_used = True

        if active_days is None and line_intervals:
            trailing = line[cursor:].strip()
            trailing_days = (
                _parse_day_expression(trailing)
                if trailing and not line_had_explicit_days
                else None
            )
            target_days = trailing_days if trailing_days is not None else list(ALL_WEEKDAYS)
            for day in target_days:
                for interval in line_intervals:
                    day_intervals[day].append(interval)

    for closed_day in closed_weekdays:
        day_intervals[closed_day] = []

    weekdays_out = {
        str(day): _merge_intervals(day_intervals[day]) for day in ALL_WEEKDAYS
    }
    has_hours = any(weekdays_out.values())
    return {
        "schema_version": SCHEMA_VERSION,
        "has_hours": has_hours,
        "weekdays": weekdays_out,
        "closed_weekdays": sorted(closed_weekdays),
        "irregular_holiday": irregular_holiday,
        "sunday_open_hint": sunday_open_hint,
    }


def serialize_business_hours(raw_text: str | None) -> str | None:
    """Serialize structured business hours to compact JSON, or None if unparseable."""
    parsed = parse_business_hours(raw_text)
    if not parsed["has_hours"] and not parsed["closed_weekdays"]:
        return None
    return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))


def _validate_schedule_dict(data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        return None
    weekdays_raw = data.get("weekdays")
    if not isinstance(weekdays_raw, dict):
        return None

    weekdays_clean: dict[str, list[list[int]]] = {}
    for day in ALL_WEEKDAYS:
        key = str(day)
        raw_list = weekdays_raw.get(key, [])
        if not isinstance(raw_list, list):
            return None
        parsed_pairs: list[list[int]] = []
        for item in raw_list:
            if (
                not isinstance(item, (list, tuple))
                or len(item) != 2
                or isinstance(item[0], bool)
                or isinstance(item[1], bool)
                or not isinstance(item[0], int)
                or not isinstance(item[1], int)
                or not (0 <= item[0] < item[1] <= MAX_INTERVAL_MINUTE)
            ):
                return None
            parsed_pairs.append([item[0], item[1]])
        weekdays_clean[key] = _merge_intervals(parsed_pairs)

    closed_raw = data.get("closed_weekdays", [])
    if not isinstance(closed_raw, list):
        return None
    closed_clean: set[int] = set()
    for day in closed_raw:
        if isinstance(day, bool) or not isinstance(day, int) or day not in ALL_WEEKDAYS:
            return None
        closed_clean.add(day)

    has_hours_raw = data.get("has_hours")
    if has_hours_raw is not None and not isinstance(has_hours_raw, bool):
        return None

    irregular_raw = data.get("irregular_holiday", False)
    sunday_hint_raw = data.get("sunday_open_hint", False)
    if not isinstance(irregular_raw, bool) or not isinstance(sunday_hint_raw, bool):
        return None

    return {
        "schema_version": SCHEMA_VERSION,
        "has_hours": any(weekdays_clean.values()),
        "weekdays": weekdays_clean,
        "closed_weekdays": sorted(closed_clean),
        "irregular_holiday": irregular_raw,
        "sunday_open_hint": sunday_hint_raw,
    }


def deserialize_business_hours(
    raw_json: str | None, fallback_text: str | None = None
) -> dict[str, Any]:
    """Safely deserialize stored business-hours JSON, falling back to raw text parsing."""
    if isinstance(raw_json, str) and raw_json.strip():
        try:
            loaded = json.loads(raw_json)
        except (ValueError, TypeError):
            loaded = None
        validated = _validate_schedule_dict(loaded)
        if validated is not None:
            return validated
    return parse_business_hours(fallback_text)


def _coerce_schedule(schedule_or_text: dict[str, Any] | str | None) -> dict[str, Any]:
    if schedule_or_text is None:
        return _empty_schedule()
    if isinstance(schedule_or_text, dict):
        validated = _validate_schedule_dict(schedule_or_text)
        return validated if validated is not None else _empty_schedule()
    if isinstance(schedule_or_text, str):
        stripped = schedule_or_text.strip()
        if stripped.startswith("{"):
            return deserialize_business_hours(stripped, fallback_text=schedule_or_text)
        return parse_business_hours(schedule_or_text)
    return _empty_schedule()


def _to_tokyo_datetime(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(TOKYO_TZ)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TOKYO_TZ)
    return dt.astimezone(TOKYO_TZ)


def _interval_contains(intervals: list[list[int]], minute: int) -> bool:
    return any(open_min <= minute < close_min for open_min, close_min in intervals)


def is_open_at(
    schedule_or_text: dict[str, Any] | str | None, dt: datetime | None = None
) -> bool | None:
    """Evaluate whether the schedule is open at ``dt`` in Asia/Tokyo.

    Checks both the current Tokyo weekday and yesterday's overnight spillover
    intervals, using half-open boundaries ``[open_min, close_min)``. Returns
    ``None`` when no structured operating hours exist.
    """
    schedule = _coerce_schedule(schedule_or_text)
    if not schedule["has_hours"]:
        return None

    tokyo_dt = _to_tokyo_datetime(dt)
    weekday = tokyo_dt.weekday()
    minute_of_day = tokyo_dt.hour * 60 + tokyo_dt.minute

    today_intervals = schedule["weekdays"][str(weekday)]
    if _interval_contains(today_intervals, minute_of_day):
        return True

    prev_weekday = (weekday - 1) % 7
    prev_intervals = schedule["weekdays"][str(prev_weekday)]
    return _interval_contains(prev_intervals, minute_of_day + MINUTES_PER_DAY)


def is_open_on_weekday(
    schedule_or_text: dict[str, Any] | str | None, weekday: int
) -> bool | None:
    """Return whether the business is open on ``weekday`` (0=Mon..6=Sun), or None if unknown."""
    if isinstance(weekday, bool) or not isinstance(weekday, int) or weekday not in ALL_WEEKDAYS:
        raise ValueError(f"weekday must be an integer in 0..6, got {weekday!r}")

    schedule = _coerce_schedule(schedule_or_text)
    if weekday in schedule["closed_weekdays"]:
        return False
    if schedule["has_hours"]:
        return bool(schedule["weekdays"][str(weekday)])
    return None


def is_open_on_sunday(schedule_or_text: dict[str, Any] | str | None) -> bool | None:
    """Shortcut for ``is_open_on_weekday(schedule_or_text, 6)``."""
    return is_open_on_weekday(schedule_or_text, 6)
