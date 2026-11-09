"""Polling fallback that durably enqueues HubSpot tickets missed by webhooks."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from ..common.config import settings
from ..db.models import Conversation, Event
from ..db.session import SessionLocal
from ..integrations.hubspot import HubSpotClient, HubSpotNotConfigured
from .inbound_worker import enqueue_inbound_ticket

logger = logging.getLogger(__name__)

TICKET_POLL_MARKER_KIND = "inbound_ticket_poll_marker"
TICKET_PROCESSED_KIND = "inbound_ticket_processed"
STAGE_POLL_MARKER_KIND = "hubspot_stage_poll_marker"
POLL_OVERLAP = timedelta(minutes=15)
POLL_BATCH_SIZE = 1000


def _ticket_changed_at(ticket: object) -> datetime | None:
    value = getattr(ticket, "updated_at", None)
    if not isinstance(value, datetime):
        value = getattr(ticket, "created_at", None)
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=value.tzinfo or timezone.utc)


def _get_last_ticket_poll_at() -> datetime:
    with SessionLocal() as session:
        row = (
            session.query(Event)
            .filter(Event.kind == TICKET_POLL_MARKER_KIND)
            .order_by(Event.created_at.desc())
            .first()
        )
    if row and row.payload and "poll_at" in row.payload:
        return datetime.fromisoformat(row.payload["poll_at"])
    return datetime.now(timezone.utc) - timedelta(hours=settings.INBOUND_INITIAL_LOOKBACK_HOURS)


def _save_ticket_poll_marker(poll_at: datetime) -> None:
    with SessionLocal() as session:
        session.add(Event(kind=TICKET_POLL_MARKER_KIND, payload={"poll_at": poll_at.isoformat()}))
        session.commit()


def _is_ticket_already_processed(ticket_id: str) -> bool:
    return ticket_id in _processed_ticket_ids()


def _processed_ticket_ids() -> set[str]:
    """Compatibility log used by InboundAgent after a successful draft."""
    with SessionLocal() as session:
        rows = session.query(Event).filter(Event.kind == TICKET_PROCESSED_KIND).all()
    return {row.payload["ticket_id"] for row in rows if row.payload and row.payload.get("ticket_id")}


def _mark_ticket_processed(ticket_id: str) -> None:
    with SessionLocal() as session:
        session.add(Event(kind=TICKET_PROCESSED_KIND, payload={"ticket_id": ticket_id}))
        session.commit()


def poll_tickets_once() -> int:
    """Discover and enqueue tickets missed by webhooks."""
    try:
        hubspot = HubSpotClient()
    except HubSpotNotConfigured:
        logger.warning("HubSpot not configured, skipping ticket poll")
        return 0

    last_poll = _get_last_ticket_poll_at()
    search_after = last_poll - POLL_OVERLAP
    now = datetime.now(timezone.utc)
    logger.info("Ticket poller checking tickets changed after %s", search_after.isoformat())
    queued = 0
    cursor = search_after
    while True:
        try:
            tickets = hubspot.search_tickets_sync(
                created_after=cursor,
                pipeline_stage=settings.HUBSPOT_TICKET_STAGE_NEW or None,
                limit=POLL_BATCH_SIZE,
            )
        except Exception:
            logger.exception("HubSpot ticket search failed during poll")
            return queued

        last_changed_at: datetime | None = None
        for ticket in tickets:
            try:
                changed_at = _ticket_changed_at(ticket)
                was_queued = enqueue_inbound_ticket(
                    ticket.id,
                    source="poller",
                    occurred_at=(changed_at or now).isoformat(),
                    event_type="ticket_changed" if changed_at else "ticket_created",
                    occurrence_key=changed_at.isoformat() if changed_at else None,
                )
            except Exception:
                # Keep the old watermark so the next poll repeats this durable write.
                logger.exception("Ticket poll failed to enqueue ticket %s", ticket.id)
                return queued
            if was_queued:
                queued += 1
            if changed_at and (last_changed_at is None or changed_at > last_changed_at):
                last_changed_at = changed_at

        if len(tickets) < POLL_BATCH_SIZE:
            break
        if last_changed_at is None or last_changed_at <= cursor:
            # Advancing the watermark here could drop tickets. Keep it unchanged and
            # retry the overlap window after the malformed/non-advancing result clears.
            logger.error("Ticket poll page was full but had no advancing modification time")
            return queued
        cursor = last_changed_at

    _save_ticket_poll_marker(now)
    logger.info("Ticket poller tick complete: %d tickets queued", queued)
    return queued


def _get_last_stage_poll_at() -> datetime:
    with SessionLocal() as session:
        row = (
            session.query(Event)
            .filter(Event.kind == STAGE_POLL_MARKER_KIND)
            .order_by(Event.created_at.desc())
            .first()
        )
    if row and row.payload and "poll_at" in row.payload:
        return datetime.fromisoformat(row.payload["poll_at"])
    return datetime.now(timezone.utc) - timedelta(hours=settings.INBOUND_INITIAL_LOOKBACK_HOURS)


def reconcile_ticket_stages_once() -> int:
    """Catch HubSpot ticket moves the webhook never delivered — and tickets we never had.

    The webhook is best-effort: a missed delivery, a bulk edit, or an import moves a
    ticket with no ``propertyChange`` reaching us. This sweeps every ticket touched
    since the last run — across ALL stages, unlike ``poll_tickets_once`` which
    deliberately searches only the New stage — and realigns our copy.

    **모르는 티켓은 주워 옵니다.** 접수 경로가 New 만 보므로, 다른 파이프라인에서 끌려왔거나
    처음부터 다른 단계로 만들어진 티켓은 행 자체가 없었습니다. 그러면 단계 동기화는 고칠
    대상이 없어 조용히 지나가고, 화면 건수가 허브스팟보다 적습니다.

    검색을 **우리 파이프라인으로 좁힙니다.** 예전에는 포털 전체를 훑었는데(다른 단계 id 는
    어차피 매핑에 없어 무해했습니다), 주워 오기 시작하면 그건 무해하지 않습니다 — CS·지원
    파이프라인의 티켓 수백 건이 이 콘솔로 들어옵니다.

    **그래서 밖으로 나간 티켓은 따로 한 번 더 검색합니다** (2026-11-09). 좁힌 검색은 우리
    파이프라인을 떠난 티켓을 다시 못 만나고, 그 이동을 아는 길이 웹훅 한 번뿐이었습니다 — 그
    한 번이 대화가 아직 없을 때 오면 문의가 목록에 영영 남았습니다(2026-11-05, 초안을 쓰던
    작업이 지워진 대화를 되살렸다). 두 번째 검색은 「우리 파이프라인 밖에서 바뀐 티켓」이고
    (실측 하루 14건 안팎), 그중 **우리가 들고 있는 것만** 내립니다 — 주워 오지 않으므로 CS
    티켓이 들어올 길은 여전히 없습니다(`stage_sync.release_tickets_moved_out`).

    Read-only against HubSpot; the only writes are to our own tables. Returns the number
    of conversations that were adopted, moved, or released because they left our pipeline.
    """
    try:
        hubspot = HubSpotClient()
    except HubSpotNotConfigured:
        return 0

    from .hubspot_backfill import B2B_PIPELINE_ID, adopt_ticket
    from .stage_sync import (
        release_tickets_moved_out,
        sync_stage_from_hubspot,
        sync_ticket_subject,
    )

    last_poll = _get_last_stage_poll_at()
    now = datetime.now(timezone.utc)
    try:
        tickets = hubspot.search_tickets_sync(
            created_after=last_poll - POLL_OVERLAP,
            pipeline_stage=None,  # every stage — that is the whole point
            pipeline=B2B_PIPELINE_ID,
            limit=POLL_BATCH_SIZE,
        )
    except Exception:
        logger.exception("HubSpot stage reconcile search failed")
        return 0

    # 우리가 아는 티켓을 **한 번에** 확인합니다. 티켓마다 조회하면 스윕 한 번이 수백
    # 왕복이고, 허브스팟 왕복은 정말 새 티켓에만 나야 합니다.
    ids = [str(ticket.id) for ticket in tickets if ticket.id]
    known: set[str] = set()
    if ids:
        with SessionLocal() as session:
            known = {
                row
                for row in session.scalars(
                    select(Conversation.hubspot_ticket_id).where(
                        Conversation.hubspot_ticket_id.in_(ids)
                    )
                )
            }

    changed = 0
    for ticket in tickets:
        try:
            if str(ticket.id) not in known:
                # **모르는 티켓은 주워 옵니다.** 접수 경로는 New 에 도착한 것만 들여오므로,
                # 영업이 다른 파이프라인에서 끌어오거나 처음부터 Negotiating·Lost·Not a Fit
                # 으로 만든 티켓은 우리 쪽에 행이 없었습니다. 단계 동기화는 그때 고칠 대상이
                # 없어 조용히 지나갔고, 화면 건수가 허브스팟보다 적었습니다. 메일도 초안도
                # 만들지 않습니다 — `adopt_ticket` 의 docstring 을 보세요.
                if adopt_ticket(ticket):
                    changed += 1
                continue
            # 이름도 같이 맞춥니다. **호출이 안 늘어납니다** — 이 티켓은 이미 통째로
            # 받아 왔고 `subject` 가 그 안에 들어 있습니다.
            moved = sync_stage_from_hubspot(ticket.id, ticket.pipeline_stage, source="poller")
            renamed = sync_ticket_subject(ticket.id, ticket.subject)
            if moved or renamed:
                changed += 1
        except Exception:
            # One bad ticket must not abort the sweep or hold back the watermark.
            logger.exception("Stage reconcile failed for ticket %s", ticket.id)

    # 우리 파이프라인 밖에서 바뀐 티켓 — 그중 우리가 들고 있는 것은 나간 티켓입니다(docstring).
    try:
        moved_out = hubspot.search_tickets_sync(
            created_after=last_poll - POLL_OVERLAP,
            exclude_pipeline=B2B_PIPELINE_ID,
            limit=POLL_BATCH_SIZE,
        )
    except Exception:
        # 워터마크를 안 밉니다. 이 검색이 빠진 창을 다음 회차가 처음부터 다시 봅니다 —
        # 위의 단계 맞추기 · 주워 오기는 같은 티켓을 두 번 봐도 결과가 같습니다.
        logger.exception("HubSpot search for tickets that left our pipeline failed")
        return changed
    changed += release_tickets_moved_out([ticket.id for ticket in moved_out])

    # 페이지가 꽉 찼다는 것은 허브스팟에 더 있다는 뜻이고, 정렬이 오름차순이라 **안 읽은
    # 쪽이 더 최신**입니다. 워터마크를 `now` 로 밀면 그 티켓들은 다음 스윕의 창 밖으로
    # 나가 영영 안 돌아옵니다. 읽은 데까지만 옮깁니다 — `poll_tickets_once` 가 같은 이유로
    # 이미 그렇게 합니다. 검색이 둘이라 둘 중 덜 읽은 쪽에 맞춥니다.
    for page in (tickets, moved_out):
        if len(page) >= POLL_BATCH_SIZE:
            read_upto = [stamp for stamp in map(_ticket_changed_at, page) if stamp]
            if read_upto:
                now = min(now, max(read_upto))
    with SessionLocal() as session:
        session.add(Event(kind=STAGE_POLL_MARKER_KIND, payload={"poll_at": now.isoformat()}))
        session.commit()
    if changed:
        logger.info("Stage reconcile: %d conversation(s) realigned to HubSpot", changed)
    return changed


async def run_poller() -> None:
    """Run the polling fallback and sheet backfill at the configured interval."""
    interval = settings.INBOUND_POLL_INTERVAL_SECONDS
    logger.info("Inbound ticket poller started (interval=%ds)", interval)
    while True:
        # **단계마다 따로 잡습니다.** 예전에는 try 하나가 일곱 단계를 전부 감쌌고, 그래서
        # 앞 단계 하나가 터지면 뒤 단계는 그 회차를 통째로 굶었습니다 — 단계 동기화는 두
        # 번째라 앞에 둘이나 있습니다. 한 단계가 실패해도 나머지는 돌아야 합니다.
        for name, run in _poller_steps():
            try:
                await asyncio.to_thread(run)
            except Exception:
                logger.exception("Inbound poller step %s failed", name)
        # **회차가 끝나면 남는 자리를 돌려줍니다.** 한 바퀴에 허브스팟 응답 수십 건을
        # 파싱하는데, 그게 끝나도 glibc 는 그 페이지를 자기 힙에 쥐고 있습니다 — 갓 뜬
        # 인스턴스 120 MB 가 하루 만에 350 MB 에서 평평해지던 이유입니다(2026-09-09 실측).
        from ..common.memory import release

        await asyncio.to_thread(release, "폴러 회차")
        await asyncio.sleep(interval)


def _fill_company_websites() -> int:
    """연락처의 회사 주소 백필 한 회차. 허브스팟이 설정 안 돼 있으면 아무 일도 안 합니다."""
    from ..integrations.hubspot import HubSpotClient, HubSpotNotConfigured
    from .contact_sync import fill_missing_websites

    try:
        client = HubSpotClient()
    except HubSpotNotConfigured:
        return 0
    return fill_missing_websites(client)


def _poller_steps() -> list[tuple[str, object]]:
    """한 회차에 도는 일들. 순서가 뜻을 갖습니다 — 접수가 먼저, 단계 맞추기가 그다음.

    임포트를 함수 안에 두는 것은 예전 그대로입니다(기동 때 무거운 모듈을 안 끌어옵니다).
    """
    from functools import partial

    from ..llm.organizer import organize_pending
    from .hubspot_backfill import process_requested_hubspot_backfill
    from .inbound import cache_korean_inquiries
    from .summaries import backfill_interaction_digests
    from .sheet_sync import (
        process_requested_sheet_sync,
        sync_pending_inbound_rows,
        sync_pending_order_rows,
    )
    from .followup_sequence import run_followup_sequence_once
    from .mailbox_sync import sync_mailboxes_once
    from .ticket_history import advance_answered_elsewhere_once, run_pending_ticket_history
    from .worker_heartbeat import record_worker_heartbeat

    return [
        ("heartbeat", partial(record_worker_heartbeat, "poller", min_interval_seconds=0)),
        ("poll_tickets", poll_tickets_once),
        ("reconcile_stages", reconcile_ticket_stages_once),
        # 접수 때 못 채운 문의 번역을 조금씩 메웁니다 — 이 기능이 생기기 전의 옛 행과,
        # 그때 모델이 안 되던 건입니다. 기다리는 사람이 없는 자리라 여기 둡니다.
        ("cache_korean", cache_korean_inquiries),
        # 요약이 비어 있는 기록에 한 줄을 채웁니다 — 화면이 본문 앞머리를 대신 보여 주던
        # 줄들입니다. **길이와 무관하게 줄마다 모델을 부릅니다**(`one_line(always=True)`,
        # 2026-09-03 운영자 지시) — 회차마다 flash 호출 20건이고, 남은 건수가 0 이 되면
        # 저절로 멎습니다. 위 번역 백필과 같은 성격이라 나란히 둡니다: 기다리는 사람이
        # 없고, 한 회차가 실패해도 다음 회차가 이어서 합니다.
        ("interaction_digests", backfill_interaction_digests),
        # 콘솔 문서(정책 문서 · 이메일 템플릿)를 구간으로 나누고 꼬리표를 답니다 (0130).
        # 회차마다 지도가 없거나 낡은 문서 **한 편**이고, 다 정리돼 있으면 조회 두어 번으로
        # 끝납니다. 저장 라우트가 모델을 안 기다리는 이유가 이 단계입니다 — 정리되기 전까지 그
        # 문서는 예전처럼 본문 통째로 초안에 갑니다.
        ("knowledge_organizer", organize_pending),
        # 티켓별 대화를 조금씩 받아옵니다. 한 바퀴를 다 돌면 가장 오래된 것부터 다시
        # 도므로, 지난 대화를 메우는 일과 새로 쌓인 대화를 따라잡는 일이 한 단계입니다.
        ("ticket_history", run_pending_ticket_history),
        # 연락처의 회사 주소를 조금씩 채웁니다 (0111). 2026-09-09 에 2분 연락처 스윕을
        # 없애면서 여기로 왔습니다 — 대기열이 `website IS NULL` 이라 다 채우면 저절로
        # 멎고, 그때는 허브스팟 왕복이 0 입니다. 급한 값이 아니라 10분이면 넉넉합니다.
        ("contact_websites", _fill_company_websites),
        # 연결된 개인 사서함에서 **우리가 아는 연락처의 메일만** 주워 옵니다 (0115).
        # 허브스팟이 못 보는 자리이고, 붙을 자리(그 고객의 최신 대화)가 있으면 바로 붙습니다 —
        # 앞의 `ticket_history` 뒤에 도는 이유: 허브스팟 줄이 먼저 서 있어야 같은 메일의 사본을
        # `same_mail` 로 알아보고 건너뜁니다(2026-09-15).
        # 연결된 사서함이 없으면 아무 일도 안 합니다 — 조회조차 안 나갑니다.
        ("personal_mailboxes", sync_mailboxes_once),
        # 콘솔 밖(허브스팟 받은편지함 · 개인 메일함)에서 첫 답이 나간 New 티켓을 Contacted · 협의 중으로 (2026-10-08).
        # 두 수집기 뒤라 그 메일이 이미 들어와 있다. 후보(New + 나간 이메일 줄)가 없으면 조회 한 번이다.
        ("answered_elsewhere", advance_answered_elsewhere_once),
        # Contacted 후속 리마인더 3·5·7일 (2026-09-17). **두 수집기 뒤에** 돕니다 — 허브스팟
        # 스레드와 개인 사서함이 다 들어온 뒤에 「답장이 왔나」를 봐야 합니다.
        # `FOLLOWUP_SEQUENCE_SINCE` 가 비면 조회조차 안 나갑니다.
        ("followup_sequence", run_followup_sequence_once),
        ("hubspot_backfill", process_requested_hubspot_backfill),
        ("sheet_inbound", sync_pending_inbound_rows),
        ("sheet_orders", sync_pending_order_rows),
        ("sheet_full_sync", process_requested_sheet_sync),
    ]
