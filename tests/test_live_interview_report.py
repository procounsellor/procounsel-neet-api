"""Live interview: panel seats, camera numbers and the detailed report (no network, no Firestore)."""
import json

import pytest

from api.mba import live_interview as li
from api.mba.live_interview_models import LiveInterview, Presence

CAM = {"durationSeconds": 60, "samples": 240, "faceVisiblePct": 96, "eyeContactPct": 72,
       "lookAwayCount": 3, "smilePct": 18, "steadiness": 81}
VOICE = {"durationSeconds": 60, "wordsPerMinute": 140, "pace": "steady", "fillerCount": 4, "fillers": {"um": 4}, "notes": []}


def turn(qtype="work", answer="I led a team of four to cut delivery time by 20 percent at my firm.", **extra):
    return {"question": "Tell us about your work.", "questionType": qtype, "askedAt": "t", "answerText": answer,
            "mode": "voice" if "delivery" in extra else "text", "answeredAt": "t", **extra}


REPORT = {
    "scores": {"structure": 4, "clarity": 4, "relevance": 5, "completeness": 3}, "band": "almost",
    "summary": "You gave clear, specific answers.", "strengths": ["Specific numbers"],
    "mistakes": ["In A2 you said 'many things' without examples."], "improvements": ["Add one example per claim."],
    "communication": {"score": 4, "notes": ["Steady pace."]}, "knowledge": {"score": 3, "notes": ["Thin on finance basics."]},
    "bodyLanguage": {"score": 4, "notes": ["Good eye contact."]}, "nextSteps": ["Record two answers daily."],
    "lastAnswer": {"scores": {"structure": 4, "clarity": 4, "relevance": 4, "completeness": 4}, "note": "Good close."},
}


def test_panel_seat_follows_question_area():
    assert li._turn_out(turn("academics"), 1)["askedBy"] == "academic"
    assert li._turn_out(turn("work"), 1)["askedBy"] == "industry"
    assert li._turn_out(turn("stress"), 1)["askedBy"] == "chair"
    assert li._turn_out(turn("unknown-type"), 1)["askedBy"] == "chair"


def test_panel_prompt_describes_the_three_seats_the_product_shows():
    assert "three-member interview panel" in li.PANEL_SYSTEM
    assert "two-member" not in li.PANEL_SYSTEM
    assert set(li.PANELIST_FOR.values()) == {"chair", "academic", "industry"}
    for seat in ("chair", "academic member", "industry member"):
        assert seat in li.PANEL_SYSTEM


def test_presence_is_validated_and_kept_on_the_turn():
    out = li._turn_out(turn(presence=CAM), 1)
    assert out["presence"] == CAM
    assert li._turn_out(turn(presence={"eyeContactPct": 500}), 1)["presence"] is None  # damaged record: dropped
    with pytest.raises(ValueError):
        Presence.model_validate({**CAM, "eyeContactPct": 101})


def test_report_parses_every_section_and_scores_out_of_100():
    parsed = li.parse_report(json.dumps(REPORT))
    parsed.pop("lastAnswer")
    report = li.finished_report(parsed, [turn(presence=CAM, delivery=VOICE), turn("academics", presence=CAM)])
    out = li._report_out(report)
    assert out["mistakes"] and out["nextSteps"]
    assert out["communication"] == {"score": 4, "notes": ["Steady pace."]}
    assert out["knowledge"]["score"] == 3 and out["bodyLanguage"]["score"] == 4
    # (4+4+5+3 + 4 + 3 + 4) / 7 * 20
    assert out["score100"] == round((4 + 4 + 5 + 3 + 4 + 3 + 4) / 7 * 20)
    assert out["camera"] == {"answers": 2, "faceVisiblePct": 96, "eyeContactPct": 72, "lookAwaysPerMinute": 3.0,
                             "smilePct": 18, "steadiness": 81}
    assert out["voice"] == {"answers": 1, "wordsPerMinute": 140, "fillerCount": 4}
    LiveInterview.model_validate(li.interview_out("x", {"status": "completed", "profile": {}, "totalQuestions": 2,
                                                         "turns": [turn(presence=CAM)], "report": report}))


