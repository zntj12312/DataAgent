import json
from pathlib import Path
from uuid import UUID

import pytest

from app.agents.contracts import AnalysisError, AnalysisInput, AnalysisType
from app.agents.mock import MockAgent
from app.services.dataset_csv import inspect_csv, preview_csv

SAMPLE = Path(__file__).resolve().parents[3] / "docs/examples/anomaly-sample.csv"


def payload(
    path: Path, analysis_type: AnalysisType = "anomaly_detection"
) -> AnalysisInput:
    return AnalysisInput(
        task_id=UUID(int=1),
        dataset_id=UUID(int=2),
        title="Sales | <script>alert(1)</script>",
        instruction="Find the cause.\n```\n~~~\n<script>alert(1)</script>",
        analysis_type=analysis_type,
        dataset_path=path,
        metadata=inspect_csv(path),
    )


def test_actual_sample_analysis_and_markdown() -> None:
    request = payload(SAMPLE)
    output = MockAgent().execute(request)
    result = output.result_data
    assert MockAgent().execute(request) == output
    assert (result.row_count, result.column_count, result.numeric_column_count) == (
        9,
        6,
        5,
    )
    amount, region, short, constant, empty, nonfinite = result.columns
    assert (amount.name, amount.dtype) == ("amount", "int64")
    assert amount.statistics is not None
    assert amount.statistics.valid_count == 9
    assert amount.statistics.minimum == 10
    assert amount.statistics.maximum == 100
    assert amount.statistics.mean == pytest.approx(208 / 9)
    assert amount.statistics.median == 14
    assert amount.statistics.stddev == pytest.approx(28.92423051891115)
    assert (amount.statistics.q1, amount.statistics.q3) == (12, 16)
    assert amount.anomalies is not None
    assert (amount.anomalies.lower_bound, amount.anomalies.upper_bound) == (6, 22)
    assert amount.anomalies.model_dump()["details"] == [{"row_number": 9, "value": 100}]
    assert result.anomaly_count == amount.anomalies.count == 1
    assert not result.anomaly_details_truncated

    assert region.missing_count == 1
    assert region.missing_ratio == pytest.approx(1 / 9)
    assert region.statistics is None
    assert region.anomalies is not None
    assert region.anomalies.skip_reason == "non_numeric"
    assert preview_csv(SAMPLE, request.metadata, 3).rows[1]["region"] == "NA"
    assert short.anomalies is not None
    assert short.anomalies.skip_reason == "insufficient_values"
    assert constant.anomalies is not None
    assert constant.anomalies.skip_reason == "zero_iqr"
    assert empty.statistics is not None
    assert empty.statistics.valid_count == 0
    assert empty.statistics.mean is None
    assert (empty.missing_count, empty.missing_ratio) == (9, 1.0)
    assert empty.anomalies is not None
    assert empty.anomalies.skip_reason == "no_finite_values"
    assert (nonfinite.missing_count, nonfinite.nonfinite_count) == (1, 2)
    assert nonfinite.statistics is not None
    assert nonfinite.statistics.valid_count == 6
    json.dumps(result.model_dump(mode="json"), allow_nan=False)

    assert "6.0 | 22.0 | 1" in output.report
    assert "| amount | 9 | 100 |" in output.report
    assert f"\n~~~~\n{request.instruction}\n~~~~\n" in output.report
    assert "Sales &#124; &#60;script&#62;" in output.report
    assert "natural language" in output.report
    assert "causal" in output.report


def test_summary_without_numeric_columns_preserves_p3_csv_rules(tmp_path: Path) -> None:
    source = tmp_path / "text.csv"
    source.write_text(
        'label,ok\n"two\nlines",true\nNA,true\n,false\n', encoding="utf-8-sig"
    )
    result = MockAgent().execute(payload(source, "summary")).result_data
    assert (result.row_count, result.numeric_column_count) == (3, 0)
    assert [column.missing_count for column in result.columns] == [1, 0]
    assert result.anomaly_count is None
    assert all(
        column.statistics is None and column.anomalies is None
        for column in result.columns
    )
    assert "No numeric columns" in " ".join(result.warnings)


