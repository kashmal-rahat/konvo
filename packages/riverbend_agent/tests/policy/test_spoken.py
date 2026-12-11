"""Exact-text tests for spoken wording, fixed replies, voice messages, and identity_texts."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from riverbend_agent.policy.guards import check_identity_from_patient
from riverbend_agent.policy.spoken import (
    action_readback,
    identity_texts,
    lookup_readback,
    outcome_text,
    speak_code,
    speak_date,
    speak_times,
    spell,
    spelled_words,
)
from riverbend_agent.policy.voice_messages import (
    VOICE_EMERGENCY_MESSAGE,
    VOICE_OFF_TOPIC_MESSAGE,
    VOICE_REASK_MESSAGE,
    VOICE_STEP_LIMIT_MESSAGE,
    VOICE_TROUBLE_MESSAGE,
    VOICE_TURN_LIMIT_MESSAGE,
)
from riverbend_agent.tools._common import format_clinic_datetime

TODAY_2026 = date(2026, 12, 1)
DENVER = ZoneInfo("America/Denver")


# --- AC 5: exact-text tests for every wording function -------------------------------------


def test_speak_times_formats_same_year_minutes_other_year_midnight_noon_leap_and_dst() -> None:
    # Exact V2.1 example: zero minutes omitted, same year omitted
    assert (
        speak_times("Thu Dec 3, 2026, 10:00 AM MST", today=TODAY_2026)
        == "Thursday, December 3rd at 10 AM Mountain Time"
    )
    # Non-zero minutes kept
    assert (
        speak_times("Thu Dec 3, 2026, 10:30 AM MST", today=TODAY_2026)
        == "Thursday, December 3rd at 10:30 AM Mountain Time"
    )
    # Year included when different from today.year
    assert (
        speak_times("Fri Jan 8, 2027, 1:15 PM MST", today=TODAY_2026)
        == "Friday, January 8th, 2027 at 1:15 PM Mountain Time"
    )
    # 12 AM, 12 PM, and 29 February (leap day)
    midnight_leap = format_clinic_datetime(datetime(2028, 2, 29, 0, 0, tzinfo=DENVER), DENVER)
    noon_leap = format_clinic_datetime(datetime(2028, 2, 29, 12, 0, tzinfo=DENVER), DENVER)
    assert (
        speak_times(midnight_leap, today=date(2028, 2, 1))
        == "Tuesday, February 29th at 12 AM Mountain Time"
    )
    assert (
        speak_times(noon_leap, today=date(2027, 12, 1))
        == "Tuesday, February 29th, 2028 at 12 PM Mountain Time"
    )
    # DST spring-forward (MDT) and fall-back (MST)
    spring_dst = format_clinic_datetime(datetime(2027, 3, 14, 9, 0, tzinfo=DENVER), DENVER)
    fall_dst = format_clinic_datetime(datetime(2027, 11, 7, 14, 45, tzinfo=DENVER), DENVER)
    assert (
        speak_times(spring_dst, today=date(2027, 3, 1))
        == "Sunday, March 14th at 9 AM Mountain Time"
    )
    assert (
        speak_times(fall_dst, today=date(2027, 11, 1))
        == "Sunday, November 7th at 2:45 PM Mountain Time"
    )
    # Multiple times in one string, and never any A.M./P.M. full stops
    multi = speak_times(
        "Reschedule Follow-up Visit from Thu Dec 3, 2026, 10:00 AM MST "
        "to Mon Jan 4, 2027, 2:05 PM MST.",
        today=TODAY_2026,
    )
    assert multi == (
        "Reschedule Follow-up Visit from Thursday, December 3rd at 10 AM Mountain Time "
        "to Monday, January 4th, 2027 at 2:05 PM Mountain Time."
    )
    assert "A.M." not in multi
    assert "P.M." not in multi


@pytest.mark.parametrize(
    ("day_value", "expected"),
    [
        (date(1946, 10, 22), "October 22nd, 1946"),
        (date(1990, 5, 1), "May 1st, 1990"),
        (date(1988, 4, 11), "April 11th, 1988"),
        (date(1988, 4, 12), "April 12th, 1988"),
        (date(1988, 4, 13), "April 13th, 1988"),
        (date(1988, 4, 21), "April 21st, 1988"),
        (date(1988, 4, 23), "April 23rd, 1988"),
        (date(1988, 1, 31), "January 31st, 1988"),
        (date(2000, 2, 29), "February 29th, 2000"),
    ],
)
def test_speak_date_exact(day_value: date, expected: str) -> None:
    assert speak_date(day_value) == expected


def test_speak_code_exact_and_every_crockford_character() -> None:
    assert speak_code("7KQ4M2XD") == "seven, Kilo, Quebec, four; Mike, two, X-ray, Delta"
    assert speak_code("7kq4-m2xd") == "seven, Kilo, Quebec, four; Mike, two, X-ray, Delta"

    # Every character of the 32-char Crockford Base32 alphabet: 0-9 A-H J K M N P-T V-Z
    expected_alphabet = {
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
    chars = list(expected_alphabet.keys())
    assert len(chars) == 32
    for idx in range(0, len(chars), 8):
        chunk = "".join(chars[idx : idx + 8])
        first_half = ", ".join(expected_alphabet[ch] for ch in chunk[:4])
        second_half = ", ".join(expected_alphabet[ch] for ch in chunk[4:])
        assert speak_code(chunk) == f"{first_half}; {second_half}"


def test_spell_and_spelled_words() -> None:
    assert spell("Ellis") == "E, L, L, I, S"
    assert spell("chen") == "C, H, E, N"

    assert spelled_words("E-L-L-I-S") == {"ellis"}
    assert spelled_words("E L L I S") == {"ellis"}
    assert spelled_words("E, L, L, I, S") == {"ellis"}
    assert spelled_words("Ellis, E-L-L-I-S, October the 22nd, 1946") == {"ellis"}
    assert spelled_words("My name is C-H-E-N and E, L, L, I, S.") == {"chen", "ellis"}
    # Fewer than 3 single letters are ignored
    assert spelled_words("A B") == set()
    assert spelled_words("10 A.M.") == set()
    assert spelled_words("I am booking a visit") == set()


def test_action_readback_exact_for_all_proposal_types() -> None:
    booking_result = {
        "status": "pending_confirmation",
        "pending_action_id": "pa-1",
        "action_type": "book",
        "readback": "Book Follow-up Visit on Thu Dec 3, 2026, 10:00 AM MST.",
        "patient_readback": "Alex Chen, born April 12, 1988",
        "advisory_note": None,
    }
    assert action_readback(booking_result, today=TODAY_2026) == (
        "Book Follow-up Visit on Thursday, December 3rd at 10 AM Mountain Time. "
        "For Alex Chen, born April 12th, 1988. Is that right, yes or no?"
    )

    reschedule_result = {
        "status": "pending_confirmation",
        "pending_action_id": "pa-2",
        "action_type": "reschedule",
        "readback": (
            "Reschedule Follow-up Visit from Thu Dec 3, 2026, 10:00 AM MST "
            "to Fri Dec 4, 2026, 2:30 PM MST (keeping your existing confirmation code)."
        ),
        "advisory_note": "Please cancel or reschedule at least 24 hours before your appointment.",
    }
    assert action_readback(reschedule_result, today=TODAY_2026) == (
        "Reschedule Follow-up Visit from Thursday, December 3rd at 10 AM Mountain Time "
        "to Friday, December 4th at 2:30 PM Mountain Time "
        "(keeping your existing confirmation code). "
        "Please cancel or reschedule at least 24 hours before your appointment. "
        "Is that right, yes or no?"
    )

    cancel_result = {
        "status": "pending_confirmation",
        "pending_action_id": "pa-3",
        "action_type": "cancel",
        "readback": "Cancel Lab Work on Thu Dec 3, 2026, 10:00 AM MST.",
        "advisory_note": None,
    }
    assert action_readback(cancel_result, today=TODAY_2026) == (
        "Cancel Lab Work on Thursday, December 3rd at 10 AM Mountain Time. "
        "Is that right, yes or no?"
    )

    confirm_result = {
        "status": "pending_confirmation",
        "pending_action_id": "pa-4",
        "action_type": "confirm",
        "readback": "Confirm attendance for Annual Physical on Thu Dec 3, 2026, 10:00 AM MST.",
        "advisory_note": None,
    }
    assert action_readback(confirm_result, today=TODAY_2026) == (
        "Confirm attendance for Annual Physical on Thursday, December 3rd at 10 AM Mountain Time. "
        "Is that right, yes or no?"
    )

    replace_result = {
        "status": "pending_confirmation",
        "pending_action_id": "pa-5",
        "action_type": "replace",
        "readback": (
            "Cancel your Follow-up Visit on Thu Dec 3, 2026, 10:00 AM MST and book a new "
            "Annual Physical on Fri Jan 8, 2027, 9:15 AM MST with a new confirmation code."
        ),
        "advisory_note": None,
    }
    assert action_readback(replace_result, today=TODAY_2026) == (
        "Cancel your Follow-up Visit on Thursday, December 3rd at 10 AM Mountain Time and book a "
        "new Annual Physical on Friday, January 8th, 2027 at 9:15 AM Mountain Time with a new "
        "confirmation code. Is that right, yes or no?"
    )


def test_lookup_readback_exact_for_name_spelled_name_and_code() -> None:
    assert (
        lookup_readback(name="Jordan Ellis", dob=date(1946, 10, 22))
        == "I have Jordan Ellis, born October 22nd, 1946. Is that right, yes or no?"
    )
    assert (
        lookup_readback(
            name="Jordan Ellis",
            dob=date(1946, 10, 22),
            caller_texts=["Jordan Ellis, E-L-L-I-S, October the 22nd, 1946"],
        )
        == "I have Jordan Ellis, spelled E, L, L, I, S, born October 22nd, 1946. "
        "Is that right, yes or no?"
    )
    assert (
        lookup_readback(
            name="José García",
            dob=date(1975, 3, 2),
            caller_texts=["My last name is G-A-R-C-I-A"],
        )
        == "I have José García, spelled G, A, R, C, Í, A, born March 2nd, 1975. "
        "Is that right, yes or no?"
    )
    assert (
        lookup_readback(code="7KQ4M2XD")
        == "I have code seven, Kilo, Quebec, four; Mike, two, X-ray, Delta. "
        "Is that right, yes or no?"
    )


def test_outcome_text_exact_for_all_results_and_none_for_errors() -> None:
    book = {
        "status": "ok",
        "action_type": "book",
        "confirmation_code": "7KQ4M2XD",
        "appointment": {
            "type_name": "Follow-up Visit",
            "display_time": "Thu Dec 3, 2026, 10:00 AM MST",
        },
    }
    assert outcome_text(book, today=TODAY_2026) == (
        "You're booked: Follow-up Visit, Thursday, December 3rd at 10 AM Mountain Time. "
        "Your confirmation code is seven, Kilo, Quebec, four; Mike, two, X-ray, Delta. "
        "It's also on your screen. Can I help with anything else?"
    )

    reschedule = {
        "status": "ok",
        "action_type": "reschedule",
        "confirmation_code": "7KQ4M2XD",
        "appointment": {
            "type_name": "Follow-up Visit",
            "display_time": "Fri Dec 4, 2026, 2:30 PM MST",
        },
    }
    assert outcome_text(reschedule, today=TODAY_2026) == (
        "Your Follow-up Visit is now Friday, December 4th at 2:30 PM Mountain Time. "
        "Your confirmation code stays the same: "
        "seven, Kilo, Quebec, four; Mike, two, X-ray, Delta. "
        "Can I help with anything else?"
    )

    cancel = {
        "status": "ok",
        "action_type": "cancel",
        "appointment": {
            "type_name": "Lab Work",
            "display_time": "Thu Dec 3, 2026, 10:00 AM MST",
        },
    }
    assert outcome_text(cancel, today=TODAY_2026) == (
        "Your Lab Work on Thursday, December 3rd at 10 AM Mountain Time is cancelled. "
        "Can I help with anything else?"
    )

    confirm = {
        "status": "ok",
        "action_type": "confirm",
        "appointment": {
            "type_name": "Annual Physical",
            "display_time": "Thu Dec 3, 2026, 10:00 AM MST",
        },
    }
    assert outcome_text(confirm, today=TODAY_2026) == (
        "Thank you. You're confirmed for your Annual Physical on Thursday, December 3rd "
        "at 10 AM Mountain Time. Can I help with anything else?"
    )

    replace = {
        "status": "ok",
        "action_type": "replace",
        "confirmation_code": "7KQ4M2XD",
        "new_appointment": {
            "type_name": "Annual Physical",
            "display_time": "Fri Jan 8, 2027, 9:15 AM MST",
        },
    }
    assert outcome_text(replace, today=TODAY_2026) == (
        "Your old appointment is cancelled, and you're booked for Annual Physical, "
        "Friday, January 8th, 2027 at 9:15 AM Mountain Time. "
        "Your new confirmation code is seven, Kilo, Quebec, four; Mike, two, X-ray, Delta. "
        "It's also on your screen. Can I help with anything else?"
    )

    unknown = {"status": "unknown", "action_type": "book", "code": "outcome_unknown"}
    assert outcome_text(unknown, today=TODAY_2026) == (
        "I sent that request, but I can't confirm yet that it went through. "
        "It won't be booked twice. Would you like me to check again?"
    )

    assert outcome_text({"status": "error", "code": "slot_unavailable"}, today=TODAY_2026) is None
    assert (
        outcome_text({"status": "blocked", "reason": "readback_required"}, today=TODAY_2026) is None
    )


def test_voice_messages_exact() -> None:
    assert VOICE_EMERGENCY_MESSAGE == (
        "If this is an emergency, call 911 now. If you are thinking about harming yourself, "
        "call or text 988 now. I'm an automated assistant and can't give emergency care."
    )
    assert VOICE_OFF_TOPIC_MESSAGE == (
        "I can only help with Riverbend appointments, insurance and clinic information. "
        "What would you like to do?"
    )
    assert VOICE_REASK_MESSAGE == "Please say yes or no."
    assert VOICE_TROUBLE_MESSAGE == "Sorry, I'm having trouble. Could you say that again?"
    assert (
        VOICE_STEP_LIMIT_MESSAGE
        == "Sorry, I couldn't finish that. Could you ask for one thing at a time?"
    )
    assert VOICE_TURN_LIMIT_MESSAGE == (
        "We've reached the limit for this call. Please type in the chat, or call the clinic. "
        "Goodbye."
    )


# --- AC 6: identity_texts with check_identity_from_patient ---------------------------------


@pytest.mark.parametrize(
    ("name", "dob", "turns"),
    [
        ("Jordan Ellis", "1946-10-22", ["Jordan Ellis, E-L-L-I-S, October the 22nd, 1946"]),
        ("Jordan Ellis", "1946-10-22", ["Jordan, E-L-L-I-S, October the 22nd, 1946"]),
        ("Jordan Ellis", "1946-10-22", ["Jordan Ellis, October twenty-second, 1946"]),
        ("Jordan Ellis", "1946-10-22", ["Jordan Ellis, October twenty second 1946"]),
        ("Alex Chen", "1988-04-05", ["Alex Chen, the fifth of April, 1988"]),
        ("Alex Chen", "1988-04-05", ["Alex Chen, April fifth 1988"]),
        ("Alex Chen", "1988-04-12", ["Alex Chen, April 12th of 1988"]),
        ("Alex Chen", "1988-04-12", ["Alex Chen, 04 12 1988"]),
        ("Alex Chen", "1988-04-12", ["Alex Chen, 4 12 88"]),
        ("Alex Chen", "1988-04-12", ["My name is Alex Chen. April 12th.", "1988."]),
        ("Jordan Ellis", "1946-10-22", ["Jordan Ellis, October the 22nd,", "1946."]),
    ],
)
def test_identity_texts_accepts_spoken_names_and_dates(
    name: str,
    dob: str,
    turns: list[str],
) -> None:
    prepared = identity_texts(turns)
    decision = check_identity_from_patient(
        patient_name=name,
        patient_dob=dob,
        patient_texts=prepared,
    )
    assert decision.allowed is True, f"Rejected {name} / {dob} from {turns} -> {prepared}"


@pytest.mark.parametrize(
    ("name", "dob", "turns"),
    [
        # Invented name
        ("Jane Doe", "1988-04-12", ["Alex Chen, April 12th of 1988"]),
        # Invented date
        ("Alex Chen", "1990-01-01", ["Alex Chen, April 12th of 1988"]),
        # Date with no year
        ("Alex Chen", "1988-04-12", ["Alex Chen, April 12th"]),
        ("Jordan Ellis", "1946-10-22", ["Jordan Ellis, October twenty-second"]),
        # Phone number that looks like a date
        ("Alex Chen", "2034-12-03", ["Alex Chen, 303 555 12 34"]),
        ("Alex Chen", "1988-04-12", ["Alex Chen, 303 04 12 88"]),
        # Time that looks like a date
        ("Alex Chen", "2030-04-12", ["Alex Chen, April 12 at 10 30"]),
        ("Alex Chen", "2010-04-12", ["Alex Chen, April 12 at 10 30"]),
    ],
)
def test_identity_texts_rejects_invented_incomplete_phone_and_time_inputs(
    name: str,
    dob: str,
    turns: list[str],
) -> None:
    prepared = identity_texts(turns)
    decision = check_identity_from_patient(
        patient_name=name,
        patient_dob=dob,
        patient_texts=prepared,
    )
    assert decision.allowed is False, f"Falsely accepted {name} / {dob} from {turns} -> {prepared}"


@pytest.mark.parametrize(
    ("dob", "turns"),
    [
        # All 10 real STT transcripts from Spike 6 Part E2
        ("1988-04-05", ["My name is Jordan Ellis.", "My date of birth is April 5th, 1988."]),
        ("1988-04-05", ["My name is Jordan Ellis.", "My date of birth is the fifth of April '88."]),
        ("1988-04-05", ["My name is Jordan Ellis.", "My date of birth is 4/5/88."]),
        (
            "1988-04-05",
            ["My name is Jordan Ellis.", "My date of birth is April 5th.", "nineteen eighty-eight"],
        ),
        (
            "1946-10-22",
            ["My name is Jordan Ellis.", "My date of birth is October the 22nd, 1946."],
        ),
        ("2000-01-01", ["My name is Jordan Ellis.", "My date of birth is January 1st, 2000."]),
        ("1999-12-31", ["My name is Jordan Ellis.", "My date of birth is 12/31/1999."]),
        ("1975-07-14", ["My name is Jordan Ellis.", "My date of birth is July 14th, 1975."]),
        (
            "1962-11-03",
            ["My name is Jordan Ellis.", "My date of birth is the third of November 1962."],
        ),
        ("1991-02-09", ["My name is Jordan Ellis.", "My date of birth is 02/09/1991."]),
        # Additional apostrophe-year and spoken-year variants
        ("2005-03-10", ["My name is Jordan Ellis.", "March 10th, '05."]),
        ("2000-01-01", ["My name is Jordan Ellis.", "January 1st.", "two thousand"]),
        ("2008-06-15", ["My name is Jordan Ellis.", "June 15th.", "twenty oh-eight"]),
        ("1909-07-04", ["My name is Jordan Ellis.", "July 4th.", "nineteen oh-nine"]),
    ],
)
def test_identity_texts_accepts_spike6_real_stt_dates(dob: str, turns: list[str]) -> None:
    prepared = identity_texts(turns)
    decision = check_identity_from_patient(
        patient_name="Jordan Ellis",
        patient_dob=dob,
        patient_texts=prepared,
    )
    assert decision.allowed is True, f"Rejected {dob} from {turns} -> {prepared}"


@pytest.mark.parametrize(
    ("dob", "turns"),
    [
        # Finding 6: apostrophe 2-digit years accept both 19yy and 20yy (e.g. born 1926-1930)
        ("1928-03-02", ["My name is Jordan Ellis.", "March 2nd, '28."]),
        ("2028-03-02", ["My name is Jordan Ellis.", "March 2nd, '28."]),
        ("1988-04-05", ["My name is Jordan Ellis.", "April 5th, '88."]),
        # Finding 7: spaced-number dates followed by sentence punctuation
        ("1988-04-05", ["My name is Jordan Ellis.", "My date of birth is 4 5 88."]),
        ("1999-12-31", ["My name is Jordan Ellis.", "My date of birth is 12 31 1999."]),
        ("1988-04-05", ["My name is Jordan Ellis.", "Is it 4 5 88?"]),
        ("1988-04-05", ["My name is Jordan Ellis.", "Born 4 5 88, yes."]),
    ],
)
def test_identity_texts_accepts_century_ambiguous_and_punctuated_dates(
    dob: str,
    turns: list[str],
) -> None:
    prepared = identity_texts(turns)
    decision = check_identity_from_patient(
        patient_name="Jordan Ellis",
        patient_dob=dob,
        patient_texts=prepared,
    )
    assert decision.allowed is True, f"Rejected {dob} from {turns} -> {prepared}"


@pytest.mark.parametrize(
    ("dob", "turns"),
    [
        # Finding 6: wrong apostrophe year is still rejected
        ("1988-04-05", ["My name is Jordan Ellis.", "April 5th, '87."]),
        # Finding 7: decimals and times are not turned into dates
        ("1988-04-05", ["My name is Jordan Ellis.", "Weight is 4 5 88.5"]),
        ("2030-04-05", ["My name is Jordan Ellis.", "Meet at 4 5:30"]),
    ],
)
def test_identity_texts_rejects_wrong_apostrophe_year_decimal_and_time(
    dob: str,
    turns: list[str],
) -> None:
    prepared = identity_texts(turns)
    decision = check_identity_from_patient(
        patient_name="Jordan Ellis",
        patient_dob=dob,
        patient_texts=prepared,
    )
    assert decision.allowed is False, f"Falsely accepted {dob} from {turns} -> {prepared}"
