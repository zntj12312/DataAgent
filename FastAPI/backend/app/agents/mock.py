"""Deterministic CSV statistics using the established dataset parsing rules."""

from __future__ import annotations

import math
from fractions import Fraction
from typing import cast

import pandas as pd
from pandas.api.types import is_bool_dtype, is_integer_dtype, is_numeric_dtype

from app.agents.contracts import (
    AnalysisData,
    AnalysisError,
    AnalysisInput,
    AnalysisOutput,
    AnomalyDetail,
    ColumnAnalysis,
    ColumnAnomalies,
    NumericStatistics,
    PreciseNumber,
)
from app.agents.report import render_report
from app.services.dataset_csv import InvalidCSV, read_stored_csv

MAX_ANOMALY_DETAILS = 100
MIN_ANOMALY_VALUES = 4
# Leave room for a fractional fence of up to three binary places past a large integer.
EXACT_INTEGER_MAGNITUDE = 2**47

LIMITATIONS = (
    "The Mock Agent preserves the original instruction and runs preset statistics. "
    "It has no natural language understanding or causal diagnosis capability.",
    "Empty CSV fields count as missing. Literal NA stays as data. Non-finite "
    "numeric values are counted separately and excluded from numeric calculations.",
    "Quartiles use linear interpolation. Standard deviation is the sample "
    "standard deviation (n − 1) and requires two finite values.",
    "Mean and standard deviation are floating-point estimates. Exact integer-derived "
    "values that cannot fit a floating-point number are returned as decimal text.",
    "IQR detection requires four finite values and a nonzero IQR. It flags values "
    "strictly outside Q1 − 1.5 × IQR and Q3 + 1.5 × IQR. "
    "Row numbers start at 1 after the header and count logical CSV records.",
    "Entries count flagged cells across columns. The report shows the first 100 "
    "details in CSV column order, then row order. A flagged value is a statistical "
    "signal and requires business context to interpret.",
)


def _finite_float(value: float) -> float | None:
    number = float(value)
    return number if math.isfinite(number) else None


def _statistics(
    finite: pd.Series[int | float], minimum: int | float, maximum: int | float
) -> NumericStatistics:
    count = len(finite)
    magnitude = max(abs(minimum), abs(maximum))
    scale = float(magnitude) if magnitude and not 1e-150 <= magnitude <= 1e150 else 1.0
    # Avoid overflow or underflow in interpolation and intermediate sums of squares.
    normalized = finite if scale == 1.0 else finite / scale
    return NumericStatistics(
        valid_count=count,
        minimum=minimum,
        maximum=maximum,
        mean=_finite_float(float(normalized.mean()) * scale),
        median=_finite_float(float(normalized.median()) * scale),
        stddev=_finite_float(float(normalized.std(ddof=1)) * scale)
        if count > 1
        else None,
        q1=_finite_float(
            float(normalized.quantile(0.25, interpolation="linear")) * scale
        ),
        q3=_finite_float(
            float(normalized.quantile(0.75, interpolation="linear")) * scale
        ),
    )


def _precise_number(value: Fraction) -> PreciseNumber:
    approximation = float(value)
    if approximation == value:
        return value.numerator if value.denominator == 1 else approximation
    # Linear quartiles divide integer differences by four. IQR fences add at most
    # one binary place, so all values passed here terminate within three places.
    return format(value, ".3f").rstrip("0").rstrip(".")


def _exact_integer_statistics(
    finite: pd.Series[int | float], minimum: int, maximum: int
) -> NumericStatistics:
    count = len(finite)
    total, squares = 0, 0
    for value in finite:
        integer = int(value)
        total += integer
        squares += integer * integer
    # Python integers preserve both signed and unsigned 64-bit sums and squares.
    sample_variance = (
        Fraction(count * squares - total * total, count * (count - 1))
        if count > 1
        else None
    )
    ordered = finite.sort_values()
    return NumericStatistics(
        valid_count=count,
        minimum=_precise_number(Fraction(minimum)),
        maximum=_precise_number(Fraction(maximum)),
        mean=float(Fraction(total, count)),
        median=_precise_number(_linear_quartile(ordered, 2)),
        stddev=math.sqrt(sample_variance) if sample_variance is not None else None,
        q1=_precise_number(_linear_quartile(ordered, 1)),
        q3=_precise_number(_linear_quartile(ordered, 3)),
    )


def _linear_quartile(ordered: pd.Series[int | float], quartile: int) -> Fraction:
    index, remainder = divmod((len(ordered) - 1) * quartile, 4)
    left = int(ordered.iloc[index])
    if not remainder:
        return Fraction(left)
    right = int(ordered.iloc[index + 1])
    return Fraction(left * (4 - remainder) + right * remainder, 4)


