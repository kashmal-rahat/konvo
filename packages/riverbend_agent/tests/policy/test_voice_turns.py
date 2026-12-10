"""Unit and property tests for pure voice turn rules, spoken-yes matching, and guards."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from riverbend_agent.pending import (
    PendingActionSealer,
    create_book_pending_action,
    create_cancel_pending_action,
)
from riverbend_agent.policy.dates import parse_iso_date
from riverbend_agent.policy.guards import (
    ConfirmationSignal,
    check_commit_allowed,
    check_lookup_allowed,
)
from riverbend_agent.policy.voice_turns import (
    ReadbackKind,
    ReadbackStatus,
    SpokenReply,
    TurnVerdict,
    VoiceTurnState,
    classify_spoken_reply,
    lookup_key,
)
from riverbend_contracts import AppointmentTypeId, Channel, PendingActionType

FROZEN_NOW = datetime(2026, 12, 1, 16, 0, tzinfo=UTC)
APPT_1 = UUID("01930000-0000-7000-8000-000000000101")
SEALER = PendingActionSealer("voice-turn-test-key-32-bytes-min!!")

YES_WORDS = ("yes", "yeah", "yep", "yup", "sure", "correct", "okay", "ok")
AGREEMENT_PHRASES = (
    "right",
    "that's right",
    "that is right",
    "that's correct",
    "that is correct",
    "it is",
    "that works",
    "works for me",
    "sounds good",
    "looks good",
    "perfect",
    "great",
    "absolutely",
    "definitely",
    "of course",
    "exactly",
    "go ahead",
    "do it",
    "do",
    "proceed",
    "confirm",
    "confirm it",
    "confirmed",
    "uh huh",
    "mm hmm",
    "mhm",
    "mm",
)
POLITE_PHRASES = ("thank you", "thanks", "please")
IGNORED_PHRASES = ("um", "uh", "oh", "and")


# --- AC 1: classify_spoken_reply -----------------------------------------------------------


@pytest.mark.parametrize("word", YES_WORDS)
def test_every_yes_word_alone_is_yes(word: str) -> None:
    assert classify_spoken_reply(word) is SpokenReply.YES
    assert classify_spoken_reply(f"  {word.upper()}!  ") is SpokenReply.YES
    assert classify_spoken_reply(f"{word}.") is SpokenReply.YES


@pytest.mark.parametrize("yes_word", YES_WORDS)
@pytest.mark.parametrize("agreement", AGREEMENT_PHRASES)
def test_every_yes_word_with_every_agreement_is_yes(yes_word: str, agreement: str) -> None:
    assert classify_spoken_reply(f"{yes_word}, {agreement}.") is SpokenReply.YES
    assert classify_spoken_reply(f"{agreement}, {yes_word}!") is SpokenReply.YES


@pytest.mark.parametrize("yes_word", YES_WORDS)
@pytest.mark.parametrize("polite", POLITE_PHRASES)
def test_every_yes_word_with_every_polite_phrase_is_yes(yes_word: str, polite: str) -> None:
    assert classify_spoken_reply(f"{yes_word}, {polite}.") is SpokenReply.YES
    assert classify_spoken_reply(f"{polite}, {yes_word}") is SpokenReply.YES


def test_spoken_reply_normalizes_curly_apostrophes_hyphens_and_ignored_fillers() -> None:
    assert classify_spoken_reply("Um, yes, that\u2019s right, thank you!") is SpokenReply.YES
    assert classify_spoken_reply("Oh, yeah, and that\u2018s correct.") is SpokenReply.YES
    assert classify_spoken_reply("Uh-huh.") is SpokenReply.UNCLEAR
    assert classify_spoken_reply("Mm-hmm.") is SpokenReply.UNCLEAR
    assert classify_spoken_reply("yes, please do, it is") is SpokenReply.YES


@pytest.mark.parametrize("agreement", AGREEMENT_PHRASES)
def test_agreement_without_yes_word_is_unclear(agreement: str) -> None:
    assert classify_spoken_reply(agreement) is SpokenReply.UNCLEAR
    assert classify_spoken_reply(f"um, {agreement}, please") is SpokenReply.UNCLEAR


@pytest.mark.parametrize("yes_word", YES_WORDS)
def test_yes_word_with_question_mark_is_unclear(yes_word: str) -> None:
    assert classify_spoken_reply(f"{yes_word}?") is SpokenReply.UNCLEAR
    assert classify_spoken_reply(f"{yes_word}, go ahead?") is SpokenReply.UNCLEAR


def test_action_phrases_match_only_their_own_action_type() -> None:
    mapping = {
        PendingActionType.BOOK: ("book it", "book that"),
        PendingActionType.CANCEL: ("cancel it", "cancel that"),
        PendingActionType.RESCHEDULE: ("reschedule it", "reschedule that"),
        PendingActionType.REPLACE: ("replace it", "replace that"),
    }
    for expected_action, phrases in mapping.items():
        for phrase in phrases:
            # With a yes word -> YES only for matching action_type, OTHER for all others + None
            assert (
                classify_spoken_reply(f"Yes, please {phrase}.", action_type=expected_action)
                is SpokenReply.YES
            )
            assert (
                classify_spoken_reply(f"Yes, please {phrase}.", action_type=None)
                is SpokenReply.OTHER
            )
            # Without a yes word -> UNCLEAR only for matching action_type, OTHER otherwise
            assert (
                classify_spoken_reply(f"Please {phrase}.", action_type=expected_action)
                is SpokenReply.UNCLEAR
            )
            assert classify_spoken_reply(f"Please {phrase}.", action_type=None) is SpokenReply.OTHER
            for other_action in PendingActionType:
                if other_action != expected_action:
                    assert (
                        classify_spoken_reply(f"Yes, please {phrase}.", action_type=other_action)
                        is SpokenReply.OTHER
                    )
                    assert (
                        classify_spoken_reply(phrase, action_type=other_action) is SpokenReply.OTHER
                    )


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "...",
        "?",
        "thanks",
        "thank you",
        "please",
        "please thank you",
        "um",
        "uh",
        "oh",
        "and",
        "um, thanks, please",
        "no",
        "nope",
        "nah",
        "yes, no",
        "no, yes",
        "yes, wait",
        "wait, yes",
        "yes, but make it three",
        "Yes. but make it three",
        "yes, actually",
        "yes, change it to Friday",
        "yes, Tuesday",
        "yes, December 3rd",
        "yes, at 3pm",
        "maybe",
        "I think so",
        "yes I guess",
        "sure, if Aetna is accepted",
        "yes unless morning is open",
        "correct, except the time",
        "okay, let me check",
        "yes, my name is Alex",
    ],
)
def test_adr012_rejections_and_non_confirmations_are_other(text: str) -> None:
    for action_type in (*PendingActionType, None):
        assert classify_spoken_reply(text, action_type=action_type) is SpokenReply.OTHER


_BLOCKED_WORDS = (
    "no",
    "wait",
    "but",
    "actually",
    "change",
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)


@settings(derandomize=True, max_examples=200)
@given(
    yes_word=st.sampled_from(YES_WORDS),
    blocked=st.sampled_from(_BLOCKED_WORDS),
    prefix=st.text(alphabet="abcdefghijklmnopqrstuvwxyz ,.!'", max_size=20),
    suffix=st.text(alphabet="abcdefghijklmnopqrstuvwxyz ,.!'", max_size=20),
    action_type=st.sampled_from((*PendingActionType, None)),
)
def test_hypothesis_yes_plus_blocked_word_is_never_yes(
    yes_word: str,
    blocked: str,
    prefix: str,
    suffix: str,
    action_type: PendingActionType | None,
) -> None:
    text = f"{yes_word} {prefix} {blocked} {suffix}"
    assert classify_spoken_reply(text, action_type=action_type) is not SpokenReply.YES


# --- AC 2: VoiceTurnState & lookup_key -----------------------------------------------------


def test_voice_turn_state_repr_hides_caller_text_and_readback_and_has_random_marker() -> None:
    t1 = VoiceTurnState()
    t2 = VoiceTurnState()
    assert t1.resume_marker != t2.resume_marker
    assert t1.resume_marker.startswith("[No words were heard. Finish or repeat your last reply.] ")
    suffix = t1.resume_marker.rsplit(" ", 1)[-1]
    assert len(suffix) == 16
    int(suffix, 16)  # valid hex

    t1.begin_turn("Jordan Ellis 1946-10-22", is_new=True)
    t1.offer_readback(ReadbackKind.LOOKUP, "jordan ellis|1946-10-22", "I have Jordan Ellis", 1)
    t1.set_outcome("Booked code 7KQ4M2XD", reply_id=2)
    text_repr = repr(t1)
    assert "Jordan" not in text_repr
    assert "1946-10-22" not in text_repr
    assert "7KQ4M2XD" not in text_repr


def test_voice_turn_state_no_readback_judging_has_no_effect() -> None:
    turn = VoiceTurnState()
    assert turn.begin_turn("yes", is_new=True) is TurnVerdict.CONTINUE
    assert turn.turn == 1
    assert turn.caller_text == "yes"
    assert turn.caller_texts == ["yes"]
    assert turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.NOT_HEARD

    assert turn.begin_turn("right", is_new=True) is TurnVerdict.CONTINUE
    assert turn.begin_turn("something else", is_new=True) is TurnVerdict.CONTINUE
    assert turn.turn == 3


def test_voice_turn_state_unplayed_readback_removed_and_late_mark_played_ignored() -> None:
    turn = VoiceTurnState()
    turn.begin_turn("book tuesday", is_new=True)
    turn.offer_readback(
        ReadbackKind.ACTION,
        "pa1",
        "Book Follow-up Visit on Thursday, December 3rd at 10 AM Mountain Time. "
        "Is that right, yes or no?",
        reply_id=2,
        action_type=PendingActionType.BOOK,
    )
    # Caller speaks yes BEFORE mark_played(2)
    assert turn.begin_turn("yes", is_new=True) is TurnVerdict.CONTINUE
    assert turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.NOT_HEARD
    # Remembered text is still available for re-reading
    assert turn.readback_text(ReadbackKind.ACTION, "pa1") is not None

    # Late mark_played for removed readback does nothing
    turn.mark_played(2)
    assert turn.begin_turn("yes", is_new=True) is TurnVerdict.CONTINUE
    assert turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.NOT_HEARD


def test_voice_turn_state_played_readback_yes_unclear_reask_and_rejected() -> None:
    turn = VoiceTurnState()
    turn.begin_turn("book tuesday", is_new=True)
    turn.offer_readback(
        ReadbackKind.ACTION,
        "pa1",
        "Book Visit. Is that right, yes or no?",
        reply_id=1,
        action_type=PendingActionType.BOOK,
    )
    # Wrong reply_id does not mark played
    turn.mark_played(99)
    turn.mark_played(1)

    # First UNCLEAR -> REASK, readback stays open
    assert turn.begin_turn("uh-huh", is_new=True) is TurnVerdict.REASK
    assert turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.NOT_HEARD

    # Second UNCLEAR after re-ask -> Rejected, CONTINUE
    assert turn.begin_turn("sounds good", is_new=True) is TurnVerdict.CONTINUE
    assert turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.REJECTED

    # Re-offering the same key clears its rejection
    turn.offer_readback(
        ReadbackKind.ACTION,
        "pa1",
        "Book Visit. Is that right, yes or no?",
        reply_id=3,
        action_type=PendingActionType.BOOK,
    )
    assert turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.NOT_HEARD
    turn.mark_played(3)

    # First UNCLEAR -> REASK, then next turn YES -> CONFIRMED
    assert turn.begin_turn("that works", is_new=True) is TurnVerdict.REASK
    assert turn.begin_turn("yes, please book it", is_new=True) is TurnVerdict.CONTINUE
    assert turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.CONFIRMED

    # consume_readback removes it
    turn.consume_readback()
    assert turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.NOT_HEARD
    # A grown turn after consume_readback cannot restore or re-confirm the consumed readback
    assert turn.begin_turn("yes, please book it", is_new=False) is TurnVerdict.CONTINUE
    assert turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.NOT_HEARD


def test_spoken_reply_handles_fullwidth_question_mark_and_very_long_input() -> None:
    assert classify_spoken_reply("yes\uff1f") is SpokenReply.UNCLEAR
    long_yes = " ".join(["yes"] * 1500)
    assert classify_spoken_reply(long_yes) is SpokenReply.YES
    assert classify_spoken_reply(f"{long_yes} no") is SpokenReply.OTHER


def test_voice_turn_state_played_readback_other_rejects() -> None:
    turn = VoiceTurnState()
    turn.begin_turn("book tuesday", is_new=True)
    turn.offer_readback(
        ReadbackKind.ACTION,
        "pa1",
        "Book Visit. Is that right, yes or no?",
        reply_id=1,
        action_type=PendingActionType.BOOK,
    )
    turn.mark_played(1)

    assert turn.begin_turn("no, make it three", is_new=True) is TurnVerdict.CONTINUE
    assert turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.REJECTED


def test_voice_turn_state_grown_turn_changes_yes_to_other_preserving_counts() -> None:
    turn = VoiceTurnState()
    turn.begin_turn("book tuesday", is_new=True)
    turn.offer_readback(
        ReadbackKind.ACTION,
        "pa1",
        "Book Visit. Is that right, yes or no?",
        reply_id=1,
        action_type=PendingActionType.BOOK,
    )
    turn.mark_played(1)

    assert turn.begin_turn("Yes.", is_new=True) is TurnVerdict.CONTINUE
    turn.llm_calls = 2
    assert turn.turn == 2
    assert turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.CONFIRMED

    # Same turn grows: "Yes. but make it three" -> OTHER -> REJECTED
    assert turn.begin_turn("Yes. but make it three", is_new=False) is TurnVerdict.CONTINUE
    assert turn.turn == 2
    assert turn.llm_calls == 2
    assert turn.caller_text == "Yes. but make it three"
    assert turn.caller_texts == ["book tuesday", "Yes. but make it three"]
    assert turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.REJECTED


def test_voice_turn_state_grown_turn_from_filler_to_yes_succeeds() -> None:
    turn = VoiceTurnState()
    turn.offer_readback(
        ReadbackKind.ACTION,
        "pa1",
        "Book Visit. Is that right, yes or no?",
        reply_id=1,
        action_type=PendingActionType.BOOK,
    )
    turn.mark_played(1)

    assert turn.begin_turn("uh", is_new=True) is TurnVerdict.CONTINUE
    assert turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.REJECTED

    assert turn.begin_turn("uh yes", is_new=False) is TurnVerdict.CONTINUE
    assert turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.CONFIRMED


def test_voice_turn_state_fail_turn_after_yes_other_consumed_and_spoke() -> None:
    # 1. After YES, not consumed, spoke=False -> repeating yes works (D10)
    t1 = VoiceTurnState()
    t1.offer_readback(
        ReadbackKind.ACTION,
        "pa1",
        "Book Visit. Is that right, yes or no?",
        reply_id=1,
        action_type=PendingActionType.BOOK,
    )
    t1.mark_played(1)
    assert t1.begin_turn("yes", is_new=True) is TurnVerdict.CONTINUE
    assert t1.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.CONFIRMED
    t1.fail_turn(spoke=False)
    # Not confirmed until caller repeats yes
    assert t1.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.NOT_HEARD
    assert t1.begin_turn("yes", is_new=True) is TurnVerdict.CONTINUE
    assert t1.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.CONFIRMED

    # 2. After OTHER -> removed; repeating yes does not confirm
    t2 = VoiceTurnState()
    t2.offer_readback(
        ReadbackKind.ACTION,
        "pa1",
        "Book Visit. Is that right, yes or no?",
        reply_id=1,
        action_type=PendingActionType.BOOK,
    )
    t2.mark_played(1)
    assert t2.begin_turn("no", is_new=True) is TurnVerdict.CONTINUE
    t2.fail_turn(spoke=False)
    assert t2.begin_turn("yes", is_new=True) is TurnVerdict.CONTINUE
    assert t2.readback_status(ReadbackKind.ACTION, "pa1") is not ReadbackStatus.CONFIRMED

    # 3. After YES with spoke=True -> removed; repeating yes is NOT_HEARD
    t3 = VoiceTurnState()
    t3.offer_readback(
        ReadbackKind.ACTION,
        "pa1",
        "Book Visit. Is that right, yes or no?",
        reply_id=1,
        action_type=PendingActionType.BOOK,
    )
    t3.mark_played(1)
    assert t3.begin_turn("yes", is_new=True) is TurnVerdict.CONTINUE
    t3.fail_turn(spoke=True)
    assert t3.begin_turn("yes", is_new=True) is TurnVerdict.CONTINUE
    assert t3.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.NOT_HEARD

    # 4. After YES when already consumed -> removed; repeating yes is NOT_HEARD
    t4 = VoiceTurnState()
    t4.offer_readback(
        ReadbackKind.ACTION,
        "pa1",
        "Book Visit. Is that right, yes or no?",
        reply_id=1,
        action_type=PendingActionType.BOOK,
    )
    t4.mark_played(1)
    assert t4.begin_turn("yes", is_new=True) is TurnVerdict.CONTINUE
    t4.consume_readback()
    t4.fail_turn(spoke=False)
    assert t4.begin_turn("yes", is_new=True) is TurnVerdict.CONTINUE
    assert t4.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.NOT_HEARD


def test_fail_turn_with_released_tool_call_blocks_repeated_yes_for_action_and_lookup() -> None:
    # Action readback: played -> "yes" -> fail_turn(spoke=True) -> "yes" -> NOT_HEARD
    action_turn = VoiceTurnState()
    action_turn.offer_readback(
        ReadbackKind.ACTION,
        "pa1",
        "Book Visit. Is that right, yes or no?",
        reply_id=1,
        action_type=PendingActionType.BOOK,
    )
    action_turn.mark_played(1)
    assert action_turn.begin_turn("yes", is_new=True) is TurnVerdict.CONTINUE
    assert action_turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.CONFIRMED
    action_turn.fail_turn(spoke=True)
    assert action_turn.begin_turn("yes", is_new=True) is TurnVerdict.CONTINUE
    assert action_turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.NOT_HEARD

    # Lookup readback: played -> "yes" -> fail_turn(spoke=True) -> "yes" -> NOT_HEARD and blocked
    lookup_turn = VoiceTurnState()
    key = lookup_key(name="Alex Chen", dob="1988-04-12")
    lookup_turn.offer_readback(
        ReadbackKind.LOOKUP,
        key,
        "I have Alex Chen, born April 12th, 1988. Is that right, yes or no?",
        reply_id=1,
    )
    lookup_turn.mark_played(1)
    assert lookup_turn.begin_turn("yes", is_new=True) is TurnVerdict.CONTINUE
    assert lookup_turn.readback_status(ReadbackKind.LOOKUP, key) is ReadbackStatus.CONFIRMED
    lookup_turn.fail_turn(spoke=True)
    assert lookup_turn.begin_turn("yes", is_new=True) is TurnVerdict.CONTINUE
    assert lookup_turn.readback_status(ReadbackKind.LOOKUP, key) is ReadbackStatus.NOT_HEARD
    decision = check_lookup_allowed(lookup_turn, code=None, name="Alex Chen", dob="1988-04-12")
    assert decision.allowed is False
    assert decision.reason == "lookup_readback_required"


def test_fail_turn_restore_accepts_only_plain_yes_and_rejects_unclear_without_reask() -> None:
    # Played readback -> "yes" -> fail_turn(spoke=False) -> "right" rejects without re-asking
    unclear_turn = VoiceTurnState()
    unclear_turn.offer_readback(
        ReadbackKind.ACTION,
        "pa1",
        "Book Visit. Is that right, yes or no?",
        reply_id=1,
        action_type=PendingActionType.BOOK,
    )
    unclear_turn.mark_played(1)
    assert unclear_turn.begin_turn("yes", is_new=True) is TurnVerdict.CONTINUE
    unclear_turn.fail_turn(spoke=False)
    assert unclear_turn.begin_turn("right", is_new=True) is TurnVerdict.CONTINUE
    assert unclear_turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.REJECTED

    # Same opening -> "yes" again still confirms (D10)
    yes_turn = VoiceTurnState()
    yes_turn.offer_readback(
        ReadbackKind.ACTION,
        "pa1",
        "Book Visit. Is that right, yes or no?",
        reply_id=1,
        action_type=PendingActionType.BOOK,
    )
    yes_turn.mark_played(1)
    assert yes_turn.begin_turn("yes", is_new=True) is TurnVerdict.CONTINUE
    yes_turn.fail_turn(spoke=False)
    assert yes_turn.begin_turn("yes", is_new=True) is TurnVerdict.CONTINUE
    assert yes_turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.CONFIRMED


def test_voice_turn_state_yes_one_turn_after_accepted_uncommitted_readback_is_not_heard() -> None:
    turn = VoiceTurnState()
    turn.offer_readback(
        ReadbackKind.ACTION,
        "pa1",
        "Book Visit. Is that right, yes or no?",
        reply_id=1,
        action_type=PendingActionType.BOOK,
    )
    turn.mark_played(1)

    assert turn.begin_turn("yes", is_new=True) is TurnVerdict.CONTINUE
    assert turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.CONFIRMED
    # Not consumed; next turn starts
    assert turn.begin_turn("yes", is_new=True) is TurnVerdict.CONTINUE
    assert turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.NOT_HEARD


def test_voice_turn_state_right_one_turn_after_confirmed_lookup_does_not_reask() -> None:
    turn = VoiceTurnState()
    key = lookup_key(name="Alex Chen", dob="1988-04-12")
    turn.offer_readback(
        ReadbackKind.LOOKUP,
        key,
        "I have Alex Chen, born April 12th, 1988. Is that right, yes or no?",
        reply_id=1,
    )
    turn.mark_played(1)

    assert turn.begin_turn("yes", is_new=True) is TurnVerdict.CONTINUE
    assert turn.readback_status(ReadbackKind.LOOKUP, key) is ReadbackStatus.CONFIRMED
    # Lookup does not consume readback, so a retry in the same turn still sees CONFIRMED
    assert turn.readback_status(ReadbackKind.LOOKUP, key) is ReadbackStatus.CONFIRMED

    # Next turn: "right" must NOT trigger REASK
    assert turn.begin_turn("right", is_new=True) is TurnVerdict.CONTINUE
    assert turn.readback_status(ReadbackKind.LOOKUP, key) is ReadbackStatus.NOT_HEARD


def test_voice_turn_state_grown_turn_after_suspend_readback_is_not_heard() -> None:
    turn = VoiceTurnState()
    turn.offer_readback(
        ReadbackKind.ACTION,
        "pa1",
        "Book Visit. Is that right, yes or no?",
        reply_id=1,
        action_type=PendingActionType.BOOK,
    )
    turn.mark_played(1)

    assert turn.begin_turn("yes", is_new=True) is TurnVerdict.CONTINUE
    turn.suspend_readback()
    assert turn.begin_turn("yes please", is_new=False) is TurnVerdict.CONTINUE
    assert turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.NOT_HEARD


def test_voice_turn_state_replacing_readback_invalidates_old_key() -> None:
    turn = VoiceTurnState()
    turn.offer_readback(
        ReadbackKind.ACTION, "pa1", "Readback 1", reply_id=1, action_type=PendingActionType.BOOK
    )
    turn.mark_played(1)
    turn.offer_readback(
        ReadbackKind.ACTION, "pa2", "Readback 2", reply_id=2, action_type=PendingActionType.BOOK
    )
    assert turn.readback_text(ReadbackKind.ACTION, "pa1") == "Readback 1"
    assert turn.readback_text(ReadbackKind.ACTION, "pa2") == "Readback 2"
    assert turn.readback_status(ReadbackKind.ACTION, "pa1") is ReadbackStatus.NOT_HEARD


def test_voice_turn_state_outcomes_none_reply_id_and_repeat_once_only() -> None:
    # Outcome set with None survives another reply being played
    turn = VoiceTurnState()
    turn.set_outcome("You're booked.", reply_id=None)
    turn.mark_played(5)  # emergency reply played; must not clear unheard outcome
    assert turn.take_unheard_outcome(6) == "You're booked."
    # Never repeated a second time, even without mark_played(6)
    assert turn.take_unheard_outcome(7) is None

    # Outcome set with reply_id is cleared when that reply finishes playing
    turn2 = VoiceTurnState()
    turn2.set_outcome("Your visit is cancelled.", reply_id=10)
    turn2.mark_played(9)  # wrong reply_id
    turn2.mark_played(10)
    assert turn2.take_unheard_outcome(11) is None

    # Outcome set with reply_id that is NOT played is returned once, then never again
    turn3 = VoiceTurnState()
    turn3.set_outcome("Your visit is cancelled.", reply_id=10)
    assert turn3.take_unheard_outcome(11) == "Your visit is cancelled."
    assert turn3.take_unheard_outcome(12) is None
    turn3.mark_played(11)
    assert turn3.take_unheard_outcome(13) is None


def test_lookup_key_normalizes_codes_and_name_dob() -> None:
    assert lookup_key(code="7kq4-m2xd") == "7KQ4M2XD"
    assert lookup_key(code="7kqO m2Id") == "7KQ0M21D"
    assert lookup_key(name="  Alex   Chen ", dob=date(1988, 4, 12)) == lookup_key(
        name="alex chen", dob="1988-04-12"
    )
    assert lookup_key(name="Alex Chen", dob="1988-04-12") != lookup_key(
        name="Alex Chen", dob="1988-04-13"
    )


# --- AC 3: check_commit_allowed spoken branch ----------------------------------------------


def _make_book_pending(state: dict[str, Any]) -> str:
    pending = create_book_pending_action(
        slot_id="slot-1",
        type_id=AppointmentTypeId.FOLLOW_UP,
        type_name="Follow-up Visit",
        starts_at=datetime(2026, 12, 3, 17, 0, tzinfo=UTC),
        ends_at=datetime(2026, 12, 3, 17, 30, tzinfo=UTC),
        display_time="Thu Dec 3, 2026, 10:00 AM MST",
        patient_name="Alex Chen",
        patient_dob=date(1988, 4, 12),
        sealer=SEALER,
        now=FROZEN_NOW,
        proposed_at_turn=1,
    )
    from riverbend_agent.state import set_pending_action

    set_pending_action(state, pending)
    return pending.pending_action_id


def test_check_commit_allowed_spoken_three_statuses_and_invariants() -> None:
    state: dict[str, Any] = {"turn_count": 1}
    pa_id = _make_book_pending(state)

    # CONFIRMED -> allowed (does not hit typed-text same-turn or is_strict_affirmation checks)
    sig_confirmed = ConfirmationSignal.from_spoken(ReadbackStatus.CONFIRMED, "yes, thank you")
    assert sig_confirmed.channel is Channel.VOICE
    assert sig_confirmed.is_button_confirm is False
    assert sig_confirmed.spoken is ReadbackStatus.CONFIRMED
    ok = check_commit_allowed(
        state,
        pending_action_id=pa_id,
        confirmation=sig_confirmed,
        now=FROZEN_NOW,
        sealer=SEALER,
    )
    assert ok.allowed is True

    # NOT_HEARD -> blocked, reason="readback_required", proposal KEPT
    not_heard = check_commit_allowed(
        state,
        pending_action_id=pa_id,
        confirmation=ConfirmationSignal.from_spoken(ReadbackStatus.NOT_HEARD, "yes"),
        now=FROZEN_NOW,
        sealer=SEALER,
    )
    assert not_heard.allowed is False
    assert not_heard.reason == "readback_required"
    assert not_heard.clear_pending is False

    # REJECTED -> blocked, reason="awaiting_explicit_confirmation", proposal CLEARED
    rejected = check_commit_allowed(
        state,
        pending_action_id=pa_id,
        confirmation=ConfirmationSignal.from_spoken(ReadbackStatus.REJECTED, "no"),
        now=FROZEN_NOW,
        sealer=SEALER,
    )
    assert rejected.allowed is False
    assert rejected.reason == "awaiting_explicit_confirmation"
    assert rejected.clear_pending is True

    # Missing pending action stays blocked even when CONFIRMED
    missing = check_commit_allowed(
        state,
        pending_action_id="wrong-id",
        confirmation=sig_confirmed,
        now=FROZEN_NOW,
        sealer=SEALER,
    )
    assert missing.allowed is False
    assert missing.code == "no_pending_action"

    # Expired pending action stays blocked even when CONFIRMED
    expired = check_commit_allowed(
        state,
        pending_action_id=pa_id,
        confirmation=sig_confirmed,
        now=FROZEN_NOW + timedelta(minutes=11),
        sealer=SEALER,
    )
    assert expired.allowed is False
    assert expired.code == "pending_action_expired"
    assert expired.clear_pending is True

    # Tampered pending action stays blocked even when CONFIRMED
    from riverbend_agent.state import set_pending_action

    tampered = create_cancel_pending_action(
        appointment_id=APPT_1,
        expected_version=1,
        type_id=AppointmentTypeId.FOLLOW_UP,
        type_name="Follow-up Visit",
        starts_at=datetime(2026, 12, 3, 17, 0, tzinfo=UTC),
        display_time="Thu Dec 3, 2026, 10:00 AM MST",
        advisory_note=None,
        now=FROZEN_NOW,
        proposed_at_turn=1,
    ).model_copy(update={"args_hash": "0" * 64})
    set_pending_action(state, tampered)
    bad = check_commit_allowed(
        state,
        pending_action_id=tampered.pending_action_id,
        confirmation=sig_confirmed,
        now=FROZEN_NOW,
        sealer=SEALER,
    )
    assert bad.allowed is False
    assert bad.code == "pending_action_invalid"
    assert bad.clear_pending is True


# --- AC 4: check_lookup_allowed & policy/dates.py ------------------------------------------


def test_parse_iso_date_moved_and_reexported() -> None:
    from riverbend_agent.tools._common import parse_iso_date as reexported

    assert reexported is parse_iso_date
    assert parse_iso_date("1988-04-12") == date(1988, 4, 12)
    assert parse_iso_date("April 12, 1988") is None
    assert parse_iso_date("1988-02-30") is None


def test_check_lookup_allowed_code_name_dob_malformed_and_changed_after_rejection() -> None:
    turn = VoiceTurnState()

    # Valid code before readback -> blocked lookup_readback_required
    blocked_code = check_lookup_allowed(turn, code="7kq4-m2xd", name=None, dob=None)
    assert blocked_code.allowed is False
    assert blocked_code.reason == "lookup_readback_required"

    # Offer + play + yes -> allowed
    code_k = lookup_key(code="7kq4-m2xd")
    turn.offer_readback(ReadbackKind.LOOKUP, code_k, "I have code ...", reply_id=1)
    turn.mark_played(1)
    turn.begin_turn("yes", is_new=True)
    assert check_lookup_allowed(turn, code="7KQ4M2XD", name=None, dob=None).allowed is True

    # Valid name + dob before readback -> blocked lookup_readback_required
    blocked_name = check_lookup_allowed(turn, code=None, name="Alex Chen", dob="1988-04-12")
    assert blocked_name.allowed is False
    assert blocked_name.reason == "lookup_readback_required"

    # Offer + play + reject ("no, it's Jordan") -> changed details need a fresh readback
    name_k = lookup_key(name="Alex Chen", dob="1988-04-12")
    turn.offer_readback(ReadbackKind.LOOKUP, name_k, "I have Alex Chen...", reply_id=2)
    turn.mark_played(2)
    turn.begin_turn("no, it's Jordan Ellis", is_new=True)
    assert (
        check_lookup_allowed(turn, code=None, name="Alex Chen", dob="1988-04-12").reason
        == "lookup_readback_required"
    )
    assert (
        check_lookup_allowed(turn, code=None, name="Jordan Ellis", dob="1988-04-12").reason
        == "lookup_readback_required"
    )

    # Confirm Jordan Ellis -> allowed
    new_k = lookup_key(name="Jordan Ellis", dob="1988-04-12")
    turn.offer_readback(ReadbackKind.LOOKUP, new_k, "I have Jordan Ellis...", reply_id=3)
    turn.mark_played(3)
    turn.begin_turn("yes, that's right", is_new=True)
    assert (
        check_lookup_allowed(turn, code=None, name="Jordan Ellis", dob="1988-04-12").allowed is True
    )

    # Malformed code on its own -> blocked code_not_understood
    malformed = check_lookup_allowed(turn, code="BAD12", name=None, dob=None)
    assert malformed.allowed is False
    assert malformed.reason == "code_not_understood"
    assert malformed.message is not None
    assert "name" in malformed.message.lower()
    assert "date of birth" in malformed.message.lower()

    # Code with invalid Crockford letter U -> code_not_understood
    bad_u = check_lookup_allowed(turn, code="7KQ4U2XD", name=None, dob=None)
    assert bad_u.allowed is False
    assert bad_u.reason == "code_not_understood"


@pytest.mark.parametrize(
    ("code", "name", "dob"),
    [
        # Unparseable dates
        (None, "Alex Chen", "April 12, 1988"),
        (None, "Alex Chen", "1988-02-30"),
        (None, "Alex Chen", "not-a-date"),
        # Date without name
        (None, None, "1988-04-12"),
        # Name without date
        (None, "Alex Chen", None),
        # Empty or whitespace-only name with date
        (None, "", "1988-04-12"),
        (None, "   ", "1988-04-12"),
        # Over-long name
        (None, "A" * 201, "1988-04-12"),
        # Code with name or date or both
        ("7KQ4M2XD", "Alex Chen", None),
        ("7KQ4M2XD", None, "1988-04-12"),
        ("7KQ4M2XD", "Alex Chen", "1988-04-12"),
        # Nothing at all
        (None, None, None),
        ("", "", ""),
    ],
)
def test_check_lookup_allowed_lets_tool_validation_refuse_invalid_shapes(
    code: str | None,
    name: str | None,
    dob: str | None,
) -> None:
    turn = VoiceTurnState()
    decision = check_lookup_allowed(turn, code=code, name=name, dob=dob)
    assert decision.allowed is True
