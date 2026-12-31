import isolated_home  # noqa: F401  (must stay first)
from contextlib import redirect_stdout, redirect_stderr
from decimal import Decimal
import io
import json
import os
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import legal_calc as calc
import legal_lpr as lpr


def invoke(command):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            rc = calc.main(command.split() + ["--json"])
        except SystemExit as exc:
            rc = exc.code
    if rc:
        return json.loads(err.getvalue())
    result = json.loads(out.getvalue())
    assert result["steps"] and result["assumptions"] and "条" in result["basis"]
    return result


def _fees(check):
    examples = {
        "court-fee": [(10000, 50, "2.50"), (100000, 2300, "2"), (200000, 4300, "1.50"),
                      (500000, 8800, "1"), (1000000, 13800, "0.90"), (2000000, 22800, "0.80"),
                      (5000000, 46800, "0.70"), (10000000, 81800, "0.60"), (20000000, 141800, "0.50")],
        "preservation-fee": [(1000, 30, "1"), (100000, 1020, "0.50"), (896000, 5000, "0")],
        "execution-fee": [(10000, 50, "1.50"), (500000, 7400, "1"), (5000000, 52400, "0.50"),
                          (10000000, 77400, "0.10")],
    }
    for verb, tiers in examples.items():
        for amount, fee, next_part in tiers:
            base = invoke(f"{verb} --amount {amount}")
            above = invoke(f"{verb} --amount {amount + 100}")
            check(f"FEE {verb} {amount}", base["amount"] == f"{fee}.00"
                  and Decimal(above["amount"]) == fee + Decimal(next_part))
    ranges = [("execution-fee", "50.00", "500.00"), ("court-fee --type divorce --amount 200000", "50.00", "300.00"),
              ("court-fee --type divorce --amount 300000 --half", "275.00", "400.00"),
              ("court-fee --type personality --amount 50000", "100.00", "500.00"),
              ("court-fee --type personality --amount 100000", "600.00", "1000.00"),
              ("court-fee --type personality --amount 100100", "600.50", "1000.50")]
    for command, low, high in ranges:
        data = invoke(command)
        check("FEE range " + command, (data["min"], data["max"]) == (low, high) and "省" in str(data["assumptions"]))
    for command, amount in [("court-fee --type labor --half", "5.00"), ("court-fee --type administrative", "50.00"),
                            ("court-fee --type administrative-special", "100.00"), ("preservation-fee", "30.00"),
                            ("court-fee --amount 10000.2", "50.01"), ("payment-order-fee --amount 10000", "16.67")]:
        check("FEE " + command, invoke(command)["amount"] == amount)
    out = io.StringIO()
    with redirect_stdout(out):
        calc.main(["court-fee", "--amount", "10001"])
    check("FEE readable", all(word in out.getvalue() for word in ("2.5%", "50.03元", "第13条", "四舍五入")))


def _snapshot(year, end_month=12):
    return {"head": {"rep_code": "200"}, "data": {"startDateCN": f"{year}-01-01", "endDateCN": f"{year}-{end_month:02}-31"},
            "records": [{"showDateCN": f"{year}-{m:02}-20", "1Y": "3.65" if m < 3 else "3.00", "5Y": "4.00"}
                        for m in range(end_month, 0, -1)]}


