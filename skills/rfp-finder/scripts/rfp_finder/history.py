"""발주기관의 지난 계약에서 '이전에 이 사업을 한 업체'를 찾는다 (조달청 계약정보서비스).

API는 한 번에 7일치만 조회할 수 있어 기간을 나눠 병렬 요청하고, 기관별 결과는 30일 동안 저장해 둔다.
"""
from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import requests

from . import g2b_api, paths

CONTRACT_URL = "https://apis.data.go.kr/1230000/ao/CntrctInfoService/getCntrctInfoListServcPPSSrch"
YEARS = 3
WINDOW_DAYS = 7
WORKERS = 6
CACHE_DAYS = 30
MAX_RESULTS = 20
# 거의 모든 사업명에 들어가 이전 사업을 가려내지 못하는 말
_STOPWORDS = {
    "ai", "인공지능", "생성형", "기반", "활용", "위한", "관련", "구축", "고도화", "개발", "사업", "용역", "시스템",
    "서비스", "플랫폼", "차세대", "통합", "지원", "체계", "계약", "선정", "업체", "운영", "관리", "수립", "연구",
    "추진", "기능", "개선", "확장", "구매", "컨설팅", "긴급", "재공고", "정정", "요청", "도입", "정보",
}


def title_keywords(title: str) -> list[str]:
    words = re.findall(r"[0-9A-Za-z가-힣]+", title)
    out = []
    for w in words:
        if len(w) < 2 or w.lower() in _STOPWORDS or re.fullmatch(r"\d+(년도?|차)?", w):
            continue
        if w not in out:
            out.append(w)
    return out


def _vendors(corp_list: str) -> str:
    """'[1^주계약업체^공동^(주)가^...],[2^...]' → '(주)가, (주)나'"""
    names = []
    for chunk in re.findall(r"\[([^\]]*)\]", corp_list or ""):
        parts = chunk.split("^")
        if len(parts) > 3 and parts[3].strip() and parts[3].strip() not in names:
            names.append(parts[3].strip())
    return ", ".join(names)


def parse_contract(item: dict) -> dict:
    amount = g2b_api.parse_budget(item.get("totCntrctAmt")) or g2b_api.parse_budget(item.get("thtmCntrctAmt"))
    return {
        "date": (item.get("cntrctCnclsDate") or item.get("cntrctDate") or "").strip(),
        "name": (item.get("cntrctNm") or "").strip(),
        "vendor": _vendors(item.get("corpList") or ""),
        "amount_krw": amount,
        "method": (item.get("cntrctCnclsMthdNm") or "").strip(),
        "url": (item.get("cntrctDtlInfoUrl") or "").strip(),
    }


def _windows(today: date) -> list[tuple[date, date]]:
    out, end, oldest = [], today, today - timedelta(days=365 * YEARS)
    while end > oldest:
        start = end - timedelta(days=WINDOW_DAYS - 1)
        out.append((start, end))
        end = start - timedelta(days=1)
    return out


def _fetch_window(service_key: str, agency: str, start: date, end: date, session) -> list[dict]:
    out, page = [], 1
    while True:
        params = {
            "serviceKey": service_key, "pageNo": page, "numOfRows": g2b_api.PAGE_SIZE, "type": "json",
            "inqryDiv": 1, "inqryBgnDate": start.strftime("%Y%m%d"), "inqryEndDate": end.strftime("%Y%m%d"),
            "insttDivCd": 2, "insttNm": agency,  # 2 = 수요기관
        }
        try:
            resp = g2b_api._get(session, CONTRACT_URL, params)
            payload = resp.json()
        except requests.RequestException as e:
            raise g2b_api.G2BApiError(f"계약정보 요청 실패: {type(e).__name__}") from None
        except ValueError:
            raise g2b_api.G2BApiError("계약정보 응답이 JSON이 아님") from None
        g2b_api._check(resp, payload)
        items = g2b_api.parse_items(payload)
        out.extend(parse_contract(i) for i in items)
        total = int(((payload.get("response") or {}).get("body") or {}).get("totalCount") or 0)
        if not items or page * g2b_api.PAGE_SIZE >= total:
            return out
        page += 1


def agency_contracts(service_key: str, agency: str, today: date, session=requests) -> tuple[list[dict], int]:
    """(최근 3년 계약 목록, 조회에 실패한 구간 수). 전부 실패하면 G2BApiError."""
    cache = paths.home() / "contracts" / (re.sub(r'[\\/:*?"<>|]', "_", agency) + ".json")
    if cache.exists():
        saved = json.loads(cache.read_text(encoding="utf-8"))
        if (today - date.fromisoformat(saved["fetched"])).days < CACHE_DAYS:
            return saved["contracts"], 0

    def one(window):
        try:
            return _fetch_window(service_key, agency, *window, session), None
        except g2b_api.G2BApiError as e:
            return [], e

    windows = _windows(today)
    with ThreadPoolExecutor(WORKERS) as pool:
        results = list(pool.map(one, windows))
    errors = [e for _, e in results if e]
    if len(errors) == len(windows):
        raise errors[0]
    contracts = [c for found, _ in results for c in found]
    if not errors:  # 일부가 빠진 결과는 저장하지 않는다
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"fetched": today.isoformat(), "contracts": contracts}, ensure_ascii=False),
                         encoding="utf-8")
    return contracts, len(errors)


def related(contracts: list[dict], keywords: list[str]) -> list[dict]:
    """계약명에 키워드가 많이 겹칠수록, 같으면 최근일수록 앞. 같은 계약의 중복(변경계약)은 하나로."""
    keys = [k.replace(" ", "").lower() for k in keywords if k.strip()]
    scored, seen = [], set()
    for c in sorted(contracts, key=lambda c: c["date"], reverse=True):
        name = c["name"].replace(" ", "").lower()
        score = sum(1 for k in keys if k in name)
        dedupe = (name, c["vendor"], c["amount_krw"])
        if score and dedupe not in seen:
            seen.add(dedupe)
            scored.append((score, c))
    scored.sort(key=lambda x: x[0], reverse=True)  # 안정 정렬이라 같은 점수 안에서는 최신순 유지
    return [c for _, c in scored[:MAX_RESULTS]]
