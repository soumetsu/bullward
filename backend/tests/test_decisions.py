"""The second model call of a decision: made for every proposed order, skipped when there is nothing to order."""
import pytest

from backend import decisions
from backend.tests.test_decisions_prompt import Provider, answer, facts


def review(provider, *, image=None, **changes):
    data = {**facts(**{key: changes.pop(key) for key in ("crossover", "shares") if key in changes}), **changes}
    questions = decisions._analyst_questions(image is not None)
    result = {"analyst": decisions._role("Fixture", "m", questions),
              "reviewer": decisions._role("Fixture", "m", [decisions._question("verdict", "Review.", decisions.VERDICTS)]),
              "eligible_for_paper_order": False}
    decisions._review_result(result, {"id": "s1", "facts": data}, image, provider)
    return result


@pytest.mark.parametrize("action, shares", [("wait", 0), ("hold", 3)])
def test_a_valid_wait_or_hold_makes_no_reviewer_call(action, shares):
    provider = Provider(paper_action=action)
    result = review(provider, shares=shares)
    assert [call["names"] for call in provider.calls] == [["paper_action"]]
    assert (result["status"], result["proposal"], result["quantity"]) == ("valid", action, None)
    assert result["eligible_for_paper_order"] is False
    reviewer = result["reviewer"]
    assert (reviewer["call"], reviewer["status"], reviewer["called_at"], reviewer["answers"]) == (
        "not_sent", "skipped_wait", None, {})                     # no verdict is made up for a call that was not made
    assert result["explanation"].endswith(f"{action.capitalize()} creates no order.")


@pytest.mark.parametrize("action, crossover, shares", [("buy", "up", 0), ("sell", "down", 3), ("close", "down", 3)])
def test_every_proposed_order_is_still_reviewed(action, crossover, shares):
    provider = Provider(paper_action=action)
    result = review(provider, crossover=crossover, shares=shares)
    assert [call["names"] for call in provider.calls] == [["paper_action"], ["verdict"]]
    assert (result["status"], result["reviewer"]["status"], result["eligible_for_paper_order"]) == ("valid", "valid", True)


@pytest.mark.parametrize("action, shares", [("wait", 3), ("hold", 0)])
def test_a_wait_or_hold_that_breaks_a_position_rule_keeps_the_review_and_stays_invalid(action, shares):
    provider = Provider(paper_action=action)
    result = review(provider, shares=shares)
    assert len(provider.calls) == 2 and result["status"] == "invalid_proposal"


def test_a_chart_review_of_a_wait_keeps_both_calls():
    calls = []

    def ask(snapshot, questions, image, context=None):
        calls.append(image)
        return answer({"verdict": "accept"} if context else {"action": "wait", "crossover": "up", "evidence": "sufficient"})

    result = review(ask, image="data:image/png;base64,AA")
    assert len(calls) == 2 and result["reviewer"]["answers"] == {"verdict": "accept"}