def test_report_escapes_column_names_and_keeps_original_metadata(
    tmp_path: Path,
) -> None:
    source = tmp_path / "column-names.csv"
    source.write_text(
        '"a|<script>\ncolumn",value\nrow,1\n', encoding="utf-8", newline=""
    )
    request = payload(source, "summary")
    request.metadata.columns[0].dtype = "object"
    output = MockAgent().execute(request)
    assert output.result_data.columns[0].dtype == "object"
    assert output.result_data.columns[0].name == "a|<script>\ncolumn"
    assert "| a&#124;&#60;script&#62;&#92;ncolumn | object |" in output.report


def test_detection_uses_strict_bounds_and_flags_both_tails(tmp_path: Path) -> None:
    source = tmp_path / "fences.csv"
    source.write_text(
        "equal,outside\n0,-100\n3,0\n4,1\n5,2\n8,3\n,100\n", encoding="utf-8"
    )
    equal, outside = (
        column.anomalies
        for column in MockAgent().execute(payload(source)).result_data.columns
    )
    assert equal is not None and outside is not None
    assert (equal.lower_bound, equal.upper_bound, equal.count) == (0, 8, 0)
    assert (outside.lower_bound, outside.upper_bound) == (-3.5, 6.5)
    assert [detail.value for detail in outside.details] == [-100, 100]


@pytest.mark.parametrize(
    ("values", "dtype", "q3", "lower", "upper", "anomaly"),
    [
        (
            [2**53, 2**53, 2**53, 2**53 + 1],
            "int64",
            "9007199254740992.25",
            "9007199254740991.625",
            "9007199254740992.625",
            (4, "9007199254740993"),
        ),
        (
            [-(2**63), -(2**63) + 1, -(2**63) + 1, -(2**63) + 1],
            "int64",
            "-9223372036854775807",
            "-9223372036854775807.625",
            "-9223372036854775806.625",
            (1, -(2**63)),
        ),
        (
            [2**64 - 2, 2**64 - 2, 2**64 - 2, 2**64 - 1],
            "uint64",
            "18446744073709551614.25",
            "18446744073709551613.625",
            "18446744073709551614.625",
            (4, "18446744073709551615"),
        ),
    ],
)
def test_adjacent_large_integers_remain_distinguishable(
    tmp_path: Path,
    values: list[int],
    dtype: str,
    q3: str,
    lower: str,
    upper: str,
    anomaly: tuple[int, int | str],
) -> None:
    source = tmp_path / "adjacent.csv"
    source.write_text("value\n" + "\n".join(map(str, values)) + "\n", encoding="utf-8")
    output = MockAgent().execute(payload(source))
    column = output.result_data.columns[0]
    assert column.dtype == dtype
    assert column.statistics is not None
    assert column.statistics.stddev == 0.5
    assert column.statistics.q3 == q3
    assert column.anomalies is not None
    assert (column.anomalies.lower_bound, column.anomalies.upper_bound) == (
        lower,
        upper,
    )
    assert [
        (detail.row_number, detail.value) for detail in column.anomalies.details
    ] == [anomaly]
    assert f"| value | {lower} | {upper} | 1 |" in output.report


@pytest.mark.parametrize("value", [2**53, 2**64 - 2])
def test_adjacent_large_integers_with_a_missing_cell_remain_distinguishable(
    tmp_path: Path, value: int
) -> None:
    source = tmp_path / "nullable-integers.csv"
    source.write_text(
        f"value,label\n{value},a\n{value},b\n,c\n{value},d\n{value + 1},e\n",
        encoding="utf-8",
    )
    request = payload(source)
    preview = preview_csv(source, request.metadata, 5)
    assert [row["value"] for row in preview.rows] == [
        value,
        value,
        None,
        value,
        value + 1,
    ]

    column = MockAgent().execute(request).result_data.columns[0]
    assert column.missing_count == 1
    assert column.statistics is not None
    assert column.statistics.valid_count == 4
    assert column.anomalies is not None
    assert [
        (detail.row_number, detail.value) for detail in column.anomalies.details
    ] == [(5, str(value + 1))]


