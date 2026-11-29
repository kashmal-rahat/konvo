"""The booking identity must come from the patient (M9 live finding: invented 'Jane Doe')."""

from __future__ import annotations

import pytest

from riverbend_agent.policy.guards import check_identity_from_patient


@pytest.mark.parametrize(
    "dob_text",
    [
        "1990-05-14",
        "05/14/1990",
        "5/14/1990",
        "5-14-1990",
        "5/14/90",
        "May 14, 1990",
        "may 14th 1990",
        "14 May 1990",
        "born on the 14th of May 1990",
    ],
)
def test_accepts_identity_the_patient_typed_in_any_common_date_format(dob_text: str) -> None:
    decision = check_identity_from_patient(
        patient_name="Jordan Rivera",
        patient_dob="1990-05-14",
        patient_texts=["Lab work on Thursday please", f"jordan rivera, {dob_text}"],
    )
    assert decision.allowed is True


def test_rejects_a_name_the_patient_never_gave() -> None:
    decision = check_identity_from_patient(
        patient_name="Jane Doe",
        patient_dob="1990-01-01",
        patient_texts=["I'm a new patient - can I come in this Saturday around noon?"],
    )
    assert decision.allowed is False
    assert decision.code == "patient_identity_not_provided"


def test_rejects_a_date_of_birth_the_patient_never_gave() -> None:
    decision = check_identity_from_patient(
        patient_name="Jordan Rivera",
        patient_dob="1990-01-01",
        patient_texts=["Jordan Rivera, born 1988-04-12"],
    )
    assert decision.allowed is False


def test_name_match_ignores_case_accents_and_punctuation_but_needs_every_part() -> None:
    texts = ["My name is josé  o'neil-garcía, DOB 03/02/1975"]
    assert check_identity_from_patient(
        patient_name="José O'Neil-García", patient_dob="1975-03-02", patient_texts=texts
    ).allowed
    assert not check_identity_from_patient(
        patient_name="José Martinez", patient_dob="1975-03-02", patient_texts=texts
    ).allowed


def test_dates_mentioned_for_appointments_do_not_count_as_a_different_dob() -> None:
    # The DOB must itself appear; an appointment date in the same message is irrelevant.
    decision = check_identity_from_patient(
        patient_name="Jordan Rivera",
        patient_dob="1988-04-12",
        patient_texts=["Thursday December 3 works, I'm Jordan Rivera"],
    )
    assert decision.allowed is False


def test_invalid_dob_argument_is_rejected() -> None:
    decision = check_identity_from_patient(
        patient_name="Jordan Rivera", patient_dob="not-a-date", patient_texts=["Jordan Rivera"]
    )
    assert decision.allowed is False
