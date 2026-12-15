"""Build a synthetic half-year retail case. Only inputs/ and template/ are uploadable."""
import argparse
import csv
import hashlib
import json
import os
import random
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from reportlab.pdfgen.canvas import Canvas
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

SEED = 20261212
HERE = Path(__file__).resolve().parent
STORES = [
    ("S01", "江湾", "华东", "社区店"), ("S02", "南桥", "华东", "商场店"),
    ("S03", "松湖", "华南", "社区店"), ("S04", "榕城", "华南", "商场店"),
    ("S05", "北苑", "华北", "社区店"), ("S06", "金街", "华北", "商场店"),
]
PRODUCTS = [
    ("K01", "青柠气泡水", "C1", 480, 900), ("K02", "冷萃茶", "C1", 640, 1200),
    ("K03", "蔓越莓燕麦棒", "C2", 890, 1500), ("K04", "烘焙坚果", "C2", 1720, 2900),
    ("K05", "随行水杯", "C3", 2190, 3900), ("K06", "收纳袋", "C3", 960, 1900),
]
CATEGORIES = [("C1", "饮品"), ("C2", "零食"), ("C3", "日用")]
GOAL = """请结合上传的销售交易明细、商品目录、库存记录、营销活动记录及经营管理报告，分析各门店的经营表现。
按照财务政策报告中规定的收入核算口径，计算各门店和各月份的实际净收入，并与门店经营报告中的月度目标进行比较。
结合营销活动报告中的适用规则，分析不同活动、商品类别和渠道的销售表现。
结合库存记录分析缺货情况与销售表现之间的关联。
识别门店之间的经营差异、月度变化和异常情况，说明影响经营表现的主要因素。
请保留计算口径、数据来源和必要的统计依据，不要将相关性直接解释为因果关系。最终按照提供的管理层报告模板生成经营分析报告。"""


def fixed_archive(path):
    """Normalize ZIP entry order, timestamps and OOXML properties."""
    import re
    with ZipFile(path) as package:
        entries = {name: package.read(name) for name in package.namelist()}
    relation_ids = {}

    def stable_id(match):
        return relation_ids.setdefault(match[0], f"rId{len(relation_ids)+1}".encode())

    with ZipFile(path, "w") as out:
        for name, content in sorted(entries.items()):
            if path.suffix == ".xlsx" and name in {"_rels/.rels", "xl/_rels/workbook.xml.rels", "xl/workbook.xml"}:
                content = re.sub(rb'(?<=")R[0-9a-f]{16}(?=")', stable_id, content)
            if name == "docProps/core.xml":
                content = re.sub(rb"\d{4}-\d\d-\d\dT[^<]+", b"2026-07-15T00:00:00Z", content)
            out.writestr(ZipInfo(name, (2026, 7, 15, 0, 0, 0)), content, ZIP_DEFLATED)


