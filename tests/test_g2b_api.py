import json
from datetime import date, datetime
from pathlib import Path

import pytest

from rfp_finder import g2b_api
from rfp_finder.g2b_api import G2BApiError, parse_bid, parse_budget, parse_items, parse_prespec

FIX = Path(__file__).parent / "fixtures" / "api"


def _load(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def _bid_fixture():
    real = FIX / "bid_service.json"
    return _load("bid_service.json") if real.exists() else _load("bid_service.synthetic.json")


def test_parse_bid_from_fixture():
    item = next(i for i in parse_items(_bid_fixture()) if i.get("ntceSpecDocUrl1"))
    n = parse_bid(item)
    assert n.kind == "bid"
    assert n.key == f"{n.bid_no}-{n.bid_ord}"
    assert n.title and n.agency
    assert isinstance(n.deadline, datetime) and n.deadline.tzinfo is None
    assert len(n.attachments) >= 1 and all(a.url for a in n.attachments)


def test_parse_prespec_from_fixture():
    item = parse_items(_load("prespec_service.json"))[0]
    n = parse_prespec(item)
    assert n.kind == "prespec"
    assert n.key == "PS-R26BD00301277"
    assert n.title.startswith("서울대학교 지능형 캠퍼스")
    assert n.category == "기술용역"
    assert n.budget_krw == 1119000000
    assert n.deadline == datetime(2026, 11, 20, 10, 0)
    assert len(n.attachments) == 2
    assert n.detail_url == "https://www.g2b.go.kr/link/PRVA004_02/single/?bfSpecRegNo=R26BD00301277"


def test_parse_items_handles_empty_and_single():
    assert parse_items({"response": {"header": {"resultCode": "00"}, "body": {"items": "", "totalCount": 0}}}) == []
    single = {"response": {"header": {"resultCode": "00"}, "body": {"items": {"item": {"a": 1}}, "totalCount": 1}}}
    assert parse_items(single) == [{"a": 1}]
    as_dict = {"response": {"header": {"resultCode": "00"}, "body": {"items": {"a": 1}, "totalCount": 1}}}
    assert parse_items(as_dict) == [{"a": 1}]


def test_parse_budget_variants():
    assert parse_budget("") is None
    assert parse_budget(None) is None
    assert parse_budget("0") is None
    assert parse_budget("1,000,000") == 1000000
    assert parse_budget("250000000") == 250000000
    assert parse_budget(381818182.0) == 381818182


class FakeResp:
    def __init__(self, payload, status=200):
        self._p, self.status_code = payload, status
        self.text = json.dumps(payload)

    def json(self):
        return self._p


class FakeSession:
    def __init__(self, total, per_page_items):
        self.total, self.calls = total, []
        self.per = per_page_items

    def get(self, url, params=None, timeout=None):
        self.calls.append(params["pageNo"])
        n = params["numOfRows"]
        start = (params["pageNo"] - 1) * n
        count = max(0, min(n, self.total - start))
        items = [dict(self.per, bfSpecRgstNo=f"R{start + i}") for i in range(count)]
        return FakeResp({"response": {"header": {"resultCode": "00"}, "body": {"items": items, "totalCount": self.total}}})


def test_fetch_paginates(monkeypatch):
    base = parse_items(_load("prespec_service.json"))[0]
    s = FakeSession(25, base)
    monkeypatch.setattr(g2b_api, "PAGE_SIZE", 10)
    out = g2b_api.fetch_prespecs("KEY", date(2026, 11, 17), date(2026, 11, 20), session=s)
    assert len(out) == 25 and s.calls == [1, 2, 3]
    assert len({n.key for n in out}) == 25


def test_api_error_hides_key():
    class ErrSession:
        def get(self, url, params=None, timeout=None):
            return FakeResp({"OpenAPI_ServiceResponse": {"cmmMsgHeader": {
                "errMsg": "SERVICE_KEY_IS_NOT_REGISTERED_ERROR", "returnAuthMsg": "등록되지 않은 서비스키",
                "returnReasonCode": "30"}}}, status=403)
    with pytest.raises(G2BApiError) as e:
        g2b_api.fetch_bid_notices("SECRET-KEY-123", date(2026, 11, 17), date(2026, 11, 20), session=ErrSession())
    assert "SECRET-KEY-123" not in str(e.value)
    assert "30" in str(e.value)


def test_header_error_code_raises():
    class S:
        def get(self, url, params=None, timeout=None):
            return FakeResp({"response": {"header": {"resultCode": "07", "resultMsg": "입력범위값 초과 에러"}}})
    with pytest.raises(G2BApiError, match="07"):
        g2b_api.fetch_prespecs("K", date(2026, 11, 17), date(2026, 11, 20), session=S())


def test_fetch_bid_notices_drops_cancelled():
    base = parse_items(_bid_fixture())[0]

    class S:
        def get(self, url, params=None, timeout=None):
            items = [dict(base, bidNtceNo="A", ntceKindNm="등록공고"), dict(base, bidNtceNo="B", ntceKindNm="취소공고"),
                     dict(base, bidNtceNo="C", ntceKindNm="재공고")]
            return FakeResp({"response": {"header": {"resultCode": "00"}, "body": {"items": items, "totalCount": 3}}})
    out = g2b_api.fetch_bid_notices("K", date(2026, 11, 17), date(2026, 11, 20), session=S())
    assert [n.bid_no for n in out] == ["A", "C"]


def test_fetch_bid_attachments():
    calls = []

    class S:
        def get(self, url, params=None, timeout=None):
            calls.append((url, params))
            return FakeResp(_load("bid_atch_file.json"))
    atts = g2b_api.fetch_bid_attachments("K", "R26BK01837750", "000", session=S())
    assert [a.name for a in atts] == ["관리용역 사업(공고문).hwpx", "관리용역 제안요청서.hwpx"]
    assert calls[0][0].endswith("/getBidPblancListInfoAtchFileInfo02")
    assert calls[0][1]["bidNtceNo"] == "R26BK01837750" and calls[0][1]["inqryDiv"] == 2


def test_fetch_splits_long_range_into_windows():
    seen = []

    class S:
        def get(self, url, params=None, timeout=None):
            seen.append((params["inqryBgnDt"], params["inqryEndDt"]))
            return FakeResp({"response": {"header": {"resultCode": "00"}, "body": {"items": "", "totalCount": 0}}})
    g2b_api.fetch_prespecs("K", date(2026, 11, 1), date(2026, 11, 20), session=S())
    assert seen == [("202611010000", "202611072359"), ("202611080000", "202611142359"), ("202611150000", "202611202359")]


def test_fetch_prespecs_calls_openapi_not_detail_page():
    """상세 화면 주소 상수가 API 주소를 덮어써 수집이 통째로 실패한 적이 있음."""
    from datetime import date

    from rfp_finder.g2b_api import fetch_prespecs

    called = []

    class Session:
        def get(self, url, **kwargs):
            called.append(url)
            raise RuntimeError("stop")

    try:
        fetch_prespecs("key", date(2026, 11, 1), date(2026, 11, 2), session=Session())
    except Exception:
        pass
    assert called and called[0].startswith("https://apis.data.go.kr/")


class _Flaky:
    """처음 fails 번은 SSLError, 그다음은 빈 정상 응답."""

    def __init__(self, fails):
        self.fails, self.calls = fails, 0

    def get(self, url, **kwargs):
        import requests

        self.calls += 1
        if self.calls <= self.fails:
            raise requests.exceptions.SSLError("boom")

        class Resp:
            status_code = 200

            def json(self):
                return {"response": {"header": {"resultCode": "00"}, "body": {"items": [], "totalCount": 0}}}

        return Resp()


def test_connection_error_is_retried(monkeypatch):
    from datetime import date

    from rfp_finder import g2b_api

    monkeypatch.setattr(g2b_api.time, "sleep", lambda s: None)
    session = _Flaky(fails=2)
    assert g2b_api.fetch_prespecs("key", date(2026, 12, 1), date(2026, 12, 2), session=session) == []
    assert session.calls == 3


def test_gives_up_after_retries(monkeypatch):
    from datetime import date

    from rfp_finder import g2b_api

    monkeypatch.setattr(g2b_api.time, "sleep", lambda s: None)
    session = _Flaky(fails=99)
    with pytest.raises(G2BApiError, match="SSLError"):
        g2b_api.fetch_prespecs("key", date(2026, 12, 1), date(2026, 12, 2), session=session)
    assert session.calls == len(g2b_api.RETRY_DELAYS) + 1


def test_parse_bid_uses_opening_time_when_close_time_is_empty():
    # 직찰 공고는 bidClseDt 가 비어 있고 opengDt 만 온다
    n = parse_bid({"bidNtceNo": "A", "bidClseDt": "", "opengDt": "2026-12-21 11:00:00"})
    assert n.deadline == datetime(2026, 12, 21, 11, 0)
    assert n.deadline_is_opening is True


def test_parse_bid_prefers_close_time():
    n = parse_bid({"bidNtceNo": "A", "bidClseDt": "2026-12-20 10:00:00", "opengDt": "2026-12-21 11:00:00"})
    assert n.deadline == datetime(2026, 12, 20, 10, 0)
    assert n.deadline_is_opening is False
