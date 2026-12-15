
"""Source assembled by the offline model fixture for isolated execution."""

CANDIDATE = '''
from collections import defaultdict
from datetime import date, datetime, time, timezone
from decimal import Decimal as D, getcontext
import json
import math
import statistics as st

getcontext().prec = 90
plan = INPUT["plan"]
dtypes = {f["field_id"]: f["data_type"] for f in INPUT["schema"]["fields"]}
types_numeric = {"integer", "decimal", "number"}
def typed(field, value):
    if value is None:
        return None
    kind = dtypes[field]
    if kind in types_numeric:
        return D(value)
    if kind == "boolean":
        return value.lower() == "true"
    if kind in {"date", "month", "datetime"} and len(value) == 7:
        value += "-01"
    if kind in {"date", "month"}:
        return date.fromisoformat(value)
    if kind == "datetime":
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.astimezone(timezone.utc).replace(tzinfo=None) if result.tzinfo else result
    if kind == "time":
        result = time.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo:
            return datetime.combine(date(2000, 1, 2), result).astimezone(timezone.utc).time()
        return result
    return value


def wire(value, field=None):
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, D):
        if value and value.adjusted() < -18:
            return str(value.normalize())
        raw = format(value, "f")
        return raw.rstrip("0").rstrip(".") if "." in raw else raw
    if isinstance(value, date) and field and dtypes[field] == "month":
        return value.isoformat()[:7]
    return str(value)


def matches(value, op, other):
    if value is None:
        return False
    if op == "eq":
        return value == other
    if op == "ne":
        return value != other
    if op == "lt":
        return value < other
    if op == "lte":
        return value <= other
    if op == "gt":
        return value > other
    return value >= other


def selected_rows(dimensions, window, field):
    rows = next((v["rows"] for v in INPUT.get("views", {}).values() if field in v["measures"]), INPUT["rows"])
    for item in rows:
        row = {key: typed(key, value) for key, value in item["values"].items()}
        if not all(
            matches(row.get(f["field"]), f["op"], typed(f["field"], f["value"])) for f in plan["filters"]
        ):
            continue
        dt = row.get(window["field"]) if window else None
        if window and (dt is None or not (
            typed(window["field"], window["start"]) <= dt < typed(window["field"], window["end"])
        )):
            continue
        period = None
        if window:
            period = dt.isoformat()[:7 if window["grain"] == "month" else 10]
        yield tuple(wire(row.get(field), field) for field in dimensions), period, row


def beta_fraction(a, b, x):
    d = 1 - (a+b)*x/(a+1)
    d = 1/(d or 1e-300)
    h, c = d, 1
    for m in range(1, 201):
        for k in (m*(b-m)*x/((a+2*m-1)*(a+2*m)), -(a+m)*(a+b+m)*x/((a+2*m)*(a+2*m+1))):
            d = 1/((1+k*d) or 1e-300)
            c = (1+k/c) or 1e-300
            h *= d*c
        if abs(d*c-1) < 3e-15:
            break
    return h


def beta_cdf(a, b, x):
    if x <= 0 or x >= 1:
        return max(0, min(1, x))
    front = math.exp(math.lgamma(a+b)-math.lgamma(a)-math.lgamma(b)+a*math.log(x)+b*math.log1p(-x))
    if x < (a+1)/(a+b+2):
        return front*beta_fraction(a, b, x)/a
    return 1-front*beta_fraction(b, a, 1-x)/b


def t_tail(t, df):
    probability = beta_cdf(df/2, 0.5, df/(df+t*t))/2
    return probability if t >= 0 else 1-probability


def p_value(t, df, parameters):
    alternative = parameters.get("alternative", "two-sided")
    if alternative == "two-sided":
        return min(1, 2*t_tail(abs(t), df))
    return t_tail(t, df) if alternative == "greater" else t_tail(-t, df)


def t_quantile(df, confidence):
    left, right = 0.0, 1.0
    tail = (1-confidence)/2
    while t_tail(right, df) > tail:
        right *= 2
    for step in range(60):
        center = (left+right)/2
        if t_tail(center, df) > tail:
            left = center
        else:
            right = center
    return (left+right)/2


def statistical(method, pairs, parameters):
    xs = [float(x) for x, y in pairs if x is not None and (y is not None or method in {"mean_ci", "welch_ttest"})]
    n = len(xs)
    if method == "mean_ci":
        confidence = parameters.get("confidence_level", "0.95")
        center = st.mean(xs)
        radius = t_quantile(n-1, float(confidence))*st.stdev(xs)/math.sqrt(n)
        return dict(n=n, mean=center, lower=center-radius, upper=center+radius, confidence_level=confidence)
    ys = [float(y) for x, y in pairs if y is not None and (x is not None or method == "welch_ttest")]
    if method == "welch_ttest":
        size = len(ys)
        vx, vy = st.variance(xs)/n, st.variance(ys)/size
        t = (st.mean(xs)-st.mean(ys))/math.sqrt(vx+vy)
        df = (vx+vy)**2/(vx**2/(n-1)+vy**2/(size-1))
        return dict(n=n, n_other=size, statistic=t, pvalue=p_value(t, df, parameters))
    r = max(-1, min(1, st.correlation(xs, ys)))
    t = math.inf if abs(r) == 1 else abs(r)*math.sqrt((n-2)/(1-r*r))
    p = p_value(math.copysign(t, r), n-2, parameters)
    if method == "pearson":
        return dict(n=n, statistic=r, pvalue=p)
    line = st.linear_regression(xs, ys)
    sx = math.fsum((x-st.mean(xs))**2 for x in xs)
    sy = math.fsum((y-st.mean(ys))**2 for y in ys)
    stderr = math.sqrt((1-r*r)*sy/sx/(n-2))
    return dict(n=n, slope=line.slope, intercept=line.intercept, rvalue=r, pvalue=p,
                stderr=stderr, intercept_stderr=stderr*math.sqrt(sx/n+st.mean(xs)**2))


def measure(metric, rows):
    method, field, other = (metric[k] for k in ("method", "field", "other_field"))
    parameters = metric["parameters"]
    values = [row.get(field) for row in rows if row.get(field) is not None]
    if method == "count":
        return len(rows) if field is None else len(values)
    if method in {"min", "max"}:
        return (min if method == "min" else max)(values)
    if method == "avg":
        return sum(values)/len(values)
    if method in {"sum", "growth_rate"}:
        return sum(values) if values else "unavailable"
    pairs = [(row.get(field), row.get(other)) for row in rows]
    if method in {"ratio", "compare"}:
        pairs = [(x,y) for x,y in pairs if x is not None and y is not None]
        left, right = sum(x for x,y in pairs), sum(y for x,y in pairs)
        return left-right if method == "compare" else left/right*D(parameters.get("multiplier", "1"))
    if method in {"pearson", "welch_ttest", "mean_ci", "linear_regression"}:
        return statistical(method, pairs, parameters)
    return "unavailable"


def candidate_value(metric):
    scope = plan | plan.get("metric_scopes", {}).get(metric["id"], {})
    dimensions, window = scope["dimensions"], scope["time_range"]
    groups = defaultdict(list)
    for group, period, row in selected_rows(dimensions, window, metric.get("field")):
        groups[group, period].append(row)
    if not dimensions and not window and not groups:
        groups[(), None] = []
    values, previous = [], {}
    for (group, period), rows in sorted(groups.items(), key=lambda item: (tuple(x or "" for x in item[0][0]), item[0][1] or "")):
        value = measure(metric, rows)
        if metric["method"] == "growth_rate":
            baseline = previous.get(group)
            previous[group] = value
            if baseline is None:
                continue
            value = (value-baseline)/baseline*D(metric["parameters"].get("multiplier", "1"))
        if isinstance(value, dict):
            value = {key: wire(item) for key,item in value.items()}
        else:
            value = wire(value, metric["field"])
        values.append(dict(groups=dict(zip(dimensions, group)), period=period, value=value))
    return values if dimensions or window else values[0]["value"]
results = {}
for metric in plan["metric_definitions"]:
    try:
        results[metric["id"]] = candidate_value(metric)
    except (ArithmeticError, st.StatisticsError, ValueError):
        results[metric["id"]] = "unavailable"
'''.lstrip()

OUTPUT = '''print(json.dumps({"results": results}, ensure_ascii=False, allow_nan=False))
'''


def source(*, statistics=True):
    candidate = CANDIDATE
    if not statistics:
        start = candidate.index("def beta_fraction")
        end = candidate.index("def measure")
        candidate = candidate[:start] + candidate[end:]
    # The fault fixture changes a numeric scalar or series. Statistical
    # payloads are structured objects and use the normal candidate.
    code = candidate + OUTPUT
    # Compact leading indentation in the offline fixture within the 8 KiB envelope.
    return "".join(" " * ((len(line) - len(line.lstrip(" "))) // 2) + line.lstrip(" ")
                   for line in code.splitlines(keepends=True))
