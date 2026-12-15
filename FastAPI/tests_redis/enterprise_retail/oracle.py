"""Private evaluator. Reads the original files only. Never import this into a Gateway or a model context."""
from collections import Counter, defaultdict
import csv
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import json
from pathlib import Path
from statistics import correlation
import sys

from docx import Document
from openpyxl import load_workbook
from pypdf import PdfReader


def ratio(a, b):
    if not b:
        return None
    return str((Decimal(a) / Decimal(b)).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP))


def sheet(path, name):
    book = load_workbook(path, read_only=True, data_only=False)
    try:
        iterator = book[name].values
        next(iterator)
        return list(iterator)
    finally:
        book.close()


def single(rows, index=0):
    result = {r[index]: r for r in rows}
    assert len(result) == len(rows)
    return result


def policy(inputs):
    ops = Document(inputs / "store_operations.docx")
    grid = [[c.text for c in r.cells] for r in ops.tables[0].rows]
    targets = {(r[0], month): int(value) * 100 for r in grid[1:] for month, value in enumerate(r[1:], 1)}
    assert len(targets) == 36 and targets["S04", 4] == 375000
    revision = PdfReader(inputs / "management_revision.pdf").pages[0].extract_text()
    assert all(piece in revision for piece in ("MC-04B", "2,250", "2,100", "驳回", "已批准"))
    targets["S04", 4] = 225000
    marketing = PdfReader(inputs / "marketing_review.pdf").pages[0].extract_text()
    assert all(piece in marketing for piece in ("M01", "M02", "联调日", "行号"))
    campaigns = {
        "M01": {"start": "2026-02-10", "end": "2026-03-15", "exclude": [],
                "stores": ["S01", "S02", "S03", "S04"], "categories": ["饮品", "零食"], "channels": ["门店", "小程序"]},
        "M02": {"start": "2026-05-05", "end": "2026-06-18", "exclude": ["2026-06-01"],
                "stores": ["S03", "S04", "S05", "S06"], "categories": ["零食", "日用"], "channels": ["小程序", "外卖"]},
    }
    return targets, campaigns


