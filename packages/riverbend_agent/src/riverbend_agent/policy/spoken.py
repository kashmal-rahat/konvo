"""Pure spoken wording, readbacks, outcomes, and voice identity helpers (zero ADK imports)."""

from __future__ import annotations

import itertools
import re
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from riverbend_agent.policy.dates import parse_iso_date
from riverbend_contracts import PendingActionType, normalize_confirmation_code

_WEEKDAY_FULL: dict[str, str] = {
    "Mon": "Monday",
    "Tue": "Tuesday",
    "Wed": "Wednesday",
    "Thu": "Thursday",
    "Fri": "Friday",
    "Sat": "Saturday",
    "Sun": "Sunday",
}

_MONTH_ABBR_FULL: dict[str, str] = {
    "Jan": "January",
    "Feb": "February",
    "Mar": "March",
    "Apr": "April",
    "May": "May",
    "Jun": "June",
    "Jul": "July",
    "Aug": "August",
    "Sep": "September",
    "Oct": "October",
    "Nov": "November",
    "Dec": "December",
}

_MONTH_NAMES: tuple[str, ...] = (
    "",
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)

_MONTH_NAME_TO_NUM: dict[str, int] = {name: idx for idx, name in enumerate(_MONTH_NAMES) if idx > 0}

_MONTH_ALT = (
    "january|jan|february|feb|march|mar|april|apr|may|june|jun|"
    "july|jul|august|aug|september|sept|sep|october|oct|november|nov|december|dec"
)

_TZ_SPOKEN: dict[str, str] = {
    "MST": "Mountain Time",
    "MDT": "Mountain Time",
}

_CLINIC_DATETIME_RE = re.compile(
    r"\b(Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+"
    r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+"
    r"(\d{1,2}),\s+(\d{4}),\s+"
    r"(\d{1,2}):(\d{2})\s+(AM|PM)"
    r"(?:\s+([A-Z]{2,5}))?\b"
)

_PATIENT_READBACK_DATE_RE = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|October|November|December)"
    r"\s+(\d{1,2}),\s+(\d{4})\b"
)

_CROCKFORD_SPOKEN: dict[str, str] = {
    "0": "zero",
    "1": "one",
    "2": "two",
    "3": "three",
    "4": "four",
    "5": "five",
    "6": "six",
    "7": "seven",
    "8": "eight",
    "9": "nine",
    "A": "Alpha",
    "B": "Bravo",
    "C": "Charlie",
    "D": "Delta",
    "E": "Echo",
    "F": "Foxtrot",
    "G": "Golf",
    "H": "Hotel",
    "J": "Juliet",
    "K": "Kilo",
    "M": "Mike",
    "N": "November",
    "P": "Papa",
    "Q": "Quebec",
    "R": "Romeo",
    "S": "Sierra",
    "T": "Tango",
    "V": "Victor",
    "W": "Whiskey",
    "X": "X-ray",
    "Y": "Yankee",
    "Z": "Zulu",
}

_SPELLED_LETTERS_RE = re.compile(r"(?<![A-Za-z'])([A-Za-z](?:[\s,.-]+[A-Za-z]){2,})(?![A-Za-z'])")

_DAY_WORDS: dict[str, int] = {
    "first": 1,
    "one": 1,
    "second": 2,
    "two": 2,
    "third": 3,
    "three": 3,
    "fourth": 4,
    "four": 4,
    "fifth": 5,
    "five": 5,
    "sixth": 6,
    "six": 6,
    "seventh": 7,
    "seven": 7,
    "eighth": 8,
    "eight": 8,
    "ninth": 9,
    "nine": 9,
    "tenth": 10,
    "ten": 10,
    "eleventh": 11,
    "eleven": 11,
    "twelfth": 12,
    "twelve": 12,
    "thirteenth": 13,
    "thirteen": 13,
    "fourteenth": 14,
    "fourteen": 14,
    "fifteenth": 15,
    "fifteen": 15,
    "sixteenth": 16,
    "sixteen": 16,
    "seventeenth": 17,
    "seventeen": 17,
    "eighteenth": 18,
    "eighteen": 18,
    "nineteenth": 19,
    "nineteen": 19,
    "twentieth": 20,
    "twenty": 20,
    "twenty-first": 21,
    "twenty first": 21,
    "twenty-one": 21,
    "twenty one": 21,
    "twenty-second": 22,
    "twenty second": 22,
    "twenty-two": 22,
    "twenty two": 22,
    "twenty-third": 23,
    "twenty third": 23,
    "twenty-three": 23,
    "twenty three": 23,
    "twenty-fourth": 24,
    "twenty fourth": 24,
    "twenty-four": 24,
    "twenty four": 24,
    "twenty-fifth": 25,
    "twenty fifth": 25,
    "twenty-five": 25,
    "twenty five": 25,
    "twenty-sixth": 26,
    "twenty sixth": 26,
    "twenty-six": 26,
    "twenty six": 26,
    "twenty-seventh": 27,
    "twenty seventh": 27,
    "twenty-seven": 27,
    "twenty seven": 27,
    "twenty-eighth": 28,
    "twenty eighth": 28,
    "twenty-eight": 28,
    "twenty eight": 28,
    "twenty-ninth": 29,
    "twenty ninth": 29,
    "twenty-nine": 29,
    "twenty nine": 29,
    "thirtieth": 30,
    "thirty": 30,
    "thirty-first": 31,
    "thirty first": 31,
    "thirty-one": 31,
    "thirty one": 31,
}

