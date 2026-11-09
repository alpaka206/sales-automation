"""HubSpot CRM v3 async client."""

from __future__ import annotations

import asyncio
import html as _html
import logging
import random
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

from ..common.config import settings
from ..common.safe_mode import guard_external_write
from .hubspot_models import ContactDTO, DealDTO, EngagementDTO, TicketDTO
from .delivery import DeliveryPermanentError, DeliveryTransientError, DeliveryUnknown

logger = logging.getLogger(__name__)

# [B2B] AI Dubbing 티켓 파이프라인. **여기 있는 이유**: 티켓을 만들 때 어느 파이프라인에
# 넣을지가 이 파일의 일인데, 원래 `agents/hubspot_backfill` 에 있어서 그리로 import 하면
# 순환이 됩니다(그 모듈이 이 파일을 씁니다). 쓰는 곳이 다섯인데 값은 하나여야 하므로,
# 저쪽은 여기서 가져다 다시 내보냅니다.
B2B_PIPELINE_ID = "798618015"

BASE_URL = "https://api.hubapi.com"

# HubSpot stores rich-text fields (notes, emails sometimes) as HTML. We want plain
# text so the LLM prompts and the approval UI stay clean. Keep paragraph breaks but
# drop every tag and decode entities. Good enough for the simple markup HubSpot emits;
# if HubSpot ever sends pathological markup we can swap in BeautifulSoup.
_BR_RE = re.compile(r"<\s*br\s*/?\s*>", flags=re.IGNORECASE)
_BLOCK_END_RE = re.compile(r"</\s*(p|div|li|h[1-6])\s*>", flags=re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_MULTI_SPACE_RE = re.compile(r"[ \t]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")


def _html_to_text(s: str | None) -> str | None:
    if not s:
        return s
    s = _BR_RE.sub("\n", s)
    s = _BLOCK_END_RE.sub("\n", s)
    s = _TAG_RE.sub("", s)
    s = _html.unescape(s)
    s = _MULTI_SPACE_RE.sub(" ", s)
    s = _MULTI_NEWLINE_RE.sub("\n\n", s)
    return s.strip() or None


# HubSpot REST returns 429 when over the per-second cap (default 100/10s). 5xx are
# also transient. We retry both with full-jitter exponential backoff.
_RETRY_STATUS = {429, 500, 502, 503, 504}
_MAX_RETRIES = 4


# 허브스팟이 인박스마다 자동 발급하는 전달 주소. 사람이 고를 주소가 아닙니다.
_RELAY_SUFFIXES = (".hs-inbox.com", ".hubspot-inbox.com")


def _is_hubspot_relay(address: str) -> bool:
    domain = (address or "").rsplit("@", 1)[-1].strip().lower()
    return domain.endswith(_RELAY_SUFFIXES)


# 살아 있는 이메일 채널 계정 목록의 캐시. 이 목록이 바뀌는 것은 운영자가 허브스팟 포털에서
# 인박스를 연결하거나 끊을 때뿐이라, 티켓을 열 때마다 물을 값이 아닙니다.
# 프로세스 안에만 삽니다 — 워커가 여럿이면 워커마다 한 시간에 한 번입니다.
# 읽는 곳은 발신 고르개(`list_sender_accounts`)와 리마인더(`followup_sequence._hubspot_reply`)입니다.
# 캐시가 **원본 목록**인 이유: 결과를 따로 재우면 같은 목록을 한 시간에 두 번 받고
# `tests/conftest.py` 가 비우는 자리도 둘이 됩니다.
_SENDER_ACCOUNTS_TTL = 3600.0
_SENDER_ACCOUNTS_CACHE: tuple[float, list[dict]] | None = None


@dataclass(frozen=True)
class ConversationReplyContext:
    """The existing HubSpot thread and connected email account used for a reply."""

    thread_id: str
    channel_id: str
    channel_account_id: str


def cross_inbox_attempt(context: ConversationReplyContext) -> ConversationReplyContext | None:
    """기본 발신 주소가 이미 정해진 것과 다르면, **같은 스레드에 그 계정만 얹은** 한 번의 시도.

    「같은 인박스여야 한다」는 허브스팟의 규칙이 아니라 우리가 건 안전장치입니다. 폼으로
    들어온 문의는 대화가 `Inbox` 인박스에만 서는데 기본 발신 주소는 `GTM Marketing` 에 있어서,
    그 안전장치 때문에 **한 건도** 그 주소로 못 나갔습니다. 읽기로는 가릴 수 없으므로
    (actor 때와 같습니다: 조회 200, 발송 400) 발송이 직접 답하게 합니다.

    ``None`` 이면 시도할 것이 없다는 뜻입니다 — 설정이 비었거나, 이미 그 주소로 나가고
    있거나, 채널이 이메일이 아닌 경우입니다.

    **발송과 고르개가 이 함수 하나를 같이 씁니다.** 화면의 「자동 — …」이 실제로 시도할
    주소를 적어야 하기 때문입니다.
    """
    preferred = settings.HUBSPOT_PREFERRED_EMAIL_CHANNEL_ACCOUNT_ID.strip()
    if not preferred or preferred == context.channel_account_id:
        return None
    if context.channel_id != "1002":
        return None
    return ConversationReplyContext(context.thread_id, "1002", preferred)


async def _request_with_retries(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    **kwargs,
) -> httpx.Response:
    """Send a request, retrying on 429/5xx with exponential backoff.

    Honors HubSpot's `Retry-After` header when present. Other status codes pass
    through (the caller decides whether to raise_for_status)."""
    delay = 1.0
    for attempt in range(_MAX_RETRIES + 1):
        try:
            response = await client.request(method, url, **kwargs)
        except (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.ConnectError) as exc:
            if attempt == _MAX_RETRIES:
                raise
            logger.warning(
                "HubSpot %s %s transport error (attempt %d): %s", method, url, attempt + 1, exc
            )
            await asyncio.sleep(delay + random.uniform(0, 0.5))
            delay = min(delay * 2, 30)
            continue

        if response.status_code not in _RETRY_STATUS:
            return response
        if attempt == _MAX_RETRIES:
            return response

        # Prefer Retry-After when the server gives us a hint.
        retry_after = response.headers.get("retry-after")
        if retry_after:
            try:
                wait = float(retry_after)
            except ValueError:
                wait = delay
        else:
            wait = delay
        wait += random.uniform(0, 0.5)
        logger.warning(
            "HubSpot %s %s returned %d (attempt %d), retrying in %.1fs",
            method,
            url,
            response.status_code,
            attempt + 1,
            wait,
        )
        await asyncio.sleep(wait)
        delay = min(delay * 2, 30)

    return response  # type: ignore[return-value]


# Private apps allow ~100 requests / 10s. A bulk walk issues its calls back to back
# and will trip that within a couple of seconds, so pace them as well as retry.
# CRM 이메일의 `hs_email_message_id` 에 박혀 있는 **스레드 메시지 id**.
# `facsimile-3-cv-d0945b6b-6462-4558-ab05-0eacc94f9530@facsimile.hubspot-networks.net`
_CONVERSATION_TWIN_RE = re.compile(r"-cv-([0-9a-fA-F][0-9a-fA-F-]{6,})@")


def conversation_message_id(hs_email_message_id: str | None) -> str | None:
    """이 CRM 이메일과 **같은 메일**인 Conversations 메시지의 id. 없으면 None.

    한 메일이 허브스팟에 객체 두 개로 삽니다(CRM 이메일 · 스레드 메시지). 이 값이 없던
    동안 두 수집기가 서로를 못 알아봐서 같은 메일이 접점 기록에 **두 줄**로 남았습니다.
    이 함수가 그 둘의 `external_id` 를 하나로 만듭니다 — 유니크 인덱스(0106)가 나머지를
    합니다.

    스레드를 안 지난 메일(개인 사서함 발신 등)에는 이 조각이 없습니다. 그때는 None 이고
    예전처럼 `hubspot:email:<id>` 로 남습니다 — 그런 메일에는 합칠 짝이 없습니다.
    """
    match = _CONVERSATION_TWIN_RE.search(hs_email_message_id or "")
    return match.group(1) if match else None


_BULK_PACE_SECONDS = 0.12


def _sync_request_with_retries(
    client: httpx.Client,
    method: str,
    url: str,
    **kwargs,
) -> httpx.Response:
    """Blocking twin of :func:`_request_with_retries`.

    The bulk backfill walks ~30 pages of tickets and several contact batches on a
    sync client; without this a single 429 mid-walk aborted the whole run (and the
    backfill is not resumable, so it restarted from page 1 every time).
    """
    delay = 1.0
    for attempt in range(_MAX_RETRIES + 1):
        try:
            response = client.request(method, url, **kwargs)
        except (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.ConnectError) as exc:
            if attempt == _MAX_RETRIES:
                raise
            logger.warning(
                "HubSpot %s %s transport error (attempt %d): %s", method, url, attempt + 1, exc
            )
            time.sleep(delay + random.uniform(0, 0.5))
            delay = min(delay * 2, 30)
            continue

        if response.status_code not in _RETRY_STATUS:
            return response
        if attempt == _MAX_RETRIES:
            return response

        retry_after = response.headers.get("retry-after")
        try:
            wait = float(retry_after) if retry_after else delay
        except ValueError:
            wait = delay
        wait += random.uniform(0, 0.5)
        logger.warning(
            "HubSpot %s %s returned %d (attempt %d), retrying in %.1fs",
            method, url, response.status_code, attempt + 1, wait,
        )
        time.sleep(wait)
        delay = min(delay * 2, 30)

    return response  # type: ignore[return-value]


class HubSpotNotConfigured(RuntimeError):
    pass


class HubSpotAPIError(RuntimeError):
    pass


def _require_token() -> str:
    token = settings.HUBSPOT_PRIVATE_APP_TOKEN
    if not token:
        raise HubSpotNotConfigured(
            "HUBSPOT_PRIVATE_APP_TOKEN is not set. HubSpot calls are unavailable."
        )
    return token


def _parse_ts(raw: object) -> datetime | None:
    """허브스팟의 ISO 시각을 datetime 으로. 못 읽으면 None — 시각 하나 때문에 스윕이 서면 안 된다."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _contact_properties() -> str:
    names = [
        "email",
        "firstname",
        "lastname",
        "company",
        "phone",
        "country",
        # Where the visitor actually browsed from. `country` is whatever they typed into
        # a form (often blank); this one HubSpot derives from the IP and it is the value
        # the workbook's IP Country column means.
        #
        # **이 포털의 이름은 `ip_country` 다** — `hs_` 접두사가 붙은 쪽은 아예 없다(2026-08-26
        # 실측). 오래 없는 이름만 물어보고 있었고, 허브스팟은 모르는 속성을 조용히 무시하므로
        # 값이 늘 비어 있어도 아무도 몰랐다. 둘 다 적어 둔다: 포털마다 다를 수 있고, 없는
        # 이름은 그냥 안 돌아온다.
        "ip_country",
        "hs_ip_country",
        "lifecyclestage",
        # 고객 상태 카드가 읽는 셋. 이름을 여기 박아도 되는 이유: 허브스팟은 **모르는 속성
        # 이름을 조용히 무시한다**(400 이 아니다 — 2026-08-26 실측). 그래서 포털에 그 속성이
        # 없으면 값이 안 올 뿐, 이 호출이 깨지지 않는다.
        "plan",
        "plan_tier",
        "plan_seq",
        "user_seq",
        "space_seq",
        "industry",
    ]
    return ",".join(names)


# 이 앱이 허브스팟에 남기는 노트의 첫머리. 세 곳이 쓴다 — `mailbox_sync._note_on_ticket`(「[개인 메일함
# <주소>] …」), `senders._send_from_mailbox`(「[개인 메일함 <주소> 에서 발송] …」), `customer_ops.
# _log_interaction_to_hubspot`(「[<채널 이름>] …」, 채널 이름은 그쪽 `_CHANNEL_LABELS`). 여기 목록과 그
# 세 곳이 어긋나면 `tests/test_mailboxes.py` 가 잡는다.
OUR_NOTE_PREFIXES = (
    "[개인 메일함 ",
    "[이메일]", "[WhatsApp]", "[전화]", "[문자]", "[카카오톡]", "[미팅 진행]", "[HubSpot]",
    "[Invoice 발송]", "[계약]", "[메모]",
)


def is_our_note(text: str | None) -> bool:
    """허브스팟에서 읽은 노트가 이 앱이 남긴 것인가 — 도로 가져오면 안 되는 것."""
    return (text or "").lstrip().startswith(OUR_NOTE_PREFIXES)


class HubSpotClient:
    """Thin async wrapper around HubSpot CRM v3."""

    def __init__(self, token: str | None = None) -> None:
        self.token = token or _require_token()
        self._client: httpx.AsyncClient | None = None

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=BASE_URL,
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=30.0,
            )
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    async def _retry(self, method: str, url: str, **kw) -> httpx.Response:
        """Internal helper — `await http.request(...)` with retry/backoff."""
        http = await self._http()
        return await _request_with_retries(http, method, url, **kw)

    async def get_contact(self, id_or_email: str) -> ContactDTO:
        """Fetch a contact by ID or email."""
        params = {"properties": _contact_properties()}
        if "@" in id_or_email:
            url = f"/crm/v3/objects/contacts/{id_or_email}"
            params["idProperty"] = "email"
        else:
            url = f"/crm/v3/objects/contacts/{id_or_email}"

        r = await self._retry("GET", url, params=params)
        if r.status_code == 404:
            raise HubSpotAPIError(f"Contact not found: {id_or_email}")
        r.raise_for_status()
        data = r.json()
        props = data.get("properties", {})
        return ContactDTO(
            id=str(data["id"]),
            email=props.get("email"),
            firstname=props.get("firstname"),
            lastname=props.get("lastname"),
            company=props.get("company"),
            phone=props.get("phone"),
            country=props.get("country"),
            ip_country=props.get("ip_country") or props.get("hs_ip_country"),
            lifecyclestage=props.get("lifecyclestage"),
            plan=props.get("plan"),
            plan_tier=props.get("plan_tier"),
            plan_seq=props.get("plan_seq"),
            user_seq=props.get("user_seq"),
            space_seq=props.get("space_seq"),
            industry=props.get("industry"),
        )

    async def update_contact(self, contact_id: str, properties: dict) -> None:
        """Update a contact's properties."""
        guard_external_write("hubspot:update_contact")
        r = await self._retry(
            "PATCH",
            f"/crm/v3/objects/contacts/{contact_id}",
            json={"properties": properties},
        )
        r.raise_for_status()

    async def emails_for_contact(self, contact_id: str, limit: int = 100) -> list[dict]:
        """그 연락처에 달린 CRM 이메일 기록 id 들. 읽기만 합니다."""
        out: list[str] = []
        after: str | None = None
        while True:
            params: dict = {"limit": limit}
            if after:
                params["after"] = after
            response = await self._retry(
                "GET",
                f"/crm/v4/objects/contacts/{contact_id}/associations/emails",
                params=params,
            )
            response.raise_for_status()
            data = response.json()
            out.extend(
                str(item.get("toObjectId"))
                for item in (data.get("results") or [])
                if item.get("toObjectId")
            )
            # 커서가 없을 때만 끝입니다 — 받아온 수를 세어 판단하면 조용히 절반만 봅니다.
            after = ((data.get("paging") or {}).get("next") or {}).get("after")
            if not after:
                return out

    async def email_ticket_ids(self, email_id: str) -> list[str]:
        """그 이메일 기록이 이미 붙어 있는 티켓들. 붙일지 말지를 여기서 가릅니다."""
        response = await self._retry(
            "GET", f"/crm/v4/objects/emails/{email_id}/associations/tickets"
        )
        response.raise_for_status()
        data = response.json()
        return [
            str(item.get("toObjectId"))
            for item in (data.get("results") or [])
            if item.get("toObjectId")
        ]

    async def attach_email_to_ticket(self, email_id: str, ticket_id: str) -> None:
        """개인 사서함으로 오간 메일 기록을 **티켓에 붙입니다** (2026-09-02 운영자 요청).

        왜 필요한가 — 실측으로 확인한 것: 개인 연결 사서함(`untae@estsoft.com` 같은)으로
        보낸 메일은 허브스팟이 **연락처에는 기록하지만 티켓에는 안 붙입니다**(운영 표본
        5건 중 티켓 연결 0건, 연락처 연결 5건). 그래서 담당자가 자기 메일로 답하면 그
        대화가 티켓 화면에서 사라집니다.

        이 함수가 그 연결을 대신 만듭니다. **기록을 새로 만들지 않습니다** — 허브스팟이
        이미 만들어 둔 기록을 티켓에 이어 붙일 뿐입니다.

        기본 연결 유형(`HUBSPOT_DEFINED` 없이 default 엔드포인트)을 씁니다. 유형을 손으로
        고르면 포털마다 다른 라벨 id 를 코드에 박게 되고, 그건 다음 포털에서 조용히
        깨집니다.
        """
        guard_external_write("hubspot:attach_email_to_ticket")
        response = await self._retry(
            "PUT",
            f"/crm/v4/objects/emails/{email_id}/associations/default/tickets/{ticket_id}",
        )
        response.raise_for_status()

    async def update_inbound_status(self, contact_id: str, status: str) -> None:
        """Update the inbound_status custom property on a contact."""
        try:
            await self.update_contact(contact_id, {"inbound_status": status})
            logger.info("Updated inbound_status=%s for contact %s", status, contact_id)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 400:
                logger.warning(
                    "inbound_status property may not exist in HubSpot. "
                    "Create it in Settings → Objects → Contacts → Properties."
                )
            raise

    @staticmethod
    def _delivery_addresses(message: dict) -> set[str]:
        """Collect email delivery identifiers from both legacy response shapes."""
        values: set[str] = set()
        for party in [*(message.get("senders") or []), *(message.get("recipients") or [])]:
            identifiers = party.get("deliveryIdentifiers") or []
            if party.get("deliveryIdentifier"):
                identifiers = [party["deliveryIdentifier"]]
            for identifier in identifiers:
                if not isinstance(identifier, dict):
                    continue
                if identifier.get("type") != "HS_EMAIL_ADDRESS":
                    continue
                value = str(identifier.get("value") or "").strip().lower()
                if value:
                    values.add(value)
        return values

    @staticmethod
    def _lookup_error(response: httpx.Response, action: str) -> RuntimeError:
        """Turn a HubSpot error response into our delivery exception.

        **The reason lives in ``errors``, not in ``message``.** A HubSpot validation
        failure answers with ``"message": "Multiple errors validating request."`` — the
        same sentence for every cause — and puts what actually failed in an ``errors``
        array. Reading only ``message`` left a log line that said something was wrong and
        never what, so a failed send could not be diagnosed from the logs at all; it cost
        a live send to find out. Both are kept: the summary names the shape, the array
        names the field.
        """
        detail = ""
        try:
            payload = response.json()
            detail = str(payload.get("message") or "")
            reasons = [
                str(item.get("message") or "").strip()
                for item in (payload.get("errors") or [])
                if isinstance(item, dict)
            ]
            joined = "; ".join(reason for reason in reasons if reason)
            if joined:
                detail = f"{detail} [{joined}]" if detail else joined
            detail = detail[:600]
        except Exception:
            detail = response.text[:600]
        message = f"HubSpot {action} failed (HTTP {response.status_code})"
        if detail:
            message += f": {detail}"
        if response.status_code == 429 or response.status_code >= 500:
            return DeliveryTransientError(message)
        return DeliveryPermanentError(message)

    async def _get_conversation_json(
        self, url: str, *, params: dict | None = None, action: str
    ) -> dict:
        """GET Conversations data with safe retries and delivery-oriented errors."""
        try:
            response = await self._retry("GET", url, params=params)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise DeliveryTransientError(f"HubSpot {action} transport failure: {exc}") from exc
        if response.status_code >= 400:
            raise self._lookup_error(response, action)
        return response.json()

    async def _all_channel_accounts(self) -> list[dict]:
        """연결된 채널 계정 **전부**. 커서를 끝까지 따라갑니다.

        예전에는 `limit=200` 한 번으로 끝냈습니다. 이 포털은 66개라 아직 안 물렸지만,
        넘는 순간 **뒤쪽 계정이 발신 주소 고르개에서 조용히 사라집니다** — 에러도 경고도
        없이 그냥 목록이 짧아지고, 운영자는 그 주소를 못 고르는 이유를 알 방법이 없습니다.
        허브스팟의 페이지 크기는 우리가 정하는 값이 아니므로, 끝을 아는 길은 커서뿐입니다
        (실측: `limit=2` 요청이 결과 1건과 `paging.next.after` 를 같이 돌려줍니다).

        한 바퀴 상한을 둡니다 — 커서가 안 끝나는 응답에 걸려 영원히 도는 것보다 목록이
        조금 짧은 편이 낫습니다.
        """
        out: list[dict] = []
        after: str | None = None
        for _ in range(20):
            params: dict[str, object] = {"limit": 200}
            if after:
                params["after"] = after
            data = await self._get_conversation_json(
                "/conversations/v3/conversations/channel-accounts",
                params=params,
                action="channel-account list",
            )
            out.extend(data.get("results") or ())
            after = ((data.get("paging") or {}).get("next") or {}).get("after")
            if not after:
                break
        else:
            logger.warning(
                "채널 계정 목록이 20페이지에서 끊겼습니다 — 고르개에 안 뜨는 주소가 있을 수 있습니다."
            )
        return out

    async def _email_channel_account(self, account_id: str) -> dict:
        data = await self._get_conversation_json(
            f"/conversations/v3/conversations/channel-accounts/{account_id}",
            action="channel-account lookup",
        )
        if str(data.get("channelId") or "") != "1002":
            raise DeliveryPermanentError(
                f"HubSpot channel account {account_id} is not an email channel"
            )
        if data.get("archived") or not data.get("active") or not data.get("authorized"):
            raise DeliveryPermanentError(
                f"HubSpot email channel account {account_id} is inactive or unauthorized"
            )
        return data

    async def validate_conversation_sender(self) -> dict:
        """Verify that the configured sender is an active HubSpot agent actor."""
        actor_id = settings.HUBSPOT_SENDER_ACTOR_ID.strip()
        if not actor_id.startswith("A-"):
            raise DeliveryPermanentError(
                "HUBSPOT_SENDER_ACTOR_ID must be an agent actor such as A-82843387"
            )
        actor = await self._get_conversation_json(
            f"/conversations/v3/conversations/actors/{actor_id}",
            action="sender actor lookup",
        )
        if actor.get("type") != "AGENT" or str(actor.get("id") or "") != actor_id:
            raise DeliveryPermanentError(
                f"HubSpot actor {actor_id} is not a valid AGENT sender"
            )
        return actor

    async def _reply_routes(
        self, ticket_id: str, recipient_email: str
    ) -> tuple[list[tuple[str, str, str, str, str]], list[dict], list[dict]]:
        """이 티켓의 회신 후보들 — 발송과 고르개가 **같은 재료**를 쓰게 합니다.

        돌려주는 셋: ``candidates`` 는 이 고객과 실제로 메일이 오간 자리
        ``(시각, 스레드, 채널, 계정, 인박스)``, ``threads`` 는 살아 있는 스레드 전부,
        ``target_threads`` 는 그중 이 고객이 등장하는 것들입니다.

        **왜 따로 뺐나.** 고르개(`list_reply_senders`)가 발송과 다른 답을 내고 있었습니다 —
        목록을 만들려고 `find_conversation_reply_context` 를 **기본 발신 주소 없이** 불렀고,
        그래서 화면은 「자동 — support@perso.ai」라고 적는데 발송은
        `perso.ai@estsoft.com` 으로 나갔습니다(2026-09-03 실측: 티켓 48건 중 41건).
        재료가 하나면 그 어긋남이 안 생깁니다.
        """
        target = recipient_email.strip().lower()
        if not ticket_id:
            raise DeliveryPermanentError("The message has no HubSpot ticket ID")
        if not target or "@" not in target:
            raise DeliveryPermanentError("The message has no valid recipient email")

        data = await self._get_conversation_json(
            "/conversations/v3/conversations/threads",
            params={
                "associatedTicketId": ticket_id,
                "association": "TICKET",
                "limit": 100,
            },
            action="ticket thread lookup",
        )
        threads = [
            thread
            for thread in (data.get("results") or [])
            if not thread.get("archived") and not thread.get("spam")
        ]
        if not threads:
            raise DeliveryPermanentError(
                f"HubSpot ticket {ticket_id} has no active Conversations thread"
            )

        # 후보에 **스레드의 인박스**도 같이 싣습니다. 고른 발신 주소가 있을 때 「그 주소를
        # 쓸 수 있는 스레드」를 고르려면 인박스를 알아야 합니다.
        candidates: list[tuple[str, str, str, str, str]] = []
        target_threads: list[dict] = []

        # **스레드들을 동시에 읽습니다** (2026-09-08 운영자 지적: 「발송 주소는 왜 이렇게
        # 늦게 떠」). 실측상 티켓 하나에 스레드가 최대 7개인데 하나씩 순서대로 물어서,
        # 왕복 하나가 200ms 인 환경에서는 그것만으로 1.5초가 넘었습니다 — 그 시간 동안
        # 화면에는 발신 고르개가 아예 없습니다.
        #
        # **순서는 그대로입니다**: `gather` 가 넘긴 순서대로 돌려주므로 아래 루프가 보던
        # 것과 같은 차례로 돕니다. 뒤에서 시각으로 다시 정렬하지만, 같은 초에 오간 메시지의
        # 앞뒤가 회차마다 바뀌면 고르개의 기본값이 흔들립니다.
        live = [t for t in threads if str(t.get("id") or "")]
        pages = await asyncio.gather(*(
            self._get_conversation_json(
                f"/conversations/v3/conversations/threads/{str(t['id'])}/messages",
                params={"limit": 100},
                action=f"thread {t['id']} message lookup",
            )
            for t in live
        ))
        for thread, messages_data in zip(live, pages, strict=True):
            thread_id = str(thread.get("id") or "")
            messages = [
                message
                for message in (messages_data.get("results") or [])
                if message.get("type") == "MESSAGE"
            ]
            if any(target in self._delivery_addresses(message) for message in messages):
                target_threads.append(thread)
            for message in messages:
                if target not in self._delivery_addresses(message):
                    continue
                channel_id = str(message.get("channelId") or "")
                account_id = str(message.get("channelAccountId") or "")
                if channel_id != "1002" or not account_id:
                    continue
                timestamp = str(message.get("createdAt") or "")
                candidates.append((
                    timestamp, thread_id, channel_id, account_id,
                    str(thread.get("inboxId") or ""),
                ))
        return candidates, threads, target_threads

    async def find_conversation_reply_context(
        self, ticket_id: str, recipient_email: str, *, preferred_account_id: str = ""
    ) -> ConversationReplyContext:
        """Select the newest safe email reply route for a ticket.

        Existing outbound/inbound email messages are the source of truth for channel
        account selection. A form-only thread has no email route to copy, so it may use
        the configured default email account only when that account belongs to the same
        inbox. Ambiguous tickets fail closed instead of replying on the wrong thread.

        ``preferred_account_id`` 는 **운영자가 고른 발신 주소**입니다(이관 0105). 비어 있으면
        예전 그대로 — 스레드가 정합니다. 값이 있으면 스레드는 아래 규칙이 똑같이 고르고
        **계정만** 그것으로 바뀝니다: 어느 스레드에 붙일지는 운영자가 판단할 일이 아니고,
        엉뚱한 스레드에 답이 붙으면 고객이 보는 대화가 두 갈래가 됩니다.

        고른 계정은 **그 스레드의 인박스에 속해야** 합니다 — 아래 폼 폴백이 이미 지키는
        규칙과 같은 규칙입니다. 인박스가 다르면 HubSpot 이 받아 줄지 알 수 없고, 받아
        준다면 그건 그것대로 남의 인박스에 우리 메일이 서는 것입니다. 실패는 **닫는 쪽**
        으로 냅니다.
        """
        candidates, threads, target_threads = await self._reply_routes(
            ticket_id, recipient_email
        )

        # **없어진 채널 계정을 만나면 다음 후보로 넘어갑니다** (2026-08-31).
        #
        # 스레드에 남은 옛 메시지가 지금은 존재하지 않는 채널 계정을 가리키는 일이 흔합니다 —
        # 담당자가 바뀌면서 연결이 끊긴 개인 메일함이 그렇습니다. 예전에는 **가장 최근 후보
        # 하나만** 검증했고, 그 조회가 404 면 `_lookup_error` 가 영구 실패를 던져 아래 폴백에
        # 닿지도 못했습니다. 운영 티켓 329건에 이 규칙을 그대로 돌려 보면 **211건이 그
        # 상태**였습니다(won 2 · negotiation 1 포함) — 발송을 누르는 순간
        # 「channel-account lookup failed (HTTP 404)」로 죽습니다.
        #
        # 후보는 각자 자기 스레드를 들고 있으므로, 넘어가도 인박스를 넘나들지 않습니다.
        wanted = (preferred_account_id or "").strip()
        if wanted:
            return await self._thread_for_chosen_sender(
                ticket_id, wanted, candidates, target_threads or threads
            )
        return await self._thread_route(ticket_id, candidates, threads, target_threads)

    async def _thread_route(
        self,
        ticket_id: str,
        candidates: list[tuple[str, str, str, str, str]],
        threads: list[dict],
        target_threads: list[dict],
    ) -> ConversationReplyContext:
        """아무도 안 골랐을 때 — **스레드가 계정을 정합니다.** 예전부터의 동작입니다.

        **기계 주소는 맨 뒤로 미룹니다** (2026-09-03 운영자 보고). 인박스를 연결하면 허브스팟이
        `support@45169260.hubspot-inbox.com` 같은 주소를 자동으로 발급하는데, 폼으로 들어온
        문의의 첫 메일이 **그 주소로 기록됩니다**(폼 채널에 「Customer agent reply email」이
        설정돼 있지 않아서입니다). 그러면 여기서 가장 최근 후보를 그대로 고르는 순간 회신의
        보낸사람이 그 기계 주소가 되고, **고객이 받는 메일에 그것이 찍힙니다.** 실측: 티켓
        103건 중 2건이 그 상태였고 둘 다 `Inbox` 인박스의 폼 스레드였습니다.

        그래서 순서가 셋입니다: ① 사람이 쓰는 주소 중 가장 최근 것 ② 없으면 설정의 기본
        발신 주소(같은 인박스일 때만 — 아래 폼 폴백) ③ 그래도 없으면 기계 주소.
        **③을 남기는 이유는 못 보내는 것이 더 나쁘기 때문입니다** — 기계 주소로라도 나가면
        고객은 답을 받고, 대화도 그 자리에 이어집니다.
        """
        relay_route: ConversationReplyContext | None = None
        for _timestamp, thread_id, channel_id, account_id, _inbox in sorted(candidates, reverse=True):
            try:
                account = await self._email_channel_account(account_id)
            except DeliveryPermanentError as exc:
                # 일시 오류(429·5xx·네트워크)는 여기서 안 잡습니다 — 그건 「이 계정이
                # 못 쓴다」가 아니라 「지금 못 물어봤다」라서, 넘어가면 멀쩡한 계정을
                # 두고 엉뚱한 주소로 나갑니다.
                logger.warning(
                    "채널 계정 %s 는 쓸 수 없어 다음 후보로 넘어갑니다 (ticket=%s): %s",
                    account_id, ticket_id, exc,
                )
                continue
            if _is_hubspot_relay((account.get("deliveryIdentifier") or {}).get("value") or ""):
                if relay_route is None:
                    relay_route = ConversationReplyContext(thread_id, channel_id, account_id)
                continue
            return ConversationReplyContext(thread_id, channel_id, account_id)

        # A brand-new form thread has no email message to copy yet. Use the configured
        # support channel only when one matching thread is unambiguous and shares its inbox.
        try:
            return await self._configured_route(ticket_id, threads, target_threads)
        except DeliveryPermanentError:
            if relay_route is not None:
                logger.warning(
                    "티켓 %s 은 사람이 쓰는 발신 주소를 못 찾아 허브스팟 기계 주소로 나갑니다.",
                    ticket_id,
                )
                return relay_route
            raise

    async def _configured_route(
        self, ticket_id: str, threads: list[dict], target_threads: list[dict]
    ) -> ConversationReplyContext:
        """설정의 기본 발신 주소로 답할 자리 — 스레드가 하나이고 같은 인박스일 때만."""
        fallback_threads = target_threads or threads
        if len(fallback_threads) != 1:
            raise DeliveryPermanentError(
                f"HubSpot ticket {ticket_id} has {len(fallback_threads)} possible threads "
                "and no prior email route to disambiguate them"
            )
        account_id = settings.HUBSPOT_DEFAULT_EMAIL_CHANNEL_ACCOUNT_ID.strip()
        if not account_id:
            raise DeliveryPermanentError(
                "HUBSPOT_DEFAULT_EMAIL_CHANNEL_ACCOUNT_ID is required for a form-only thread"
            )
        thread = fallback_threads[0]
        account = await self._email_channel_account(account_id)
        if str(account.get("inboxId") or "") != str(thread.get("inboxId") or ""):
            raise DeliveryPermanentError(
                f"HubSpot email channel account {account_id} does not belong to thread inbox"
            )
        return ConversationReplyContext(str(thread["id"]), "1002", account_id)

    async def _resolve_reply_context(
        self,
        ticket_id: str,
        preferred: str,
        candidates: list[tuple[str, str, str, str, str]],
        threads: list[dict],
        target_threads: list[dict],
    ) -> ConversationReplyContext:
        """운영자가 **아무것도 안 골랐을 때** 나갈 주소. 설정의 기본 발신 → 안 되면 스레드.

        **기본값은 못 쓰면 물러섭니다.** 그 티켓은 그 주소가 연결된 인박스에 대화가 없다는
        뜻이라, 여기서 막으면 답을 아예 못 보냅니다 — 「가능하면 이 주소로」가 설정의 뜻입니다.
        운영자가 **직접 고른** 값은 이 길로 안 옵니다(`find_conversation_reply_context` 가
        그대로 실패시킵니다): 「이 주소로 보낸다」고 고른 것이라 다른 주소로 나가면 고른
        의미가 없고, 나간 뒤에는 못 되돌립니다.

        **이 함수가 하나여야 하는 이유.** 예전에는 이 정책이 발송 경로에만 있었고 고르개는
        기본 발신 주소를 아예 안 봤습니다. 그래서 화면은 「자동 — support@perso.ai」라고
        적는데 메일은 `perso.ai@estsoft.com` 으로 나갔습니다(2026-09-03 실측, 48건 중 41건).
        """
        if preferred:
            try:
                return await self._thread_for_chosen_sender(
                    ticket_id, preferred, candidates, target_threads or threads
                )
            except DeliveryPermanentError as exc:
                logger.warning(
                    "기본 발신 주소 %s 를 티켓 %s 에 쓸 수 없어 스레드가 정하는 주소로 갑니다: %s",
                    preferred, ticket_id, exc,
                )
        return await self._thread_route(ticket_id, candidates, threads, target_threads)

    async def find_default_reply_context(
        self, ticket_id: str, recipient_email: str
    ) -> ConversationReplyContext:
        """아무도 안 골랐을 때 이 티켓의 회신이 나갈 자리. 발송과 고르개가 같이 씁니다."""
        candidates, threads, target_threads = await self._reply_routes(
            ticket_id, recipient_email
        )
        return await self._resolve_reply_context(
            ticket_id,
            settings.HUBSPOT_PREFERRED_EMAIL_CHANNEL_ACCOUNT_ID.strip(),
            candidates, threads, target_threads,
        )

    async def _thread_for_chosen_sender(
        self,
        ticket_id: str,
        account_id: str,
        candidates: list[tuple[str, str, str, str, str]],
        threads: list[dict],
        *,
        inbox_id: str = "",
    ) -> ConversationReplyContext:
        """운영자가 고른 주소로 보낼 수 있는 스레드를 고릅니다.

        **스레드를 고르는 규칙이 뒤집힙니다.** 아무도 안 골랐을 때는 「가장 최근에 이 고객과
        메일이 오간 스레드」가 이기고 계정은 그 스레드가 정합니다. 골랐을 때는 반대로 **계정이
        먼저**이고, 그 계정을 쓸 수 있는 스레드를 찾습니다 — 안 그러면 고른 주소가 그 스레드의
        인박스에 없다는 이유로 늘 거절됩니다(운영 실측: 그렇게 하면 B2B 티켓의 32%만
        `perso.ai@estsoft.com` 으로 나갔습니다).

        찾는 순서는 둘입니다:

        1. **그 인박스에서 이 고객과 이미 메일이 오간 스레드** — 가장 최근 것. 대화가 이어지는
           자리라 제일 안전합니다.
        2. 그런 스레드가 없으면, **그 인박스에 이 티켓의 스레드가 하나뿐일 때만** 그것.
           폼·챗봇으로만 들어와 아직 메일이 오간 적 없는 스레드가 이 경우입니다. 둘 이상이면
           어느 쪽인지 우리가 정할 수 없어 실패합니다 — 엉뚱한 스레드에 답이 붙으면 고객이
           보는 대화가 두 갈래가 됩니다.

        **인박스가 달라도 됩니다 — 실발송으로 확인했습니다** (2026-09-03 운영자 실측).
        오랫동안 「같은 인박스여야 한다」로 막아 두었습니다. 근거는 허브스팟 답장창 드롭다운이
        그 대화의 인박스 계정만 보여 준다는 화면 관찰이었는데, **화면이 안 보여 주는 것과 API
        가 거절하는 것은 다른 이야기였습니다.** 운영자가 폼으로 들어온(=`Inbox` 인박스) 티켓에
        `perso.ai@estsoft.com`(GTM Marketing)으로 보냈고 **그대로 나갔습니다.**

        그래서 인박스는 스레드를 고르는 **우선순위**로만 씁니다: 같은 인박스에 붙일 자리가
        있으면 그쪽이 먼저이고(대화가 이어지는 자리라 제일 안전합니다), 없으면 이 고객과 가장
        최근에 메일이 오간 스레드에 그 계정을 얹습니다. **막지는 않습니다.**
        """
        # ``inbox_id`` 는 **이미 알고 있으면 넘기는** 값입니다. 고르개는 계정 목록을 통째로
        # 들고 돌므로 계정마다 다시 조회할 이유가 없습니다 — 규칙은 그대로 이 함수 하나이고,
        # 아끼는 것은 왕복뿐입니다.
        if not inbox_id:
            account = await self._email_channel_account(account_id)
            inbox_id = str(account.get("inboxId") or "")
        same_inbox = sorted(
            (item for item in candidates if item[4] == inbox_id), reverse=True
        )
        if same_inbox:
            return ConversationReplyContext(same_inbox[0][1], same_inbox[0][2], account_id)
        in_inbox = [t for t in threads if str(t.get("inboxId") or "") == inbox_id]
        if len(in_inbox) == 1:
            return ConversationReplyContext(str(in_inbox[0]["id"]), "1002", account_id)

        # 같은 인박스에 자리가 없으면 **인박스를 넘어갑니다.** 붙을 스레드는 아래 순서로
        # 고릅니다 — 그 계정을 어디에 얹든 고객이 보는 대화는 하나여야 하기 때문입니다.
        any_inbox = sorted(candidates, reverse=True)
        if any_inbox:
            return ConversationReplyContext(any_inbox[0][1], any_inbox[0][2], account_id)
        if len(threads) == 1:
            return ConversationReplyContext(str(threads[0]["id"]), "1002", account_id)
        raise DeliveryPermanentError(
            f"고른 발신 주소로 답할 스레드를 정할 수 없습니다 (티켓 {ticket_id}, 후보 "
            f"{len(threads)}개) — 이 고객과 오간 메일이 아직 없어 어느 대화에 붙일지 "
            "정할 수 없습니다"
        )

    async def list_sender_accounts(self) -> dict:
        """고를 수 있는 발신 주소들 — **티켓과 무관합니다.** 읽기만 합니다.

        예전에는 티켓마다 물었습니다(`list_reply_senders`): 스레드 목록 한 번 + 스레드마다
        메시지 한 번(실측 최대 7개) + 채널 계정 목록. 티켓 하나를 **열 때마다** 허브스팟
        왕복 서넛에서 아홉이었고, 그 시간 동안 화면에는 발신 고르개가 아예 없었습니다.

        **그 왕복이 사던 것은 「이 티켓에 붙을 스레드가 있는 계정만 남긴다」였습니다.**
        지금 그 검사는 거의 아무것도 안 거릅니다 — 허용 목록
        (`HUBSPOT_REPLY_SENDER_ACCOUNT_IDS`)이 계정 하나라 결과가 「그 주소 하나 또는
        없음」뿐이고, **없다고 나와도 발송은 성공할 수 있습니다**(`cross_inbox_attempt`
        가 다른 인박스에 한 번 두드립니다 — 폼으로만 들어온 티켓 93건이 그 경우입니다).
        즉 쓸 수 있는 주소를 숨기는 쪽으로 작동하고 있었습니다.

        **울타리는 그대로 서버에 있습니다.** 목록을 만드는 곳이 여기 한 곳이라 화면이
        스스로 섞지 않고, 살아 있는 이메일 채널·허용 목록·기계 주소 제외가 전부 남습니다.
        빠진 것은 「이 티켓에서 쓸 수 있나」 하나이고, 그 판단은 어차피 발송이 다시 합니다 —
        고른 계정을 못 쓰면 조용히 다른 주소로 나가지 않고 실패합니다.

        답은 **한 시간 캐시**합니다(`_live_email_channel_accounts`). 이 목록이 바뀌는 것은
        운영자가 허브스팟 포털에서 인박스를 연결하거나 끊을 때뿐입니다.
        """
        preferred = settings.HUBSPOT_PREFERRED_EMAIL_CHANNEL_ACCOUNT_ID.strip()
        # **고르개에 뜰 주소는 운영자가 정합니다**(`HUBSPOT_REPLY_SENDER_ACCOUNT_IDS`).
        # 비어 있으면 쓸 수 있는 주소가 전부 뜹니다. 기본 발신 주소는 이 울타리와 무관하게
        # 나갑니다 — 이건 「고를 수 있는 것」이지 「나갈 수 있는 것」이 아닙니다.
        allowed = {
            item.strip()
            for item in settings.HUBSPOT_REPLY_SENDER_ACCOUNT_IDS.split(",")
            if item.strip()
        }
        out: list[dict] = []
        default_address = ""
        for account in await self._live_email_channel_accounts():
            account_id = str(account.get("id") or "")
            address = (account.get("deliveryIdentifier") or {}).get("value") or ""
            is_default = bool(preferred) and account_id == preferred
            if is_default:
                # **기본값의 주소는 거르기 전에 적어 둡니다.** 기계 주소가 기본값일 수
                # 있는데, 목록에서만 빼고 끝내면 화면의 「자동 — …」이 적을 것을 잃습니다.
                default_address = address or (account.get("name") or "")
            # **허브스팟 내부 전달 주소는 고르개에 안 넣습니다** (2026-09-03 운영자 지시).
            # 인박스를 연결하면 자동으로 발급되는 기계 주소라, 고를 수 있게 두면 언젠가
            # 골라지고 고객이 받는 메일의 보낸사람이 그것이 됩니다.
            if _is_hubspot_relay(address):
                continue
            if allowed and account_id not in allowed:
                continue
            out.append({
                "id": account_id,
                "address": address or (account.get("name") or ""),
                "is_default": is_default,
            })
        out.sort(key=lambda item: (not item["is_default"], item["address"]))
        return {"senders": out, "default_address": default_address}

    async def _live_email_channel_accounts(self) -> list[dict]:
        """이메일 채널(1002)이고 active · authorized · 안 archived 인 계정들 — 한 시간 캐시."""
        global _SENDER_ACCOUNTS_CACHE
        cached = _SENDER_ACCOUNTS_CACHE
        if cached is not None and time.monotonic() - cached[0] < _SENDER_ACCOUNTS_TTL:
            return cached[1]
        live = [
            account for account in await self._all_channel_accounts()
            if str(account.get("channelId") or "") == "1002"
            and account.get("active") and account.get("authorized")
            and not account.get("archived")
        ]
        _SENDER_ACCOUNTS_CACHE = (time.monotonic(), live)
        return live

    async def ticket_notes(self, ticket_id: str) -> list[str]:
        """그 티켓에 붙은 노트 본문들(글자만). **적기 전에 이미 있는지** 보는 자리다
        (2026-09-22 운영자 지시: 「허브스팟에도 기록되었는지 확인하고 기록할지」).

        읽기만 한다 — `batch/read` 는 POST 지만 조회이고, `_ticket_of_emails` 가 같은 길을
        쓴다. 본문은 `_html_to_text` 로 푼다: 허브스팟이 노트를 HTML 로 돌려주기도 해서
        (`<p>` 로 감싼다) 글자를 그대로 비교하면 같은 노트가 다른 노트로 보인다.
        """
        listing = await self._retry(
            "GET", f"/crm/v3/objects/tickets/{ticket_id}/associations/notes",
            params={"limit": 500},
        )
        listing.raise_for_status()
        ids = [str(item["id"]) for item in listing.json().get("results") or [] if item.get("id")]
        out: list[str] = []
        for start in range(0, len(ids), 100):  # 배치 상한
            read = await self._retry(
                "POST", "/crm/v3/objects/notes/batch/read",
                json={
                    "properties": ["hs_note_body"],
                    "inputs": [{"id": note_id} for note_id in ids[start : start + 100]],
                },
            )
            read.raise_for_status()
            out.extend(
                _html_to_text((row.get("properties") or {}).get("hs_note_body")) or ""
                for row in read.json().get("results") or []
            )
        return out

    async def ticket_emails(self, ticket_id: str) -> list[dict]:
        """그 티켓에 붙은 CRM 메일 기록들 — {when, from, text}. 노트를 적기 전에 **같은 메일이 이미
        있는지** 보는 자리다(2026-09-29 운영 실측: 허브스팟의 지메일 연동이 자동으로 기록한 메일을 우리
        개인함 노트가 한 번 더 적었다 — 티켓 셋에서 여덟 쌍). 읽기만 한다.
        """
        listing = await self._retry(
            "GET", f"/crm/v3/objects/tickets/{ticket_id}/associations/emails",
            params={"limit": 500},
        )
        listing.raise_for_status()
        ids = [str(item["id"]) for item in listing.json().get("results") or [] if item.get("id")]
        out: list[dict] = []
        for start in range(0, len(ids), 100):  # 배치 상한
            read = await self._retry(
                "POST", "/crm/v3/objects/emails/batch/read",
                json={
                    "properties": ["hs_timestamp", "hs_email_from_email", "hs_email_text", "hs_email_html"],
                    "inputs": [{"id": email_id} for email_id in ids[start : start + 100]],
                },
            )
            read.raise_for_status()
            for row in read.json().get("results") or []:
                props = row.get("properties") or {}
                when = None
                try:
                    when = datetime.fromisoformat(str(props.get("hs_timestamp") or "").replace("Z", "+00:00"))
                except ValueError:
                    pass
                out.append({
                    "when": when,
                    "from": str(props.get("hs_email_from_email") or ""),
                    "text": props.get("hs_email_text") or _html_to_text(props.get("hs_email_html")) or "",
                })
        return out

    async def send_conversation_message(
        self,
        context: ConversationReplyContext,
        *,
        recipient_email: str,
        subject: str,
        text: str,
        rich_text: str,
        cc: Sequence[str] = (),
    ) -> str:
        """Send one reply to an existing thread and return the HubSpot message ID.

        The POST is deliberately attempted once. A timeout, connection break, or 5xx
        response is quarantined as delivery-unknown because HubSpot may already have
        accepted the message and this endpoint has no idempotency key.
        """
        guard_external_write("hubspot:send_conversation_message")
        actor = await self.validate_conversation_sender()
        actor_id = str(actor["id"])
        recipient = recipient_email.strip()
        payload = {
            "type": "MESSAGE",
            "subject": subject,
            "text": text,
            "richText": rich_text,
            "senderActorId": actor_id,
            "channelId": context.channel_id,
            "channelAccountId": context.channel_account_id,
            # 수신자는 **주소로만** 지정합니다 — ``actorId`` 를 넣지 않습니다.
            #
            # HubSpot 문서의 예시에는 ``"actorId": "E-user@hubspot.com"`` 이 있고, actor 조회
            # 엔드포인트도 그 ID 를 200 으로 받아줍니다(``{"type": "EMAIL"}``). 그래서 읽기
            # 검증만으로는 멀쩡해 보입니다. 그런데 **발송 엔드포인트만** 그것을 거부합니다::
            #
            #     Actor type EMAIL is not supported for receiving;
            #     `E-devrel.365@gmail.com` is not a valid actor ID
            #
            # (2026-08-26, msg 62 — 이 포털의 첫 실제 발송이 이것으로 실패했습니다.)
            # 이 포털에서 성공한 발신 28건도 전부 recipients 에 actorId 가 없습니다.
            # 문서가 API 보다 오래됐습니다.
            "recipients": [
                {
                    "recipientField": "TO",
                    "deliveryIdentifiers": [
                        {"type": "HS_EMAIL_ADDRESS", "value": recipient}
                    ],
                },
                # **참조는 같은 모양으로 얹습니다** (이관 0112). 비어 있으면 이 목록에
                # 아무것도 안 붙어 payload 가 예전과 한 글자도 다르지 않습니다 — 이미
                # 나가고 있는 발송을 건드리지 않는다는 것이 그 뜻입니다.
                #
                # **문서가 아니라 이 포털에서 실제로 나간 메시지로 확인했습니다**
                # (2026-09-07, 스레드 600개·메시지 666건 읽기 전용 조사): `recipientField`
                # 가 `TO` 546 · `BCC` 6 · `CC` 5 이고, CC 가 붙은 OUTGOING 이 4건, 그중
                # 하나는 CC 가 넷입니다. 모양은 `TO` 와 같습니다 — `HS_EMAIL_ADDRESS` +
                # 주소, `actorId` 없음. actorId 때 배운 규칙을 그대로 따랐습니다.
                *(
                    {
                        "recipientField": "CC",
                        "deliveryIdentifiers": [
                            {"type": "HS_EMAIL_ADDRESS", "value": address}
                        ],
                    }
                    for address in cc
                ),
            ],
        }
        http = await self._http()
        try:
            response = await http.post(
                f"/conversations/v3/conversations/threads/{context.thread_id}/messages",
                json=payload,
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise DeliveryUnknown(
                f"HubSpot message delivery outcome is unknown: {exc}"
            ) from exc

        if 200 <= response.status_code < 300:
            # 받았다는 답이 왔는데 본문을 못 읽으면 **나간 것일 수 있습니다** — 영구 실패로
            # 떨어뜨리면 재승인이 같은 메일을 한 번 더 보냅니다.
            try:
                message_id = str(response.json().get("id") or "")
            except (ValueError, AttributeError):
                message_id = ""
            if not message_id:
                raise DeliveryUnknown("HubSpot accepted the message but returned no message ID")
            return message_id
        if response.status_code == 429:
            raise DeliveryTransientError("HubSpot rate-limited the message send (HTTP 429)")
        if response.status_code >= 500:
            raise DeliveryUnknown(
                f"HubSpot message delivery outcome is unknown (HTTP {response.status_code})"
            )
        raise self._lookup_error(response, "conversation message send")

    # ------ Sync helpers (for use in synchronous agent code) ------

    def update_inbound_status_sync(self, contact_id: str, status: str) -> None:
        """Synchronous version of update_inbound_status."""
        guard_external_write("hubspot:update_inbound_status")
        headers = {"Authorization": f"Bearer {self.token}"}
        with httpx.Client(headers=headers, timeout=30.0) as client:
            r = client.patch(
                f"{BASE_URL}/crm/v3/objects/contacts/{contact_id}",
                json={"properties": {"inbound_status": status}},
            )
        if r.status_code == 400:
            logger.warning(
                "inbound_status property may not exist in HubSpot. "
                "Create it in Settings → Objects → Contacts → Properties."
            )
        r.raise_for_status()
        logger.info("Updated inbound_status=%s for contact %s", status, contact_id)

    def update_contact_company_sync(self, contact_id: str, company: str) -> None:
        """연락처의 회사 이름을 허브스팟에도 씁니다.

        콘솔의 「연락처 정보」에서 고친 회사 이름이 우리 DB 에만 남던 것을 고칩니다 —
        같은 사람의 회사가 두 화면에서 다르면 어느 쪽이 맞는지 알 방법이 없습니다.

        **회사 이름 한 칸만** 씁니다. 다른 속성은 이 경로로 못 지나가므로, 콘솔에 닿은
        누구든 `email` 이나 `lifecyclestage` 를 덮어쓰는 일은 생기지 않습니다(플랜 다섯
        칸이 `RECORD_FIELDS.editable` 로 울타리를 치는 것과 같은 이유입니다).
        """
        guard_external_write("hubspot:update_contact_company")
        headers = {"Authorization": f"Bearer {self.token}"}
        with httpx.Client(headers=headers, timeout=30.0) as client:
            r = client.patch(
                f"{BASE_URL}/crm/v3/objects/contacts/{contact_id}",
                json={"properties": {"company": company}},
            )
        r.raise_for_status()
        logger.info("Updated company for contact %s", contact_id)

    def get_contact_sync(self, id_or_email: str) -> ContactDTO:
        """Synchronous version of get_contact."""
        params = {"properties": _contact_properties()}
        if "@" in id_or_email:
            url = f"{BASE_URL}/crm/v3/objects/contacts/{id_or_email}"
            params["idProperty"] = "email"
        else:
            url = f"{BASE_URL}/crm/v3/objects/contacts/{id_or_email}"

        with httpx.Client(
            headers={"Authorization": f"Bearer {self.token}"}, timeout=30.0
        ) as client:
            r = client.get(url, params=params)
        if r.status_code == 404:
            raise HubSpotAPIError(f"Contact not found: {id_or_email}")
        r.raise_for_status()
        data = r.json()
        props = data.get("properties", {})
        return ContactDTO(
            id=str(data["id"]),
            email=props.get("email"),
            firstname=props.get("firstname"),
            lastname=props.get("lastname"),
            company=props.get("company"),
            phone=props.get("phone"),
            country=props.get("country"),
            ip_country=props.get("ip_country") or props.get("hs_ip_country"),
            lifecyclestage=props.get("lifecyclestage"),
            plan=props.get("plan"),
            plan_tier=props.get("plan_tier"),
            plan_seq=props.get("plan_seq"),
            user_seq=props.get("user_seq"),
            space_seq=props.get("space_seq"),
            industry=props.get("industry"),
        )

    def list_tickets_with_contacts_sync(
        self, pipeline: str | None = None, page_limit: int = 100
    ) -> list[tuple[TicketDTO, list[str]]]:
        """Every ticket plus its associated contact ids, as (ticket, contact_ids).

        Uses the LIST endpoint rather than search because only list can return
        associations inline (``associations=contacts``). That trades a slightly
        larger scan — every pipeline, ~29 pages for this portal — for one call per
        page instead of one association GET per ticket, and it avoids
        ``get_ticket_primary_contact_sync``'s ``limit=1`` (which drops the second
        contact on multi-contact tickets) and its habit of reporting a 429 as
        "no contact". ``pipeline`` filters client-side, after the fetch.

        Raises on any non-200 so a rate-limited page fails the run loudly instead
        of silently yielding a short list.
        """
        headers = {"Authorization": f"Bearer {self.token}"}
        out: list[tuple[TicketDTO, list[str]]] = []
        after: str | None = None
        with httpx.Client(headers=headers, timeout=60.0) as client:
            while True:
                params: dict[str, str | int] = {
                    "limit": page_limit,
                    "properties": self._TICKET_PROPERTIES,
                    "associations": "contacts",
                }
                if after:
                    params["after"] = after
                r = _sync_request_with_retries(
                    client, "GET", f"{BASE_URL}/crm/v3/objects/tickets", params=params
                )
                r.raise_for_status()
                page = r.json()
                for item in page.get("results", []):
                    ticket = self._ticket_from_api(item)
                    if pipeline and ticket.pipeline != pipeline:
                        continue
                    ids = [
                        str(a["id"])
                        for a in item.get("associations", {})
                        .get("contacts", {})
                        .get("results", [])
                        if a.get("id")
                    ]
                    out.append((ticket, ids))
                after = page.get("paging", {}).get("next", {}).get("after")
                if not after:
                    break
                time.sleep(_BULK_PACE_SECONDS)
        return out

    def get_contacts_batch_sync(self, contact_ids: list[str]) -> dict[str, ContactDTO]:
        """Fetch many contacts in 100-id batches, keyed by id.

        A backfill would otherwise issue one GET per ticket. Ids that no longer
        exist are simply absent from the result — HubSpot returns 207 with the
        survivors rather than failing the whole batch, so a deleted contact costs
        us that one row instead of the run.
        """
        out: dict[str, ContactDTO] = {}
        if not contact_ids:
            return out
        props = _contact_properties().split(",")
        headers = {"Authorization": f"Bearer {self.token}"}
        unique = list(dict.fromkeys(str(c) for c in contact_ids if c))
        with httpx.Client(headers=headers, timeout=60.0) as client:
            for start in range(0, len(unique), 100):
                if start:
                    time.sleep(_BULK_PACE_SECONDS)
                chunk = unique[start : start + 100]
                r = _sync_request_with_retries(
                    client,
                    "POST",
                    f"{BASE_URL}/crm/v3/objects/contacts/batch/read",
                    json={"properties": props, "inputs": [{"id": cid} for cid in chunk]},
                )
                if r.status_code not in (200, 207):
                    raise HubSpotAPIError(
                        f"contacts batch read failed ({r.status_code}): {r.text[:200]}"
                    )
                for item in r.json().get("results", []):
                    p = item.get("properties", {}) or {}
                    out[str(item["id"])] = ContactDTO(
                        id=str(item["id"]),
                        email=p.get("email"),
                        firstname=p.get("firstname"),
                        lastname=p.get("lastname"),
                        company=p.get("company"),
                        phone=p.get("phone"),
                        country=p.get("country"),
                        ip_country=p.get("hs_ip_country"),
                        lifecyclestage=p.get("lifecyclestage"),
                    )
        return out

    def company_websites_sync(self, contact_ids: list[str]) -> dict[str, str]:
        """연락처 id → 연결된 회사의 Website URL. **물어본 사람은 전부 답에 있습니다.**

        회사가 없거나 회사에 주소가 없으면 빈 문자열입니다 — 부르는 쪽이 그것을 「물어봤고
        없었다」로 저장해 다시 묻지 않습니다. 빠뜨리면 그 사람은 영원히 대기열에 남습니다.

        왕복은 배치 둘입니다(연결 100명 → 회사 100개). 그래서 사람당 두 번이 아니라 백 명당
        두 번이고, 스윕 한 회차가 이것 때문에 길어지지 않습니다.

        회사가 여럿이면 **첫 번째**를 씁니다. 허브스팟은 「주 회사」를 association label 로
        표시하는데, 이 값이 하는 일은 사이드바에 한 줄 그리는 것이라 라벨을 읽어 가릴 만큼의
        일이 아닙니다.
        ponytail: 첫 회사. 담당자 하나가 회사 여럿에 걸린 건이 문제가 되면 그때 primary 라벨을 본다.
        """
        unique = [str(c) for c in dict.fromkeys(contact_ids) if c]
        if not unique:
            return {}
        out: dict[str, str] = dict.fromkeys(unique, "")
        headers = {"Authorization": f"Bearer {self.token}"}
        with httpx.Client(headers=headers, timeout=60.0) as client:
            for start in range(0, len(unique), 100):
                if start:
                    time.sleep(_BULK_PACE_SECONDS)
                chunk = unique[start : start + 100]
                r = _sync_request_with_retries(
                    client,
                    "POST",
                    f"{BASE_URL}/crm/v4/associations/contacts/companies/batch/read",
                    json={"inputs": [{"id": cid} for cid in chunk]},
                )
                if r.status_code not in (200, 207):
                    raise HubSpotAPIError(
                        f"contact→company associations failed ({r.status_code}): {r.text[:200]}"
                    )
                company_of: dict[str, str] = {}
                for item in r.json().get("results", []):
                    linked = item.get("to") or []
                    if linked:
                        company_of[str(item["from"]["id"])] = str(linked[0]["toObjectId"])
                if not company_of:
                    continue

                time.sleep(_BULK_PACE_SECONDS)
                r = _sync_request_with_retries(
                    client,
                    "POST",
                    f"{BASE_URL}/crm/v3/objects/companies/batch/read",
                    json={
                        "properties": ["website"],
                        "inputs": [{"id": cid} for cid in dict.fromkeys(company_of.values())],
                    },
                )
                if r.status_code not in (200, 207):
                    raise HubSpotAPIError(
                        f"companies batch read failed ({r.status_code}): {r.text[:200]}"
                    )
                sites = {
                    str(item["id"]): str((item.get("properties") or {}).get("website") or "").strip()
                    for item in r.json().get("results", [])
                }
                for contact_id, company_id in company_of.items():
                    out[contact_id] = sites.get(company_id, "")
        return out

    def existing_ticket_ids_sync(self, ticket_ids: list[str]) -> set[str]:
        """Which of these ticket ids HubSpot still has, in 100-id batches.

        Absence is the answer we are after, so this returns ids rather than tickets:
        a batch read answers "is it gone?" for a hundred tickets in one call, where
        ``get_ticket_sync`` answers it for one and needs a 404 to do it. HubSpot
        returns 207 with the survivors and leaves the rest out — deleted tickets are
        archived, and an archived object is absent from a plain read.

        Raises rather than returning a short set when a batch fails: a caller that
        deletes what is missing must never read "the token expired" as "all gone".

        **404 is the exception, and it is the case this exists for.** HubSpot does not
        always answer a partially-missing batch with 207 — it can refuse the whole read
        with 404 ("Could not get some TICKET objects, they may be deleted"), which is
        precisely the answer we were asking for. Treating that as a failed batch skipped
        the deletion pass every time there was something to delete, so a deleted ticket
        stayed on the board no matter how often 최신화 was pressed. That chunk is asked
        again one at a time, where a 404 is unambiguous.
        """
        found: set[str] = set()
        unique = list(dict.fromkeys(str(t) for t in ticket_ids if t))
        if not unique:
            return found
        headers = {"Authorization": f"Bearer {self.token}"}
        with httpx.Client(headers=headers, timeout=60.0) as client:
            for start in range(0, len(unique), 100):
                if start:
                    time.sleep(_BULK_PACE_SECONDS)
                chunk = unique[start : start + 100]
                r = _sync_request_with_retries(
                    client,
                    "POST",
                    f"{BASE_URL}/crm/v3/objects/tickets/batch/read",
                    json={"properties": ["hs_object_id"], "inputs": [{"id": t} for t in chunk]},
                )
                if r.status_code == 404:
                    found.update(self._existing_one_by_one(client, chunk))
                    continue
                if r.status_code not in (200, 207):
                    raise HubSpotAPIError(
                        f"tickets batch read failed ({r.status_code}): {r.text[:200]}"
                    )
                found.update(str(item["id"]) for item in r.json().get("results", []))
        return found

    def _existing_one_by_one(self, client: httpx.Client, ticket_ids: list[str]) -> set[str]:
        """Which of these exist, one GET each. The slow path behind a refused batch.

        Only 404/410 counts as absent. Anything else raises — a chunk that fails because
        of the token must not come back as "these hundred are gone".
        """
        alive: set[str] = set()
        for ticket_id in ticket_ids:
            r = _sync_request_with_retries(
                client, "GET", f"{BASE_URL}/crm/v3/objects/tickets/{ticket_id}"
            )
            if r.status_code == 200:
                alive.add(str(ticket_id))
            elif r.status_code not in (404, 410):
                raise HubSpotAPIError(
                    f"ticket {ticket_id} existence check failed ({r.status_code}): {r.text[:200]}"
                )
        return alive

    async def create_interaction_note(
        self,
        contact_id: str,
        body: str,
        happened_at: datetime | None = None,
        ticket_id: str | None = None,
    ) -> str:
        """Put one 소통 히스토리 on the contact's HubSpot timeline, as a note.

        A note, and ONE object type for all ten of the console's channels — not
        hs_call / hs_meeting / hs_communication. What the operator files is a whole
        exchange summarized once ("전화로 단가 재확인, 검토 후 회신하기로"), which is
        not what a call object's duration, direction and status columns are for; the
        channel goes on the note's first line instead. Three more object types buy
        HubSpot-side REPORTING on calls, and nothing at all for reading the timeline —
        so they can earn their own path on the day somebody asks to filter by it.

        Associations use the v4 default endpoint, so no association type id is spelled
        out here and none can be spelled wrong.
        """
        guard_external_write("hubspot:create_interaction_note")
        http = await self._http()
        # 시간대 없는 값은 **UTC** 다(이 앱의 DB 자). `.timestamp()` 는 그런 값을 서버의 현지 시각으로
        # 읽는다 — 운영(UTC)에서는 맞고 KST PC 에서는 9시간 틀린다. 자를 여기서 박는다.
        at = happened_at or datetime.now(timezone.utc)
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        ts = int(at.timestamp() * 1000)
        r = await http.post(
            "/crm/v3/objects/notes",
            json={
                "properties": {
                    "hs_timestamp": str(ts),
                    "hubspot_owner_id": settings.HUBSPOT_OWNER_ID or None,
                    "hs_note_body": body,
                }
            },
        )
        r.raise_for_status()
        note_id = r.json()["id"]

        link = await http.put(
            f"/crm/v4/objects/notes/{note_id}/associations/default/contacts/{contact_id}"
        )
        link.raise_for_status()

        if ticket_id:
            # Best effort, same as the email engagement: the note already exists and is
            # worth keeping even if it ends up on the contact timeline only.
            try:
                ticket_link = await http.put(
                    f"/crm/v4/objects/notes/{note_id}/associations/default/tickets/{ticket_id}"
                )
                ticket_link.raise_for_status()
            except Exception:
                logger.warning(
                    "Note %s was logged but could not be attached to ticket %s.",
                    note_id, ticket_id, exc_info=True,
                )

        logger.info("Logged interaction note %s for contact %s", note_id, contact_id)
        return note_id

    def get_recent_emails_sync(self, contact_id: str, limit: int = 5) -> list[EngagementDTO]:
        """Fetch email engagements with content for a contact (sync), newest side first.

        **연결 목록은 페이지를 끝까지 넘깁니다.** 예전에는 첫 페이지만 읽고 `limit` 을
        그대로 넘겼는데, 그러면 그 수를 넘긴 사람은 **조용히 잘렸습니다** — 실측으로
        허브스팟에 메일 30통이 있는 연락처가 우리 화면에는 20통이었고, 어디에도 「덜
        가져왔다」는 표시가 없었습니다(2026-08-20). 그래서 `limit` 은 이제 **몇 통까지
        본문을 받아올지**만 정합니다. 목록 자체는 전부 세어 봐야 「다 가져왔나」에
        답할 수 있습니다.
        """
        headers = {"Authorization": f"Bearer {self.token}"}
        with httpx.Client(headers=headers, timeout=30.0) as client:
            assoc_results: list[dict] = []
            after: str | None = None
            while True:
                params: dict[str, object] = {"limit": 500}
                if after:
                    params["after"] = after
                r = client.get(
                    f"{BASE_URL}/crm/v3/objects/contacts/{contact_id}/associations/emails",
                    params=params,
                )
                r.raise_for_status()
                page = r.json()
                assoc_results.extend(page.get("results", []))
                after = ((page.get("paging") or {}).get("next") or {}).get("after")
                if not after:
                    break
            # 연결 목록은 오래된 것부터 옵니다. 본문을 일부만 받아올 때 버릴 쪽은
            # 오래된 쪽입니다 — 「최근 것 좀 당겨오기」가 이 함수의 쓰임입니다.
            if limit and len(assoc_results) > limit:
                assoc_results = assoc_results[-limit:]

            email_ids = [str(i.get("id", "")) for i in assoc_results if i.get("id")]
            # 어느 티켓의 메일인지는 **허브스팟에 적혀 있습니다.** 한 번에 물어봅니다 —
            # 메일마다 따로 물으면 연락처 한 명에 왕복이 두 배가 됩니다.
            ticket_of = self._ticket_of_emails(client, email_ids)

            engagements: list[EngagementDTO] = []
            for email_id in email_ids:
                er = client.get(
                    f"{BASE_URL}/crm/v3/objects/emails/{email_id}",
                    params={
                        "properties": (
                            "hs_email_subject,hs_email_text,hs_email_timestamp,hs_timestamp,"
                            # **보낸 주소**. 방향을 이것으로 정합니다 — `hs_email_direction`
                            # 만 믿으면 우리 쪽 사람이 자기 메일함에서 답한 것이 「고객이 한
                            # 말」로 뒤집힙니다(실측: `untae@estsoft.com` 발신 81건이 전부
                            # `INCOMING_EMAIL` 이었습니다).
                            # **같은 메일의 스레드 쪽 id 가 이 안에 있습니다.**
                            # `facsimile-3-cv-<스레드 메시지 id>@facsimile.hubspot-
                            # networks.net` 꼴이라, 이 한 칸이 CRM 이메일과 Conversations
                            # 메시지를 잇는 유일한 열쇠입니다. 안 물어보던 동안 같은 메일이
                            # 두 줄로 저장됐습니다.
                            "hs_email_direction,hs_email_from_email,hs_email_message_id"
                        )
                    },
                )
                if er.status_code != 200:
                    continue
                ep = er.json().get("properties", {})
                engagements.append(
                    EngagementDTO(
                        id=email_id,
                        type=(ep.get("hs_email_direction") or "email").lower(),
                        subject=ep.get("hs_email_subject"),
                        body=ep.get("hs_email_text"),
                        timestamp=(
                            datetime.fromisoformat(
                                ep.get("hs_email_timestamp") or ep["hs_timestamp"]
                            )
                            if ep.get("hs_email_timestamp") or ep.get("hs_timestamp")
                            else None
                        ),
                        ticket_id=ticket_of.get(email_id),
                        from_email=ep.get("hs_email_from_email"),
                        conversation_message_id=conversation_message_id(
                            ep.get("hs_email_message_id")
                        ),
                    )
                )
        return engagements

    @staticmethod
    def _ticket_of_emails(client: httpx.Client, email_ids: list[str]) -> dict[str, str]:
        """{email id: ticket id} — 붙어 있는 티켓이 있는 메일만.

        실측(2026-08-20)으로 표본 9건 중 8건에 티켓 연결이 있었습니다. 영업이 티켓에서
        회신하면 허브스팟이 그렇게 답니다. 연결이 여럿이면 첫 번째만 씁니다 — 한 메일이
        두 문의의 답인 경우는 우리 화면에 표현할 자리가 없습니다.

        실패해도 조용히 빕니다: 티켓을 못 붙이는 것과 기록을 통째로 못 가져오는 것 중
        나쁜 쪽은 뒤엣것입니다.
        """
        out: dict[str, str] = {}
        for start in range(0, len(email_ids), 100):  # 배치 상한
            chunk = email_ids[start : start + 100]
            try:
                r = client.post(
                    f"{BASE_URL}/crm/v4/associations/emails/tickets/batch/read",
                    json={"inputs": [{"id": eid} for eid in chunk]},
                )
                if r.status_code != 200:
                    continue
                for row in r.json().get("results", []):
                    targets = row.get("to") or []
                    if targets:
                        out[str(row.get("from", {}).get("id"))] = str(targets[0].get("toObjectId"))
            except Exception:
                logger.warning("메일-티켓 연결 조회 실패 (%d건)", len(chunk), exc_info=True)
        return out

    # What a person logs in HubSpot by hand, per object type: (channel we file it under,
    # title property, body property, time property). Emails are NOT here — they have
    # their own reader above, and this app writes them.
    _LOGGED_ENGAGEMENTS = {
        "calls": ("phone", "hs_call_title", "hs_call_body", "hs_timestamp"),
        "meetings": ("meeting", "hs_meeting_title", "hs_meeting_body", "hs_meeting_start_time"),
        "communications": ("manual", None, "hs_communication_body", "hs_timestamp"),
    }

    def get_logged_engagements_sync(
        self, contact_id: str, limit: int = 20
    ) -> list[tuple[str, EngagementDTO]]:
        """(channel, engagement) for the calls, meetings and messages logged in HubSpot.

        The other half of the history. Somebody presses "Log a call" in HubSpot and this
        console showed nothing — and the 리드 히스토리 screen is the one that claims to
        hold everything, so a missing record reads as "no contact since", not as "look
        somewhere else".

        One bad object type must not cost the other two: HubSpot returns 400 for a type
        the portal does not have enabled, and this is a background sync.
        """
        out: list[tuple[str, EngagementDTO]] = []
        headers = {"Authorization": f"Bearer {self.token}"}
        with httpx.Client(headers=headers, timeout=30.0) as client:
            for object_type, (channel, title_prop, body_prop, time_prop) in (
                self._LOGGED_ENGAGEMENTS.items()
            ):
                try:
                    r = client.get(
                        f"{BASE_URL}/crm/v3/objects/contacts/{contact_id}"
                        f"/associations/{object_type}",
                        params={"limit": limit},
                    )
                    if r.status_code != 200:
                        continue
                    props = ",".join(p for p in (title_prop, body_prop, time_prop) if p)
                    for item in r.json().get("results", []):
                        object_id = str(item.get("id", ""))
                        if not object_id:
                            continue
                        detail = client.get(
                            f"{BASE_URL}/crm/v3/objects/{object_type}/{object_id}",
                            params={"properties": props},
                        )
                        if detail.status_code != 200:
                            continue
                        p = detail.json().get("properties", {}) or {}
                        raw_time = p.get(time_prop) or p.get("hs_timestamp")
                        out.append((
                            channel,
                            EngagementDTO(
                                id=f"{object_type}:{object_id}",
                                type=object_type,
                                subject=_html_to_text(p.get(title_prop)) if title_prop else None,
                                body=_html_to_text(p.get(body_prop)),
                                timestamp=(
                                    datetime.fromisoformat(raw_time) if raw_time else None
                                ),
                            ),
                        ))
                except Exception:
                    logger.warning(
                        "Could not read %s for contact %s", object_type, contact_id, exc_info=True
                    )
        return out

    def get_latest_form_submission(self, contact_id: str) -> str | None:
        """Fetch the most recent form submission text for a contact."""
        headers = {"Authorization": f"Bearer {self.token}"}
        with httpx.Client(headers=headers, timeout=30.0) as client:
            r = client.get(
                f"{BASE_URL}/crm/v3/objects/contacts/{contact_id}",
                params={"properties": "hs_latest_source_data_2,hs_latest_source"},
            )
            if r.status_code != 200:
                return None
            props = r.json().get("properties", {})
            if props.get("hs_latest_source") != "FORM_SUBMISSION":
                return None
            # hs_latest_source_data_2 holds the form submission message
            return _html_to_text(props.get("hs_latest_source_data_2") or None)

    def get_latest_inbound_email(self, contact_id: str) -> str | None:
        """Fetch body of the most recent inbound email for a contact."""
        headers = {"Authorization": f"Bearer {self.token}"}
        with httpx.Client(headers=headers, timeout=30.0) as client:
            r = client.get(
                f"{BASE_URL}/crm/v3/objects/contacts/{contact_id}/associations/emails",
                params={"limit": 5},
            )
            if r.status_code != 200:
                return None
            assoc_results = r.json().get("results", [])

            for item in assoc_results:
                email_id = str(item.get("id", ""))
                if not email_id:
                    continue
                er = client.get(
                    f"{BASE_URL}/crm/v3/objects/emails/{email_id}",
                    params={"properties": "hs_email_direction,hs_email_text,hs_email_subject"},
                )
                if er.status_code != 200:
                    continue
                ep = er.json().get("properties", {})
                if ep.get("hs_email_direction") == "INCOMING_EMAIL":
                    return _html_to_text(
                        ep.get("hs_email_text") or ep.get("hs_email_subject") or None
                    )
        return None

    def get_latest_note(self, contact_id: str) -> str | None:
        """Fetch body of the most recent note associated with a contact.

        **우리가 남긴 노트는 돌려주지 않는다** (2026-09-15). 개인함 수집과 소통 기록 폼이 허브스팟에
        노트를 남기는데(`create_interaction_note`), 그것을 다시 읽어 오면 같은 메일이 「노트」로 한 번
        더 선다 — 운영자가 본 「세 번 기록」의 한 자리. 우리 노트는 전부 `OUR_NOTE_PREFIXES` 로 시작한다.
        """
        headers = {"Authorization": f"Bearer {self.token}"}
        with httpx.Client(headers=headers, timeout=30.0) as client:
            r = client.get(
                f"{BASE_URL}/crm/v3/objects/contacts/{contact_id}/associations/notes",
                params={"limit": 1},
            )
            if r.status_code != 200:
                return None
            assoc_results = r.json().get("results", [])
            if not assoc_results:
                return None
            note_id = str(assoc_results[0].get("id", ""))
            if not note_id:
                return None
            nr = client.get(
                f"{BASE_URL}/crm/v3/objects/notes/{note_id}",
                params={"properties": "hs_note_body"},
            )
            if nr.status_code != 200:
                return None
            text = _html_to_text(nr.json().get("properties", {}).get("hs_note_body") or None)
            if text and is_our_note(text):
                return None
            return text

    def get_associated_deals_sync(self, contact_id: str) -> list[DealDTO]:
        """Fetch deals associated with a contact (sync)."""
        headers = {"Authorization": f"Bearer {self.token}"}
        with httpx.Client(headers=headers, timeout=30.0) as client:
            r = client.get(
                f"{BASE_URL}/crm/v3/objects/contacts/{contact_id}/associations/deals",
                params={"limit": 10},
            )
            r.raise_for_status()
            assoc_results = r.json().get("results", [])

            deals: list[DealDTO] = []
            for item in assoc_results:
                deal_id = str(item.get("id", ""))
                if not deal_id:
                    continue
                dr = client.get(
                    f"{BASE_URL}/crm/v3/objects/deals/{deal_id}",
                    params={"properties": "dealname,dealstage,amount"},
                )
                if dr.status_code != 200:
                    continue
                dp = dr.json().get("properties", {})
                deals.append(
                    DealDTO(
                        id=deal_id,
                        name=dp.get("dealname"),
                        stage=dp.get("dealstage"),
                        amount=dp.get("amount"),
                    )
                )
        return deals

    # ------ Ticket API (inbound ticket workflow) ------

    _TICKET_PROPERTIES = (
        "subject,content,hs_pipeline,hs_pipeline_stage,hs_ticket_priority,"
        "source_type,createdate,hs_lastmodifieddate,hs_all_associated_contact_emails"
    )

    def _ticket_from_api(self, item: dict, primary_contact_id: str | None = None) -> TicketDTO:
        props = item.get("properties", {})
        created_raw = props.get("createdate")
        updated_raw = props.get("hs_lastmodifieddate")
        created_at = None
        updated_at = None
        if created_raw:
            try:
                created_at = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
            except ValueError:
                created_at = None
        if updated_raw:
            try:
                updated_at = datetime.fromisoformat(updated_raw.replace("Z", "+00:00"))
            except ValueError:
                updated_at = None
        return TicketDTO(
            id=str(item["id"]),
            subject=props.get("subject"),
            content=_html_to_text(props.get("content")),
            pipeline=props.get("hs_pipeline"),
            pipeline_stage=props.get("hs_pipeline_stage"),
            priority=props.get("hs_ticket_priority"),
            source_type=props.get("source_type"),
            created_at=created_at,
            updated_at=updated_at,
            primary_contact_id=primary_contact_id,
            contact_emails=props.get("hs_all_associated_contact_emails"),
        )

    def get_ticket_sync(self, ticket_id: str) -> TicketDTO:
        headers = {"Authorization": f"Bearer {self.token}"}
        with httpx.Client(headers=headers, timeout=30.0) as client:
            r = client.get(
                f"{BASE_URL}/crm/v3/objects/tickets/{ticket_id}",
                params={"properties": self._TICKET_PROPERTIES},
            )
        r.raise_for_status()
        return self._ticket_from_api(r.json())

    def get_ticket_primary_contact_sync(self, ticket_id: str) -> str | None:
        """First associated contact id, or None if the ticket has no contact."""
        headers = {"Authorization": f"Bearer {self.token}"}
        with httpx.Client(headers=headers, timeout=30.0) as client:
            r = client.get(
                f"{BASE_URL}/crm/v3/objects/tickets/{ticket_id}/associations/contacts",
                params={"limit": 1},
            )
        if r.status_code != 200:
            return None
        results = r.json().get("results", [])
        if not results:
            return None
        return str(results[0].get("id") or "") or None

    def ticket_for_thread_sync(self, thread_id: str) -> str:
        """그 스레드가 붙어 있는 **티켓 id**. 웹훅이 이걸로 되짚습니다. 읽기만 합니다.

        **스레드 객체로는 못 찾습니다** — 실측으로 돌려주는 키가 `associatedContactId` ·
        `inboxId` · `originalChannelId` · `latestMessageTimestamp` 뿐이고 티켓이 없습니다.
        찾는 길은 **연결(association)** 입니다: 스레드는 `conversation` 객체이고, 거기서
        티켓으로 가는 연결이 있습니다(실측 3/3 정확, `typeId 31`).

        빈 문자열이면 「이 스레드에 붙은 티켓이 없다」입니다 — 실제로 그런 스레드가
        있습니다(티켓이 생기기 전의 옛 대화). 부르는 쪽이 연락처로 물러섭니다.

        못 읽어도 빈 문자열입니다 — 웹훅 안에서 도는 조회라 여기서 터지면 허브스팟이
        그 배치를 통째로 다시 보냅니다.
        """
        headers = {"Authorization": f"Bearer {self.token}"}
        try:
            with httpx.Client(headers=headers, timeout=10.0) as client:
                r = client.get(
                    f"{BASE_URL}/crm/v4/objects/conversation/{thread_id}"
                    "/associations/tickets"
                )
            if r.status_code != 200:
                return ""
            results = r.json().get("results") or []
            return str(results[0]["toObjectId"]) if results else ""
        except Exception:
            logger.warning("스레드 %s 의 티켓을 못 찾았습니다", thread_id, exc_info=True)
            return ""

    def get_conversation_thread_sync(self, thread_id: str) -> dict:
        """스레드 하나. 위 연결 조회가 빈손일 때 연락처로 물러서는 길입니다."""
        headers = {"Authorization": f"Bearer {self.token}"}
        try:
            with httpx.Client(headers=headers, timeout=10.0) as client:
                r = client.get(
                    f"{BASE_URL}/conversations/v3/conversations/threads/{thread_id}"
                )
            return r.json() if r.status_code == 200 else {}
        except Exception:
            logger.warning("스레드 %s 를 못 읽었습니다", thread_id, exc_info=True)
            return {}

    def find_or_create_contact_sync(
        self, email: str, *, full_name: str = "", company: str = ""
    ) -> str:
        """그 주소의 허브스팟 연락처 id. 없으면 만듭니다.

        **찾기가 먼저입니다.** 같은 사람이 연락처 둘로 갈리면 그 뒤로 티켓·메일·플랜이
        두 갈래로 쌓이고, 합치는 것은 저쪽 화면에서 사람이 할 일이 됩니다. 이 앱이
        지금까지 그것을 피해 온 이유이기도 합니다(Client ID 가 회사 하나에 하나인 것과
        같은 이야기).

        만들 때 이름을 성/이름으로 자릅니다 — 허브스팟에 「전체 이름」 칸이 없습니다.
        공백이 없으면 통째로 성에 넣습니다: 이름 칸에 넣으면 목록이 성으로만 정렬될 때
        그 사람만 맨 앞이나 맨 뒤에 섭니다.
        """
        guard_external_write("hubspot:create_contact")
        clean = email.strip().lower()
        headers = {"Authorization": f"Bearer {self.token}"}
        with httpx.Client(headers=headers, timeout=30.0) as client:
            found = _sync_request_with_retries(
                client, "POST", f"{BASE_URL}/crm/v3/objects/contacts/search",
                json={
                    "filterGroups": [{"filters": [
                        {"propertyName": "email", "operator": "EQ", "value": clean}
                    ]}],
                    "properties": ["email"],
                    "limit": 1,
                },
            )
            if found.status_code == 200:
                results = found.json().get("results") or []
                if results:
                    return str(results[0]["id"])

            first, _, last = full_name.strip().partition(" ")
            properties = {"email": clean}
            if last:
                properties["firstname"], properties["lastname"] = first, last
            elif first:
                properties["lastname"] = first
            if company.strip():
                properties["company"] = company.strip()
            created = _sync_request_with_retries(
                client, "POST", f"{BASE_URL}/crm/v3/objects/contacts",
                json={"properties": properties},
            )
        if created.status_code not in (200, 201):
            raise HubSpotAPIError(
                f"contact create failed ({created.status_code}): {created.text[:200]}"
            )
        return str(created.json()["id"])

    def create_ticket_sync(
        self, *, subject: str, content: str, stage_id: str, contact_id: str
    ) -> str:
        """파이프라인에 티켓 하나를 만들고 연락처에 붙입니다. 티켓 id 를 돌려줍니다.

        **연결까지가 한 동작입니다.** 연락처 없는 티켓은 이 앱이 자리 표시 연락처를 지어
        붙여야 하는 상태이고(`hubspot_backfill._placeholder_contact`), 방금 사람이 주소를
        적어 만든 티켓이 그렇게 되면 안 됩니다. 연결이 실패하면 티켓은 남습니다 —
        지우면 저쪽에 만들어진 것을 우리가 지우는 셈이고, 그건 다음 스윕이 주워 옵니다.
        """
        guard_external_write("hubspot:create_ticket")
        headers = {"Authorization": f"Bearer {self.token}"}
        with httpx.Client(headers=headers, timeout=30.0) as client:
            created = _sync_request_with_retries(
                client, "POST", f"{BASE_URL}/crm/v3/objects/tickets",
                json={"properties": {
                    "subject": subject,
                    "content": content,
                    "hs_pipeline": B2B_PIPELINE_ID,
                    "hs_pipeline_stage": stage_id,
                }},
            )
            if created.status_code not in (200, 201):
                raise HubSpotAPIError(
                    f"ticket create failed ({created.status_code}): {created.text[:200]}"
                )
            ticket_id = str(created.json()["id"])
            link = _sync_request_with_retries(
                client, "PUT",
                f"{BASE_URL}/crm/v4/objects/tickets/{ticket_id}"
                f"/associations/default/contacts/{contact_id}",
            )
        if link.status_code not in (200, 201, 204):
            logger.warning(
                "티켓 %s 를 만들었지만 연락처 %s 에 못 붙였습니다 (%s).",
                ticket_id, contact_id, link.status_code,
            )
        return ticket_id

    def update_ticket_stage_sync(self, ticket_id: str, stage_id: str) -> None:
        """Move a ticket to a different pipeline stage. Raises on HTTP error."""
        guard_external_write("hubspot:update_ticket_stage")
        headers = {"Authorization": f"Bearer {self.token}"}
        with httpx.Client(headers=headers, timeout=30.0) as client:
            r = client.patch(
                f"{BASE_URL}/crm/v3/objects/tickets/{ticket_id}",
                json={"properties": {"hs_pipeline_stage": stage_id}},
            )
        r.raise_for_status()

    def search_contacts_changed_since(
        self, since: datetime, limit: int = 200
    ) -> list[ContactDTO]:
        """마지막 스윕 이후 바뀐 연락처. 폴러가 웹훅의 그물 밑을 받칩니다.

        티켓 검색과 같은 모양입니다 — ``hs_lastmodifieddate`` 로 자르고 오름차순으로 페이지를
        따라갑니다. 돌려주는 것은 같은 ``ContactDTO`` 라, 부르는 쪽이 웹훅으로 온 건과 스윕으로
        온 건을 다르게 다룰 일이 없습니다.
        """
        headers = {"Authorization": f"Bearer {self.token}"}
        ts_ms = str(int(since.timestamp() * 1000))
        contacts: list[ContactDTO] = []
        after: str | None = None
        with httpx.Client(headers=headers, timeout=30.0) as client:
            while len(contacts) < limit:
                body: dict = {
                    "filterGroups": [
                        {
                            "filters": [
                                {
                                    "propertyName": "lastmodifieddate",
                                    "operator": "GT",
                                    "value": ts_ms,
                                }
                            ]
                        }
                    ],
                    "sorts": [
                        {"propertyName": "lastmodifieddate", "direction": "ASCENDING"}
                    ],
                    "properties": _contact_properties().split(",") + ["lastmodifieddate"],
                    "limit": min(100, limit - len(contacts)),
                }
                if after:
                    body["after"] = after
                response = _sync_request_with_retries(
                    client, "POST", f"{BASE_URL}/crm/v3/objects/contacts/search", json=body
                )
                response.raise_for_status()
                page = response.json()
                for item in page.get("results", []):
                    props = item.get("properties") or {}
                    contacts.append(
                        ContactDTO(
                            id=str(item["id"]),
                            email=props.get("email"),
                            firstname=props.get("firstname"),
                            lastname=props.get("lastname"),
                            company=props.get("company"),
                            phone=props.get("phone"),
                            country=props.get("country"),
                            ip_country=props.get("ip_country") or props.get("hs_ip_country"),
                            lifecyclestage=props.get("lifecyclestage"),
                            updated_at=_parse_ts(props.get("lastmodifieddate")),
                            plan=props.get("plan"),
                            user_seq=props.get("user_seq"),
                            industry=props.get("industry"),
                        )
                    )
                after = page.get("paging", {}).get("next", {}).get("after")
                if not after:
                    break
        return contacts

    def search_tickets_sync(
        self,
        created_after: datetime,
        pipeline_stage: str | None = None,
        limit: int = 100,
        pipeline: str | None = None,
        exclude_pipeline: str | None = None,
    ) -> list[TicketDTO]:
        """Tickets changed after a timestamp, following HubSpot search pages.

        Searching the modification timestamp also catches tickets created in
        another stage and later moved into the configured New stage.

        ``pipeline`` narrows to one pipeline across ALL its stages — that is what a
        backfill wants, whereas ``pipeline_stage`` pins a single stage.
        ``exclude_pipeline`` is the opposite: every pipeline BUT that one — the 10-minute
        sweep uses it to see our tickets that were moved somewhere else. The
        timestamp filter must stay first: tests/test_hubspot.py pins filters[0].
        """
        headers = {"Authorization": f"Bearer {self.token}"}
        ts_ms = str(int(created_after.timestamp() * 1000))
        filters: list[dict] = [
            {"propertyName": "hs_lastmodifieddate", "operator": "GT", "value": ts_ms},
        ]
        if pipeline:
            filters.append(
                {"propertyName": "hs_pipeline", "operator": "EQ", "value": pipeline}
            )
        if exclude_pipeline:
            filters.append(
                {"propertyName": "hs_pipeline", "operator": "NEQ", "value": exclude_pipeline}
            )
        if pipeline_stage:
            filters.append(
                {"propertyName": "hs_pipeline_stage", "operator": "EQ", "value": pipeline_stage}
            )
        tickets: list[TicketDTO] = []
        after: str | None = None
        with httpx.Client(headers=headers, timeout=30.0) as client:
            while len(tickets) < limit:
                body = {
                    "filterGroups": [{"filters": filters}],
                    "sorts": [
                        {"propertyName": "hs_lastmodifieddate", "direction": "ASCENDING"}
                    ],
                    "properties": self._TICKET_PROPERTIES.split(","),
                    "limit": min(100, limit - len(tickets)),
                }
                if after:
                    body["after"] = after
                response = client.post(f"{BASE_URL}/crm/v3/objects/tickets/search", json=body)
                response.raise_for_status()
                page = response.json()
                tickets.extend(self._ticket_from_api(item) for item in page.get("results", []))
                after = page.get("paging", {}).get("next", {}).get("after")
                if not after:
                    break
        return tickets


def move_ticket_stage_after_send(ticket_id: str | None) -> bool:
    """Best-effort: move a ticket to settings.HUBSPOT_TICKET_STAGE_AFTER_SEND.

    Shared by the approval endpoint (mark_sent) and the send worker so the
    post-send ticket-stage transition lives in one place. Never raises — the
    email already went out, so a HubSpot failure here must not reverse the send.
    """
    target = settings.HUBSPOT_TICKET_STAGE_AFTER_SEND
    if not ticket_id or not target:
        return True
    try:
        HubSpotClient().update_ticket_stage_sync(ticket_id, target)
        succeeded = True
        logger.info("Moved ticket %s → stage %s after send.", ticket_id, target)
    except HubSpotNotConfigured:
        succeeded = False
        logger.warning("HubSpot not configured; cannot move ticket %s stage.", ticket_id)
    except Exception:
        succeeded = False
        logger.exception("Ticket stage update failed (ticket=%s). Send succeeded.", ticket_id)
    return succeeded