def _lpr(check, tmp):
    requests = []

    def response(req, timeout):
        params = parse_qs(urlsplit(req.full_url).query)
        requests.append(req)
        assert req.get_method() == "POST" and req.get_header("Referer") == lpr.SOURCE
        assert req.full_url.startswith(lpr.URL) and params["lang"] == ["CN"]
        year = int(params["strStartDate"][0][:4])
        assert params["strEndDate"] == [f"{year}-12-31"]
        return io.BytesIO(json.dumps(_snapshot(year)).encode())

    command = "interest --principal 36500 --from 2024-03-19 --to 2024-03-21 --lpr 1Y"
    with patch.dict(os.environ, LPR_CACHE_DIR=str(tmp / "lpr")), patch.object(lpr, "build_opener") as opener:
        opener.return_value.open.side_effect = response
        data = invoke(command + " --multiple 2")
        check("LPR change on quote day", data["amount"] == "13.30" and len(data["steps"]) == 2)
        check("LPR 5Y", invoke(command.replace("1Y", "5Y"))["amount"] == "8.00")
        check("LPR one year per POST", invoke(command.replace("2024-03-19", "2023-12-30"))["days"] == 82
              and len(requests) == 2)
        opener.return_value.open.side_effect = OSError
        check("LPR cached prior-year anchor", invoke("private-lending-cap --date 2024-01-01")["rate_percent"] == "12.00")
        check("LPR contract eve", invoke("private-lending-cap --date 2024-03-19")["rate_percent"] == "14.60")
        check("LPR contract day", invoke("private-lending-cap --date 2024-03-20")["rate_percent"] == "12.00")
        check("LPR missing year", "无法" in invoke("private-lending-cap --date 2022-12-12")["error"])
        check("LPR prehistory", "2019-08-20" in invoke("private-lending-cap --date 2019-08-19")["error"])
        cache = tmp / "lpr/2024.json"
        cache.write_text(json.dumps(_snapshot(2024, 1)))
        check("LPR truncated coverage", "error" in invoke(command))
        raw = _snapshot(2024)
        raw["records"].pop(-3)
        cache.write_text(json.dumps(raw))
        check("LPR missing month", "error" in invoke(command))


def _interest(check):
    fixed = "interest --principal 36500 --from 2024-02-28 --to 2024-03-01 --rate 3.6"
    check("INT leap and 365", invoke(fixed)["amount"] == "7.20")
    check("INT 360", invoke(fixed + " --day-basis 360")["amount"] == "7.30")
    late = "delay-interest --principal 10000 --ordinary-interest 100 --from 2024-02-27 --to 2024-03-01"
    check("INT excludes ordinary", invoke(late)["amount"] == "5.25")
    data = invoke(late + " --payment 2024-02-28:5100 --payment 2024-02-29:5001")
    check("INT partial order", data["remaining_principal"] == "0.00" and data["accrued"] == "2.63"
          and data["amount"] == "1.63")
    for cmd in [fixed + " --lpr 1Y", fixed + " --multiple 2", fixed.replace("3.6", "NaN"),
                fixed.replace("03-01", "02-28"), late + " --payment 2024-03-02:1", late + " --payment 2024-02-28:10200",
                "court-fee --amount -1", "preservation-fee --amount 0.001", "court-fee", "payment-order-fee"]:
        check("CALC rejected " + cmd, bool(invoke(cmd).get("error")))


def _labor(check):
    base = "severance --from 2010-01-01 --minimum-wage 2000 --local-average 3000 --to "
    for end, wage, amount in [("2010-06-30", "1000", "1000.00"), ("2010-07-01", "1000", "2000.00"),
                              ("2011-01-01", "3000", "3000.00"), ("2011-01-02", "3000", "4500.00"),
                              ("2025-01-01", "9000", "135000.00"), ("2025-01-01", "9000.01", "108000.00"),
                              ("2025-01-01", "12000 --unlawful", "216000.00")]:
        check("LAB severance " + end + wage, invoke(base + end + " --wage " + wage)["amount"] == amount)
    command = "double-wage --wage 3000 --from 2024-01-01 --to "
    data = invoke(command + "2025-02-01")
    check("LAB eleven months", data["first_day"] == "2024-02-01" and data["last_day"] == "2024-12-31"
          and data["amount"] == "33000.00" and data["double_total"] == "66000.00")
    check("LAB signing day excluded", invoke(command + "2024-02-01")["amount"] == "0.00")
    check("LAB leap month", invoke(command + "2024-03-01")["amount"] == "3000.00")
    check("LAB require partial pay", "error" in invoke(command + "2024-03-10"))
    check("LAB actual partial pay", invoke(command + "2024-03-10 --partial-wage 500")["amount"] == "3500.00")


def run(check, tmp):
    _fees(check)
    _interest(check)
    _lpr(check, tmp)
    _labor(check)
