"""Bounded Office package checks and relationship-based drawing readback."""

from io import BytesIO
from pathlib import PurePosixPath
from posixpath import normpath
import re
from zipfile import ZipFile

from defusedxml.ElementTree import fromstring

from documents.parser import DOC_REL_NS, MAX_INPUT_BYTES, OOXML_NS, ZIP_REL_NS, ParseProblem, archive_ok

WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
WORD_DRAWING_NS = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
SHEET_DRAWING_NS = "{http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing}"
DRAWING_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
CHART_NS = "{http://schemas.openxmlformats.org/drawingml/2006/chart}"

_FIXED_PARTS = {
    "[Content_Types].xml", "_rels/.rels", "docProps/core.xml", "docProps/app.xml",
}
_WORD_PARTS = _FIXED_PARTS | {
    "word/document.xml", "word/_rels/document.xml.rels", "word/styles.xml",
    "word/stylesWithEffects.xml", "word/settings.xml", "word/webSettings.xml", "word/fontTable.xml",
    "word/theme/theme1.xml", "word/numbering.xml", "docProps/thumbnail.jpeg",
    "customXml/item1.xml", "customXml/_rels/item1.xml.rels", "customXml/itemProps1.xml",
}
_SHEET_PARTS = _FIXED_PARTS | {
    "xl/workbook.xml", "xl/_rels/workbook.xml.rels", "xl/styles.xml",
    "xl/theme/theme1.xml", "xl/sharedStrings.xml",
}
_WORD_CANDIDATE = re.compile(r"word/media/image[1-9][0-9]*\.png")
_SHEET_CANDIDATE = re.compile(
    r"xl/(?:worksheets/sheet[1-9][0-9]*\.xml|drawings/drawing[1-9][0-9]*\.xml|"
    r"(?:worksheets|drawings)/_rels/(?:sheet|drawing)[1-9][0-9]*\.xml\.rels|media/image[1-9][0-9]*\.png)"
)
_UNSUPPORTED_PART = re.compile(
    r"(?:word|xl)/(?:activeX|attachments|charts|comments|drawings/vml|embeddings|endnotes|"
    r"externalLinks|footer|footnotes|header|metadata|people|pivot|printerSettings|queryTables|"
    r"richData|slicer|tables|threadedComments|vba|webextensions)",
    re.IGNORECASE,
)
_ACTIVE_MARKERS = ("macroenabled", "vbaproject", "macrosheet")


def open_package(raw: bytes, fmt: str) -> ZipFile:
    if fmt not in {"docx", "xlsx"}:
        raise ParseProblem("unsupported_format")
    if not raw:
        raise ParseProblem("invalid_document")
    if len(raw) > MAX_INPUT_BYTES:
        raise ParseProblem("input_limit", "limit")
    archive_ok(raw, fmt)
    return ZipFile(BytesIO(raw))


def xml(archive, path):
    return fromstring(archive.read(path), forbid_dtd=True)


def _relationship_path(part):
    source = PurePosixPath(part)
    return str(source.parent / "_rels" / (source.name + ".rels"))


def relationships(archive, part):
    path = _relationship_path(part)
    if path not in archive.namelist():
        return {}
    nodes = xml(archive, path).findall(ZIP_REL_NS + "Relationship")
    return {node.get("Id"): node for node in nodes}


def internal_target(archive, part, relations, ident, kind, prefix):
    node = relations.get(ident)
    if node is None or node.get("TargetMode", "Internal") != "Internal":
        raise ParseProblem("invalid_relationship")
    if node.get("Type") != DOC_REL_NS[1:-1] + "/" + kind:
        raise ParseProblem("invalid_relationship")
    target = node.get("Target", "")
    base = str(PurePosixPath(part).parent)
    path = normpath(target.lstrip("/") if target.startswith("/") else base + "/" + target)
    if not target or "\\" in target or ":" in target or not path.startswith(prefix):
        raise ParseProblem("invalid_relationship")
    if path not in archive.namelist():
        raise ParseProblem("invalid_relationship")
    return path


def package_diagnostics(archive, fmt, *, candidate=False):
    diagnostics = []
    fixed, variable = (_WORD_PARTS, _WORD_CANDIDATE) if fmt == "docx" else (_SHEET_PARTS, _SHEET_CANDIDATE)
    for item in xml(archive, "[Content_Types].xml"):
        kind = item.get("ContentType", "").lower()
        if any(marker in kind for marker in _ACTIVE_MARKERS):
            raise ParseProblem("active_content_disallowed")
    for index, name in enumerate(archive.namelist(), 1):
        place = {"part": index}
        if candidate and name not in fixed and variable.fullmatch(name) is None:
            diagnostics.append({"code": "unexpected_part", "location": place})
        elif not candidate and _UNSUPPORTED_PART.match(name):
            diagnostics.append({"code": "unsupported_part", "location": place})
        if name.endswith(".rels"):
            nodes = xml(archive, name).findall(ZIP_REL_NS + "Relationship")
            ids = [node.get("Id") for node in nodes]
            if len(ids) != len(set(ids)):
                raise ParseProblem("invalid_relationship")
            for node in nodes:
                relation_type = node.get("Type", "").lower()
                if any(marker in relation_type for marker in _ACTIVE_MARKERS):
                    raise ParseProblem("active_content_disallowed")
                if node.get("TargetMode", "Internal") != "Internal":
                    diagnostics.append({"code": "external_link_skipped", "location": place})
    return diagnostics


def word_body(archive):
    body = xml(archive, "word/document.xml").find(WORD_NS + "body")
    if body is None:
        raise ParseProblem("invalid_format")
    return body