_DAY_WORD_ALT = "|".join(re.escape(word) for word in sorted(_DAY_WORDS, key=len, reverse=True))

_THE_ORDINAL_RE = re.compile(r"\bthe\s+(\d{1,2}(?:st|nd|rd|th))\b", re.IGNORECASE)
_MONTH_DAY_WORD_RE = re.compile(
    rf"\b({_MONTH_ALT})\.?\s+(?:the\s+)?({_DAY_WORD_ALT})\b",
    re.IGNORECASE,
)
_DAY_WORD_MONTH_RE = re.compile(
    rf"\b(?:the\s+)?({_DAY_WORD_ALT})\s+(?:(of)\s+)?({_MONTH_ALT})\.?\b",
    re.IGNORECASE,
)
_MONTH_DAY_OF_YEAR_RE = re.compile(
    rf"\b({_MONTH_ALT})\.?\s+(\d{{1,2}}(?:st|nd|rd|th)?),?\s+of\s+(\d{{4}})\b",
    re.IGNORECASE,
)
_NUMBER_RUN_RE = re.compile(r"(?<![\d/:.-])\b\d+(?:\s+\d+)+\b(?![\d/:-]|\.\d)")
_APOSTROPHE_YEAR_RE = re.compile(
    rf"(\b(?:{_MONTH_ALT})\.?|\b\d{{1,2}}(?:st|nd|rd|th)?)(,?\s+)['\u2019](\d{{2}})\b",
    re.IGNORECASE,
)

_UNITS_WORDS: dict[str, int] = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
}
_TEENS_WORDS: dict[str, int] = {
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
}
_TENS_WORDS: dict[str, int] = {
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}

_UNIT_ALT = "|".join(_UNITS_WORDS)
_TEEN_ALT = "|".join(_TEENS_WORDS)
_TEN_ALT = "|".join(_TENS_WORDS)
_TWO_DIGIT_WORD_ALT = (
    rf"(?:oh|o)[\s-]+(?:{_UNIT_ALT})|"
    rf"(?:{_TEN_ALT})(?:[\s-]+(?:{_UNIT_ALT}))?|"
    rf"(?:{_TEEN_ALT})"
)
_SPOKEN_CENTURY_YEAR_RE = re.compile(
    rf"\b(nineteen|twenty)[\s-]+({_TWO_DIGIT_WORD_ALT})\b",
    re.IGNORECASE,
)
_SPOKEN_TWO_THOUSAND_RE = re.compile(
    rf"\btwo\s+thousand(?:\s+(?:and\s+)?({_TWO_DIGIT_WORD_ALT}|{_UNIT_ALT}))?\b",
    re.IGNORECASE,
)


def _ordinal(day: int) -> str:
    if 11 <= (day % 100) <= 13:
        return f"{day}th"
    suffix = {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suffix}"


def speak_date(value: date) -> str:
    """Format a calendar date for natural speech, e.g. 'October 22nd, 1946'."""
    return f"{_MONTH_NAMES[value.month]} {_ordinal(value.day)}, {value.year}"


def speak_times(text: str, *, today: date) -> str:
    """Rewrite every format_clinic_datetime timestamp in text into spoken form."""

    def _replace(match: re.Match[str]) -> str:
        weekday_abbr, month_abbr, day_s, year_s, hour_s, minute_s, meridiem, tz_abbr = (
            match.groups()
        )
        weekday = _WEEKDAY_FULL[weekday_abbr]
        month = _MONTH_ABBR_FULL[month_abbr]
        day_num = int(day_s)
        year_num = int(year_s)
        hour_num = int(hour_s)
        minute_num = int(minute_s)

        date_part = f"{weekday}, {month} {_ordinal(day_num)}"
        if year_num != today.year:
            date_part = f"{date_part}, {year_num}"
        time_part = (
            f"{hour_num} {meridiem}" if minute_num == 0 else f"{hour_num}:{minute_s} {meridiem}"
        )
        tz_text = _TZ_SPOKEN.get(tz_abbr, tz_abbr) if tz_abbr else ""
        tz_suffix = f" {tz_text}" if tz_text else ""
        return f"{date_part} at {time_part}{tz_suffix}"

    return _CLINIC_DATETIME_RE.sub(_replace, text)


