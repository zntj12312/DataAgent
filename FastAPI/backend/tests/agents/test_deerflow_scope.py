import pytest

from app.agents.scope import AnalysisOptions, ScopeError, build_scope
from app.schemas.datasets import DatasetMetadata

METADATA = DatasetMetadata(
    row_count=9,
    column_count=3,
    columns=[
        {"name": "when", "dtype": "str"},
        {"name": "category", "dtype": "str"},
        {"name": "amount", "dtype": "Float64"},
    ],
)


def options(*operations):
    return AnalysisOptions.model_validate({"operations": operations})


def test_legacy_types_and_explicit_combined_scope():
    assert build_scope("summary", None, METADATA)["operations"] == ["describe"]
    assert build_scope("anomaly_detection", None, METADATA)["operations"] == ["iqr"]
    request = options(
        {"operation": "trend", "date_column": "when", "value_column": "amount"},
        {"operation": "group", "group_by": "category", "value_column": "amount"},
    )
    scope = build_scope("combined", request, METADATA)
    assert scope["expected_args"]["trend"] == {
        "date_column": "when",
        "value_column": "amount",
        "grain": "month",
        "aggregation": "sum",
    }
    assert scope["operations"] == ["trend", "group"]


def test_missing_or_ambiguous_scope_is_rejected():
    with pytest.raises(ScopeError, match="options"):
        build_scope("group", None, METADATA)
    with pytest.raises(ScopeError, match="unknown"):
        build_scope(
            "summary",
            options({"operation": "summary", "columns": ["profit"]}),
            METADATA,
        )
    with pytest.raises(ScopeError, match="numeric"):
        build_scope(
            "trend",
            options(
                {
                    "operation": "trend",
                    "date_column": "when",
                    "value_column": "category",
                }
            ),
            METADATA,
        )