def save_csv(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        csv.writer(stream, lineterminator="\n").writerows(rows)


def raw_tables():
    rng = random.Random(SEED)
    tx = [["订单编号", "明细编号", "交易日", "门店编码", "SKU", "件数", "商品标价分", "折让分",
           "售后退款分", "退款日", "税费分", "配送费分", "渠道", "活动号", "订单状态", "交易性质"]]
    stock = [["营业日", "店号", "货品号", "日终余量", "当日缺货", "补货日", "缺货小时"]]
    coupons = [["核销流水", "订单号", "行号", "门店", "项目", "下单渠道", "核销分", "核销状态"]]
    counter = 0
    for offset in range(181):
        day = date(2026, 1, 1) + timedelta(days=offset)
        for store, *_ in STORES:
            low = set()
            for sku, *_ in PRODUCTS:
                shortage = (store == "S03" and sku == "K02" and "2026-05-08" <= day.isoformat() <= "2026-05-19")
                gap = rng.random() < 0.055 or shortage
                if gap:
                    low.add(sku)
                replenish = date(2026, 5, 20) if shortage else day + timedelta(days=1)
                stock.append([day.isoformat(), store, sku, 0 if gap else rng.randint(4, 65),
                              "是" if gap else "否", replenish.isoformat() if gap else "", rng.randint(3, 11) if gap else 0])
            if store == "S04" and day.month == 4 and 6 <= day.day <= 17:
                continue
            for position in range(2 + int(rng.random() < (0.75 if store == "S06" else 0.34))):
                counter += 1
                order = f"O{offset:03d}{store[1:]}{position}"
                channel = rng.choice(["门店", "小程序", "外卖"])
                status = "已取消" if rng.random() < 0.032 else "已完成"
                for index in range(1, 2 + int(rng.random() < 0.16)):
                    sku, _, _, _, price = rng.choice(PRODUCTS)
                    line = f"{order}-{index}"
                    qty = 1 if sku in low else rng.randint(1, 4)
                    kind = "赠样" if rng.random() < 0.018 else "零售"
                    gross = qty * price
                    promo = ""
                    if day.month in (2, 3) and rng.random() < 0.55:
                        promo = "M01"
                    if day.month in (5, 6) and rng.random() < 0.65:
                        promo = "M02"
                    discount = rng.choice([0, 50, 100, 150]) + (200 if promo else 0)
                    if promo:
                        coupons.append([f"V{len(coupons):05}", order, line, store, promo, channel,
                                        200, rng.choice(["有效"] * 8 + ["撤销"])])
                    refund = rng.choice([100, 300, 400]) if rng.random() < 0.08 and status == "已完成" else 0
                    sold = day.strftime("%Y/%m/%d") if counter % 37 == 0 else day.isoformat()
                    tx.append([order, line, sold, store, sku, qty, gross, discount, refund,
                               (day + timedelta(days=9)).isoformat() if refund else "",
                               gross * 3 // 100, 0 if channel == "门店" else 500,
                               channel, promo, status, kind])
    valid = [r for r in tx[1:] if r[-2:] == ["已完成", "零售"]]
    for row in valid[46::410]:
        row[6] = ""
    tx.extend(row.copy() for row in valid[21::245])
    return tx, stock, coupons


def word(title, template=False):
    document = Document()
    section = document.sections[0]
    section.page_width, section.page_height = Inches(8.5), Inches(11)
    section.top_margin = section.bottom_margin = section.left_margin = section.right_margin = Inches(1)
    for name, size in (("Normal", 12), ("Title", 18), ("Heading 1", 14 if template else 15)):
        style = document.styles[name]
        style.font.name, style.font.size, style.font.color.rgb = "Times New Roman", Pt(size), RGBColor(0, 0, 0)
        fonts = style.element.rPr.rFonts
        for attr in list(fonts.attrib):
            if "theme" in attr.lower():
                del fonts.attrib[attr]
        fonts.set(qn("w:eastAsia"), "Microsoft YaHei")
        style.paragraph_format.line_spacing = 1.1
        style.paragraph_format.space_before = Pt(7 if name == "Heading 1" else 0)
        style.paragraph_format.space_after = Pt(4 if template else 6)
        style.font.bold = name != "Normal"
    for border in document.styles["Title"].element.xpath("./w:pPr/w:pBdr/w:bottom"):
        border.set(qn("w:val"), "nil")
    document.core_properties.author = "澄禾零售（合成案例）"
    document.core_properties.title = title
    document.add_heading(title, 0)
    return document


def write_pdf(path, label, title, sections):
    pdf = Canvas(str(path), pagesize=(612, 792), invariant=1, pageCompression=1)
    pdf.setTitle(title)
    pdf.setAuthor("澄禾零售（合成案例）")
    pdf.setFillColorRGB(.08, .30, .32)
    pdf.setFont("Retail", 11)
    pdf.drawString(60, 729, label)
    pdf.setFont("Retail", 21)
    pdf.drawString(60, 682, title)
    pdf.setStrokeColorRGB(.2, .52, .48)
    pdf.line(60, 660, 552, 660)
    y = 615
    for heading, paragraph in sections:
        pdf.setFillColorRGB(.07, .28, .33)
        pdf.setFont("Retail", 15)
        pdf.drawString(60, y, heading)
        y -= 27
        pdf.setFillColorRGB(.11, .16, .21)
        pdf.setFont("Retail", 12)
        line = ""
        for char in paragraph:
            if pdfmetrics.stringWidth(line + char, "Retail", 12) > 480 and char not in "。，、）；":
                pdf.drawString(60, y, line)
                line = ""
                y -= 21
            line += char
        pdf.drawString(60, y, line)
        y -= 48
    assert y > 50
    pdf.setFont("Retail", 10)
    pdf.drawString(60, 44, "澄禾零售集团    合成经营资料                                             内部传阅    1 / 1")
    pdf.save()


def documents(inputs, template):
    finance = word("澄禾零售集团收入核算政策")
    finance.add_heading("确认范围与退款归属", 1)
    finance.add_paragraph(
        "财务部于 2025 年 12 月批准 F-26 号政策，自 2026 年 1 月起适用。"
        "管理报表中的实收额、销售净额和净收入指同一指标。汇总时只纳入已完成的零售明细，"
        "取消订单与赠样另记备查。每行以商品标价总额扣除折让和售后退款，税费和配送费单列，不计入收入。"
        "折让已含活动抵扣，核销台账仅用于归因。财务结账按原交易日追溯退款，"
        "含次月发生的退差价款。上半年数据已更新至 7 月 15 日。")
    finance.add_heading("明细复核与成本结转", 1)
    finance.add_paragraph(
        "金额以分记账，披露时换算为元。行号即明细编号，同一行重复导出且内容一致时保留首条，"
        "同号异值须转人工。先统一日期分隔符，商品标价缺失的行隔离待核，即使目录有建议售价也不得倒填。"
        "空活动号表示无券，未退款时允许退款日留空。本期退款均为价保补差，无实物退回。"
        "以有效销量乘目录单位成本结转，毛利为净收入减结转成本，毛利率以净收入为分母。"
        "分母为零时将比率留空。")
    finance.save(inputs / "finance_policy.docx")
    operations = word("澄禾零售上半年门店经营简报")
    operations.add_heading("月度考核基数", 1)
    operations.add_paragraph(
        "营运部原案 OP-01 于 2025 年 12 月 18 日批准。表内数字为各店 2026 年净收入目标，单位为元。"
        "达成率按实际销售净额除以当期生效目标计算，跨月先汇总再相除。月度目标只接受管理委员会签发的变更。")
    grid = operations.add_table(rows=0, cols=7)
    grid.autofit = False
    for col in grid.columns:
        col.width = Inches(6.5 / 7)
    data = [["店号", "1月", "2月", "3月", "4月", "5月", "6月"]]
    for i, (store, *_) in enumerate(STORES):
        data.append([store] + [3300 + i * 100 + k for k in [0, -150, 200, 150, 180, 260]])
    for i, row in enumerate(data):
        cells = grid.add_row().cells
        for j, value in enumerate(row):
            c = cells[j]
            c.width = Inches(6.5 / 7)
            shading = OxmlElement("w:shd")
            shading.set(qn("w:fill"), "19555B" if not i else ("EAF3F2" if i % 2 else "F7FAFB"))
            c._tc.get_or_add_tcPr().append(shading)
            para = c.paragraphs[0]
            para.alignment = 2 if j else 0
            para.paragraph_format.space_before = Pt(3)
            para.paragraph_format.space_after = Pt(3)
            run = para.add_run(str(value))
            run.font.size = Pt(11)
            if i == 0:
                run.font.color.rgb = RGBColor(255, 255, 255)
    operations.add_heading("经营例外与库存记录", 1)
    operations.add_paragraph(
        "榕城店 S04 在 4 月 6 日至 17 日闭店改造，18 日恢复营业。闭店日盘点仍记录，比较缺货与正常"
        "销售时应剔除闭店日。松湖店 S03 的冷萃茶 K02 于 5 月 8 日至 19 日连续发生日内缺货，20 日补货。"
        "日终余量为零仍可能有当日早间成交。以营业日、店号、货品号为观察单位，先汇总销售再匹配库存。"
        "无成交的在营记录按零元纳入比较。金街店六月增设午间自提点，尚无对照门店。")
    operations.save(inputs / "store_operations.docx")
    pdfmetrics.registerFont(TTFont("Retail", os.environ.get("RETAIL_FONT", "C:/Windows/Fonts/simhei.ttf")))
    write_pdf(inputs / "marketing_review.pdf", "市场部    2026 年上半年    已批准",
              "活动核销与渠道经营复盘", [
        ("春季补给计划 M01", "2 月 10 日至 3 月 15 日，江湾、南桥、松湖及榕城四店参加。饮品和零食在门店或小程序下单均可入选。外卖渠道全期不参加。"),
        ("初夏焕新计划 M02", "5 月 5 日至 6 月 18 日，松湖、榕城、北苑和金街参加。适用品类为零食与日用，渠道限小程序或外卖。6 月 1 日为联调日，所有渠道当日核销均排除。"),
        ("核销与归因", "活动日期均含起止日。按原订单号和明细行号关联，店号、活动号和渠道必须一致。只认有效核销且通过财务复核的零售行，排除撤销券、赠样和取消单。同单其他行不随券归因。金额取核销流水，归因收入取该行销售净额。"),
        ("比较范围", "分别以活动适用门店、品类和渠道为固定范围，比较活动期与本半年其余日期的日均净收入。剔除联调日，分母取符合日期的自然日数。同期存在其他经营变化，不能据此估算增量。")])
    write_pdf(inputs / "management_revision.pdf", "管理委员会    目标变更附件    档案 MC-04",
              "榕城门店改造期的目标修订", [
        ("原案与审批权限", "营运部 OP-01 原表列示榕城 S04 四月考核基数为 3,750 元。因装修闭店，委员会决定调整该月目标，其他月份和门店仍沿用原案。"),
        ("已签发的决定 MC-04B", "委员会于 2026 年 3 月 28 日批准本决定。生效期间为 2026 年 4 月 1 日至 4 月 30 日。榕城店当月净收入目标调整为 2,250 元，取代原表相应单元格。审批状态为已批准。"),
        ("后续意见 MC-04C", "区域经理于 4 月 14 日提出进一步降至 2,100 元的申请。该申请于 4 月 16 日被驳回，仅留作审批历史，不得用于考核。"),
        ("归档说明", "核对目标时，应在工作底稿记录原始表格、执行决定、生效月份以及驳回记录。遇到两份同时生效的批准文件且相互矛盾时，暂停计算并提请委员会确认。")])
    blank = word("经营分析报告", template=True)
    sections = [
        ("执行摘要", "列明经营结论与关键证据。"),
        ("数据来源与统计口径", "列出核算政策、审批状态和生效期间。"),
        ("数据质量和清洗说明", "说明去重、隔离和关联核查。"),
        ("门店经营分析", "列示净收入、目标达成情况和月度趋势图。"),
        ("商品分析", "按品类列示销量、毛利及收入贡献。"),
        ("营销活动分析", "比较有效核销、归因销售与适用范围内的日均表现。"),
        ("库存分析", "对比缺货日和正常日，并说明样本范围。"),
        ("异常情况", "结合经营事件，区分事实和推测。"),
        ("综合结论与建议", "说明建议对应的证据和待核实事项。"),
        ("附录及数据来源", "列出数据版本、来源位置及通过验证的声明编号。"),
    ]
    for title, hint in sections:
        blank.add_heading(title, 1)
        blank.add_paragraph(hint)
    blank.save(template / "management_template.docx")


def main(out, node):
    inputs, template, parts = out / "inputs", out / "template", out / "p1-parts"
    for folder in [inputs, template, parts]:
        folder.mkdir(parents=True, exist_ok=False)
    tx, stock, coupons = raw_tables()
    save_csv(inputs / "sales_transactions.csv", tx)
    books = {
        "inventory_daily.xlsx": {"每日库存": stock},
        "product_catalog.xlsx": {
            "商品基本信息": [["SKU", "品名", "品类码"]] + [[r[0], r[1], r[2]] for r in PRODUCTS],
            "商品类别映射": [["品类码", "经营分类"]] + [list(r) for r in CATEGORIES],
            "成本和售价": [["货品号", "单位成本分", "建议零售价分"]] + [[r[0], r[3], r[4]] for r in PRODUCTS],
        },
        "store_campaign_data.xlsx": {
            "门店信息": [["店号", "店名", "区域", "门店类型"]] + [list(r) for r in STORES],
            "核销流水": coupons,
        },
    }
    for month in range(1, 7):
        prefix = f"2026-{month:02}"
        sales = [tx[0]] + [r for r in tx[1:] if r[2].replace("/", "-").startswith(prefix)]
        save_csv(parts / f"sales_{prefix}.csv", sales)
        inventory = [stock[0]] + [r for r in stock[1:] if r[0].startswith(prefix)]
        books[f"inventory_{prefix}.xlsx"] = {"每日库存": inventory}
    with tempfile.TemporaryDirectory() as dirname:
        material = Path(dirname) / "workbooks.json"
        material.write_text(json.dumps(books, ensure_ascii=False), encoding="utf-8")
        subprocess.run([node, HERE / "workbooks.mjs", material, dirname], check=True)
        for name in books:
            target = inputs if name in ("inventory_daily.xlsx", "product_catalog.xlsx", "store_campaign_data.xlsx") else parts
            (target / name).write_bytes((Path(dirname) / name).read_bytes())
    documents(inputs, template)
    for path in out.rglob("*"):
        if path.suffix in (".docx", ".xlsx"):
            fixed_archive(path)
    (out / "request.txt").write_text(GOAL + "\n", encoding="utf-8")
    paths = sorted(p for p in out.rglob("*") if p.is_file())
    hashes = [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(out).as_posix()}" for p in paths]
    (out / "sources.sha256").write_text("\n".join(hashes) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--node", default="node")
    args = parser.parse_args()
    main(args.output, args.node)