def speak_code(code: str) -> str:
    """Format a confirmation code in groups of four using digits and NATO phonetic words."""
    normalized = normalize_confirmation_code(code)
    groups = [normalized[idx : idx + 4] for idx in range(0, len(normalized), 4)]
    return "; ".join(
        ", ".join(_CROCKFORD_SPOKEN.get(ch, ch) for ch in group) for group in groups if group
    )


def spell(word: str) -> str:
    """Spell a word aloud letter by letter, e.g. 'Ellis' -> 'E, L, L, I, S'."""
    return ", ".join(ch.upper() for ch in word if ch.isalpha())


def spelled_words(text: str) -> set[str]:
    """Return lowercased words spelled out as three or more separated single letters."""
    words: set[str] = set()
    for match in _SPELLED_LETTERS_RE.findall(text):
        letters = "".join(ch.lower() for ch in match if ch.isalpha())
        if len(letters) >= 3:
            words.add(letters)
    return words


def _rewrite_three_spaced_numbers(match: re.Match[str]) -> str:
    raw = match.group(0)
    parts = raw.split()
    if len(parts) != 3:
        return raw
    first, second, third = parts
    if not (1 <= len(first) <= 2 and 1 <= len(second) <= 2 and len(third) in (2, 4)):
        return raw
    a, b = int(first), int(second)
    if not (1 <= a <= 31 and 1 <= b <= 31 and (a <= 12 or b <= 12)):
        return raw
    return f"{first}/{second}/{third}"


def _parse_two_digit_word(raw: str) -> int | None:
    tokens = [tok for tok in re.split(r"[\s-]+", raw.strip().lower()) if tok]
    if not tokens:
        return None
    if len(tokens) == 1:
        tok = tokens[0]
        if tok in _UNITS_WORDS:
            return _UNITS_WORDS[tok]
        if tok in _TEENS_WORDS:
            return _TEENS_WORDS[tok]
        return _TENS_WORDS.get(tok)
    if len(tokens) == 2:
        first, second = tokens
        if first in ("oh", "o") and second in _UNITS_WORDS:
            return _UNITS_WORDS[second]
        if first in _TENS_WORDS and second in _UNITS_WORDS:
            return _TENS_WORDS[first] + _UNITS_WORDS[second]
    return None


def _expand_apostrophe_years(text: str) -> list[str]:
    if not _APOSTROPHE_YEAR_RE.search(text):
        return [text]
    return [_APOSTROPHE_YEAR_RE.sub(rf"\g<1>\g<2>{century}\g<3>", text) for century in ("19", "20")]


def _replace_century_year(match: re.Match[str]) -> str:
    century_word, tail = match.groups()
    remainder = _parse_two_digit_word(tail)
    if remainder is None:
        return match.group(0)
    base = 1900 if century_word.lower() == "nineteen" else 2000
    return str(base + remainder)


def _replace_two_thousand_year(match: re.Match[str]) -> str:
    tail = match.group(1)
    if not tail:
        return "2000"
    remainder = _parse_two_digit_word(tail)
    return str(2000 + remainder) if remainder is not None else match.group(0)


def _rewrite_spoken_dates(text: str) -> list[str]:
    rewritten = _THE_ORDINAL_RE.sub(r"\1", text)
    rewritten = _MONTH_DAY_WORD_RE.sub(
        lambda m: f"{m.group(1)} {_DAY_WORDS[m.group(2).lower()]}",
        rewritten,
    )
    rewritten = _DAY_WORD_MONTH_RE.sub(
        lambda m: (
            f"{_DAY_WORDS[m.group(1).lower()]} of {m.group(3)}"
            if m.group(2)
            else f"{_DAY_WORDS[m.group(1).lower()]} {m.group(3)}"
        ),
        rewritten,
    )
    rewritten = _MONTH_DAY_OF_YEAR_RE.sub(r"\1 \2 \3", rewritten)
    rewritten = _SPOKEN_CENTURY_YEAR_RE.sub(_replace_century_year, rewritten)
    rewritten = _SPOKEN_TWO_THOUSAND_RE.sub(_replace_two_thousand_year, rewritten)
    rewritten = _NUMBER_RUN_RE.sub(_rewrite_three_spaced_numbers, rewritten)
    return _expand_apostrophe_years(rewritten)


def _prepare_identity_texts(text: str) -> list[str]:
    variants = _rewrite_spoken_dates(text)
    spelled = spelled_words(text)
    if not spelled:
        return variants
    suffix = " ".join(sorted(spelled))
    return [f"{variant} {suffix}" for variant in variants]