def test_no_camera_means_no_body_language_even_if_the_model_writes_some():
    parsed = li.parse_report(json.dumps(REPORT))
    parsed.pop("lastAnswer")
    report = li._report_out(li.finished_report(parsed, [turn(), turn("academics")]))
    assert report["bodyLanguage"] is None and report["camera"] is None
    assert report["score100"] == round((4 + 4 + 5 + 3 + 4 + 3) / 6 * 20)


def test_report_prompt_carries_measurements_or_says_there_are_none():
    with_cam = li.build_report_messages({}, [turn(presence=CAM, delivery=VOICE)])[1]["content"]
    assert "looking toward the screen 72%" in with_cam and "140 words/min" in with_cam
    without = li.build_report_messages({}, [turn()])[1]["content"]
    assert "bodyLanguage must be null" in without


def test_old_reports_still_render():
    old = {"scores": REPORT["scores"], "band": "almost", "summary": "s", "strengths": ["a"], "improvements": ["b"],
           "fallback": False}
    out = li._report_out(old)
    assert out["score100"] == round((4 + 4 + 5 + 3) / 4 * 20)
    assert out["mistakes"] == [] and out["communication"] is None and out["camera"] is None
    assert li._report_out(li.finished_report(None, []))["fallback"] is True


# ---------------------------------------------------------------- follow-up questions
def _pace(total, months=18):
    """The (move, area) for every question after the opening one."""
    turns, out = [turn("personal")], []
    while len(turns) < total:
        move, area = li.next_move({"workMonths": months}, turns, total)
        out.append((move, area))
        turns.append(turn(area or turns[-1]["questionType"], move=move, area=area))
    return out


def test_every_new_area_gets_a_follow_up_before_the_next_one():
    assert _pace(5) == [("probe", None), ("new", "work"), ("probe", None), ("close", None)]
    assert _pace(7) == [("probe", None), ("new", "work"), ("probe", None), ("new", "academics"), ("probe", None),
                        ("close", None)]
    assert _pace(7, months=0)[1] == ("new", "academics")
    assert [m for m, _ in _pace(10)].count("new") == 4 and _pace(10)[-1] == ("close", None)
    assert _pace(4)[-1] == ("close", None)


STOCK = ("At one client I found slow moving stock worth about forty lakh rupees. But I could only report it. I did not "
         "know how to suggest what the company should do.")


def test_a_new_detail_in_a_follow_up_answer_gets_a_second_follow_up():
    """The live test on 16 Dec 2026: the forty lakh came in answer 2 and the panel moved on to theory."""
    profile = {"workMonths": 18}
    turns = [turn("personal", "I work in an audit firm."), turn("work", STOCK, move="probe")]
    assert li.next_move(profile, turns, 7) == ("dig", None)
    assert "something new and specific" in li.build_turn_messages(profile, turns, 7)[1]["content"]
    turns.append(turn("work", "I would sell it at 30 percent off.", move="dig"))
    assert li.next_move(profile, turns, 7) == ("new", "academics")  # never a third


def test_no_second_follow_up_when_it_would_not_help():
    profile = {"workMonths": 18}
    opening = turn("personal", "I found stock worth forty lakh rupees and did not know what to do.")
    vague = turn("work", "I worked hard and learned many things.", move="probe")
    assert li.next_move(profile, [opening, vague], 7)[0] == "new"
    old_news = turn("work", "Yes, it was forty lakh rupees.", move="probe")
    assert li.next_move(profile, [opening, old_news], 7)[0] == "new"
    imagined = turn("situational", "I would refuse, even for 5 crore.", move="probe")
    assert li.next_move(profile, [opening, imagined], 7)[0] == "new"
    assert li.next_move(profile, [turn("personal", "Hello."), turn("work", STOCK, move="probe")], 4)[0] == "new"


def test_interviews_started_before_moves_were_stored_still_continue():
    old_turns = [turn("personal"), turn("work"), turn("work")]
    assert li.next_move({}, old_turns, 7) == ("probe", None)


