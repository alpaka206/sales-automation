"""수주 고객 → 워크북 탭. 어느 행에 쓸지 정하는 규칙만 고정합니다.

값을 만드는 쪽(``_client_row`` 등)은 틀려도 눈에 보입니다 — 시트에 이상한 값이 뜹니다.
**행을 고르는 쪽이 틀리면 남의 행을 덮어씁니다**, 그리고 그건 아무도 못 봅니다. 그래서
``plan_tab`` 만 순수 함수로 떼어 두고 여기서 네 가지를 고정합니다:

1. 빈 시트면 위에서부터 채운다.
2. 자연키(Client ID·차수·회차)가 같으면 **제자리**에 덮어쓴다 (행이 늘지 않는다).
3. 콘솔이 모르는 Client ID 의 행은 **건드리지 않는다** (손으로 쓴 행).
4. 콘솔이 아는 고객인데 콘솔이 안 들고 온 행은 **콘솔이 쓰던 칸만** 비운다 (수식 칸은 그대로).
"""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

from src.agents import won_sheets
from src.agents.won_sheets import CLIENTS, _client_row, plan_tab


def _client(client_id: int, company: str = "예시대학교"):
    return SimpleNamespace(
        client_id=client_id,
        company=company,
        country="한국",
        department="GTM",
        first_won_on="2026-05-19",
        # 플랜 상태는 저장된 값이 아니라 **계약 기간**에서 나옵니다(won.plan_status,
        # 2026-09-21). 기간 안인 계약 하나를 주면 시트 J열이 「사용중」이 됩니다.
        contracts=[
            SimpleNamespace(
                starts_on=(date.today() - timedelta(days=30)).isoformat(),
                ends_on=(date.today() + timedelta(days=300)).isoformat(),
                plan_starts_on=None, plan_ends_on=None, terminated_on=None,
            )
        ],
        owner="이혜람",
    )


def _sheet(*rows: dict) -> dict[str, list[str]]:
    """행 목록을 plan_tab 이 받는 모양(열 문자 → 값 목록)으로."""
    letters = {letter for row in rows for letter in row}
    return {letter: [row.get(letter, "") for row in rows] for letter in letters}


def test_an_empty_sheet_fills_from_the_top():
    plan = plan_tab(CLIENTS, {}, [_client_row(_client(1108))], {"1108"})

    assert [entry["range"] for entry in plan.entered] == [
        "'고객 기본 정보'!A2:A2",
        "'고객 기본 정보'!I2:I2",
    ]
    # 붙어 있는 열은 한 범위로 묶입니다 — 칸마다 한 범위면 요청이 열 배가 됩니다.
    # 사이가 끊기는 것은 B·G(수식)와 D(Website URL)·E(산업 분야, 이관 0124 뒤로 시트 것)·
    # H(최초 연락일, 시트 것) 때문입니다. E 가 빠지면서 예전의 `E2:F2` 가 `F2:F2` 입니다.
    assert [entry["range"] for entry in plan.raw] == [
        "'고객 기본 정보'!C2:C2",
        "'고객 기본 정보'!F2:F2",
        "'고객 기본 정보'!J2:J2",
    ]
    assert plan.clears == []
    assert plan.dropped == 0


def test_the_same_client_id_is_overwritten_in_place():
    grid = _sheet({"A": "1108", "C": "예시대학교"})
    plan = plan_tab(CLIENTS, grid, [_client_row(_client(1108, "예시대 연구소"))], {"1108"})

    assert "'고객 기본 정보'!C2:C2" in [entry["range"] for entry in plan.raw]
    # 새 행이 생기면 안 됩니다.
    assert not any("3" in entry["range"] for entry in plan.entered + plan.raw)
    assert plan.clears == []


def test_a_row_for_an_unknown_client_is_left_alone():
    """콘솔이 모르는 Client ID = 손으로 쓴 행. 콘솔은 그 아래 빈 행에 씁니다."""
    grid = _sheet({"A": "9999", "C": "손으로 적은 고객"})
    plan = plan_tab(CLIENTS, grid, [_client_row(_client(1108))], {"1108"})

    assert plan.clears == []
    assert [entry["range"] for entry in plan.entered] == [
        "'고객 기본 정보'!A3:A3",
        "'고객 기본 정보'!I3:I3",
    ]


def test_a_hand_typed_row_is_adopted_once_the_console_knows_that_client():
    """운영자가 먼저 채워 둔 1108 행. 콘솔이 그 행을 이어받아야 두 줄이 안 됩니다."""
    grid = _sheet({"A": "9999", "C": "남의 행"}, {"A": "1108", "C": "예시대학교"})
    plan = plan_tab(CLIENTS, grid, [_client_row(_client(1108))], {"1108"})

    assert [entry["range"] for entry in plan.entered] == [
        "'고객 기본 정보'!A3:A3",
        "'고객 기본 정보'!I3:I3",
    ]
    assert plan.clears == []


