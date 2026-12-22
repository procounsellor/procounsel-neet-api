"""Public Q&A about MBA colleges and exams, pre-moderated (contract: docs/mba-api.md -> "College reviews and Q&A").

* ``mbaCollegeQuestions/{uuid hex}`` = ``{ topic: "college"|"exam", collegeSlug|null, examId|null, targetName, text,
  userId, authorInitials, showInitials, ipHash, flags[], status, rejectionReason, approvedAt, moderatedBy,
  moderatedAt, moderationLog[], createdAt, updatedAt }``
* ``mbaCollegeAnswers/{uuid hex}`` = ``{ questionId, topic, collegeSlug|null, examId|null, by: "student"|"staff", text,
  userId|null, adminId|null, authorInitials, showInitials, ipHash, flags[], status, ... same moderation
  fields }``. Staff answers (written in the Admin panel) show as "ProCounsel team" and are moderated like any other.

Logged-in students ask and answer; everything starts ``pending`` and only ``approved`` questions with their
``approved`` answers are public. Students can answer approved questions only (the ones they can see), once each.

Why not ``mbaDoubts`` (community.py)? Doubts are private boards (question-reveal / study-group gated), shown at once
and moderated after the fact, with replies embedded in one doc. Public Q&A needs per-item pre-moderation and
anonymous public reads, so it has its own collections; it reuses the doubts text patterns and the daily limits
(``mbaCommunityUsage``). The website's Java community (``communityQuestions`` ...) is Java-owned and read-only here.
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from api.auth import CurrentAdmin, CurrentUser
from api.db import SafeFirestore, get_db
from api.db.firebase import DB_TIMEOUT

from . import ugc
from .admin_roles import community_moderator, community_reader
from .community import consume
from .store import get_doc, iso, query_eq, stream_all, utcnow

router = APIRouter()

QUESTIONS = "mbaCollegeQuestions"
ANSWERS = "mbaCollegeAnswers"
Q_NOT_FOUND = "Question not found."
A_NOT_FOUND = "Answer not found."
Q_MIN, Q_MAX = 15, 600
A_MIN, A_MAX = 10, 3000
EXAM_NAMES = {"cat": "CAT", "xat": "XAT", "snap": "SNAP", "nmat": "NMAT", "cmat": "CMAT", "mat": "MAT", "gmat": "GMAT",
              "mah-mba-cet": "MAH-MBA-CET"}

Topic = Literal["college", "exam"]
By = Literal["student", "staff"]


# ---------------------------------------------------------------- models
class QuestionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    collegeSlug: str | None = Field(default=None, max_length=80)
    examId: str | None = Field(default=None, max_length=20)
    text: str = Field(min_length=Q_MIN, max_length=Q_MAX)
    showInitials: bool = False

    @model_validator(mode="after")
    def _one_target(self) -> "QuestionInput":
        if bool(self.collegeSlug) == bool(self.examId):
            raise ValueError("give exactly one of collegeSlug or examId")
        if len(ugc.squash(self.text)) < Q_MIN:
            raise ValueError(f"text must have at least {Q_MIN} characters")
        return self


class AnswerInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    text: str = Field(min_length=A_MIN, max_length=A_MAX)
    showInitials: bool = False


class StaffAnswerInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    text: str = Field(min_length=A_MIN, max_length=A_MAX)


class TextEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str | None = Field(default=None, max_length=A_MAX)
    redactPii: bool = False
    note: str | None = Field(default=None, max_length=ugc.REASON_MAX)


class PublicAnswer(BaseModel):
    id: str
    by: By
    authorName: str  # "ProCounsel team" for staff, else "Verified student" or initials
    text: str
    publishedAt: str


class PublicQuestion(BaseModel):
    id: str
    topic: Topic
    collegeSlug: str | None
    examId: str | None
    text: str
    authorName: str
    publishedAt: str
    answers: list[PublicAnswer]  # staff first, then oldest first


class Target(BaseModel):
    topic: Topic
    id: str
    name: str


class PublicQnaResponse(BaseModel):
    target: Target
    questions: list[PublicQuestion]  # newest first
    total: int  # approved questions


class MyQuestion(BaseModel):
    id: str
    topic: Topic
    collegeSlug: str | None
    examId: str | None
    targetName: str
    text: str
    status: ugc.Status
    rejectionReason: str | None
    showInitials: bool
    publicName: str
    createdAt: str
    updatedAt: str | None


class MyAnswer(BaseModel):
    id: str
    questionId: str
    questionText: str | None  # null when the question was withdrawn
    text: str
    status: ugc.Status
    rejectionReason: str | None
    showInitials: bool
    publicName: str
    createdAt: str
    updatedAt: str | None


class MyQnaResponse(BaseModel):
    questions: list[MyQuestion]
    answers: list[MyAnswer]


class AdminQuestion(ugc.AdminCommon, MyQuestion):
    answerCounts: ugc.AdminCounts


class AdminAnswer(ugc.AdminCommon):
    questionId: str
    questionText: str | None
    questionStatus: ugc.Status | None
    topic: Topic
    collegeSlug: str | None
    examId: str | None
    by: By
    adminId: str | None
    text: str


class AdminQuestionDetail(AdminQuestion):
    answers: list[AdminAnswer]


class AdminQuestionsResponse(BaseModel):
    questions: list[AdminQuestion]
    counts: ugc.AdminCounts


class AdminAnswersResponse(BaseModel):
    answers: list[AdminAnswer]
    counts: ugc.AdminCounts


# ---------------------------------------------------------------- views
def _target_name(db: SafeFirestore, topic: str, target: str) -> str:
    return ugc.require_college(db, target) if topic == "college" else EXAM_NAMES.get(ugc.require_exam(target), target.upper())


def _published(doc: dict[str, Any]) -> str:
    return str(doc.get("approvedAt") or doc.get("createdAt") or "")


def _public_answer(doc_id: str, doc: dict[str, Any]) -> dict[str, Any]:
    return {"id": doc_id, "by": "staff" if doc.get("by") == "staff" else "student", "authorName": ugc.public_name(doc),
            "text": doc.get("text") or "", "publishedAt": _published(doc)}


def _public_question(doc_id: str, doc: dict[str, Any], answers: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    answers = sorted(answers, key=lambda r: (r[1].get("by") != "staff", _published(r[1])))
    return {"id": doc_id, "topic": doc.get("topic") or "college", "collegeSlug": doc.get("collegeSlug"),
            "examId": doc.get("examId"), "text": doc.get("text") or "", "authorName": ugc.public_name(doc),
            "publishedAt": _published(doc), "answers": [_public_answer(i, a) for i, a in answers]}


def _my_question(doc_id: str, doc: dict[str, Any]) -> dict[str, Any]:
    return {"id": doc_id, "topic": doc.get("topic") or "college", "collegeSlug": doc.get("collegeSlug"),
            "examId": doc.get("examId"), "targetName": doc.get("targetName") or "", "text": doc.get("text") or "",
            "status": doc.get("status") or "pending", "rejectionReason": doc.get("rejectionReason"),
            "showInitials": doc.get("showInitials") is True, "publicName": ugc.public_name(doc),
            "createdAt": str(doc.get("createdAt") or ""), "updatedAt": doc.get("updatedAt")}


def _my_answer(doc_id: str, doc: dict[str, Any], question: dict[str, Any] | None) -> dict[str, Any]:
    return {"id": doc_id, "questionId": doc.get("questionId") or "", "questionText": (question or {}).get("text"),
            "text": doc.get("text") or "", "status": doc.get("status") or "pending",
            "rejectionReason": doc.get("rejectionReason"), "showInitials": doc.get("showInitials") is True,
            "publicName": ugc.public_name(doc), "createdAt": str(doc.get("createdAt") or ""), "updatedAt": doc.get("updatedAt")}


def _counts(rows: list[tuple[str, dict[str, Any]]]) -> dict[str, int]:
    counts = {s: sum(1 for _, d in rows if (d.get("status") or "pending") == s) for s in ("pending", "approved", "rejected")}
    counts["flagged"] = sum(1 for _, d in rows if (d.get("status") or "pending") == "pending" and d.get("flags"))
    return counts


def _admin_question(doc_id: str, doc: dict[str, Any], answers: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    return {**_my_question(doc_id, doc), **ugc.admin_common(doc_id, doc), "answerCounts": _counts(answers)}


def _admin_answer(doc_id: str, doc: dict[str, Any], question: dict[str, Any] | None) -> dict[str, Any]:
    q = question or {}
    return {**ugc.admin_common(doc_id, doc), "questionId": doc.get("questionId") or "", "questionText": q.get("text"),
            "questionStatus": q.get("status") if question else None, "topic": doc.get("topic") or "college",
            "collegeSlug": doc.get("collegeSlug"), "examId": doc.get("examId"),
            "by": "staff" if doc.get("by") == "staff" else "student", "adminId": doc.get("adminId"), "text": doc.get("text") or ""}


def _public_list(db: SafeFirestore, topic: str, target: str, limit: int, offset: int) -> dict[str, Any]:
    field = "collegeSlug" if topic == "college" else "examId"
    name = _target_name(db, topic, target)
    questions = [(i, d) for i, d in ugc.approved(db, QUESTIONS, field, target) if d.get("topic") == topic]
    questions.sort(key=lambda r: _published(r[1]), reverse=True)
    by_question: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for i, a in ugc.approved(db, ANSWERS, field, target):  # one query for every answer of this college/exam
        by_question.setdefault(str(a.get("questionId") or ""), []).append((i, a))
    page = questions[offset:offset + limit]
    return {"target": {"topic": topic, "id": target, "name": name}, "total": len(questions),
            "questions": [_public_question(i, d, by_question.get(i, [])) for i, d in page]}


# ---------------------------------------------------------------- public
@router.get("/public/colleges/{slug}/questions", response_model=PublicQnaResponse)
def public_college_questions(slug: str, response: Response, limit: int = Query(default=20, ge=1, le=100),
                             offset: int = Query(default=0, ge=0, le=10_000), db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    out = _public_list(db, "college", slug, limit, offset)
    response.headers["Cache-Control"] = ugc.PUBLIC_CACHE
    return out


@router.get("/public/exams/{exam_id}/questions", response_model=PublicQnaResponse)
def public_exam_questions(exam_id: str, response: Response, limit: int = Query(default=20, ge=1, le=100),
                          offset: int = Query(default=0, ge=0, le=10_000), db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    out = _public_list(db, "exam", exam_id, limit, offset)
    response.headers["Cache-Control"] = ugc.PUBLIC_CACHE
    return out


@router.get("/public/qna/questions/{question_id}", response_model=PublicQuestion)
def public_question(question_id: str, response: Response, db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    doc = ugc.load(db, QUESTIONS, question_id, Q_NOT_FOUND)
    if doc.get("status") != "approved":
        raise HTTPException(404, Q_NOT_FOUND)
    answers = [(i, a) for i, a in query_eq(db, ANSWERS, "questionId", question_id) if a.get("status") == "approved"]
    response.headers["Cache-Control"] = ugc.PUBLIC_CACHE
    return _public_question(question_id, doc, answers)


# ---------------------------------------------------------------- student
@router.post("/qna/questions", response_model=MyQuestion, status_code=201)
def ask_question(body: QuestionInput, request: Request, response: Response, user: CurrentUser = Depends(ugc.member),
                 db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    response.headers["Cache-Control"] = ugc.NO_STORE
    topic, target = ("college", body.collegeSlug) if body.collegeSlug else ("exam", body.examId)
    name = _target_name(db, topic, str(target))
    ugc.check_ip(request)
    consume(db, user.user_id, "collegeQuestions")
    text = ugc.squash(body.text)
    stamp = iso(utcnow())
    doc = {
        "topic": topic, "collegeSlug": target if topic == "college" else None, "examId": target if topic == "exam" else None,
        "targetName": name, "text": text, **ugc.submission_meta(user, request, body.showInitials),
        "flags": ugc.scan({"text": text}), "status": "pending", "rejectionReason": None, "approvedAt": None,
        "moderatedBy": None, "moderatedAt": None, "moderationLog": ugc.new_log("submitted", stamp),
        "createdAt": stamp, "updatedAt": stamp,
    }
    doc_id = uuid.uuid4().hex
    db.collection(QUESTIONS).document(doc_id).create(doc, timeout=DB_TIMEOUT)
    return _my_question(doc_id, doc)


@router.post("/qna/questions/{question_id}/answers", response_model=MyAnswer, status_code=201)
def answer_question(question_id: str, body: AnswerInput, request: Request, response: Response,
                    user: CurrentUser = Depends(ugc.member), db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    response.headers["Cache-Control"] = ugc.NO_STORE
    question = ugc.load(db, QUESTIONS, question_id, Q_NOT_FOUND)
    if question.get("status") != "approved":
        raise HTTPException(404, Q_NOT_FOUND)
    if any(a.get("userId") == user.user_id and a.get("status") != "rejected"
           for _, a in query_eq(db, ANSWERS, "questionId", question_id)):
        raise HTTPException(409, "You have already answered this question.")
    ugc.check_ip(request)
    consume(db, user.user_id, "collegeAnswers")
    text = ugc.squash(body.text)
    if len(text) < A_MIN:
        raise HTTPException(422, f"Write at least {A_MIN} characters.")
    stamp = iso(utcnow())
    doc = {
        "questionId": question_id, "topic": question.get("topic") or "college", "collegeSlug": question.get("collegeSlug"),
        "examId": question.get("examId"), "by": "student", "adminId": None, "text": text,
        **ugc.submission_meta(user, request, body.showInitials), "flags": ugc.scan({"text": text}), "status": "pending",
        "rejectionReason": None, "approvedAt": None, "moderatedBy": None, "moderatedAt": None,
        "moderationLog": ugc.new_log("submitted", stamp), "createdAt": stamp, "updatedAt": stamp,
    }
    doc_id = uuid.uuid4().hex
    db.collection(ANSWERS).document(doc_id).create(doc, timeout=DB_TIMEOUT)
    return _my_answer(doc_id, doc, question)


@router.get("/me/qna", response_model=MyQnaResponse)
def my_qna(response: Response, user: CurrentUser = Depends(ugc.member), db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    response.headers["Cache-Control"] = ugc.NO_STORE
    questions = sorted(query_eq(db, QUESTIONS, "userId", user.user_id), key=lambda r: str(r[1].get("createdAt") or ""), reverse=True)
    answers = sorted(query_eq(db, ANSWERS, "userId", user.user_id), key=lambda r: str(r[1].get("createdAt") or ""), reverse=True)
    return {"questions": [_my_question(i, d) for i, d in questions],
            "answers": [_my_answer(i, a, get_doc(db, QUESTIONS, str(a.get("questionId") or ""))) for i, a in answers]}


def _withdraw(db: SafeFirestore, collection: str, doc_id: str, user: CurrentUser, not_found: str) -> None:
    doc = ugc.load(db, collection, doc_id, not_found)
    if doc.get("userId") != user.user_id:
        raise HTTPException(404, not_found)
    db.collection(collection).document(doc_id).delete(timeout=DB_TIMEOUT)


@router.delete("/me/qna/questions/{question_id}", status_code=204)
def withdraw_question(question_id: str, user: CurrentUser = Depends(ugc.member), db: SafeFirestore = Depends(get_db)) -> None:
    _withdraw(db, QUESTIONS, question_id, user, Q_NOT_FOUND)


@router.delete("/me/qna/answers/{answer_id}", status_code=204)
def withdraw_answer(answer_id: str, user: CurrentUser = Depends(ugc.member), db: SafeFirestore = Depends(get_db)) -> None:
    _withdraw(db, ANSWERS, answer_id, user, A_NOT_FOUND)


# ---------------------------------------------------------------- admin: questions
def _target_filter(collegeSlug: str | None, examId: str | None):  # noqa: N803
    return lambda d: (not collegeSlug or d.get("collegeSlug") == collegeSlug) and (not examId or d.get("examId") == examId)


@router.get("/admin/community/questions", response_model=AdminQuestionsResponse)
def admin_questions(response: Response, status: ugc.StatusFilter = Query(default="pending"),
                    collegeSlug: str | None = Query(default=None, max_length=80),  # noqa: N803 - query names in the contract
                    examId: str | None = Query(default=None, max_length=20),  # noqa: N803
                    flagged: bool | None = None, limit: int = Query(default=100, ge=1, le=500),
                    _admin: CurrentAdmin = Depends(community_reader), db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    response.headers["Cache-Control"] = ugc.NO_STORE
    rows, counts = ugc.admin_list(db, QUESTIONS, status, _target_filter(collegeSlug, examId), flagged, limit)
    answers: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for i, a in stream_all(db, ANSWERS):
        answers.setdefault(str(a.get("questionId") or ""), []).append((i, a))
    return {"questions": [_admin_question(i, d, answers.get(i, [])) for i, d in rows], "counts": counts}


def _question_detail(db: SafeFirestore, question_id: str, doc: dict[str, Any]) -> dict[str, Any]:
    answers = sorted(query_eq(db, ANSWERS, "questionId", question_id), key=lambda r: str(r[1].get("createdAt") or ""))
    return {**_admin_question(question_id, doc, answers), "answers": [_admin_answer(i, a, doc) for i, a in answers]}


@router.get("/admin/community/questions/{question_id}", response_model=AdminQuestionDetail)
def admin_question(question_id: str, response: Response, _admin: CurrentAdmin = Depends(community_reader),
                   db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    response.headers["Cache-Control"] = ugc.NO_STORE
    return _question_detail(db, question_id, ugc.load(db, QUESTIONS, question_id, Q_NOT_FOUND))


@router.post("/admin/community/questions/{question_id}/moderate", response_model=AdminQuestionDetail)
def moderate_question(question_id: str, body: ugc.ModerateInput, admin: CurrentAdmin = Depends(community_moderator),
                      db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    ugc.load(db, QUESTIONS, question_id, Q_NOT_FOUND)
    return _question_detail(db, question_id, ugc.moderate(db, QUESTIONS, question_id, body, admin, Q_NOT_FOUND))


def _check_question_text(texts: dict[str, str | None]) -> None:
    if len(texts.get("text") or "") < Q_MIN or len(texts.get("text") or "") > Q_MAX:
        raise HTTPException(422, f"A question has {Q_MIN}-{Q_MAX} characters. Reject it instead of emptying it.")


@router.patch("/admin/community/questions/{question_id}", response_model=AdminQuestionDetail)
def edit_question(question_id: str, body: TextEdit, admin: CurrentAdmin = Depends(community_moderator),
                  db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    ugc.load(db, QUESTIONS, question_id, Q_NOT_FOUND)
    changes = {"text": body.text} if body.text is not None else {}
    doc = ugc.edit(db, QUESTIONS, question_id, admin, changes, ("text",), body.redactPii, body.note, Q_NOT_FOUND,
                   _check_question_text)
    return _question_detail(db, question_id, doc)


@router.post("/admin/community/questions/{question_id}/answers", response_model=AdminQuestionDetail, status_code=201)
def staff_answer(question_id: str, body: StaffAnswerInput, admin: CurrentAdmin = Depends(community_moderator),
                 db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    """A "ProCounsel team" answer. It is moderated like any answer (approve it in the answers queue or here)."""
    question = ugc.load(db, QUESTIONS, question_id, Q_NOT_FOUND)
    text = ugc.squash(body.text)
    if len(text) < A_MIN:
        raise HTTPException(422, f"Write at least {A_MIN} characters.")
    stamp = iso(utcnow())
    doc = {
        "questionId": question_id, "topic": question.get("topic") or "college", "collegeSlug": question.get("collegeSlug"),
        "examId": question.get("examId"), "by": "staff", "adminId": admin.admin_id, "userId": None, "authorInitials": None,
        "showInitials": False, "ipHash": None, "text": text, "flags": ugc.scan({"text": text}),
        "status": "pending", "rejectionReason": None, "approvedAt": None, "moderatedBy": None, "moderatedAt": None,
        "moderationLog": [ugc.log_entry("staff_answer", admin, at=stamp)], "createdAt": stamp, "updatedAt": stamp,
    }
    db.collection(ANSWERS).document(uuid.uuid4().hex).create(doc, timeout=DB_TIMEOUT)
    return _question_detail(db, question_id, question)


# ---------------------------------------------------------------- admin: answers
@router.get("/admin/community/answers", response_model=AdminAnswersResponse)
def admin_answers(response: Response, status: ugc.StatusFilter = Query(default="pending"),
                  questionId: str | None = Query(default=None, max_length=80),  # noqa: N803 - query names in the contract
                  collegeSlug: str | None = Query(default=None, max_length=80),  # noqa: N803
                  examId: str | None = Query(default=None, max_length=20),  # noqa: N803
                  by: By | None = None, flagged: bool | None = None, limit: int = Query(default=100, ge=1, le=500),
                  _admin: CurrentAdmin = Depends(community_reader), db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    response.headers["Cache-Control"] = ugc.NO_STORE
    target = _target_filter(collegeSlug, examId)

    def keep(d: dict[str, Any]) -> bool:
        return target(d) and (not questionId or d.get("questionId") == questionId) and (not by or (d.get("by") or "student") == by)

    rows, counts = ugc.admin_list(db, ANSWERS, status, keep, flagged, limit)
    questions = {i: d for i, d in stream_all(db, QUESTIONS)} if rows else {}
    return {"answers": [_admin_answer(i, a, questions.get(str(a.get("questionId") or ""))) for i, a in rows], "counts": counts}


def _answer_view(db: SafeFirestore, answer_id: str, doc: dict[str, Any]) -> dict[str, Any]:
    return _admin_answer(answer_id, doc, get_doc(db, QUESTIONS, str(doc.get("questionId") or "")))


@router.get("/admin/community/answers/{answer_id}", response_model=AdminAnswer)
def admin_answer(answer_id: str, response: Response, _admin: CurrentAdmin = Depends(community_reader),
                 db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    response.headers["Cache-Control"] = ugc.NO_STORE
    return _answer_view(db, answer_id, ugc.load(db, ANSWERS, answer_id, A_NOT_FOUND))


@router.post("/admin/community/answers/{answer_id}/moderate", response_model=AdminAnswer)
def moderate_answer(answer_id: str, body: ugc.ModerateInput, admin: CurrentAdmin = Depends(community_moderator),
                    db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    ugc.load(db, ANSWERS, answer_id, A_NOT_FOUND)

    def question_exists(doc: dict[str, Any]) -> None:
        if get_doc(db, QUESTIONS, str(doc.get("questionId") or "")) is None:
            raise HTTPException(409, "The question was withdrawn. Reject this answer instead.")

    return _answer_view(db, answer_id, ugc.moderate(db, ANSWERS, answer_id, body, admin, A_NOT_FOUND, question_exists))


def _check_answer_text(texts: dict[str, str | None]) -> None:
    if len(texts.get("text") or "") < A_MIN:
        raise HTTPException(422, f"An answer has at least {A_MIN} characters. Reject it instead of emptying it.")


@router.patch("/admin/community/answers/{answer_id}", response_model=AdminAnswer)
def edit_answer(answer_id: str, body: TextEdit, admin: CurrentAdmin = Depends(community_moderator),
                db: SafeFirestore = Depends(get_db)) -> dict[str, Any]:
    ugc.load(db, ANSWERS, answer_id, A_NOT_FOUND)
    changes = {"text": body.text} if body.text is not None else {}
    doc = ugc.edit(db, ANSWERS, answer_id, admin, changes, ("text",), body.redactPii, body.note, A_NOT_FOUND, _check_answer_text)
    return _answer_view(db, answer_id, doc)
