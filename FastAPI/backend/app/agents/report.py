"""Render the structured analysis as a Markdown report."""

import re
import string

from app.agents.contracts import (
    AnalysisData,
    AnalysisInput,
    AnomalySkipReason,
    PreciseNumber,
)

_MARKDOWN_ENTITIES = str.maketrans(
    {char: f"&#{ord(char)};" for char in string.punctuation}
)
_SKIP_LABELS: dict[AnomalySkipReason, str] = {
    "non_numeric": "Non-numeric column",
    "no_finite_values": "No finite values",
    "insufficient_values": "Fewer than four finite values",
    "zero_iqr": "Zero IQR",
    "nonfinite_bounds": "Detection bounds exceed the finite numeric range",
}


def _inline(text: str) -> str:
    # Prevent names and titles from introducing new rows, links, or raw HTML.
    single_line = text.replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")
    return single_line.translate(_MARKDOWN_ENTITIES)


def _number(value: PreciseNumber | None) -> str:
    return "—" if value is None else str(value)


def _table_row(*cells: object) -> str:
    return "| " + " | ".join(str(cell) for cell in cells) + " |"


def render_report(payload: AnalysisInput, result: AnalysisData, summary: str) -> str:
    # A longer fence keeps the exact instruction inside a literal code block.
    longest_run = max(
        (len(match[0]) for match in re.finditer(r"~+", payload.instruction)), default=0
    )
    fence = "~" * max(3, longest_run + 1)
    lines = [
        "# Analysis report",
        "",
        "## Task information",
        "",
        f"- Title {_inline(payload.title)}",
        f"- Task ID `{payload.task_id}`",
        f"- Dataset ID `{payload.dataset_id}`",
        f"- Analysis type `{payload.analysis_type}`",
        "",
        "## Original instruction",
        "",
        fence,
        payload.instruction,
        fence,
        "",
        "## Dataset overview",
        "",
        f"- Rows {result.row_count}",
        f"- Columns {result.column_count}",
        f"- Numeric columns {result.numeric_column_count}",
        "",
        "## Data quality and missing values",
        "",
        "| Column | Type | Missing count | Missing ratio | Non-finite count |",
        "| --- | --- | ---: | ---: | ---: |",
    ]
    lines.extend(
        _table_row(
            _inline(column.name),
            _inline(column.dtype),
            column.missing_count,
            column.missing_ratio,
            column.nonfinite_count,
        )
        for column in result.columns
    )
    lines.extend(["", "## Descriptive statistics", ""])
    if result.numeric_column_count:
        lines.extend(
            [
                "| Column | Valid count | Min | Max | Mean | Median | Sample std dev | Q1 | Q3 |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for column in result.columns:
            stats = column.statistics
            if stats is None:
                continue
            lines.append(
                _table_row(
                    _inline(column.name),
                    stats.valid_count,
                    _number(stats.minimum),
                    _number(stats.maximum),
                    _number(stats.mean),
                    _number(stats.median),
                    _number(stats.stddev),
                    _number(stats.q1),
                    _number(stats.q3),
                )
            )
    else:
        lines.append("No numeric columns were available.")

    lines.extend(["", "## Anomaly detection", ""])
    if result.anomaly_count is None:
        lines.append("Summary mode computes descriptive statistics only.")
    else:
        lines.extend(_anomaly_table(result))
    lines.extend(["", "## Conclusion and limitations", "", summary, ""])
    lines.extend(f"- {entry}" for entry in (*result.warnings, *result.limitations))
    return "\n".join(lines) + "\n"


def _anomaly_table(result: AnalysisData) -> list[str]:
    lines = [
        f"IQR detection flagged {result.anomaly_count} cells in total.",
        "",
        "| Column | Lower bound | Upper bound | Count | Details truncated | Status |",
        "| --- | ---: | ---: | ---: | --- | --- |",
    ]
    details: list[str] = []
    for column in result.columns:
        outcome = column.anomalies
        if outcome is None:
            continue
        name = _inline(column.name)
        lines.append(
            _table_row(
                name,
                _number(outcome.lower_bound),
                _number(outcome.upper_bound),
                outcome.count,
                "Yes" if outcome.truncated else "No",
                _SKIP_LABELS[outcome.skip_reason] if outcome.skip_reason else "Checked",
            )
        )
        details.extend(
            _table_row(name, detail.row_number, detail.value)
            for detail in outcome.details
        )
    if details:
        lines.extend(
            ["", "| Column | Data row | Value |", "| --- | ---: | ---: |", *details]
        )
    return lines