def test_a_row_the_console_no_longer_has_is_cleared_but_formulas_survive():
    grid = _sheet({"A": "2102", "C": "예시 크리에이터"})
    plan = plan_tab(CLIENTS, grid, [], {"2102"})

    # B·G(수식)와 D(Website URL)·E(산업 분야)·H(최초 연락일)는 콘솔이 안 쓰므로 그대로
    # 둡니다 — E 는 이관 0124 부터 그 목록에 들어왔습니다.
    assert plan.clears == [
        "'고객 기본 정보'!A2:A2",
        "'고객 기본 정보'!C2:C2",
        "'고객 기본 정보'!F2:F2",
        "'고객 기본 정보'!I2:J2",
    ]
    assert plan.entered == [] and plan.raw == []


def test_rows_past_the_formula_block_are_reported_not_silently_dropped():
    """수식이 깔린 마지막 행을 넘기면 조용히 사라지지 않고 세어서 돌려줍니다."""
    rows = [_client_row(_client(1000 + n)) for n in range(won_sheets.MAX_ROW + 5)]
    plan = plan_tab(CLIENTS, {}, rows, set())

    assert plan.dropped == len(rows) - (won_sheets.MAX_ROW - 1)


def test_the_sheet_formula_calls_the_1000_band_gtm_inbound():
    """시트의 고객 종류는 **시트 안의 ARRAYFORMULA** 라, 파이썬 표만 고치면 살아 있는
    워크북은 예전 이름을 그대로 씁니다. 두 곳이 같은 말을 하는지 여기서 봅니다."""
    import sys

    sys.argv = ["x"]
    from scripts.build_won_sheets import TABS, choices

    from src.common.won import CLIENT_ID_BANDS

    registry = next(tab for tab in TABS if tab["title"] == "고객 기본 정보")
    formula = registry["array"]["B"]
    for floor, label in CLIENT_ID_BANDS:
        assert f'$A$2:$A>={floor},"{label}"' in formula, (floor, label)

    # 드롭다운도 같은 목록입니다 — 규칙 안에 값을 들고 있어서 따로 고쳐야 합니다.
    assert set(choices("고객 종류")) == {label for _floor, label in CLIENT_ID_BANDS}


def test_the_payment_method_dropdown_says_what_the_console_saves():
    """콘솔의 고르개와 워크북의 드롭다운은 **같은 말**을 해야 합니다.

    `client_contracts.payment_method` 에 들어가는 것은 라벨이 아니라 **그 글자 그대로**
    이고, 동기화가 그 글자를 시트 계약 탭 Q열에 씁니다. 목록이 갈라지면 콘솔이 쓴 값이
    시트의 데이터 확인 목록에 없는 말이 되고, **그러면 그 행이 영업팀의 어느 필터에도
    안 걸립니다** — 단계 표기에서 이미 한 번 데었고(`google_sheets._STAGE_VALUES`),
    「제외」를 `PLAN_STATUSES` 에 안 넣는 이유도 같습니다.

    2026-09-21 에 「계좌이체」가 「직접거래」가 되면서(운영자 지시, 이관 0122 가 행을 같이
    옮겼습니다) 실제로 두 곳을 따로 고쳐야 했습니다. 그때까지 **어긋나도 빨개지는 곳이
    없었습니다.**
    """
    import sys

    sys.argv = ["x"]
    from scripts.build_won_sheets import choices

    from src.common import won

    assert set(choices("결제 수단")) == set(won.PAYMENT_METHODS)


def test_the_supply_price_column_stays_but_the_console_writes_nothing_there():
    """계약 탭 M열(공급가) — 값은 없어졌고 열은 남습니다 (2026-09-22, 이관 0127).

    열을 지우면 N~AM 이 한 칸씩 밀려 들어가고 예외는 안 납니다. 그리고 **owned 에는 남아야
    합니다**: 빼면 `plan_tab` 이 비운 행을 다음 계약에 다시 쓸 때 지워진 계약의 옛 공급가가
    남의 행에 얹혀 그 행의 총액과 안 맞습니다(I·N·P 와 같은 이유).
    """
    from src.agents.won_sheets import CONTRACTS, _contract_row

    contract = SimpleNamespace(
        client_id=1108, seq=1, ticket_id=None, deal_type="MRR", currency="KRW",
        starts_on="2026-01-01", ends_on="2026-12-31", credits=60_000,
        amount_incl_vat=11_000_000, installments=None, first_payment_on=None,
        plan_starts_on=None, plan_ends_on=None, invite_limit=None, queue_limit=None,
        concurrent_jobs=None, space_count=None, payment_method=None, payment_type=None,
        billing_email=None, note=None, revenue_from=None, plan=None, plan_name=None,
        perso_email=None, space_seq=None, terminated_on=None,
    )
    row = _contract_row(contract)

    assert row.entered["L"] == 11_000_000
    assert row.entered["M"] == ""
    assert "M" in CONTRACTS.owned
