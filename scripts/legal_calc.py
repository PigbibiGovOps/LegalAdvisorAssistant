#!/usr/bin/env python3
"""Calculate fees, interest and labor amounts in yuan. Rates are percentages."""
import argparse
import datetime as dt
from decimal import Decimal as D, ROUND_HALF_UP, localcontext
import json
import re
import sys

from legal_deadlines import add_months
import legal_lpr

CENT = D("0.01")
DAY = dt.timedelta(days=1)
PROPERTY = [(10000, "0"), (100000, "2.5"), (200000, "2"), (500000, "1.5"),
            (1000000, "1"), (2000000, "0.9"), (5000000, "0.8"), (10000000, "0.7"),
            (20000000, "0.6"), (None, "0.5")]
EXECUTION = [(10000, "0"), (500000, "1.5"), (5000000, "1"), (10000000, "0.5"), (None, "0.1")]
PRESERVATION = [(1000, "0"), (100000, "1"), (None, "0.5")]
COURT = {
    "property": (50, 50, PROPERTY),
    "labor": (10, 10, []),
    "administrative": (50, 50, []),
    "administrative-special": (100, 100, []),
    "divorce": (50, 300, [(200000, "0"), (None, "0.5")]),
    "personality": (100, 500, [(50000, "0"), (100000, "1"), (None, "0.5")]),
}


def decimal(value):
    if not re.fullmatch(r"[0-9]{1,18}(?:\.[0-9]{1,10})?", value):
        raise ValueError("请输入非负十进制数。")
    return D(value)


def money(value):
    num = decimal(value)
    if num.as_tuple().exponent < -2:
        raise ValueError("金额最多保留到分。")
    return num


def positive(value):
    num = money(value)
    if not num:
        raise ValueError("金额必须大于零。")
    return num


def cents(value):
    return str(value.quantize(CENT, rounding=ROUND_HALF_UP))


def result(amount, basis, steps, assumptions, **extra):
    return dict(amount=cents(amount), unit="元", basis=basis, steps=steps,
                assumptions=assumptions, **extra)


def _tiers(amount, tiers, steps):
    total, lower = D(0), 0
    for upper, rate in tiers:
        part = min(amount, upper or amount) - lower
        fee = part * D(rate) / 100
        if fee:
            steps.append(f"超过 {lower} 元的这一段按 {part} × {rate}% = {fee} 元计。")
            total += fee
        if not upper or amount <= upper:
            break
        lower = upper
    return total


def _fee_spec(args):
    if args.verb == "court-fee":
        if args.type == "property" and not args.amount:
            raise ValueError("请提供财产案件的标的额。")
        if not COURT[args.type][2] and args.amount is not None:
            raise ValueError("该类案件按件收费，不需要金额。")
        return COURT[args.type]
    if args.verb == "preservation-fee":
        return 30, 30, PRESERVATION
    if args.verb == "execution-fee":
        return (50, 50, EXECUTION) if args.amount else (50, 500, [])
    return COURT["property"]


# National baseline follows State Council Order 481, article 13(2).
# Optional local schedules can be injected via custom wrappers rather than hardcoded per-city URLs.
def _local_basis(jurisdiction):
    _ = jurisdiction
    return None


def _base_fee(args, basis):
    low, high, tiers = _fee_spec(args)
    local = _local_basis(getattr(args, "jurisdiction", ""))
    if low != high and args.verb == "court-fee" and local:
        low = high = local[2 if args.type == "divorce" else 3]
        basis += "、" + local[0] + " " + local[1]
    return low, high, tiers, basis


def fees(args):
    if getattr(args, "notice_amount", None) is not None:
        return result(args.notice_amount, "法院缴费通知", ["按通知所列实缴金额办理。"], [])

    court = args.verb == "court-fee"
    basis = "《诉讼费用交纳办法》" + ("第13条" if court else "第14条")
    assumptions = ["按一件案件计算，最终金额四舍五入到分。"]
    if args.verb == "payment-order-fee":
        basis += "、第13条"
    if not args.amount and not court:
        assumptions.append("按不涉及财产金额计算。")
    if court and args.type == "administrative-special":
        assumptions.append("限商标、专利或海事行政案件。")
    low, high, tiers, basis = _base_fee(args, basis)
    base = str(low) if low == high else f"{low} 至 {high}"
    steps = [f"基础费用为 {base} 元。"]
    extra = _tiers(args.amount or D(0), tiers, steps)
    lo, hi = low + extra, high + extra
    if args.verb == "preservation-fee":
        lo = hi = min(lo, D(5000))
        steps.append("保全申请费最高为 5000 元。")
    if args.verb == "payment-order-fee":
        lo = hi = lo / 3
        steps.append("按财产案件受理费的三分之一收取。")
    if court and args.half:
        lo, hi = lo / 2, hi / 2
        basis += "、第15、16条"
        steps.append("按简易程序、调解结案或申请撤诉减半一次。")
    if lo != hi:
        assumptions.append("所在省市的具体收费标准尚未核实，暂列全国范围，请以法院缴费通知为准。")
        return dict(min=cents(lo), max=cents(hi), unit="元", steps=steps, basis=basis, assumptions=assumptions)
    return result(lo, basis, steps, assumptions)