def _detect(
    finite: pd.Series[int | float],
    statistics: NumericStatistics,
    detail_budget: int,
    *,
    exact_integer: bool,
) -> ColumnAnomalies:
    if finite.empty:
        return ColumnAnomalies(skip_reason="no_finite_values")
    if len(finite) < MIN_ANOMALY_VALUES:
        return ColumnAnomalies(skip_reason="insufficient_values")
    if statistics.q1 is None or statistics.q3 is None:
        return ColumnAnomalies(skip_reason="nonfinite_bounds")

    q1 = Fraction(statistics.q1) if exact_integer else float(statistics.q1)
    q3 = Fraction(statistics.q3) if exact_integer else float(statistics.q3)
    iqr = q3 - q1
    if iqr == 0:
        return ColumnAnomalies(skip_reason="zero_iqr")
    expansion = Fraction(3, 2) * iqr
    lower, upper = q1 - expansion, q3 + expansion
    if not (math.isfinite(lower) and math.isfinite(upper)):
        return ColumnAnomalies(skip_reason="nonfinite_bounds")

    lower_bound: PreciseNumber
    upper_bound: PreciseNumber
    if isinstance(lower, Fraction) and isinstance(upper, Fraction):
        # Integer inequalities can use rounded fences without changing strictness.
        # Clamp to the observed range before comparing with a fixed-width dtype.
        lower_threshold = max(math.ceil(lower), int(finite.min()))
        upper_threshold = min(math.floor(upper), int(finite.max()))
        anomalous = finite[(finite < lower_threshold) | (finite > upper_threshold)]
        lower_bound, upper_bound = _precise_number(lower), _precise_number(upper)
    else:
        lower_bound, upper_bound = float(lower), float(upper)
        anomalous = finite[(finite < lower_bound) | (finite > upper_bound)]
    # The shared stored reader verifies that the original index is a RangeIndex.
    details = [
        AnomalyDetail(
            row_number=cast(int, index) + 1,
            value=_precise_number(Fraction(int(value))) if exact_integer else value,
        )
        for index, value in anomalous.iloc[:detail_budget].items()
    ]
    return ColumnAnomalies(
        lower_bound=lower_bound,
        upper_bound=upper_bound,
        count=len(anomalous),
        details=details,
        truncated=len(anomalous) > len(details),
    )


def _numeric_analysis(
    finite: pd.Series[int | float], detect_anomalies: bool, detail_budget: int
) -> tuple[NumericStatistics, ColumnAnomalies | None]:
    exact_integer = False
    if finite.empty:
        stats = NumericStatistics(valid_count=0)
    else:
        native_type = int if is_integer_dtype(finite.dtype) else float
        minimum, maximum = native_type(finite.min()), native_type(finite.max())
        if (
            isinstance(minimum, int)
            and isinstance(maximum, int)
            and max(abs(minimum), abs(maximum)) > EXACT_INTEGER_MAGNITUDE
        ):
            stats = _exact_integer_statistics(finite, minimum, maximum)
            exact_integer = True
        else:
            stats = _statistics(finite, minimum, maximum)
    anomalies = (
        _detect(finite, stats, detail_budget, exact_integer=exact_integer)
        if detect_anomalies
        else None
    )
    return stats, anomalies


def _warnings(
    columns: list[ColumnAnalysis], numeric_count: int, details_truncated: bool
) -> list[str]:
    warnings: list[str] = []
    if numeric_count == 0:
        warnings.append("No numeric columns were available for analysis.")
    if any(column.nonfinite_count for column in columns):
        warnings.append("Non-finite numeric values were excluded from calculations.")
    if any(
        stats is not None and stats.valid_count > 1 and stats.stddev is None
        for stats in (column.statistics for column in columns)
    ):
        warnings.append("Some standard deviations exceed the finite numeric range.")
    if details_truncated:
        warnings.append(
            f"Anomaly details were limited to {MAX_ANOMALY_DETAILS} entries."
        )
    return warnings


class MockAgent:
    def execute(self, payload: AnalysisInput) -> AnalysisOutput:
        try:
            frame = read_stored_csv(payload.dataset_path, payload.metadata)
        except InvalidCSV, OSError:
            raise AnalysisError("Dataset CSV could not be read") from None

        row_count, column_count = frame.shape
        detect_anomalies = payload.analysis_type == "anomaly_detection"
        detail_budget = MAX_ANOMALY_DETAILS
        columns: list[ColumnAnalysis] = []
        for column in payload.metadata.columns:
            series = frame[column.name]
            missing_count = int(series.isna().sum())
            nonfinite_count = 0
            stats = None
            anomalies = None
            if is_numeric_dtype(series.dtype) and not is_bool_dtype(series.dtype):
                numeric: pd.Series[int | float] = series
                finite = numeric[
                    numeric.between(-math.inf, math.inf, inclusive="neither")
                ]
                nonfinite_count = row_count - missing_count - len(finite)
                stats, anomalies = _numeric_analysis(
                    finite, detect_anomalies, detail_budget
                )
                if anomalies is not None:
                    detail_budget -= len(anomalies.details)
            elif detect_anomalies:
                anomalies = ColumnAnomalies(skip_reason="non_numeric")

            columns.append(
                ColumnAnalysis(
                    name=column.name,
                    dtype=column.dtype,
                    missing_count=missing_count,
                    missing_ratio=missing_count / row_count,
                    nonfinite_count=nonfinite_count,
                    statistics=stats,
                    anomalies=anomalies,
                )
            )

        detection = [
            column.anomalies for column in columns if column.anomalies is not None
        ]
        numeric_count = sum(column.statistics is not None for column in columns)
        details_truncated = any(column.truncated for column in detection)
        result = AnalysisData(
            analysis_type=payload.analysis_type,
            row_count=row_count,
            column_count=column_count,
            numeric_column_count=numeric_count,
            columns=columns,
            anomaly_count=sum(column.count for column in detection)
            if detect_anomalies
            else None,
            anomaly_details_truncated=details_truncated,
            warnings=_warnings(columns, numeric_count, details_truncated),
            limitations=list(LIMITATIONS),
        )
        summary = (
            f"Analyzed {row_count} rows and {column_count} columns "
            f"({result.numeric_column_count} numeric)."
        )
        if result.anomaly_count is not None:
            summary += f" IQR detection flagged {result.anomaly_count} cells."
        return AnalysisOutput(
            summary=summary,
            result_data=result,
            report=render_report(payload, result, summary),
        )
