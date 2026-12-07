from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

import market_providers as market
from instruments import _screen_options


def _use_mock_client(monkeypatch, respond):
    client = httpx.Client
    monkeypatch.setattr(market.httpx, "Client", lambda **_: client(transport=httpx.MockTransport(respond)))


def test_sse_official_contract_master_and_order_book_use_the_same_id(monkeypatch):
    calls = []

    def reply(request):
        calls.append(request.url.path)
        if request.url.path.endswith("stockexpire"):
            return httpx.Response(200, json={"list": [["510300", 202612], ["510300", 202701], ["510500", 202612]]})
        if request.url.host == "query.sse.com.cn":
            assert request.url.params["securityId"] == "510300"
            assert request.url.params["expireDate"] == "202612"
            return httpx.Response(200, json={
                "pageHelp": {"pageCount": 1},
                "result": [
                    {"SECURITY_ID": "10012433", "CONTRACT_ID": "510300C2612M04100",
                     "EXPIRE_DATE": "20261223", "EXERCISE_PRICE": "4.100", "CONTRACT_UNIT": "10000"},
                    {"SECURITY_ID": "10000455", "CONTRACT_ID": "510300C2612A04100",
                     "EXPIRE_DATE": "20261223", "EXERCISE_PRICE": "4.100", "CONTRACT_UNIT": "10100"},
                ],
            })
        assert request.url.path.endswith("/snap/10012433")
        assert request.url.params["select"].split(",") == [
            "code", "contractid", "ask", "bid", "volume", "open_interest", "tradephase",
        ]
        return httpx.Response(200, json={
            "date": 20261203, "time": 101805,
            "snap": ["10012433", "510300C2612M04100", [0.0808, 2], [0.0804, 10], 13013, 66833, "T 01"],
        })

    _use_mock_client(monkeypatch, reply)
    note = list(market.option_sources("510300.SH", "CALL", 4.14, date(2026, 12, 17),
                                     date(2026, 12, 24), date(2026, 12, 24), None))
    assert [name for name, _, _ in note] == ["sse"]
    _, rows, error = note[0]
    assert error is None and len(rows) == 1
    row = rows[0]
    assert row["contract_id"] == "10012433" and row["contract_size"] == 10000
    assert row["expiry"] == date(2026, 12, 23)
    assert row["currency"] == "CNY" and row["price_unit"] == "per_etf_unit"
    assert row["bid"] == 0.0804 and row["ask"] == 0.0808
    assert row["bid_size"] == 10 and row["ask_size"] == 2 and row["open_interest"] == 66833
    assert row["time_basis"] == "exchange_snapshot"
    assert row["timestamp"].isoformat() == "2026-12-03T10:18:05+08:00"
    assert len(calls) == 3


def test_hkex_public_contract_detail_carries_delay_and_price_units(monkeypatch):
    detail = """
      <table><tr><td>Strike</td><td>Form control</td></tr></table>
      <div id="detail_page">
      <div>Last Updated: 03/12/2026 09:55 (All data delayed at least 15 minutes)</div>
      <table>
        <tr><td><span>Bid / Ask</span><strong>7.900 / 8.210</strong></td>
            <td><span>Currency</span><strong>HKD</strong></td></tr>
        <tr><td><span>Volume</span><strong>57</strong></td></tr>
        <tr><td>Contract Size (Shares)</td><td>100</td></tr>
        <tr><td>Strike</td><td>350.00</td></tr><tr><td>Expiry (D/M/Y)</td><td>30/12/2026</td></tr>
        <tr><td>Call / Put</td><td>Call</td></tr><tr><td>Implied Volatility (%)</td><td>30.68</td></tr>
        <tr><td>Previous Day Gross Open Interest</td><td>5,035</td></tr>
      </table></div>
    """
    fields = (
        "", "", '<a href="stock_options_detail.aspx?oID=1390924&ucode=00700"></a>',
        "00700", "Tencent", "TCH", "Call", "30/12/26", "350.00", "8.29", "",
        "2.28% OTM", "", "", "", "", "", "57", "5035",
    )
    search = "<tr>" + "".join(f"<td>{field}</td>" for field in fields) + "</tr>"
    calls = []

    def reply(request):
        calls.append(request)
        if request.url.path.endswith("stock_options_detail.aspx"):
            assert request.url.params["oID"] == "1390924" and request.url.params["ucode"] == "00700"
            return httpx.Response(200, text=detail)
        assert request.method == "POST" and b"code=00700" in request.content
        wrapper = "<!--SORC_HACK_HANWEB_START--><br><!--SORC_HACK_HANWEB_END-->"
        if b"type=initOption" in request.content:
            body = '<option value="2026-12-11">11 Dec 2026</option><option value="2026-12-30">30 Dec 2026</option>'
        else:
            assert b"mdate=2026-12-30" in request.content
            body = search
        return httpx.Response(200, text=wrapper + body)

    _use_mock_client(monkeypatch, reply)
    source, rows, error = next(market.option_sources(
        "00700.HK", "CALL", 343.0, date(2026, 12, 23), date(2027, 1, 2), date(2026, 12, 28), None,
    ))
    assert source == "hkex" and error is None and len(rows) == 1 and len(calls) == 3
    row = rows[0]
    assert row["currency"] == "HKD" and row["price_unit"] == "per_share" and row["contract_size"] == 100
    assert row["open_interest"] == 5035 and row["open_interest_basis"] == "previous_day_gross"

    now = datetime(2026, 12, 3, 10, 20, tzinfo=ZoneInfo("Asia/Hong_Kong"))
    selected = _screen_options(rows, "CALL", 343.0, now, 20, 30, 25, .60, "HK")
    assert len(selected) == 1
    assert selected[0]["source_time"] == "2026-12-03T09:55:00+08:00"
    assert selected[0]["time_basis"] == "exchange_delayed_snapshot"
    assert selected[0]["delay_minutes_min"] == 15
    assert not _screen_options(rows, "CALL", 343.0, now + timedelta(minutes=11), 20, 30, 25, .60, "HK")
