from datetime import date

import pytest

from rfp_finder import g2b_api, history


def _contract(name, day="2026-02-06", vendor="(주)가", amount=100):
    return {"date": day, "name": name, "vendor": vendor, "amount_krw": amount, "method": "", "url": ""}


def test_title_keywords_drop_common_words():
    assert history.title_keywords("2026년 AI 콜봇 고도화 사업") == ["콜봇"]


def test_parse_contract_lists_all_vendors():
    c = history.parse_contract({
        "cntrctNm": "AI 콜봇 구축 사업", "cntrctCnclsDate": "2026-02-06", "totCntrctAmt": "0",
        "thtmCntrctAmt": "777700000",
        "corpList": "[1^주계약업체^공동^(주)가^대표^대한민국^50],[2^도급업체^공동^(주)나^대표^대한민국^50]",
    })
    assert c["vendor"] == "(주)가, (주)나"
    assert c["amount_krw"] == 777700000


def test_related_ranks_by_overlap_then_recent_and_dedupes():
    contracts = [
        _contract("상담센터 전화 서비스", "2026-07-01"),
        _contract("AI 콜봇 구축 사업", "2026-01-07"),
        _contract("AI 콜봇 구축 사업", "2026-01-05"),
        _contract("AI 콜봇 상담 고도화", "2024-02-27"),
        _contract("청소 용역", "2026-08-01"),
    ]
    names = [(c["name"], c["date"]) for c in history.related(contracts, ["콜봇", "상담"])]
    assert names == [
        ("AI 콜봇 상담 고도화", "2024-02-27"),
        ("상담센터 전화 서비스", "2026-07-01"),
        ("AI 콜봇 구축 사업", "2026-01-07"),
    ]


class _Session:
    def __init__(self, payload):
        self.payload, self.calls = payload, 0

    def get(self, url, **kwargs):
        self.calls += 1
        payload = self.payload

        class Resp:
            status_code = 200

            def json(self):
                return payload

        return Resp()


def test_agency_contracts_covers_three_years_and_caches(monkeypatch, tmp_path):
    monkeypatch.setattr(history.paths, "home", lambda: tmp_path)
    ok = {"response": {"header": {"resultCode": "00"}, "body": {"items": [], "totalCount": 0}}}
    session = _Session(ok)
    today = date(2026, 12, 10)
    assert history.agency_contracts("k", "기관", today, session=session) == ([], 0)
    assert session.calls == len(history._windows(today)) >= 156
    history.agency_contracts("k", "기관", today, session=session)
    assert session.calls == len(history._windows(today))  # 두 번째는 저장본


def test_agency_contracts_raises_when_everything_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(history.paths, "home", lambda: tmp_path)
    bad = {"OpenAPI_ServiceResponse": {"cmmMsgHeader": {"returnReasonCode": "30"}}}
    with pytest.raises(g2b_api.G2BApiError):
        history.agency_contracts("k", "기관", date(2026, 12, 10), session=_Session(bad))