def main(case):
    inputs = case / "inputs"
    targets, campaigns = policy(inputs)
    inventory = sheet(inputs / "inventory_daily.xlsx", "每日库存")
    stock = {(day, store, sku): (left, flag, replenish, hours) for day, store, sku, left, flag, replenish, hours in inventory}
    catalogue = inputs / "product_catalog.xlsx"
    products = single(sheet(catalogue, "商品基本信息"))
    classes = single(sheet(catalogue, "商品类别映射"))
    costs = single(sheet(catalogue, "成本和售价"))
    campaign_file = inputs / "store_campaign_data.xlsx"
    stores = single(sheet(campaign_file, "门店信息"))
    coupons = single(sheet(campaign_file, "核销流水"), 2)
    dates = [(date(2026, 1, 1) + timedelta(days=i)).isoformat() for i in range(181)]
    assert len(inventory) == len(stock) == len(dates) * len(stores) * len(products)
    assert all((day, store, sku) in stock for day in dates for store in stores for sku in products)
    with (inputs / "sales_transactions.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.reader(stream))[1:]
    assert rows
    parts = case / "p1-parts"
    split_rows, split_stock = [], []
    for part in sorted(parts.glob("sales_*.csv")):
        with part.open(encoding="utf-8-sig", newline="") as stream:
            split_rows.extend(list(csv.reader(stream))[1:])
    for part in sorted(parts.glob("inventory_*.xlsx")):
        split_stock.extend(sheet(part, "每日库存"))
    assert Counter(map(tuple, rows)) == Counter(map(tuple, split_rows)) and split_stock == inventory
    quality = Counter()
    excluded = defaultdict(list)
    totals = defaultdict(Counter)
    monthly, by_day = Counter(), Counter()
    groups = defaultdict(lambda: defaultdict(Counter))
    coupon_totals = defaultdict(Counter)
    seen = {}
    for row in rows:
        order, line, day, store, sku, qty, gross, discount, refund, refund_day, tax, shipping, channel, promo, state, kind = row
        if line in seen:
            assert seen[line] == row
            excluded["exact_duplicate"].append(line)
            continue
        seen[line] = row
        quality["date_reformatted"] += "/" in day
        day = day.replace("/", "-")
        assert (day, store, sku) in stock
        if promo:
            assert coupons[line][1:6] == (order, line, store, promo, channel)
        if not gross:
            excluded["missing_price"].append(line)
            continue
        if state == "已取消" or kind == "赠样":
            excluded["cancelled" if state == "已取消" else "sample"].append(line)
            continue
        assert state == "已完成" and kind == "零售"
        net = int(gross) - int(discount) - int(refund)
        assert int(gross) == int(qty) * costs[sku][2]
        margin = net - costs[sku][1] * int(qty)
        quality["accepted"] += 1
        quality["cross_month_refund"] += bool(refund_day and refund_day[:7] != day[:7])
        _, name, region, style = stores[store]
        category = classes[products[sku][2]][1]
        month = int(day[5:7])
        monthly[store, month] += net
        by_day[day, store, sku] += net
        for dimension, value in (("store", store), ("month", day[:7]), ("region", region), ("format", style),
                                 ("sku", sku), ("category", category), ("channel", channel)):
            groups[dimension][value].update(net=net, gross_profit=margin, units=int(qty), lines=1)
        for code, rule in campaigns.items():
            if (store not in rule["stores"] or category not in rule["categories"] or channel not in rule["channels"]
                    or day in rule["exclude"]):
                continue
            active = rule["start"] <= day <= rule["end"]
            totals[code]["during" if active else "outside"] += net
            if active and promo == code and coupons[line][7] == "有效":
                for key in [code, code + "/" + channel, code + "/" + category]:
                    coupon_totals[key].update(count=1, redeemed=coupons[line][6], net=net)
    assert set(coupons) == {line for line, r in seen.items() if r[13]}
    assert len(rows) == quality["accepted"] + sum(map(len, excluded.values()))
    net = sum(monthly.values())
    for dimension, data in groups.items():
        assert sum(bucket["net"] for bucket in data.values()) == net
        for key, bucket in data.items():
            bucket["share"] = ratio(bucket["net"], net)
            bucket["gross_margin"] = ratio(bucket["gross_profit"], bucket["net"])
            if dimension == "store":
                bucket["name"] = stores[key][1]
                bucket["target"] = sum(targets[key, m] for m in range(1, 7))
                bucket["attainment"] = ratio(bucket["net"], bucket["target"])
            if dimension == "month":
                m = int(key[-2:])
                bucket["target"] = sum(targets[store, m] for store in stores)
                bucket["attainment"] = ratio(bucket["net"], bucket["target"])
                prior = sum(monthly[store, m - 1] for store in stores)
                bucket["mom"] = ratio(bucket["net"] - prior, prior)
    matrix = []
    for store, m in sorted(targets):
        current, prior = monthly[store, m], monthly[store, m - 1]
        matrix.append(dict(store=store, month=m, net=current, target=targets[store, m],
                           attainment=ratio(current, targets[store, m]), mom=ratio(current-prior, prior)))
    for code, rule in campaigns.items():
        for during in [True, False]:
            label = "during" if during else "outside"
            n = sum(day not in rule["exclude"] and (rule["start"] <= day <= rule["end"]) == during for day in dates)
            totals[code][label + "_days"] = n
            totals[code][label + "_daily"] = ratio(totals[code][label], n)
    observations = defaultdict(Counter)
    flags, sales = [], []
    for (day, store, sku), (left, flag, replenish, hours) in stock.items():
        if store == "S04" and "2026-04-06" <= day <= "2026-04-17":
            assert not by_day[day, store, sku]
            continue
        assert (flag == "是") == (left == 0) == (hours > 0) == bool(replenish)
        value = by_day[day, store, sku]
        for key in ["all", store, sku]:
            observations[key + "/" + flag].update(days=1, hours=hours, net=value)
        flags.append(int(flag == "是"))
        sales.append(value)
    assert sum(sales) == net
    for bucket in observations.values():
        bucket["daily"] = ratio(bucket["net"], bucket["days"])
    result = {
        "role": "private independent baseline only; no model access",
        "money": "整数分，daily 为分/日，比例用小数，环比首月为 null，八位小数四舍五入",
        "originals_sha256": {p.name: sha256(p.read_bytes()).hexdigest() for p in sorted(inputs.iterdir())},
        "inputs": dict(raw_rows=len(rows), unique_lines=len(seen), orders=len({r[0] for r in rows}), inventory=len(stock),
                       redemptions=len(coupons), stores=len(stores), skus=len(products), shard_multiset_verified=True),
        "joins": {"明细编号": "核销流水.行号，另核订单号、店号、活动号、渠道", "交易日+门店编码+SKU": "每日库存.营业日+店号+货品号",
                  "SKU": "商品基本信息.SKU → 品类码 → 经营分类；成本和售价.货品号", "门店编码+月": "门店信息.店号及营运表列月份"},
        "quality": dict(quality), "exclusion_counts": {k: len(v) for k, v in excluded.items()}, "exclusion_ids": excluded,
        "finance": "F-26：首条去重，日期统一，缺价隔离，已完成零售行按交易日计标价减折让减退款，不另减券，不加配送或税。成本按销售数量结转。",
        "revision": {"key": ["S04", "2026-04"], "original": 375000, "approved_MC-04B": 225000,
                     "rejected_MC-04C": 210000, "effective": ["2026-04-01", "2026-04-30"]},
        "rules": campaigns, "campaign_attribution": coupon_totals, "campaign_windows": totals,
        "net": net, "groups": groups, "store_month": matrix,
        "stock_days": observations, "stock_active_n": len(flags), "pearson": round(correlation(flags, sales), 10),
        "highest_revenue": max(stores, key=lambda store: groups["store"][store]["net"]),
        "lowest_attainment": min(matrix, key=lambda row: Decimal(row["attainment"])),
        "highest_units": max(products, key=lambda sku: groups["sku"][sku]["units"]),
        "lowest_units": min(products, key=lambda sku: groups["sku"][sku]["units"]),
        "interpretation": "缺货样本以营业门店、SKU、日为单位，零成交保留。停业与异常和销售的同期变化不证明因果。"
    }
    target = case / "review"
    target.mkdir(exist_ok=True)
    (target / "expected.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(result["inputs"], result["quality"], result["exclusion_counts"], result["net"], result["highest_revenue"])


if __name__ == "__main__":
    main(Path(sys.argv[1]))