def interest(args):
    if args.rate is not None:
        if args.multiple is not None:
            raise ValueError("固定年利率不能另加 LPR 倍数。")
        rates = [(args.start, args.rate)]
    else:
        rates = legal_lpr.history(args.start, args.end - DAY, args.lpr)
    multiple = args.multiple if args.multiple is not None else D(1)
    if multiple <= 0:
        raise ValueError("倍数必须大于零。")
    basis = "《民法典》第674、680条，利率和计息口径以约定或生效文书为准"
    notes = [f"按单利算，首日计息，末日不计。每年按 {args.day_basis} 天，合计后四舍五入到分。"]
    if args.lpr:
        notes.append(f"按全国银行间同业拆借中心 {args.lpr} LPR 的 {multiple} 倍，公布当日调整。{legal_lpr.SOURCE}")
    # Months with an unchanged rate read as one period.
    rates = [r for i, r in enumerate(rates) if not i or r[1] != rates[i - 1][1]]
    steps, total = [], D(0)
    for (published, rate), (stop, _) in zip(rates, rates[1:] + [(args.end, None)]):
        start = max(published, args.start)
        days = (stop - start).days
        numerator = args.principal * rate * multiple * days
        total += numerator
        source = f"按 {published} 起公布的利率，" if args.lpr else ""
        steps.append(f"{start} 至 {stop}，{source}{args.principal} × {rate}% × {multiple} × {days} 天 ÷ {args.day_basis}。")
    return result(total / (100 * args.day_basis), basis, steps, notes, days=(args.end - args.start).days)


def cap(args):
    published, rate = legal_lpr.history(args.date, args.date, "1Y")[0]
    return dict(rate_percent=str(rate * 4), unit="%", basis="《最高人民法院关于审理民间借贷案件适用法律若干问题的规定》第25条",
                steps=[f"合同成立日为 {args.date}，采用 {published} 公布的一年期 LPR，{rate}% × 4。"],
                assumptions=[f"仅算约定年利率的司法保护上限，旧合同另核过渡规定。{legal_lpr.SOURCE}"])


def payment(value):
    date, _, amount = value.partition(":")
    return dt.date.fromisoformat(date), positive(amount)


def delay(args):
    principal, ordinary = args.principal, args.ordinary_interest
    basis = "《民事诉讼法》第264条、《最高人民法院关于执行程序中计算迟延履行期间的债务利息适用法律若干问题的解释》第1至4条、《民法典》第561条"
    notes = ["本金指未清偿的金钱债务，不含一般利息。一般利息按已给定金额，不另计新增利息或费用。",
             "从首个计息日算起，不含结束日。还款当日起扣减。假定没有另行约定或应扣除的期间。"]
    start, accrued, paid, steps = args.start, D(0), D(0), []
    for stop, amount in sorted(args.payment) + [(args.end, D(0))]:
        if not start <= stop <= args.end:
            raise ValueError("还款日期超出计算区间。")
        days = (stop - start).days
        if days and principal:
            accrued += principal * D("0.000175") * days
            steps.append(f"{start} 至 {stop}，加倍部分按 {principal} × 0.000175 × {days} 天计算。")
        start = stop
        if amount:
            interest_paid = min(amount, ordinary)
            ordinary -= interest_paid
            debt_paid = min(amount - interest_paid, principal)
            principal -= debt_paid
            paid += amount - interest_paid - debt_paid
            if paid > accrued.quantize(CENT, rounding=ROUND_HALF_UP):
                raise ValueError("还款超过已知债务及应计利息。")
            steps.append(f"{stop} 还款 {amount} 元，先抵一般利息 {interest_paid} 元和本金 {debt_paid} 元，余款抵加倍部分。")
    return result(max(D(0), accrued - paid), basis, steps, notes, accrued=cents(accrued),
                  remaining_principal=cents(principal), remaining_ordinary_interest=cents(ordinary))


def service(start, end):
    months = (end.year - start.year) * 12 + end.month - start.month
    if add_months(start, months) > end:
        months -= 1
    return months, (end - add_months(start, months)).days


def severance(args):
    months, days = service(args.start, args.end)
    years, tail = divmod(months, 12)
    units = D(years)
    if tail >= 6:
        units += 1
    elif tail or days:
        units += D("0.5")
    ceiling = args.local_average * 3
    if args.minimum_wage > ceiling:
        raise ValueError("最低工资不能高于当地平均工资的三倍。")
    wage = max(args.wage, args.minimum_wage)
    steps = [f"工龄为 {years} 年 {tail} 个月 {days} 天，余期满半年按一年，不满半年按半年，折合 {units} 个月工资。",
             f"月平均应得工资 {args.wage} 元，最低工资 {args.minimum_wage} 元，当地月平均工资三倍为 {ceiling} 元。"]
    if wage > ceiling:
        wage, units = ceiling, min(units, D(12))
        steps.append("工资超过三倍，按三倍计算，年限最多十二年。")
    factor = 2 if args.unlawful else 1
    steps.append(f"按 {wage} × {units} × {factor} 计算。")
    basis = "《劳动合同法》第46、47条、《劳动合同法实施条例》第27条"
    if args.unlawful:
        basis += "、《劳动合同法》第87条"
    notes = ["起日为入职日，止日为首个不在职日。假定工龄连续且均适用同一规则。",
             "月工资取离职前十二个月平均应得工资，不满十二个月按实际月份。"]
    return result(wage * units * factor, basis, steps, notes, units=str(units), wage_base=cents(wage))