def identity_texts(texts: Sequence[str]) -> list[str]:
    """Prepare caller transcripts for check_identity_from_patient without inventing data."""
    candidates: list[str] = list(texts)
    for first, second in itertools.pairwise(texts):
        joined = f"{first.rstrip(' \t\r\n.,!?;:')} {second.lstrip()}".strip()
        if joined:
            candidates.append(joined)
    return [item for candidate in candidates for item in _prepare_identity_texts(candidate)]


def _speak_patient_readback(patient_readback: str) -> str:
    def _replace_date(match: re.Match[str]) -> str:
        month_name, day_s, year_s = match.groups()
        try:
            parsed = date(int(year_s), _MONTH_NAME_TO_NUM[month_name], int(day_s))
        except ValueError:
            return match.group(0)
        return speak_date(parsed)

    return _PATIENT_READBACK_DATE_RE.sub(_replace_date, patient_readback.strip()).rstrip(".")


def action_readback(result: Mapping[str, Any], *, today: date) -> str:
    """Build the spoken readback for any propose_* tool result."""
    raw_readback = str(result.get("readback", "")).strip()
    parts = [speak_times(raw_readback, today=today)]

    patient_rb = result.get("patient_readback")
    if isinstance(patient_rb, str) and patient_rb.strip():
        parts.append(f"For {_speak_patient_readback(patient_rb)}.")

    advisory = result.get("advisory_note")
    if isinstance(advisory, str) and advisory.strip():
        parts.append(advisory.strip())

    parts.append("Is that right, yes or no?")
    return " ".join(parts)


def lookup_readback(
    *,
    code: str | None = None,
    name: str | None = None,
    dob: date | str | None = None,
    caller_texts: Sequence[str] = (),
) -> str:
    """Build the spoken confirmation readback before calling verify_patient."""
    if code is not None and code.strip():
        return f"I have code {speak_code(code)}. Is that right, yes or no?"

    parsed_dob = parse_iso_date(dob) if isinstance(dob, str) else dob
    cleaned_name = " ".join(name.split()) if name else ""
    if not cleaned_name or parsed_dob is None:
        msg = "lookup_readback requires either code or both name and dob."
        raise ValueError(msg)

    last_name = cleaned_name.split()[-1]
    folded_last = unicodedata.normalize("NFKD", last_name)
    last_norm = "".join(
        ch.lower() for ch in folded_last if not unicodedata.combining(ch) and ch.isalpha()
    )
    spelled = {word for text in caller_texts for word in spelled_words(text)}
    if last_norm and last_norm in spelled:
        return (
            f"I have {cleaned_name}, spelled {spell(last_name)}, "
            f"born {speak_date(parsed_dob)}. Is that right, yes or no?"
        )
    return f"I have {cleaned_name}, born {speak_date(parsed_dob)}. Is that right, yes or no?"


def outcome_text(result: Mapping[str, Any], *, today: date) -> str | None:
    """Build the spoken confirmation outcome for commit_pending_action, or None on errors."""
    status = result.get("status")
    if status == "unknown":
        return (
            "I sent that request, but I can't confirm yet that it went through. "
            "It won't be booked twice. Would you like me to check again?"
        )
    if status != "ok":
        return None

    action_type = str(result.get("action_type", ""))
    appt_key = (
        "new_appointment" if action_type == PendingActionType.REPLACE.value else "appointment"
    )
    appt = result.get(appt_key)
    if not isinstance(appt, Mapping):
        return None

    type_name = str(appt["type_name"])
    spoken_time = speak_times(str(appt["display_time"]), today=today)
    code_raw = str(result.get("confirmation_code") or appt.get("confirmation_code") or "")

    if action_type == PendingActionType.BOOK.value:
        return (
            f"You're booked: {type_name}, {spoken_time}. "
            f"Your confirmation code is {speak_code(code_raw)}. "
            "It's also on your screen. Can I help with anything else?"
        )
    if action_type == PendingActionType.RESCHEDULE.value:
        return (
            f"Your {type_name} is now {spoken_time}. "
            f"Your confirmation code stays the same: {speak_code(code_raw)}. "
            "Can I help with anything else?"
        )
    if action_type == PendingActionType.CANCEL.value:
        return f"Your {type_name} on {spoken_time} is cancelled. Can I help with anything else?"
    if action_type == PendingActionType.CONFIRM.value:
        return (
            f"Thank you. You're confirmed for your {type_name} on {spoken_time}. "
            "Can I help with anything else?"
        )
    if action_type == PendingActionType.REPLACE.value:
        return (
            f"Your old appointment is cancelled, and you're booked for {type_name}, "
            f"{spoken_time}. Your new confirmation code is {speak_code(code_raw)}. "
            "It's also on your screen. Can I help with anything else?"
        )
    return None
