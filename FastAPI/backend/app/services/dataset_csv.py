"""CSV structure validation and Pandas metadata and preview reads."""

import csv
import math
import re
from pathlib import Path

import pandas as pd

from app.schemas.datasets import (
    CsvValue,
    DatasetColumn,
    DatasetMetadata,
    DatasetPreview,
)

_CSV_ENCODING = "utf-8-sig"
_FLOAT_INTEGER_LIMIT = 2**53
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1
_UINT64_MAX = 2**64 - 1
_INTEGER_TOKEN = re.compile(r"[+-]?[0-9]+")


class InvalidCSV(ValueError):
    """The file does not meet the supported CSV contract."""


def _parse_csv(
    path: Path,
    *,
    dtype: dict[str, str] | None = None,
    limit: int | None = None,
    low_memory: bool = True,
) -> pd.DataFrame:
    return pd.read_csv(
        path,
        encoding=_CSV_ENCODING,
        nrows=limit,
        dtype=dtype,
        keep_default_na=False,
        na_values=[""],
        skip_blank_lines=False,
        low_memory=low_memory,
    )


def _nullable_integer_dtypes(path: Path, frame: pd.DataFrame) -> dict[str, str]:
    # Pandas can round large integers to float when a cell is missing, or fall
    # back to strings with literal empty cells for values above signed int64.
    candidates: dict[int, tuple[int, int]] = {}
    for index, (name, dtype) in enumerate(frame.dtypes.items()):
        column = frame[name]
        if (
            dtype == "float64"
            and column.hasnans
            and (
                column.min() <= -_FLOAT_INTEGER_LIMIT
                or column.max() >= _FLOAT_INTEGER_LIMIT
            )
        ):
            candidates[index] = (0, 0)
        elif dtype == "str" and column.eq("").any():
            candidates[index] = (0, 0)
    if not candidates:
        return {}

    with path.open(encoding=_CSV_ENCODING, newline="") as source:
        reader = csv.reader(source, strict=True)
        next(reader)
        for row in reader:
            for index, (minimum, maximum) in tuple(candidates.items()):
                if not row[index]:
                    continue
                token = row[index].strip()
                try:
                    number = int(token) if _INTEGER_TOKEN.fullmatch(token) else None
                except ValueError:
                    number = None
                if number is not None:
                    minimum, maximum = min(minimum, number), max(maximum, number)
                    if (
                        _INT64_MIN <= minimum
                        and maximum <= _UINT64_MAX
                        and (minimum >= 0 or maximum <= _INT64_MAX)
                    ):
                        candidates[index] = (minimum, maximum)
                        continue
                del candidates[index]
            if not candidates:
                break

    return {
        str(frame.columns[index]): "UInt64" if maximum > _INT64_MAX else "Int64"
        for index, (_, maximum) in candidates.items()
    }


def inspect_csv(path: Path) -> DatasetMetadata:
    try:
        with path.open(encoding=_CSV_ENCODING, newline="") as source:
            reader = csv.reader(source, strict=True)
            header = next(reader, [])
            names = [name.strip() for name in header]
            if not names or "" in names or len(set(names)) != len(names):
                raise InvalidCSV("CSV requires nonempty and unique column names")
            if any("\x00" in name for name in header):
                raise InvalidCSV("CSV cannot contain NUL characters")
            has_values = False
            row_count = 0
            for row in reader:
                if len(row) != len(header):
                    raise InvalidCSV("CSV rows must match the header column count")
                if any("\x00" in value for value in row):
                    raise InvalidCSV("CSV cannot contain NUL characters")
                row_count += 1
                has_values |= any(value.strip() for value in row)
    except UnicodeDecodeError as error:
        raise InvalidCSV("CSV must be UTF-8 encoded") from error
    except csv.Error as error:
        raise InvalidCSV("CSV could not be parsed") from error

    if not has_values:
        raise InvalidCSV("CSV must contain at least one row with data")

    try:
        frame = _parse_csv(path, low_memory=False)
    except (UnicodeError, pd.errors.ParserError, pd.errors.EmptyDataError) as error:
        raise InvalidCSV("CSV could not be parsed") from error
    if list(frame.columns) != header or len(frame) != row_count:
        raise InvalidCSV("CSV structure could not be read consistently")
    nullable_dtypes = _nullable_integer_dtypes(path, frame)
    return DatasetMetadata(
        row_count=row_count,
        column_count=len(header),
        columns=[
            DatasetColumn(name=name, dtype=nullable_dtypes.get(name, str(dtype)))
            for name, dtype in zip(header, frame.dtypes, strict=True)
        ],
    )


def json_cell(value: object) -> CsvValue:
    if value is None or value is pd.NA:
        return None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (str, int)):
        return value
    raise InvalidCSV("Stored CSV contains an unsupported value")


def read_stored_csv(
    path: Path, metadata: DatasetMetadata, limit: int | None = None
) -> pd.DataFrame:
    # Preview and analysis both use the types recorded when the file was uploaded.
    dtypes = {
        column.name: "str" if column.dtype == "object" else column.dtype
        for column in metadata.columns
    }
    try:
        frame = _parse_csv(path, dtype=dtypes, limit=limit)
    except (ValueError, OverflowError) as error:
        raise InvalidCSV("Stored CSV could not be parsed") from error
    expected_rows = (
        metadata.row_count if limit is None else min(limit, metadata.row_count)
    )
    if (
        list(frame.columns) != [column.name for column in metadata.columns]
        or len(frame) != expected_rows
        or not isinstance(frame.index, pd.RangeIndex)
    ):
        raise InvalidCSV("Stored CSV structure changed")
    return frame


def preview_csv(path: Path, metadata: DatasetMetadata, limit: int) -> DatasetPreview:
    frame = read_stored_csv(path, metadata, limit)
    return DatasetPreview(
        columns=metadata.columns,
        rows=[
            {str(key): json_cell(value) for key, value in record.items()}
            for record in frame.to_dict(orient="records")
        ],
    )