def word_diagnostics(body, *, candidate=False):
    diagnostics = []
    unsupported = {
        "fldSimple": "unsupported_field", "fldChar": "unsupported_field", "instrText": "unsupported_field",
        "object": "unsupported_embedded_object", "pict": "unsupported_drawing", "txbxContent": "unsupported_shape",
        "sdt": "unsupported_content_control", "altChunk": "unsupported_embedded_object",
        "customXml": "unsupported_content_control", "ins": "unsupported_revision", "del": "unsupported_revision",
        "moveFrom": "unsupported_revision", "moveTo": "unsupported_revision",
        "gridSpan": "unsupported_table_layout", "vMerge": "unsupported_table_layout",
        "vanish": "hidden_content", "webHidden": "hidden_content", "specVanish": "hidden_content",
        "hyperlink": "unsupported_hyperlink", "sym": "unsupported_symbol", "subDoc": "unsupported_embedded_object",
    }
    for index, block in enumerate(body, 1):
        place = {"block": index}
        if block.tag not in {WORD_NS + "p", WORD_NS + "tbl", WORD_NS + "sectPr"}:
            diagnostics.append({"code": "unsupported_block", "location": place})
        for tag in {node.tag for node in block.iter()}:
            code = unsupported.get(tag.removeprefix(WORD_NS)) if tag.startswith(WORD_NS) else None
            if tag == WORD_DRAWING_NS + "anchor":
                code = "unsupported_floating_drawing"
            elif tag == CHART_NS + "chart":
                code = "unsupported_native_chart"
            elif candidate and tag == WORD_NS + "drawing" and block.tag != WORD_NS + "p":
                code = "unexpected_drawing"
            if code is not None:
                diagnostics.append({"code": code, "location": place})
    return sorted(diagnostics, key=lambda item: (item["location"]["block"], item["code"]))


def word_picture_paths(archive, block):
    part = "word/document.xml"
    rels = relationships(archive, part)
    pictures = []
    for drawing in block.iter(WORD_NS + "drawing"):
        inline = drawing.find(WORD_DRAWING_NS + "inline")
        if inline is None:
            raise ParseProblem("invalid_chart_placement")
        blips = list(inline.iter(DRAWING_NS + "blip"))
        if len(blips) != 1:
            raise ParseProblem("invalid_chart_placement")
        pictures.append(internal_target(
            archive, part, rels, blips[0].get(DOC_REL_NS + "embed"), "image", "word/media/",
        ))
    return pictures


def sheet_diagnostics(root, sheet_index):
    diagnostics = []
    flags = {
        OOXML_NS + "f": "formula_skipped",
        OOXML_NS + "hyperlinks": "unsupported_hyperlink",
        OOXML_NS + "legacyDrawing": "unsupported_drawing",
        OOXML_NS + "conditionalFormatting": "unsupported_conditional_formatting",
        OOXML_NS + "dataValidations": "unsupported_data_validation",
        OOXML_NS + "oleObjects": "unsupported_embedded_object",
        OOXML_NS + "extLst": "unsupported_extension",
        OOXML_NS + "tableParts": "unsupported_table_layout",
    }
    for node in root:
        if node.tag in flags:
            diagnostics.append({"code": flags[node.tag], "location": {"sheet": sheet_index}})
    for node in root.iter(OOXML_NS + "c"):
        if node.find(OOXML_NS + "f") is not None:
            diagnostics.append({
                "code": "formula_skipped", "location": {"sheet": sheet_index, "cell": node.get("r")},
            })
    for name in ("row", "col"):
        if any(node.get("hidden") in {"1", "true"} for node in root.iter(OOXML_NS + name)):
            diagnostics.append({"code": "hidden_content", "location": {"sheet": sheet_index}})
    return diagnostics


def sheet_drawings(archive, sheet_part, root, *, candidate=False):
    """Read worksheet drawing anchors and targets without opening user images."""
    picture_records = []
    for tag in root.findall(OOXML_NS + "drawing"):
        path = internal_target(
            archive, sheet_part, relationships(archive, sheet_part),
            tag.get(DOC_REL_NS + "id"), "drawing", "xl/drawings/",
        )
        drawing = xml(archive, path)
        rels = relationships(archive, path)
        for node in drawing:
            kind = node.tag.removeprefix(SHEET_DRAWING_NS)
            origin = node.find(SHEET_DRAWING_NS + "from")
            position = {}
            if origin is not None:
                for label in ("row", "col", "rowOff", "colOff"):
                    position[label] = int(origin.findtext(SHEET_DRAWING_NS + label, "0"))
            blips = list(node.iter(DRAWING_NS + "blip"))
            extent = node.find(SHEET_DRAWING_NS + "ext")
            record = {"kind": kind, "position": position, "extent": None if extent is None else {
                key: int(extent.get(key, "0")) for key in ("cx", "cy")
            }}
            if len(blips) == 1:
                record["path"] = internal_target(
                    archive, path, rels, blips[0].get(DOC_REL_NS + "embed"), "image", "xl/media/",
                )
                record["object"] = "image"
            elif next(node.iter(CHART_NS + "chart"), None) is not None:
                record["object"] = "native_chart"
                if not candidate:
                    chart = next(node.iter(CHART_NS + "chart"))
                    record["chart_part"] = internal_target(
                        archive, path, rels, chart.get(DOC_REL_NS + "id"), "chart", "xl/charts/",
                    )
            else:
                record["object"] = "unsupported_shape"
            if candidate and (kind != "oneCellAnchor" or record["object"] != "image"):
                raise ParseProblem("invalid_chart_placement")
            picture_records.append(record)
    return picture_records
