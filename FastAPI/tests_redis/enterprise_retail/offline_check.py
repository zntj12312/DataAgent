"""Evaluator side only, inside the pinned offline AIO image. No model, no expected file."""
from hashlib import sha256
import json
from pathlib import Path
import sys
from uuid import uuid5, NAMESPACE_URL

for phase in (2, 1, 3, 4):
    sys.path[:0] = [f"/opt/dataagent-p{phase}", f"/opt/dataagent-p{phase}/vendor"]

from documents.parser import parse_document
from cleaning.quality import DatasetValidationService
from cleaning.verification import DUCKDB_CONFIG
from reporting.office import inspect_template
import duckdb

ROOT = Path("/case")


def parse():
    inventory, sales, products, classes, costs, coupons, stores = [], [], [], [], [], [], []
    mapping = {"每日库存": inventory, "商品基本信息": products, "商品类别映射": classes,
               "成本和售价": costs, "核销流水": coupons, "门店信息": stores}
    overview = {}
    for path in sorted([*(ROOT / "inputs").iterdir(), *(ROOT / "p1-parts").iterdir()]):
        key = path.name
        digest = sha256(path.read_bytes()).hexdigest()
        result = parse_document(path, str(uuid5(NAMESPACE_URL, digest)), path.suffix[1:], digest)
        record = {"sha256": digest, "status": result["parse_status"], "warnings": result["warnings"],
                  "sections": result["sections"], "tables": []}
        overview[key] = record
        for table in result["tables"]:
            matrix = [[c["value"] for c in row["cells"]] for row in table["rows"]]
            record["tables"].append({"locator": table["location"], "rows": len(matrix)-1, "headers": matrix[0]})
            if path.suffix == ".docx":
                record["target_cells"] = table["rows"]
            elif path.suffix == ".csv" and path.parent.name == "p1-parts":
                sales.extend(matrix[1:])
            elif path.suffix == ".xlsx" and key != "inventory_daily.xlsx":
                mapping[table["location"]["sheet"]].extend(matrix[1:])
        print("parse", key, record["status"], record["warnings"], file=sys.stderr)
    template = inspect_template((ROOT / "template/management_template.docx").read_bytes(), "docx", "blank_template")
    assert len(template["sections"]) == 10
    return overview, template, sales, inventory, products, classes, costs, coupons, stores


def verify_totals(tables):
    sales, stock, products, classes, costs, coupons, stores = tables
    with duckdb.connect(":memory:", config=DUCKDB_CONFIG) as db:
        for name, data, fields in [
            ("sales", sales, "ord,line,day0,store,sku,qty,gross,discount,refund,refund_day,tax,freight,channel,promo,state,kind"),
            ("inventory", stock, "dt,store,sku,onhand,flag,replenished,hours"),
            ("catalogue", products, "sku,product,category"), ("categories", classes, "category,label"),
            ("costs", costs, "sku,unit_cost,price"), ("branches", stores, "store,branch,region,kind"),
            ("coupons", coupons, "serial,ord,line,store,promo,channel,amount,valid"),
        ]:
            cols = ",".join(f"v[{i}] AS {key}" for i, key in enumerate(fields.split(","), 1))
            db.execute(f"create table {name} as select {cols} from unnest(?::varchar[][]) t(v)", [data])
        db.execute("""
            create table valid_lines as
            select line,ord,replace(day0,'/','-') as dt,store,sku,channel,promo,label,region,branch,
                   gross::int-discount::int-refund::int as net, qty::int as units,
                   qty::int*unit_cost::int as cost
            from (select distinct * from sales where state='已完成' and kind='零售' and gross is not null) s
            join catalogue using (sku) join categories using (category) join costs using(sku)
            join branches using(store)
        """)
        db.execute("""
            create table daily as
            select i.store, i.sku, i.dt, (i.flag='是')::int as gap, coalesce(sum(v.net),0)::int as income
            from inventory i left join valid_lines v using (store,sku,dt)
            where not (i.store='S04' and i.dt between '2026-04-06' and '2026-04-17')
            group by all
        """)
        actual = db.execute("""
            select store,month(dt::date),sum(net),sum(units),sum(net-cost) from valid_lines group by all order by 1,2
        """).fetchall()
        stats = db.execute("""
            select promo,count(*),sum(amount::int),sum(net) from valid_lines join coupons using(ord,line,store,promo,channel)
            where valid='有效' and (
            (promo='M01' and dt between '2026-02-10' and '2026-03-15' and store in ('S01','S02','S03','S04')
              and label in ('饮品','零食') and channel in ('门店','小程序'))
            or (promo='M02' and dt between '2026-05-05' and '2026-06-18' and dt!='2026-06-01'
              and store in ('S03','S04','S05','S06') and label in ('日用','零食') and channel in ('小程序','外卖')))
            group by all order by 1
        """).fetchall()
        pairs = db.execute("select gap, income from daily order by store, sku, dt").fetchall()
        rows = [{"id": line, "values": {"net": str(net)}} for line, net in db.execute(
            "select line, net from valid_lines order by line").fetchall()]
        quality = DatasetValidationService({"fields": {"net": {"type": "integer", "nullable": False, "min": 0}},
                                            "strict": True}).validate(rows)
        assert quality["passed"] and len({r["id"] for r in rows}) == len(rows)
        return {"day_pairs": len(pairs), "stock_correlation": {"statistic": db.execute("select corr(gap, income) from daily").fetchone()[0], "n": len(pairs)},
                "by_store_month": actual, "campaigns": stats, "quality": quality, "accepted": len(rows),
                "stock_by_flag": db.execute("select gap,count(*),sum(income) from daily group by 1 order by 1").fetchall()}


if __name__ == "__main__":
    overview, template, *tables = parse()
    report = {"mode": "offline test harness, no Agent", "parses": overview, "template": template,
              "independent_sql": verify_totals(tables)}
    print(json.dumps(report, default=str, ensure_ascii=True, allow_nan=False))