def double_wage(args):
    first = add_months(args.start, 1)
    stop = min(args.end, add_months(args.start, 12))
    months, days = 0, 0
    if stop > first:
        months, days = service(args.start, stop)
        months = min(11, months - 1)
    if days and args.partial_wage is None:
        raise ValueError("不足整月，请提供按实际工作日核算的该段工资 --partial-wage。")
    partial = args.partial_wage or D(0)
    if (partial and not days) or partial > args.wage:
        raise ValueError("请核对不足整月的工资。")
    extra = months * args.wage + partial
    window = f"从 {first} 算到 {stop - DAY}，最多十一个月。" if stop > first else "还没有超过一个月。"
    steps = [window,
             f"应补差额按 {months} × {args.wage} + {partial} 计算。"]
    basis = "《劳动合同法》第82条、《劳动合同法实施条例》第6、7条、《最高人民法院关于审理劳动争议案件适用法律问题的解释（二）》第6条"
    notes = ["入职当天计入首月，满一个月的次日起算，止日为补签日或首个不在职日，当天不计。",
             "假定工资固定且已发一倍，金额为还需补付的一倍，不足整月按实际工作日工资。"]
    return result(extra, basis, steps, notes, months=months, double_total=cents(extra * 2),
                  first_day=str(first) if stop > first else None, last_day=str(stop - DAY) if stop > first else None)


class CalculatorParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def parser():
    root = CalculatorParser(description=__doc__, allow_abbrev=False)
    verbs = root.add_subparsers(dest="verb", required=True)

    def command(name, calculate):
        p = verbs.add_parser(name, allow_abbrev=False)
        p.add_argument("--json", action="store_true")
        if calculate == fees:
            p.add_argument("--notice-amount", type=money)
        p.set_defaults(calculate=calculate)
        return p

    court = command("court-fee", fees)
    court.add_argument("--type", choices=COURT, default="property")
    court.add_argument("--jurisdiction", default="")
    court.add_argument("--half", action="store_true")
    court.add_argument("--amount", type=money)
    for name in ("preservation-fee", "execution-fee", "payment-order-fee"):
        command(name, fees).add_argument("--amount", type=positive, required=name == "payment-order-fee")
    command("private-lending-cap", cap).add_argument("--date", type=dt.date.fromisoformat, required=True)
    loan = command("interest", interest)
    rate = loan.add_mutually_exclusive_group(required=True)
    rate.add_argument("--rate", type=decimal, help="Annual percent, e.g. 3.5")
    rate.add_argument("--lpr", choices=("1Y", "5Y"))
    loan.add_argument("--multiple", type=decimal)
    loan.add_argument("--day-basis", choices=(365, 360), type=int, default=365)
    late = command("delay-interest", delay)
    late.add_argument("--ordinary-interest", type=money, default=D(0))
    late.add_argument("--payment", type=payment, action="append", default=[], metavar="YYYY-MM-DD:AMOUNT")
    for p in (loan, late):
        p.add_argument("--principal", required=True, type=positive)
    pay = command("severance", severance)
    pay.add_argument("--minimum-wage", required=True, type=positive)
    pay.add_argument("--local-average", required=True, type=positive)
    pay.add_argument("--unlawful", action="store_true")
    double = command("double-wage", double_wage)
    double.add_argument("--partial-wage", type=money)
    for p in (pay, double):
        p.add_argument("--wage", type=positive, required=True)
    for p in (loan, late, pay, double):
        p.add_argument("--from", dest="start", type=dt.date.fromisoformat, required=True)
        p.add_argument("--to", dest="end", type=dt.date.fromisoformat, required=True, help="Exclusive end")
    return root


def readable(data):
    if "min" in data:
        value = f"{data['min']} 至 {data['max']}"
    else:
        value = data.get("amount", data.get("rate_percent"))
    return "\n".join([value + data["unit"], *data["steps"], data["basis"], *data["assumptions"]])


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        args = parser().parse_args(argv)
        if hasattr(args, "start") and args.start >= args.end:
            raise ValueError("结束日须晚于起算日。")
        with localcontext() as ctx:
            ctx.prec = 80
            data = args.calculate(args)
    except (ValueError, OverflowError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False) if "--json" in argv else exc, file=sys.stderr)
        return 2
    print(json.dumps(data, ensure_ascii=False) if args.json else readable(data))
    return 0


if __name__ == "__main__":
    sys.exit(main())
