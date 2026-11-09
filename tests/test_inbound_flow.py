"""End-to-end test for the inbound agent with mocked LLM and DB."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from unittest.mock import patch, MagicMock

from src.agents.inbound import (
    InboundAgent,
    ClassifyResult,
    DraftResult,
    _RequestsResult,
    _normalize_email,
    _processed,
)
from src.common.config import settings
from src.db.models import Contact, Conversation, InboundJob, Message
from src.db.models import PolicySource
from src.integrations.hubspot import ContactDTO, EngagementDTO, DealDTO
from src.llm import knowledge
# 아래 픽스처가 `src.db.session.SessionLocal` 을 메모리 DB 로 바꾸기 **전에** 들여옵니다. 이 모듈은 들여올 때
# SessionLocal 을 묶는데, 테스트 안에서 처음 들여오면 바뀐 쪽에 묶이고 — 메모리 DB 는 연결이 하나라 — 그
# 세션이 닫히며 `_persist_placeholder` 의 아직 커밋 안 한 문의를 되돌립니다(이 파일만 돌릴 때만 났습니다).
import src.db.email_templates  # noqa: E402,F401


@pytest.fixture(autouse=True)
def _clear_dedup():
    _processed.clear()
    yield
    _processed.clear()


@pytest.fixture(autouse=True)
def _isolated_knowledge_db(db_session, db_session_factory, monkeypatch):
    """Point knowledge loader at the test DB session so it starts empty."""
    factory = lambda: db_session  # noqa: E731
    monkeypatch.setattr(knowledge, "SessionLocal", factory)
    # Rules and routing candidates now share one policy read through db.session.
    monkeypatch.setattr("src.db.session.SessionLocal", db_session_factory)
    knowledge.reset_cache()
    yield db_session
    knowledge.reset_cache()


def _mock_llm():
    llm = MagicMock()

    def side_effect(prompt_name, variables=None, schema=None, **kw):
        if "classify" in prompt_name:
            return ClassifyResult(category="purchase_inquiry", reasoning="Wants to buy")
        if "draft_reply" in prompt_name:
            return DraftResult(
                subject="Re: Inquiry",
                body="Thank you for your interest.",
                language="ko",
                tone_notes="formal",
            )
        if "extract_requests" in prompt_name:
            return _RequestsResult(customer_requests="- 요청사항")
        if "detect_language" in prompt_name:
            return "en"
        if "translate_ko" in prompt_name:
            return "관심 가져주셔서 감사합니다."
        if "translate_to" in prompt_name:
            return "translated text"
        return "ok"

    llm.complete = MagicMock(side_effect=side_effect)
    return llm


def test_normalize_email() -> None:
    assert _normalize_email("Foo+tag@Bar.COM") == "foo@bar.com"
    assert _normalize_email("user@example.com") == "user@example.com"


def test_inbound_handle_creates_db_rows(db_session) -> None:
    llm = _mock_llm()

    with patch("src.agents.inbound.SessionLocal", return_value=db_session):
        agent = InboundAgent(llm=llm, hubspot=None)
        result = agent.handle(
            {
                "object_id": "hs-123",
                "occurred_at": "2026-05-14T10:00:00Z",
                "email": "buyer@acme.co.kr",
                "full_name": "Kim Buyer",
                "company": "Acme Corp",
                "country": "korea",
                "last_message": "We want to purchase your product.",
                "subject": "Bulk dubbing quote",
            }
        )

    assert result is not None
    assert result["category"] == "purchase_inquiry"
    assert result["channel"] == "email"

    # 유형은 저장됩니다(0049). 목록이 채널 자리에 이것을 보여주고 — 채널은 전 행이 "email"
    # 이라 아무것도 구분하지 못했습니다 — "검토 필요" 문구가 하던 일도 이쪽이 합니다.
    conversation = db_session.query(Conversation).one()
    assert conversation.inquiry_category == "purchase_inquiry"

    contacts = db_session.query(Contact).all()
    assert len(contacts) == 1
    assert contacts[0].normalized_email == "buyer@acme.co.kr"

    messages = db_session.query(Message).all()
    assert len(messages) == 2
    inbound_msg = [m for m in messages if m.direction == "inbound"]
    reply_msg = [m for m in messages if m.direction == "outgoing"]
    assert len(inbound_msg) == 1
    assert inbound_msg[0].status == "received"
    assert len(reply_msg) == 1
    assert reply_msg[0].status == "pending_approval"
    assert not any(m.prompt_variant == "auto_ack" for m in messages)
    # 제목은 코드가 고릅니다(`choose_reply_subject`). 이어지는 이메일 스레드가 없는 첫 회신은 새 스레드라
    # 검사를 지난 모델 제안을 RE: 없이 씁니다 — 허브스팟 티켓 이름(「Bulk dubbing quote」)은 CS 가 붙인
    # 내부 이름일 수 있어 후보가 아닙니다(2026-10-06).
    assert reply_msg[0].subject == "Inquiry"
    # **초안은 나갈 언어로 씁니다.** 예전에는 늘 한국어였고 승인 때 번역했는데, 그러면
    # 정책 문서에 영어로 써 둔 완성 메일이 고객에게 그대로 갈 길이 없었습니다.
    assert reply_msg[0].language == "en"
    assert reply_msg[0].target_language == "en"

    conversations = db_session.query(Conversation).all()
    assert len(conversations) == 1
    # The AI category is no longer persisted — it routes knowledge docs and adjusts the
    # score inside this run and is then discarded. The column now holds the customer's
    # own subject line instead (migration 0041).
    assert conversations[0].inquiry_subject == "Bulk dubbing quote"


def test_a_draft_that_finishes_after_the_ticket_moved_is_closed_on_the_spot(db_session) -> None:
    """미팅 링크가 나가는 동안 쓰이고 있던 초안.

    handle() 의 단계 확인은 **접수 시점 한 번**뿐인데 초안 작성은 몇 분이 걸립니다. 그 사이에
    단계가 옮겨지면(미팅 링크 발송, HubSpot 에서의 답장, 콘솔 보드 이동) 완성된 초안은 늦은
    답입니다. 발송 대기에 올리지도, 검토 요청을 보내지도 않습니다 — 그리고 이 대화에는 다시
    아무 이벤트도 오지 않으므로, 여기서 안 닫으면 아무도 안 닫습니다.
    """
    real_draft_reply = InboundAgent._draft_reply

    def move_the_stage_while_drafting(self, contact_info, classification, conv_id, lang):
        draft = real_draft_reply(self, contact_info, classification, conv_id, lang)
        conversation = db_session.get(Conversation, conv_id)
        conversation.stage = "meeting_link_sent"
        db_session.commit()
        return draft

    with patch("src.agents.inbound.SessionLocal", return_value=db_session), patch.object(
        InboundAgent, "_draft_reply", move_the_stage_while_drafting
    ), patch("src.agents.inbound.notify_approval_once") as notify:
        result = InboundAgent(llm=_mock_llm(), hubspot=None).handle(
            {
                "object_id": "hs-race",
                "email": "buyer@acme.co.kr",
                "full_name": "Kim Buyer",
                "company": "Acme Corp",
                "last_message": "We want to purchase your product.",
                "subject": "Bulk dubbing quote",
            }
        )

    reply = db_session.get(Message, result["message_id"])
    assert reply is None, "나가지 않은 초안은 지웁니다 (2026-08-19)"
    notify.assert_not_called()


def test_a_nameless_ticket_takes_the_subject_a_later_event_brings(db_session) -> None:
    """One ticket produces several events — webhook, poller, ticket change. The subject
    used to be written by the Conversation constructor only, so whichever event happened
    to create the row decided the ticket name forever: if that one carried none (a
    HubSpot ticket fetch that failed, a contact-only webhook), the board showed
    "(제목 없음)" for a ticket every later event knew the name of."""
    with patch("src.agents.inbound.SessionLocal", return_value=db_session):
        agent = InboundAgent(llm=_mock_llm(), hubspot=None)
        base = {
            "object_id": "hs-late-subject",
            "email": "buyer@nameless.co.kr",
            "full_name": "Kim Buyer",
            "ticket_id": "T-late-subject",
            "last_message": "안녕하세요, 문의드립니다.",
        }
        agent._persist_placeholder({**base, "subject": ""}, "email", "ko")
        conversation = db_session.query(Conversation).one()
        assert conversation.inquiry_subject is None

        agent._persist_placeholder({**base, "subject": "더빙 단가 문의"}, "email", "ko")

    assert db_session.query(Conversation).one().inquiry_subject == "더빙 단가 문의"


def test_personal_domain_not_stored(db_session) -> None:
    """Personal/free-email senders (gmail) must not get a company domain — otherwise
    unrelated customers would be grouped and their history cross-exposed."""
    llm = _mock_llm()
    with patch("src.agents.inbound.SessionLocal", return_value=db_session):
        agent = InboundAgent(llm=llm, hubspot=None)
        agent.handle(
            {
                "object_id": "hs-personal",
                "occurred_at": "2026-05-14T10:30:00Z",
                "email": "someone@gmail.com",
                "full_name": "Personal User",
                "last_message": "Hi, a question.",
            }
        )
    c = db_session.query(Contact).filter_by(normalized_email="someone@gmail.com").first()
    assert c is not None
    assert c.domain is None


def test_inbound_dedup(db_session) -> None:
    llm = _mock_llm()

    event = {
        "object_id": "hs-456",
        "occurred_at": "2026-05-14T11:00:00Z",
        "email": "dup@example.com",
        "full_name": "Dup User",
        "last_message": "Hello",
    }

    with patch("src.agents.inbound.SessionLocal", return_value=db_session):
        agent = InboundAgent(llm=llm, hubspot=None)
        r1 = agent.handle(event)
        r2 = agent.handle(event)

    assert r1 is not None
    assert r2 is not None
    assert r2["status"] == "skipped_existing_pending"
    assert db_session.query(Message).filter_by(direction="outgoing").count() == 1


def test_durable_retry_resumes_linked_placeholder(db_session, db_session_factory) -> None:
    """A lease retry finishes the same draft instead of leaving it spinning forever."""
    now = datetime.now(timezone.utc)
    job = InboundJob(
        event_key="hubspot:ticket:T-resume:created",
        source="webhook",
        payload={"ticket_id": "T-resume"},
        status="processing",
        attempts=1,
        available_at=now,
        locked_at=now,
    )
    db_session.add(job)
    db_session.commit()

    info = {
        "object_id": "hs-resume",
        "ticket_id": "T-resume",
        "ticket_stage": settings.HUBSPOT_TICKET_STAGE_NEW,
        "email": "resume@example.com",
        "full_name": "Resume User",
        "company": "Resume Co",
        "country": "us",
        "last_message": "Please tell me about the service.",
    }
    with patch("src.agents.inbound.SessionLocal", db_session_factory):
        agent = InboundAgent(llm=_mock_llm(), hubspot=None)
        message_id, _, _ = agent._persist_placeholder(
            info, "email", "en", inbound_job_id=job.id
        )

        db_session.expire_all()
        assert db_session.get(InboundJob, job.id).payload["draft_message_id"] == message_id

        result = agent.handle(
            {
                **info,
                "_inbound_job_id": job.id,
                "_draft_message_id": message_id,
            }
        )

    assert result["message_id"] == message_id
    assert db_session.query(Message).filter_by(direction="inbound").count() == 1
    detailed = (
        db_session.query(Message)
        .filter(Message.direction == "outgoing", Message.prompt_variant.is_(None))
        .all()
    )
    assert len(detailed) == 1
    assert detailed[0].status == "pending_approval"


def test_a_retry_whose_draft_was_deleted_does_not_bring_the_inquiry_back(
    db_session, db_session_factory, monkeypatch
) -> None:
    """2026-11-05 운영 사고. 초안을 쓰는 동안 티켓이 다른 파이프라인으로 옮겨졌고 웹훅이 대화와
    초안을 지웠다. 실패한 작업이 재시도되며 **작업에 남은 초안 번호**로 New 관문을 비켜 갔고, 지워진
    연락처 · 대화(New) · 초안을 새로 만들었다. 그 티켓은 이미 우리 파이프라인 밖이라 아무도 다시 안
    내렸다. 번호만 남은 초안은 이어 쓰기가 아니라 새 접수다 — 단계부터 다시 본다."""
    from src.agents.hubspot_reconcile import delete_conversation

    monkeypatch.setattr(settings, "HUBSPOT_TICKET_STAGE_NEW", "1172180243")
    now = datetime.now(timezone.utc)
    job = InboundJob(
        event_key="hubspot:ticket:T-left:created",
        source="webhook",
        payload={"ticket_id": "T-left"},
        status="processing",
        attempts=1,
        available_at=now,
        locked_at=now,
    )
    db_session.add(job)
    db_session.commit()

    info = {
        "object_id": "hs-left",
        "ticket_id": "T-left",
        "ticket_stage": "1172180243",
        "email": "anchor@example.com",
        "full_name": "Anchor Buyer",
        "last_message": "AI 앵커 서비스 이용 관련 문의드립니다.",
    }
    with patch("src.agents.inbound.SessionLocal", db_session_factory), patch(
        "src.agents.hubspot_reconcile.SessionLocal", db_session_factory
    ):
        agent = InboundAgent(llm=_mock_llm(), hubspot=None)
        message_id, conv_id, _ = agent._persist_placeholder(
            info, "email", "ko", inbound_job_id=job.id
        )
        # 2분 뒤 티켓이 다른 팀 파이프라인으로 — 웹훅이 대화를 지운다.
        delete_conversation(conv_id, "T-left")

        # 그 사이 실패한 작업이 재시도된다. 지금 티켓은 다른 파이프라인의 단계다.
        result = agent.handle(
            {
                **info,
                "ticket_stage": "555000111",
                "_inbound_job_id": job.id,
                "_draft_message_id": message_id,
            }
        )

    assert result["status"] == "skipped_not_new"
    db_session.expire_all()
    assert db_session.query(Conversation).filter_by(hubspot_ticket_id="T-left").count() == 0
    assert db_session.query(Message).count() == 0
    assert db_session.query(Contact).count() == 0


def test_later_contact_reply_marks_latest_sent_message_answered(db_session) -> None:
    llm = _mock_llm()
    first_event = {
        "object_id": "hs-returning",
        "occurred_at": "2026-05-14T11:00:00Z",
        "email": "returning@example.com",
        "full_name": "Returning Buyer",
        "last_message": "Please send pricing.",
    }
    second_event = {
        **first_event,
        "occurred_at": "2026-05-15T11:00:00Z",
        "last_message": "Thanks. Can we meet tomorrow?",
    }

    with patch("src.agents.inbound.SessionLocal", return_value=db_session):
        agent = InboundAgent(llm=llm, hubspot=None)
        first = agent.handle(first_event)
        sent = db_session.get(Message, first["message_id"])
        sent.status = "sent"
        sent.sent_at = sent.created_at
        db_session.commit()

        second = agent.handle(second_event)

    assert second is not None
    assert db_session.get(Message, first["message_id"]).replied is True
    # 자동 초안은 첫 회신 한 번뿐입니다 (0064 시점의 운영자 결정). 두 번째 고객 메시지는
    # 기록되고 첫 회신을 "답변됨" 으로 표시하지만, 초안을 하나 더 만들지 않습니다 — 그
    # 이후 회신은 사람이 직접 등록합니다.
    assert second["status"] == "skipped_reply_exists"
    assert second["message_id"] is None
    assert db_session.query(Message).filter_by(direction="outgoing").count() == 1
    assert db_session.query(Message).filter_by(direction="inbound").count() == 2


def test_test_sent_reply_is_marked_answered_in_safe_mode(db_session) -> None:
    """Pre-launch safe mode stores "test_sent", not "sent" — replies must still count.

    Matching only status=="sent" left Message.replied permanently False before
    go-live, zeroing the reply-rate report and /messages?status=replied.
    """
    llm = _mock_llm()
    first_event = {
        "object_id": "hs-safe-mode-reply",
        "occurred_at": "2026-05-14T11:00:00Z",
        "email": "safemode@example.com",
        "full_name": "Safe Mode Buyer",
        "last_message": "Please send pricing.",
    }
    second_event = {
        **first_event,
        "occurred_at": "2026-05-15T11:00:00Z",
        "last_message": "Thanks. Can we meet tomorrow?",
    }

    with patch("src.agents.inbound.SessionLocal", return_value=db_session):
        agent = InboundAgent(llm=llm, hubspot=None)
        first = agent.handle(first_event)
        sent = db_session.get(Message, first["message_id"])
        sent.status = "test_sent"  # what safe mode actually writes
        sent.sent_at = sent.created_at
        db_session.commit()

        agent.handle(second_event)

    assert db_session.get(Message, first["message_id"]).replied is True


def test_inbound_channel_selection() -> None:
    agent = InboundAgent(llm=_mock_llm(), hubspot=None)

    assert agent._pick_channel({"email": "a@b.com", "phone": "+821012345678"}) == "email"
    assert agent._pick_channel({"email": "a@b.com"}) == "email"
    assert agent._pick_channel({}) == "none"


def test_inbound_skips_ticket_outside_new_stage(monkeypatch) -> None:
    from src.agents.inbound import _processed
    from src.common.config import settings

    monkeypatch.setattr(settings, "HUBSPOT_TICKET_STAGE_NEW", "1")
    agent = InboundAgent.__new__(InboundAgent)
    agent.llm = _mock_llm()
    agent.hubspot = None
    agent._fetch_contact = MagicMock(
        return_value={
            "object_id": "hs-stage",
            "ticket_id": "ticket-1",
            "ticket_stage": "2",
            "last_message": "Question",
        }
    )
    _processed.discard("hs-stage:stage-test")

    result = agent.handle({"object_id": "hs-stage", "occurred_at": "stage-test"})

    assert result["status"] == "skipped_not_new"


def test_inbound_enriched_from_hubspot(db_session, monkeypatch) -> None:
    # This test asserts on the *classify* call (call_args_list[0]) and on
    # email/deal enrichment — not domain enrichment. Disable domain enrichment so
    # it doesn't fire an earlier LLM call (which would shift call_args_list).
    from src.common.config import settings

    monkeypatch.setattr(settings, "INBOUND_DOMAIN_ENRICHMENT_ENABLED", False)
    llm = _mock_llm()

    mock_hs = MagicMock()
    mock_hs.get_contact_sync.return_value = ContactDTO(
        id="hs-999",
        email="enriched@acme.co.kr",
        firstname="Kim",
        lastname="Enriched",
        company="Acme Enriched",
        phone="+8210-1234",
        country="korea",
        lifecyclestage="opportunity",
    )
    mock_hs.get_recent_emails_sync.return_value = [
        EngagementDTO(
            id="e1", type="email", subject="Previous email", body="We discussed pricing."
        ),
    ]
    mock_hs.get_associated_deals_sync.return_value = [
        DealDTO(id="d1", name="Acme Deal", stage="negotiation", amount="50000"),
    ]

    with patch("src.agents.inbound.SessionLocal", return_value=db_session):
        agent = InboundAgent(llm=llm, hubspot=mock_hs)
        result = agent.handle(
            {
                "object_id": "hs-999",
                "occurred_at": "2026-05-14T12:00:00Z",
                "email": "orig@acme.co.kr",
                "full_name": "Orig Name",
                "last_message": "We want to proceed.",
            }
        )

    assert result is not None

    # Find the classify call by name — language detection now runs before it, so it's
    # no longer guaranteed to be call index 0.
    classify_call = next(c for c in llm.complete.call_args_list if "classify" in c[0][0])
    classify_vars = classify_call[0][1]
    assert classify_vars["contact_name"] == "Kim Enriched"
    assert "Previous email" in classify_vars["enrichment_context"]
    assert "Acme Deal" in classify_vars["enrichment_context"]

    contacts = db_session.query(Contact).all()
    assert contacts[0].normalized_email == "enriched@acme.co.kr"


def test_inbound_passes_knowledge_docs_to_draft(db_session) -> None:
    """When classification matches a knowledge_base doc, its body must reach the draft prompt."""
    knowledge.reset_cache()
    doc = PolicySource(
        label="Plans", title="Plans", doc_key="p" * 32, mode="knowledge", body="Starter plan starts at 99k KRW.")
    db_session.add(doc)
    db_session.commit()

    llm = _mock_llm()
    with patch("src.agents.inbound.SessionLocal", return_value=db_session):
        agent = InboundAgent(llm=llm, hubspot=None)
        agent.handle(
            {
                "object_id": "hs-kb-1",
                "occurred_at": "2026-05-14T13:00:00Z",
                "email": "kb@acme.co.kr",
                "full_name": "KB Tester",
                "last_message": "What plans do you offer?",
            }
        )

    # 고른 문서는 회사 문서와 함께 초안 호출의 system 으로 갑니다(정리된 지식, 2026-10-06).
    draft_call = next(c for c in llm.complete.call_args_list if "draft_reply" in c[0][0])
    knowledge_text = draft_call.kwargs["knowledge"]
    assert "Plans" in knowledge_text
    assert "Starter plan starts at 99k KRW." in knowledge_text
    assert "knowledge_docs" not in draft_call[0][1]


def test_a_spam_classification_still_gets_documents(db_session) -> None:
    """It used to be refused at the door. 영업·홍보 목적의 문의에도 회신은 나가고,
    그 회신이 볼 것이 소개 문서입니다 — so the one reply written from no source at all
    was exactly the one this rule produced. What to send is the operator's call on the
    draft, not something decided by withholding the documents."""
    knowledge.reset_cache()
    doc = PolicySource(
        label="General", title="General", doc_key="g" * 32, mode="knowledge", body="Always-on company info.")
    db_session.add(doc)
    db_session.commit()

    llm = MagicMock()

    def side_effect(prompt_name, variables=None, schema=None, **kw):
        if "classify" in prompt_name:
            return ClassifyResult(category="spam", reasoning="Junk")
        if "draft_reply" in prompt_name:
            return DraftResult(subject="", body="Thanks for reaching out.", language="en")
        return "ok"

    llm.complete = MagicMock(side_effect=side_effect)

    with patch("src.agents.inbound.SessionLocal", return_value=db_session):
        agent = InboundAgent(llm=llm, hubspot=None)
        agent.handle(
            {
                "object_id": "hs-spam-1",
                "occurred_at": "2026-05-14T14:00:00Z",
                "email": "spam@example.com",
                "full_name": "Spammer",
                "last_message": "BUY VIAGRA CHEAP",
            }
        )

    draft_call = next(c for c in llm.complete.call_args_list if "draft_reply" in c[0][0])
    assert "Always-on company info." in draft_call.kwargs["knowledge"]