def test_large_fractional_column_with_missing_cell_keeps_float_inference(
    tmp_path: Path,
) -> None:
    source = tmp_path / "nullable-floats.csv"
    source.write_text("value,label\n9007199254740992,a\n,b\n1.5,c\n", encoding="utf-8")
    metadata = inspect_csv(source)
    assert metadata.columns[0].dtype == "float64"
    assert [row["value"] for row in preview_csv(source, metadata, 3).rows] == [
        9007199254740992.0,
        None,
        1.5,
    ]


def test_full_signed_integer_range_keeps_exact_mean_and_outliers(
    tmp_path: Path,
) -> None:
    source = tmp_path / "signed-range.csv"
    source.write_text(f"value\n{-(2**63)}\n0\n1\n2\n3\n{2**63 - 1}\n", encoding="utf-8")
    column = MockAgent().execute(payload(source)).result_data.columns[0]
    assert column.statistics is not None
    assert column.statistics.mean == pytest.approx(5 / 6)
    assert (column.statistics.q1, column.statistics.q3) == (0.25, 2.75)
    assert column.anomalies is not None
    assert [detail.value for detail in column.anomalies.details] == [
        -(2**63),
        str(2**63 - 1),
    ]


def test_row_ordinals_and_global_detail_budget(tmp_path: Path) -> None:
    source = tmp_path / "many-anomalies.csv"
    records = ['"line\nbreak",0,0']
    records.extend(f"label,{index % 4},{index % 4}" for index in range(398))
    records.extend("label,100,100" for _ in range(60))
    source.write_text("label,x,y\n" + "\n".join(records), encoding="utf-8")
    result = MockAgent().execute(payload(source)).result_data
    assert result.row_count == 459
    first, second = (column.anomalies for column in result.columns[1:])
    assert first is not None and second is not None
    assert result.anomaly_count == 120
    assert result.anomaly_details_truncated
    assert (first.count, len(first.details), first.truncated) == (60, 60, False)
    assert (second.count, len(second.details), second.truncated) == (60, 40, True)
    assert first.details[0].row_number == second.details[0].row_number == 400


def test_nonfinite_only_and_extreme_statistics_are_json_safe(tmp_path: Path) -> None:
    source = tmp_path / "extreme.csv"
    source.write_text(
        "extreme,inf_only,once,beyond_std\n"
        "1e308,inf,1,1.7e308\n1e308,-inf,,-1.7e308\n-1e308,inf,,\n-1e308,-inf,,\n",
        encoding="utf-8",
    )
    result = MockAgent().execute(payload(source)).result_data
    extreme, inf_only, once, beyond_std = result.columns
    assert extreme.statistics is not None
    assert extreme.statistics.mean == 0
    assert extreme.statistics.median == 0
    assert extreme.statistics.stddev == pytest.approx(1.1547005383792515e308)
    assert extreme.anomalies is not None
    assert extreme.anomalies.skip_reason == "nonfinite_bounds"
    assert inf_only.nonfinite_count == 4
    assert inf_only.anomalies is not None
    assert inf_only.anomalies.skip_reason == "no_finite_values"
    assert once.statistics is not None
    assert once.statistics.stddev is None
    assert beyond_std.statistics is not None
    assert beyond_std.statistics.valid_count == 2
    assert beyond_std.statistics.stddev is None
    assert (
        "Some standard deviations exceed the finite numeric range." in result.warnings
    )
    json.dumps(result.model_dump(mode="json"), allow_nan=False)


def test_changed_or_missing_dataset_does_not_leak_paths(tmp_path: Path) -> None:
    source = tmp_path / "private.csv"
    source.write_text("value\n1\n2\n", encoding="utf-8")
    request = payload(source)
    source.write_text("value\n1\n", encoding="utf-8")
    with pytest.raises(AnalysisError, match="could not be read") as changed:
        MockAgent().execute(request)
    source.unlink()
    with pytest.raises(AnalysisError, match="could not be read") as missing:
        MockAgent().execute(request)
    assert str(source) not in str(changed.value)
    assert str(source) not in str(missing.value)