def test_an_area_is_not_repeated_when_the_model_labels_it_differently():
    turns = [turn("personal"), turn("personal", move="probe"), turn("personal", move="new", area="work"),
             turn("personal", move="probe")]
    assert li.next_move({"workMonths": 18}, turns, 7) == ("new", "academics")


def test_turn_prompt_says_what_to_do_next():
    def ask(turns, total=7):
        return li.build_turn_messages({"workMonths": 18}, turns, total)[1]["content"]

    assert "FOLLOW UP on answer 1" in ask([turn("personal")])
    assert 'Set questionType to "work"' in ask([turn("personal"), turn("personal", move="probe")])
    assert "CLOSE" in ask([turn("personal")] * 6)


def test_interview_model_falls_back_when_the_account_cannot_use_it(monkeypatch):
    import httpx
    import openai

    from api.mba import gdpi

    used = []

    class Client:
        def __init__(self, **_):
            self.chat = self
            self.completions = self

        def create(self, model, **_):
            used.append(model)
            if model == "no-access":
                raise openai.NotFoundError("no", response=httpx.Response(404, request=httpx.Request("POST", "http://x")),
                                           body=None)
            message = type("M", (), {"content": "{}"})
            return type("R", (), {"choices": [type("C", (), {"message": message})]})

    monkeypatch.setattr(openai, "OpenAI", Client)
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("OPENAI_MODEL", "usual")
    assert gdpi.call_openai_json([], 10, model="no-access") == "{}"
    assert used == ["no-access", "usual"]


def test_speaker_label_is_removed_from_the_question():
    asked = li.parse_question(json.dumps({"nextQuestion": "The panel: You play chess. Who taught you?"}))
    assert asked == {"nextQuestion": "You play chess. Who taught you?", "questionType": "personal"}
    assert li.parse_question("{}") is None


def test_an_answer_is_scored_without_seeing_the_next_topic(monkeypatch):
    """Live test on 16 Dec 2026: a good work answer got 1/1/1/1 because the next area was academics."""
    from api.mba import gdpi

    seen = []
    scores = {"structure": 4, "clarity": 4, "relevance": 5, "completeness": 3}

    def fake(messages, max_tokens=0, model=None):
        seen.append(messages[1]["content"])
        if messages[0]["content"] == li.EVAL_SYSTEM:
            return json.dumps({"scores": scores, "note": "Add a number."})
        return json.dumps({"nextQuestion": "Which accounting concept do you use most?", "questionType": "academics"})

    monkeypatch.setattr(gdpi, "call_openai_json", fake)
    turns = [turn("personal"), {**turn("work", move="probe"), "question": "What would you do about it today?"}]
    question, evaluation = li.ask_and_score({"workMonths": 18}, turns, 7)
    assert question["questionType"] == "academics"
    assert evaluation == {"scores": scores, "note": "Add a number."}
    scored = next(m for m in seen if m.startswith("Question: "))
    assert "What would you do about it today?" in scored and "NEW AREA" not in scored and "Tell us about" not in scored


def test_a_failed_score_does_not_stop_the_interview(monkeypatch):
    from fastapi import HTTPException

    from api.mba import gdpi

    def fake(messages, max_tokens=0, model=None):
        if messages[0]["content"] == li.EVAL_SYSTEM:
            raise HTTPException(503, "down")
        return json.dumps({"nextQuestion": "Who did you tell first?", "questionType": "work"})

    monkeypatch.setattr(gdpi, "call_openai_json", fake)
    question, evaluation = li.ask_and_score({}, [turn("personal")], 7)
    assert question["nextQuestion"] == "Who did you tell first?"
    assert evaluation == {"scores": None, "note": None}


def test_nearly_the_same_question_counts_as_a_repeat():
    asked = [{"question": "You would involve more team members in the analysis. Tell us one instance where involving "
                          "others changed your solution approach."}]
    assert li.is_repeat("You said you would involve more team members in the analysis. Tell us about a time when "
                        "involving others changed your approach.", asked)
    assert not li.is_repeat("Suppose your manager asks you to hide a small bug. What would you do?", asked)
