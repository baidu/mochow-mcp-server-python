# Copyright 2025 Baidu, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may not use this file
# except in compliance with the License. You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software distributed under the
# License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND,
# either express or implied. See the License for the specific language governing permissions
# and limitations under the License.

"""
MCP server tools for interacting with a Mochow vector database instance.

This module defines runtime configuration parsing, the Mochow connector, and
FastMCP tool handlers for database, table, index, row, and search operations.
"""

import argparse
import json
import os
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Optional

from dotenv import load_dotenv
from mcp.server.fastmcp import Context, FastMCP

from pymochow import MochowClient
from pymochow.auth.bce_credentials import BceCredentials
from pymochow.configuration import Configuration
from pymochow.exception import ServerError
from pymochow.http.http_response import HttpResponse
from pymochow.model.enum import (
    ElementType,
    FieldType,
    FilterMode,
    IndexType,
    InvertedIndexAnalyzer,
    InvertedIndexFieldAttribute,
    InvertedIndexParseMode,
    MapKeyType,
    MapValueType,
    MetricType,
    PartitionType,
    ReadConsistency,
    ServerErrCode,
)
from pymochow.model.schema import (
    AutoBuildTool,
    DISKANNParams,
    Field,
    FilteringIndex,
    HNSWParams,
    HNSWPQParams,
    HNSWSQParams,
    InvertedIndex,
    InvertedIndexParams,
    IVFParams,
    IVFSQParams,
    PUCKParams,
    Schema,
    SecondaryIndex,
    VectorIndex,
)
from pymochow.model.table import (
    AdvancedOptions,
    BM25SearchRequest,
    BatchQueryKey,
    BinaryVector,
    FloatVector,
    HybridSearchRequest,
    Partition,
    Row,
    SparseFloatVector,
    VectorRangeSearchRequest,
    VectorSearchConfig,
    VectorTopkSearchRequest,
)


MISSING = object()


def _normalize_endpoint(endpoint: str) -> str:
    """Accept host:port input while keeping full URLs unchanged."""
    if "://" in endpoint:
        return endpoint
    return f"http://{endpoint}"


def _env_or_default(name: str, default: str) -> str:
    """Use an environment value only when it is set to a non-empty string."""
    return os.environ.get(name) or default


def _env_or_none(name: str) -> Optional[str]:
    """Use an environment value only when it is set to a non-empty string."""
    return os.environ.get(name) or None


def _optional_int(value: Optional[Any], label: str) -> Optional[int]:
    """Convert an optional value to int for runtime configuration."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{label} must be an integer") from error


def _get_value(data: dict[str, Any], *keys: str, default: Any = None) -> Any:
    """Read a value from snake_case or camelCase MCP input."""
    for key in keys:
        if key in data:
            return data[key]
    return default


def _normalize_name(value: str) -> str:
    """Normalize user input names for enum and alias matching."""
    return value.replace("-", "_").upper()


def _enum_value(enum_cls: Any, value: Any, label: str, default: Any = MISSING) -> Any:
    """Convert MCP string input to a pymochow enum value."""
    if value is None:
        if default is MISSING:
            raise ValueError(f"{label} is required")
        return default
    if isinstance(value, enum_cls):
        return value

    normalized = _normalize_name(str(value))
    for member in enum_cls:
        if member.name == normalized or _normalize_name(str(member.value)) == normalized:
            return member

    supported = ", ".join(member.value for member in enum_cls)
    raise ValueError(f"Unsupported {label} '{value}'. Supported values: {supported}")


INDEX_TYPE_ALIASES = {
    "BM25": IndexType.INVERTED_INDEX,
    "FULLTEXT": IndexType.INVERTED_INDEX,
    "FULL_TEXT": IndexType.INVERTED_INDEX,
}

INVERTED_INDEX_FIELD_TYPES = {
    FieldType.TEXT,
    FieldType.TEXT_GBK,
    FieldType.TEXT_GB18030,
}


def _index_type_value(value: Any, label: str = "index_type") -> IndexType:
    """Convert MCP index_type input to a pymochow IndexType, including LLM-friendly aliases."""
    if value is None:
        raise ValueError(f"{label} is required")
    if isinstance(value, IndexType):
        return value

    alias = INDEX_TYPE_ALIASES.get(_normalize_name(str(value)))
    if alias is not None:
        return alias
    return _enum_value(IndexType, value, label)


def _optional_enum_value(enum_cls: Any, value: Any, label: str) -> Any:
    """Convert an optional MCP string input to a pymochow enum value."""
    if value is None:
        return None
    return _enum_value(enum_cls, value, label)


def _params_dict(params: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Normalize an optional params object to a dictionary."""
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise ValueError("params must be a dictionary")
    return params


def _param(params: dict[str, Any], *keys: str, default: Any = None) -> Any:
    """Read a parameter value from alternate snake_case or camelCase keys."""
    return _get_value(params, *keys, default=default)


def _required_param(params: dict[str, Any], index_type: str, *keys: str) -> Any:
    """Read a required index parameter and raise a clear error when missing."""
    value = _param(params, *keys, default=MISSING)
    if value is MISSING:
        names = "/".join(keys)
        raise ValueError(f"{index_type} index requires params.{names}")
    return value


def _get_auto_build_policy_config(data: dict[str, Any]) -> Any:
    """Read auto build policy configuration from supported MCP key aliases."""
    return _get_value(
        data,
        "auto_build_policy",
        "autoBuildPolicy",
        "auto_build_index_policy",
        "autoBuildIndexPolicy",
    )


def _build_auto_build_policy(policy_config: Optional[dict[str, Any]]) -> Any:
    """Build a pymochow auto build policy model from MCP input."""
    if policy_config is None:
        return None
    if not isinstance(policy_config, dict):
        raise ValueError("auto_build_policy must be a dictionary")

    policy_type = _get_value(policy_config, "policy_type", "policyType")
    if not policy_type:
        raise ValueError("auto_build_policy.policy_type is required")

    policy_name = _normalize_name(str(policy_type))
    canonical: dict[str, Any] = {"policyType": policy_name}
    if policy_name == "TIMING":
        timing = _get_value(policy_config, "timing", default=MISSING)
        if timing is MISSING:
            raise ValueError("TIMING auto_build_policy requires timing")
        canonical["timing"] = timing
    elif policy_name == "PERIODICAL":
        period = _get_value(
            policy_config,
            "periodInSecond",
            "period_in_second",
            "period_s",
            default=MISSING,
        )
        if period is MISSING:
            raise ValueError("PERIODICAL auto_build_policy requires periodInSecond")
        canonical["periodInSecond"] = period
        timing = _get_value(policy_config, "timing", default=None)
        if timing:
            canonical["timing"] = timing
    elif policy_name == "ROW_COUNT_INCREMENT":
        row_count_increment = _get_value(
            policy_config,
            "rowCountIncrement",
            "row_count_increment",
            default=None,
        )
        row_count_increment_ratio = _get_value(
            policy_config,
            "rowCountIncrementRatio",
            "row_count_increment_ratio",
            default=None,
        )
        if row_count_increment is None and row_count_increment_ratio is None:
            raise ValueError(
                "ROW_COUNT_INCREMENT auto_build_policy requires rowCountIncrement "
                "or rowCountIncrementRatio"
            )
        if row_count_increment is not None:
            canonical["rowCountIncrement"] = row_count_increment
        if row_count_increment_ratio is not None:
            canonical["rowCountIncrementRatio"] = row_count_increment_ratio
    else:
        raise ValueError(
            "auto_build_policy.policy_type must be TIMING, PERIODICAL, "
            "or ROW_COUNT_INCREMENT"
        )

    return AutoBuildTool.get_auto_build_index_policy(canonical)


def _build_vector_index(
    index_name: str,
    field_name: str,
    index_type: str,
    metric_type: str = "L2",
    params: Optional[dict[str, Any]] = None,
    auto_build: bool = False,
    auto_build_policy: Optional[dict[str, Any]] = None,
) -> VectorIndex:
    """Build a pymochow VectorIndex from MCP input."""
    index_params = _params_dict(params)
    policy_model = _build_auto_build_policy(auto_build_policy)
    index_enum = _enum_value(IndexType, index_type, "index_type")
    metric_enum = _enum_value(MetricType, metric_type, "metric_type")

    params_model = None
    if index_enum == IndexType.HNSW:
        params_model = HNSWParams(
            m=_param(index_params, "M", "m", default=16),
            efconstruction=_param(index_params, "efConstruction", "ef_construction", default=200),
        )
    elif index_enum == IndexType.HNSWPQ:
        params_model = HNSWPQParams(
            m=_param(index_params, "M", "m", default=16),
            efconstruction=_param(index_params, "efConstruction", "ef_construction", default=200),
            NSQ=_param(index_params, "NSQ", "nsq", default=8),
            samplerate=_param(index_params, "sampleRate", "sample_rate", default=1.0),
        )
    elif index_enum == IndexType.HNSWSQ:
        params_model = HNSWSQParams(
            m=_param(index_params, "M", "m", default=16),
            efconstruction=_param(index_params, "efConstruction", "ef_construction", default=200),
            qtBits=_param(index_params, "qtBits", "qt_bits", default=8),
        )
    elif index_enum == IndexType.PUCK:
        params_model = PUCKParams(
            coarseClusterCount=_param(
                index_params, "coarseClusterCount", "coarse_cluster_count", default=5
            ),
            fineClusterCount=_param(
                index_params, "fineClusterCount", "fine_cluster_count", default=5
            ),
        )
    elif index_enum == IndexType.IVF:
        params_model = IVFParams(
            nlist=_required_param(index_params, index_enum.value, "nlist")
        )
    elif index_enum == IndexType.IVFSQ:
        params_model = IVFSQParams(
            nlist=_required_param(index_params, index_enum.value, "nlist"),
            qtBits=_required_param(index_params, index_enum.value, "qtBits", "qt_bits"),
        )
    elif index_enum == IndexType.DISKANN:
        params_model = DISKANNParams(
            NSQ=_required_param(index_params, index_enum.value, "NSQ", "nsq"),
            R=_required_param(index_params, index_enum.value, "R", "r"),
            L=_required_param(index_params, index_enum.value, "L", "l"),
        )
    elif index_enum in (IndexType.FLAT, IndexType.SPARSE_OPTIMIZED_FLAT):
        params_model = None
    else:
        raise ValueError(
            "Only vector index types FLAT, HNSW, HNSWPQ, HNSWSQ, PUCK, IVF, "
            "IVFSQ, DISKANN, and SPARSE_OPTIMIZED_FLAT are supported."
        )

    return VectorIndex(
        index_name=index_name,
        index_type=index_enum,
        field=field_name,
        metric_type=metric_enum,
        params=params_model,
        auto_build=bool(policy_model),
        auto_build_index_policy=policy_model,
    )


def _build_field(field_config: dict[str, Any]) -> Field:
    """Build a pymochow field model from MCP field input."""
    field_name = _get_value(field_config, "field_name", "fieldName")
    field_type = _get_value(field_config, "field_type", "fieldType")
    if not field_name:
        raise ValueError("field.field_name is required")

    primary_key = bool(_get_value(field_config, "primary_key", "primaryKey", default=False))
    partition_key = bool(_get_value(field_config, "partition_key", "partitionKey", default=False))
    not_null_value = _get_value(field_config, "not_null", "notNull", default=None)
    if primary_key and not_null_value is False:
        raise ValueError(f"primary key field '{field_name}' must not set not_null false")
    if partition_key and not_null_value is False:
        raise ValueError(f"partition key field '{field_name}' must not set not_null false")
    not_null = bool(not_null_value) or primary_key or partition_key

    return Field(
        field_name=field_name,
        field_type=_enum_value(FieldType, field_type, "field_type"),
        primary_key=primary_key,
        partition_key=partition_key,
        auto_increment=bool(
            _get_value(field_config, "auto_increment", "autoIncrement", default=False)
        ),
        not_null=not_null,
        dimension=int(_get_value(field_config, "dimension", default=0)),
        element_type=_optional_enum_value(
            ElementType,
            _get_value(field_config, "element_type", "elementType"),
            "element_type",
        ),
        max_capacity=_get_value(field_config, "max_capacity", "maxCapacity"),
        key_type=_optional_enum_value(
            MapKeyType, _get_value(field_config, "key_type", "keyType"), "key_type"
        ),
        value_type=_optional_enum_value(
            MapValueType, _get_value(field_config, "value_type", "valueType"), "value_type"
        ),
    )


def _schema_index_fields(index_config: dict[str, Any], index_label: str) -> list[str]:
    """Read one or more schema index fields from MCP index input."""
    fields = _get_value(index_config, "fields", default=None)
    if isinstance(fields, str):
        fields = [fields]
    if not fields:
        field_name = _get_value(index_config, "field_name", "fieldName", "field")
        fields = [field_name] if field_name else []
    if not fields:
        raise ValueError(f"{index_label} requires fields")
    return fields


def _build_inverted_index(index_config: dict[str, Any]) -> InvertedIndex:
    """Build an inverted index model for table schema creation."""
    index_name = _get_value(index_config, "index_name", "indexName")
    fields = _schema_index_fields(index_config, "inverted index")
    if not index_name:
        raise ValueError("index.index_name is required")

    params = _params_dict(_get_value(index_config, "params", default={}))
    attributes = [
        _enum_value(InvertedIndexFieldAttribute, attribute, "field_attribute")
        for attribute in _get_value(
            index_config, "field_attributes", "fieldsIndexAttributes", default=[]
        )
    ]

    return InvertedIndex(
        index_name=index_name,
        fields=fields,
        params=InvertedIndexParams(
            analyzer=_enum_value(
                InvertedIndexAnalyzer,
                _param(params, "analyzer", default="ENGLISH_ANALYZER"),
                "analyzer",
            ),
            parse_mode=_optional_enum_value(
                InvertedIndexParseMode, _param(params, "parseMode", "parse_mode"), "parse_mode"
            ),
            case_sensitive=bool(
                _param(params, "analyzerCaseSensitive", "case_sensitive", default=True)
            ),
        ),
        field_attributes=attributes,
    )


def _build_schema_index(index_config: dict[str, Any]) -> Any:
    """Build a schema index model from MCP index input."""
    index_type = _get_value(index_config, "index_type", "indexType", "type")
    index_enum = _index_type_value(index_type)
    index_name = _get_value(index_config, "index_name", "indexName")
    if not index_name:
        raise ValueError("index.index_name is required")

    if index_enum in {
        IndexType.FLAT,
        IndexType.HNSW,
        IndexType.HNSWPQ,
        IndexType.HNSWSQ,
        IndexType.PUCK,
        IndexType.IVF,
        IndexType.IVFSQ,
        IndexType.DISKANN,
        IndexType.SPARSE_OPTIMIZED_FLAT,
    }:
        field_name = _get_value(index_config, "field_name", "fieldName", "field")
        if not field_name:
            raise ValueError("vector index requires field_name")
        return _build_vector_index(
            index_name=index_name,
            field_name=field_name,
            index_type=index_enum.value,
            metric_type=_get_value(index_config, "metric_type", "metricType", default="L2"),
            params=_get_value(index_config, "params"),
            auto_build=bool(_get_value(index_config, "auto_build", "autoBuild", default=False)),
            auto_build_policy=_get_auto_build_policy_config(index_config),
        )

    if index_enum == IndexType.INVERTED_INDEX:
        return _build_inverted_index(index_config)

    if index_enum == IndexType.SECONDARY_INDEX:
        field_name = _get_value(index_config, "field_name", "fieldName", "field")
        if not field_name:
            raise ValueError("secondary index requires field_name")
        return SecondaryIndex(index_name=index_name, field=field_name)

    if index_enum == IndexType.FILTERING_INDEX:
        fields = _schema_index_fields(index_config, "filtering index")
        return FilteringIndex(index_name=index_name, fields=fields)

    raise ValueError(f"Unsupported index_type '{index_type}' for table schema")


def _manual_rebuild_vector_indexes(indexes: list[dict[str, Any]]) -> list[str]:
    """Find vector indexes that need a manual rebuild after table creation."""
    index_names = []
    for index_config in indexes:
        index_type = _get_value(index_config, "index_type", "indexType", "type")
        index_enum = _index_type_value(index_type)
        if index_enum not in {
            IndexType.FLAT,
            IndexType.HNSW,
            IndexType.HNSWPQ,
            IndexType.HNSWSQ,
            IndexType.PUCK,
            IndexType.IVF,
            IndexType.IVFSQ,
            IndexType.DISKANN,
            IndexType.SPARSE_OPTIMIZED_FLAT,
        }:
            continue
        if not bool(_get_value(index_config, "auto_build", "autoBuild", default=False)):
            continue
        if _get_auto_build_policy_config(index_config) is not None:
            continue
        index_name = _get_value(index_config, "index_name", "indexName")
        if index_name:
            index_names.append(index_name)
    return index_names


def _validate_schema(fields: list[dict[str, Any]], indexes: list[dict[str, Any]]) -> None:
    """Validate cross-field constraints for schema and index input."""
    field_types: dict[str, FieldType] = {}
    for field_config in fields:
        field_name = _get_value(field_config, "field_name", "fieldName")
        field_type = _get_value(field_config, "field_type", "fieldType")
        if field_name:
            field_types[field_name] = _enum_value(FieldType, field_type, "field_type")

    for index_config in indexes:
        index_type = _get_value(index_config, "index_type", "indexType", "type")
        if _index_type_value(index_type) != IndexType.INVERTED_INDEX:
            continue
        for field_name in _schema_index_fields(index_config, "inverted index"):
            if field_name not in field_types:
                raise ValueError(f"inverted index field '{field_name}' is not defined")
            if field_types[field_name] not in INVERTED_INDEX_FIELD_TYPES:
                raise ValueError(
                    f"inverted index field '{field_name}' must use field_type "
                    "TEXT, TEXT_GBK, or TEXT_GB18030"
                )


def _build_schema(
    fields: list[dict[str, Any]],
    indexes: Optional[list[dict[str, Any]]] = None,
) -> Schema:
    """Build a pymochow table schema from MCP fields and indexes."""
    if not fields:
        raise ValueError("fields must not be empty")
    _validate_schema(fields, indexes or [])
    return Schema(
        fields=[_build_field(field_config) for field_config in fields],
        indexes=[_build_schema_index(index_config) for index_config in indexes or []],
    )


def _build_vector(vector: Any, vector_type: str = "FLOAT") -> Any:
    """Build a pymochow vector model from MCP vector input."""
    vector_kind = _normalize_name(vector_type)
    if vector_kind in {"FLOAT", "FLOAT_VECTOR"}:
        return FloatVector(vector)
    if vector_kind in {"BINARY", "BINARY_VECTOR"}:
        if isinstance(vector, str):
            return BinaryVector(vector)
        return BinaryVector.from_binary_list(vector)
    if vector_kind in {"SPARSE", "SPARSE_FLOAT", "SPARSE_FLOAT_VECTOR"}:
        if isinstance(vector, dict):
            return SparseFloatVector.from_dict({int(k): float(v) for k, v in vector.items()})
        return SparseFloatVector(vector)
    raise ValueError("vector_type must be FLOAT, BINARY, or SPARSE_FLOAT")


def _build_rows(
    rows: list[dict[str, Any]],
    vector_fields: Optional[dict[str, str]] = None,
) -> list[Row]:
    """Build pymochow row models and convert configured vector fields."""
    if not rows:
        raise ValueError("rows must not be empty")

    vector_fields = vector_fields or {}
    result = []
    for row_data in rows:
        converted = dict(row_data)
        for field_name, vector_type in vector_fields.items():
            if field_name in converted:
                converted[field_name] = _build_vector(converted[field_name], vector_type)
        result.append(Row(**converted))
    return result


def _validate_key_object(
    value: Any,
    label: str,
    *,
    allow_none: bool = False,
    empty_message: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Validate primary or partition key input objects."""
    if value is None:
        if allow_none:
            return None
        raise ValueError(empty_message or f"{label} must not be empty")
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a dictionary")
    if not value:
        raise ValueError(empty_message or f"{label} must not be empty")
    return value


def _build_update_fields(
    update_fields: dict[str, Any],
    vector_fields: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """Build update fields for row partial update requests."""
    if update_fields is None or update_fields == {}:
        raise ValueError("update_fields must not be empty")
    if not isinstance(update_fields, dict):
        raise ValueError("update_fields must be a dictionary")

    converted = dict(update_fields)
    for field_name, vector_type in (vector_fields or {}).items():
        if field_name in converted:
            converted[field_name] = _build_vector(converted[field_name], vector_type)
    return Row(**converted).to_dict()


def _build_row_updates(
    updates: list[dict[str, Any]],
    vector_fields: Optional[dict[str, str]] = None,
) -> list[dict[str, Any]]:
    """Build validated row update requests from MCP input."""
    if not updates:
        raise ValueError("updates must not be empty")

    result = []
    for update in updates:
        if not isinstance(update, dict):
            raise ValueError("row update must be a dictionary")
        primary_key = _get_value(update, "primary_key", "primaryKey")
        update_fields = _get_value(update, "update_fields", "updateFields", "update")
        result.append(
            {
                "primary_key": _validate_key_object(
                    primary_key,
                    "primary_key",
                    empty_message="row update requires primary_key",
                ),
                "partition_key": _validate_key_object(
                    _get_value(update, "partition_key", "partitionKey"),
                    "partition_key",
                    allow_none=True,
                ),
                "update_fields": _build_update_fields(update_fields, vector_fields),
            }
        )
    return result


def _build_batch_query_keys(keys: list[dict[str, Any]]) -> list[BatchQueryKey]:
    """Build pymochow batch query key models from MCP input."""
    if not keys:
        raise ValueError("keys must not be empty")

    result = []
    for key in keys:
        primary_key = _get_value(key, "primary_key", "primaryKey")
        if primary_key is None:
            raise ValueError("batch query key requires primary_key")
        result.append(
            BatchQueryKey(
                primary_key=primary_key,
                partition_key=_get_value(key, "partition_key", "partitionKey"),
            )
        )
    return result


def _build_vector_search_config(params: Optional[dict[str, Any]]) -> VectorSearchConfig:
    """Build vector search config from optional MCP params."""
    params = _params_dict(params)
    return VectorSearchConfig(
        ef=_param(params, "ef"),
        pruning=_param(params, "pruning"),
        search_coarse_count=_param(
            params, "searchCoarseCount", "search_coarse_count"
        ),
        w=_param(params, "W", "w"),
        search_l=_param(params, "searchL", "search_l"),
        nprobe=_param(params, "nprobe"),
        filter_mode=_optional_enum_value(
            FilterMode, _param(params, "filterMode", "filter_mode", default="AUTO"), "filter_mode"
        ),
        post_filter_amplification_factor=_param(
            params, "postFilterAmplificationFactor", "post_filter_amplification_factor"
        ),
    )


def _build_advanced_options(params: Optional[dict[str, Any]]) -> Optional[AdvancedOptions]:
    """Build optional advanced search options from MCP params."""
    params = _params_dict(params)
    keys = {
        "acceptPartialSuccessOnMPP",
        "accept_partial_success_on_mpp",
        "successRateLowerBoundOnMPP",
        "success_rate_lower_bound_on_mpp",
        "twoPhaseRetrieval",
        "two_phase_retrieval",
    }
    if not any(key in params for key in keys):
        return None
    return AdvancedOptions(
        accept_partial_success_on_mpp=bool(
            _param(params, "acceptPartialSuccessOnMPP", "accept_partial_success_on_mpp", default=False)
        ),
        success_rate_lower_bound_on_mpp=float(
            _param(params, "successRateLowerBoundOnMPP", "success_rate_lower_bound_on_mpp", default=1.0)
        ),
        two_phase_retrieval=_param(params, "twoPhaseRetrieval", "two_phase_retrieval"),
    )


def _read_consistency(value: str = "EVENTUAL") -> ReadConsistency:
    """Convert read consistency input to a pymochow enum value."""
    return _enum_value(ReadConsistency, value, "read_consistency")


def _row_for_output(row: Any) -> Any:
    """Normalize a row-like object for MCP text output."""
    if hasattr(row, "to_dict"):
        row = row.to_dict()
    if isinstance(row, dict) and "row" in row:
        if len(row) == 1:
            return row["row"]
        normalized = dict(row)
        row_value = normalized["row"]
        if hasattr(row_value, "to_dict"):
            normalized["row"] = row_value.to_dict()
        return normalized
    return row


def _format_output_value(value: Any) -> str:
    """Format structured row data as readable JSON for MCP text output."""
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def _format_rows_response(title: str, response: HttpResponse) -> str:
    """Format a row response as a readable MCP tool result."""
    response_fields = getattr(response, "__dict__", {})
    rows = response_fields.get("rows", MISSING)
    if rows is MISSING:
        row = response_fields.get("row", MISSING)
        if row is MISSING:
            rows = [response]
        elif row is None or row == {}:
            rows = []
        else:
            rows = [row]

    output = f"{title}\n"
    if not rows:
        return f"{output}No rows returned.\n"
    for row in rows:
        output += f"{_format_output_value(_row_for_output(row))}\n"
    return output


class MochowConnector:
    """
    Connector for managing databases, tables, rows, indexes, and searches.
    """

    def __init__(self, endpoint: str, api_key: Optional[str] = None, user: str = "root"):
        """Initialize the Mochow client and normalize connection settings."""
        self.endpoint = _normalize_endpoint(endpoint)
        self.api_key = api_key
        self.user = user
        self.database = None
        config = Configuration(credentials=BceCredentials(user, api_key), endpoint=self.endpoint)
        self.client = MochowClient(config)

    def _require_database(self):
        """Return the selected database or raise a clear precondition error."""
        if self.database is None:
            raise ValueError("Switch to the database before operating on tables.")
        return self.database

    def _table(self, table_name: str):
        """Return a table object from the selected database."""
        return self._require_database().table(table_name)

    @staticmethod
    def _is_index_missing(error: ServerError) -> bool:
        """Check whether a server error represents a missing index."""
        return getattr(error, "code", None) == ServerErrCode.INDEX_NOT_EXIST

    def _ensure_index_absent(self, table_name: str, index_name: str) -> None:
        """Validate that an index does not already exist."""
        try:
            self._table(table_name).describe_index(index_name)
        except ServerError as error:
            if self._is_index_missing(error):
                return
            raise ValueError(f"Failed to get index detail for '{index_name}': {str(error)}")
        raise ValueError(f"Index already existed with same name '{index_name}'")

    def _ensure_index_present(self, table_name: str, index_name: str) -> None:
        """Validate that an index exists before index operations."""
        try:
            self._table(table_name).describe_index(index_name)
        except ServerError as error:
            if self._is_index_missing(error):
                raise ValueError(f"Vector index not existed with name '{index_name}'")
            raise ValueError(f"Failed to get index detail for '{index_name}': {str(error)}")

    async def list_databases(self) -> list[str]:
        """List database names in the Mochow instance."""
        try:
            databases = self.client.list_databases()
            return [database.database_name for database in databases]
        except Exception as error:
            raise ValueError(f"Failed to list databases: {str(error)}")

    async def create_database(self, db_name: str) -> bool:
        """Create a database if it does not already exist."""
        try:
            for db in self.client.list_databases():
                if db.database_name == db_name:
                    return True
            self.client.create_database(db_name)
            self.database = self.client.database(db_name)
            return True
        except Exception as error:
            raise ValueError(f"Failed to create database '{db_name}': {str(error)}")

    async def use_database(self, db_name: str) -> bool:
        """Select a database for subsequent table operations."""
        try:
            self.database = self.client.database(db_name)
            return True
        except Exception as error:
            raise ValueError(f"Failed to switch database '{db_name}': {str(error)}")

    async def list_tables(self) -> list[str]:
        """List table names in the selected database."""
        database = self._require_database()
        try:
            tables = database.list_table()
            return [table.table_name for table in tables]
        except Exception as error:
            raise ValueError(f"Failed to list tables: {str(error)}")

    async def create_table(
        self,
        table_name: str,
        fields: list[dict[str, Any]],
        indexes: Optional[list[dict[str, Any]]] = None,
        replication: int = 1,
        partition_num: int = 1,
        partition_type: str = "HASH",
        enable_dynamic_field: bool = False,
        description: Optional[str] = None,
        ttl: int = 0,
    ) -> bool:
        """Create a table with schema, partition, and optional indexes."""
        database = self._require_database()
        manual_rebuild_indexes = _manual_rebuild_vector_indexes(indexes or [])
        try:
            database.create_table(
                table_name=table_name,
                replication=replication,
                partition=Partition(
                    partition_num=partition_num,
                    partition_type=_enum_value(PartitionType, partition_type, "partition_type"),
                ),
                schema=_build_schema(fields=fields, indexes=indexes),
                enable_dynamic_field=enable_dynamic_field,
                description=description,
                ttl=ttl,
            )
            if manual_rebuild_indexes:
                table = database.table(table_name)
                for index_name in manual_rebuild_indexes:
                    table.rebuild_index(index_name)
            return True
        except Exception as error:
            raise ValueError(f"Failed to create table '{table_name}': {str(error)}")

    async def describe_table_info(self, table_name: str) -> dict:
        """Describe a table in the selected database."""
        database = self._require_database()
        try:
            return database.describe_table(table_name).to_dict()
        except Exception as error:
            raise ValueError(f"Failed to get table detail info for '{table_name}': {str(error)}")

    async def get_table_statistics(self, table_name: str) -> HttpResponse:
        """Get table statistics from Mochow."""
        try:
            return self._table(table_name).stats()
        except Exception as error:
            raise ValueError(f"Failed to get table statistics for '{table_name}': {str(error)}")

    async def describe_index_info(self, table_name: str, index_name: str) -> dict:
        """Describe an index on a table."""
        try:
            return self._table(table_name).describe_index(index_name).to_dict()
        except Exception as error:
            raise ValueError(
                f"Failed to get index detail info for '{index_name}' on '{table_name}': {str(error)}"
            )

    async def create_vector_index(
        self,
        table_name: str,
        index_name: str,
        field_name: str,
        index_type: str = "HNSW",
        metric_type: str = "L2",
        params: Optional[dict[str, Any]] = None,
        auto_build: bool = False,
        auto_build_policy: Optional[dict[str, Any]] = None,
    ) -> bool:
        """Create a vector index and optionally trigger or configure auto build."""
        self._ensure_index_absent(table_name, index_name)
        try:
            table = self._table(table_name)
            table.create_indexes(
                [
                    _build_vector_index(
                        index_name=index_name,
                        index_type=index_type,
                        field_name=field_name,
                        metric_type=metric_type,
                        params=params,
                        auto_build=auto_build,
                        auto_build_policy=auto_build_policy,
                    )
                ]
            )
            if auto_build and auto_build_policy is None:
                table.rebuild_index(index_name)
            return True
        except Exception as error:
            raise ValueError(f"Failed to create vector index '{index_name}': {str(error)}")

    async def create_scalar_index(
        self,
        table_name: str,
        index_name: str,
        field_name: Optional[str] = None,
        fields: Optional[list[str]] = None,
        index_type: str = "SECONDARY",
    ) -> bool:
        """Create a scalar secondary or filtering index."""
        self._ensure_index_absent(table_name, index_name)
        index_enum = _enum_value(IndexType, index_type, "index_type")
        if index_enum == IndexType.SECONDARY_INDEX:
            if not field_name:
                raise ValueError("field_name is required for SECONDARY index")
            index = SecondaryIndex(index_name=index_name, field=field_name)
        elif index_enum == IndexType.FILTERING_INDEX:
            filter_fields = fields or ([field_name] if field_name else [])
            if not filter_fields:
                raise ValueError("fields or field_name is required for FILTERING index")
            index = FilteringIndex(index_name=index_name, fields=filter_fields)
        else:
            raise ValueError("Only SECONDARY and FILTERING scalar index types are supported.")

        try:
            self._table(table_name).create_indexes([index])
            return True
        except Exception as error:
            raise ValueError(f"Failed to create scalar index '{index_name}': {str(error)}")

    async def rebuild_vector_index(self, table_name: str, index_name: str) -> bool:
        """Trigger rebuild for an existing vector index."""
        self._ensure_index_present(table_name, index_name)
        try:
            self._table(table_name).rebuild_index(index_name)
            return True
        except Exception as error:
            raise ValueError(f"Failed to rebuild vector index '{index_name}': {str(error)}")

    async def drop_vector_index(self, table_name: str, index_name: str) -> bool:
        """Drop a vector index, treating a missing index as success."""
        try:
            self._table(table_name).describe_index(index_name)
        except ServerError as error:
            if self._is_index_missing(error):
                return True
            raise ValueError(f"Failed to get index detail for '{index_name}': {str(error)}")

        try:
            self._table(table_name).drop_index(index_name)
            return True
        except Exception as error:
            raise ValueError(f"Failed to drop vector index '{index_name}': {str(error)}")

    async def upsert_rows(
        self,
        table_name: str,
        rows: list[dict[str, Any]],
        vector_fields: Optional[dict[str, str]] = None,
    ) -> bool:
        """Upsert rows into a Mochow table."""
        try:
            self._table(table_name).upsert(_build_rows(rows, vector_fields))
            return True
        except Exception as error:
            raise ValueError(f"Failed to upsert rows into '{table_name}': {str(error)}")

    async def update_rows(
        self,
        table_name: str,
        updates: list[dict[str, Any]],
        vector_fields: Optional[dict[str, str]] = None,
    ) -> int:
        """Partially update rows by primary key."""
        row_updates = _build_row_updates(updates, vector_fields)
        try:
            table = self._table(table_name)
            for update in row_updates:
                table.update(
                    primary_key=update["primary_key"],
                    partition_key=update["partition_key"],
                    update_fields=update["update_fields"],
                )
            return len(row_updates)
        except Exception as error:
            raise ValueError(f"Failed to update rows in '{table_name}': {str(error)}")

    async def query_rows(
        self,
        table_name: str,
        primary_key: dict[str, Any],
        partition_key: Optional[dict[str, Any]] = None,
        output_fields: Optional[list[str]] = None,
        retrieve_vector: bool = False,
        read_consistency: str = "EVENTUAL",
    ) -> HttpResponse:
        """Query a row by primary key."""
        primary_key = _validate_key_object(primary_key, "primary_key")
        partition_key = _validate_key_object(
            partition_key,
            "partition_key",
            allow_none=True,
        )
        try:
            return self._table(table_name).query(
                primary_key=primary_key,
                partition_key=partition_key,
                projections=output_fields,
                retrieve_vector=retrieve_vector,
                read_consistency=_read_consistency(read_consistency),
            )
        except Exception as error:
            raise ValueError(f"Failed to query rows from '{table_name}': {str(error)}")

    async def batch_query_rows(
        self,
        table_name: str,
        keys: list[dict[str, Any]],
        output_fields: Optional[list[str]] = None,
        retrieve_vector: bool = False,
        read_consistency: str = "EVENTUAL",
    ) -> HttpResponse:
        """Query multiple rows by primary keys."""
        try:
            return self._table(table_name).batch_query(
                keys=_build_batch_query_keys(keys),
                projections=output_fields,
                retrieve_vector=retrieve_vector,
                read_consistency=_read_consistency(read_consistency),
            )
        except Exception as error:
            raise ValueError(f"Failed to batch query rows from '{table_name}': {str(error)}")

    async def select_rows(
        self,
        table_name: str,
        filter_expr: Optional[str] = None,
        limit: int = 10,
        output_fields: Optional[list[str]] = None,
        read_consistency: str = "EVENTUAL",
    ) -> HttpResponse:
        """Select rows with an optional filter expression."""
        try:
            return self._table(table_name).select(
                filter=filter_expr,
                projections=output_fields,
                read_consistency=_read_consistency(read_consistency),
                limit=limit,
            )
        except Exception as error:
            raise ValueError(
                f"Failed to select data with filter expression from '{table_name}': {str(error)}"
            )

    async def delete_rows(self, table_name: str, filter_expr: str) -> bool:
        """Delete rows matching a filter expression."""
        try:
            self._table(table_name).delete(filter=filter_expr)
            return True
        except Exception as error:
            raise ValueError(
                f"Failed to delete data with filter expression '{filter_expr}' "
                f"from '{table_name}': {str(error)}"
            )

    async def delete_rows_by_key(
        self,
        table_name: str,
        primary_key: dict[str, Any],
        partition_key: Optional[dict[str, Any]] = None,
    ) -> bool:
        """Delete a row by primary key and optional partition key."""
        primary_key = _validate_key_object(primary_key, "primary_key")
        partition_key = _validate_key_object(
            partition_key,
            "partition_key",
            allow_none=True,
        )
        try:
            self._table(table_name).delete(primary_key=primary_key, partition_key=partition_key)
            return True
        except Exception as error:
            raise ValueError(
                f"Failed to delete row by primary key from '{table_name}': {str(error)}"
            )

    async def vector_search(
        self,
        table_name: str,
        vector: Any,
        vector_field: str = "vector",
        limit: int = 10,
        output_fields: Optional[list[str]] = None,
        filter_expr: Optional[str] = None,
        params: Optional[dict[str, Any]] = None,
        offset: Optional[int] = None,
        vector_type: str = "FLOAT",
    ) -> HttpResponse:
        """Perform topK vector search on a table."""
        request = VectorTopkSearchRequest(
            vector_field=vector_field,
            vector=_build_vector(vector, vector_type),
            limit=limit,
            offset=offset,
            filter=filter_expr,
            config=_build_vector_search_config(params),
            advanced_options=_build_advanced_options(params),
        )
        try:
            return self._table(table_name).vector_search(request=request, projections=output_fields)
        except Exception as error:
            raise ValueError(f"Failed to perform vector search on '{table_name}': {str(error)}")

    async def vector_range_search(
        self,
        table_name: str,
        vector: Any,
        distance_near: float,
        distance_far: float,
        vector_field: str = "vector",
        limit: int = 10,
        output_fields: Optional[list[str]] = None,
        filter_expr: Optional[str] = None,
        params: Optional[dict[str, Any]] = None,
        offset: Optional[int] = None,
        vector_type: str = "FLOAT",
    ) -> HttpResponse:
        """Perform vector range search on a table."""
        request = VectorRangeSearchRequest(
            vector_field=vector_field,
            vector=_build_vector(vector, vector_type),
            distance_range=(distance_near, distance_far),
            limit=limit,
            offset=offset,
            filter=filter_expr,
            config=_build_vector_search_config(params),
            advanced_options=_build_advanced_options(params),
        )
        try:
            return self._table(table_name).vector_search(request=request, projections=output_fields)
        except Exception as error:
            raise ValueError(
                f"Failed to perform vector range search on '{table_name}': {str(error)}"
            )

    async def fulltext_search(
        self,
        table_name: str,
        index_name: str,
        search_text: str,
        limit: int = 10,
        output_fields: Optional[list[str]] = None,
        filter_expr: Optional[str] = None,
    ) -> HttpResponse:
        """Perform BM25 full text search on an inverted index."""
        request = BM25SearchRequest(
            index_name=index_name,
            search_text=search_text,
            limit=limit,
            filter=filter_expr,
        )
        try:
            return self._table(table_name).bm25_search(request=request, projections=output_fields)
        except Exception as error:
            raise ValueError(f"Failed to perform full text search on '{table_name}': {str(error)}")

    async def hybrid_search(
        self,
        table_name: str,
        vector: Any,
        index_name: str,
        search_text: str,
        vector_field: str = "vector",
        limit: int = 10,
        output_fields: Optional[list[str]] = None,
        filter_expr: Optional[str] = None,
        vector_weight: float = 0.5,
        bm25_weight: float = 0.5,
        params: Optional[dict[str, Any]] = None,
        vector_type: str = "FLOAT",
    ) -> HttpResponse:
        """Perform hybrid vector and BM25 search on a table."""
        vector_request = VectorTopkSearchRequest(
            vector_field=vector_field,
            vector=_build_vector(vector, vector_type),
            limit=None,
            config=_build_vector_search_config(params),
        )
        bm25_request = BM25SearchRequest(index_name=index_name, search_text=search_text)
        request = HybridSearchRequest(
            vector_request=vector_request,
            bm25_request=bm25_request,
            vector_weight=vector_weight,
            bm25_weight=bm25_weight,
            limit=limit,
            filter=filter_expr,
            advanced_options=_build_advanced_options(params),
        )
        try:
            return self._table(table_name).hybrid_search(request=request, projections=output_fields)
        except Exception as error:
            raise ValueError(f"Failed to perform hybrid search on '{table_name}': {str(error)}")


class MochowContext:
    """Context object stored in the FastMCP lifespan."""

    def __init__(self, connector: MochowConnector):
        """Store the request-scoped Mochow connector."""
        self.connector = connector


@asynccontextmanager
async def server_lifespan(server: FastMCP) -> AsyncIterator[MochowContext]:
    """Create the Mochow connector used by MCP tool handlers."""
    config = server.config
    connector = MochowConnector(
        endpoint=config.get("endpoint", "http://localhost:8287"),
        api_key=config.get("api_key"),
        user=config.get("user", "root"),
    )
    yield MochowContext(connector)


mcp = FastMCP("Mochow", lifespan=server_lifespan)


def _connector(ctx: Context) -> MochowConnector:
    """Read the Mochow connector from the FastMCP request context."""
    return ctx.request_context.lifespan_context.connector


@mcp.tool()
async def list_databases(ctx: Context = None) -> str:
    """List all databases in the Mochow instance."""
    databases = await _connector(ctx).list_databases()
    return f"Databases in Mochow instance:\n{', '.join(databases)}"


@mcp.tool()
async def create_database(database_name: str, ctx: Context = None) -> str:
    """Create a database in the Mochow instance."""
    await _connector(ctx).create_database(database_name)
    return f"Created a database named '{database_name}' in Mochow instance."


@mcp.tool()
async def use_database(database_name: str, ctx: Context = None) -> str:
    """Switch to a different database."""
    await _connector(ctx).use_database(database_name)
    return f"Switched to database '{database_name}' successfully."


@mcp.tool()
async def list_tables(ctx: Context = None) -> str:
    """List all tables in the current database."""
    tables = await _connector(ctx).list_tables()
    return f"Tables in database:\n{', '.join(tables)}"


@mcp.tool()
async def create_table(
    table_name: str,
    fields: list[dict[str, Any]],
    indexes: Optional[list[dict[str, Any]]] = None,
    replication: int = 1,
    partition_num: int = 1,
    partition_type: str = "HASH",
    enable_dynamic_field: bool = False,
    description: Optional[str] = None,
    ttl: int = 0,
    ctx: Context = None,
) -> str:
    """
    Create a table with structured fields and optional indexes.

    Field entries accept snake_case or camelCase keys such as field_name,
    field_type, primary_key, partition_key, not_null, and dimension. Primary key
    and partition key fields default to not_null when not_null is omitted;
    explicit not_null false is rejected for primary keys and partition keys.
    Index entries accept index_name, index_type, field_name or fields, metric_type,
    and params. Text/BM25 search uses index_type INVERTED; BM25 and FULLTEXT are
    accepted as aliases for INVERTED when creating table schema indexes. Fields
    used by INVERTED indexes must use field_type TEXT, TEXT_GBK, or TEXT_GB18030.
    """
    await _connector(ctx).create_table(
        table_name=table_name,
        fields=fields,
        indexes=indexes,
        replication=replication,
        partition_num=partition_num,
        partition_type=partition_type,
        enable_dynamic_field=enable_dynamic_field,
        description=description,
        ttl=ttl,
    )
    return f"Created table '{table_name}' successfully."


@mcp.tool()
async def describe_table(table_name: str, ctx: Context = None) -> str:
    """Describe table details in the Mochow instance."""
    details = await _connector(ctx).describe_table_info(table_name)
    return f"Table details named '{table_name}' in Mochow instance:\n{str(details)}"


@mcp.tool()
async def stats_table(table_name: str, ctx: Context = None) -> str:
    """Get table statistics in the Mochow instance."""
    stats = await _connector(ctx).get_table_statistics(table_name)
    output = f"Table statistics named '{table_name}' in Mochow instance:\n"
    output += f"TotalRowCount: {str(stats.row_count)}\n"
    output += f"MemorySizeInByte: {str(stats.memory_size_in_byte)}\n"
    output += f"DiskSizeInByte: {str(stats.disk_size_in_byte)}\n"
    return output


@mcp.tool()
async def create_vector_index(
    table_name: str,
    index_name: str,
    field_name: str,
    index_type: str = "HNSW",
    metric_type: str = "L2",
    params: Optional[dict[str, Any]] = None,
    auto_build: bool = False,
    auto_build_policy: Optional[dict[str, Any]] = None,
    ctx: Context = None,
) -> str:
    """
    Create a vector index on a vector field.

    Supported index types are FLAT, HNSW, HNSWPQ, HNSWSQ, PUCK, IVF, IVFSQ,
    DISKANN, and SPARSE_OPTIMIZED_FLAT. When auto_build is true without
    auto_build_policy, the MCP server creates the index first and then starts
    rebuild_vector_index. Provide auto_build_policy to use Mochow's native
    automatic build strategy. Do not create multiple vector indexes on the same
    field; use another vector field or a separate temporary table when testing
    create/drop lifecycle.
    """
    await _connector(ctx).create_vector_index(
        table_name=table_name,
        index_name=index_name,
        field_name=field_name,
        index_type=index_type,
        metric_type=metric_type,
        params=params,
        auto_build=auto_build,
        auto_build_policy=auto_build_policy,
    )
    if auto_build_policy is not None:
        return f"Vector index '{index_name}' created successfully with auto build policy."
    if auto_build:
        return f"Vector index '{index_name}' created successfully and rebuild was initiated."
    return f"Vector index '{index_name}' created successfully."


@mcp.tool()
async def create_scalar_index(
    table_name: str,
    index_name: str,
    field_name: Optional[str] = None,
    fields: Optional[list[str]] = None,
    index_type: str = "SECONDARY",
    ctx: Context = None,
) -> str:
    """Create a SECONDARY or FILTERING scalar index.

    SECONDARY index fields must be declared with not_null true when creating the
    table; Mochow rejects nullable secondary index keys.
    """
    await _connector(ctx).create_scalar_index(
        table_name=table_name,
        index_name=index_name,
        field_name=field_name,
        fields=fields,
        index_type=index_type,
    )
    return f"Scalar index '{index_name}' created successfully."


@mcp.tool()
async def describe_index(table_name: str, index_name: str, ctx: Context = None) -> str:
    """Describe index details in the Mochow instance."""
    details = await _connector(ctx).describe_index_info(table_name, index_name)
    return (
        f"Index details named '{index_name}' for table named '{table_name}' "
        f"in Mochow instance:\n{str(details)}"
    )


@mcp.tool()
async def rebuild_vector_index(table_name: str, index_name: str, ctx: Context = None) -> str:
    """Rebuild a vector index in the Mochow instance."""
    await _connector(ctx).rebuild_vector_index(table_name, index_name)
    return f"Initiate the rebuild of vector index '{index_name}' successfully."


@mcp.tool()
async def drop_vector_index(table_name: str, index_name: str, ctx: Context = None) -> str:
    """Drop a vector index in the Mochow instance."""
    await _connector(ctx).drop_vector_index(table_name, index_name)
    return f"Drop the vector index '{index_name}' successfully."


@mcp.tool()
async def upsert_rows(
    table_name: str,
    rows: list[dict[str, Any]],
    vector_fields: Optional[dict[str, str]] = None,
    ctx: Context = None,
) -> str:
    """Upsert rows into a Mochow table."""
    await _connector(ctx).upsert_rows(table_name, rows, vector_fields)
    return f"Upserted {len(rows)} rows into table '{table_name}' successfully."


@mcp.tool()
async def update_rows(
    table_name: str,
    updates: list[dict[str, Any]],
    vector_fields: Optional[dict[str, str]] = None,
    ctx: Context = None,
) -> str:
    """
    Update existing rows by primary key.

    Each update item accepts primary_key, optional partition_key, and update_fields.
    Use vector_fields when update_fields contains vector values.
    """
    updated_count = await _connector(ctx).update_rows(table_name, updates, vector_fields)
    return f"Updated {updated_count} rows in table '{table_name}' successfully."


@mcp.tool()
async def query_rows(
    table_name: str,
    primary_key: dict[str, Any],
    partition_key: Optional[dict[str, Any]] = None,
    output_fields: Optional[list[str]] = None,
    retrieve_vector: bool = False,
    read_consistency: str = "EVENTUAL",
    ctx: Context = None,
) -> str:
    """Query rows by primary key."""
    result = await _connector(ctx).query_rows(
        table_name=table_name,
        primary_key=primary_key,
        partition_key=partition_key,
        output_fields=output_fields,
        retrieve_vector=retrieve_vector,
        read_consistency=read_consistency,
    )
    return _format_rows_response(f"Query rows results for '{table_name}':", result)


@mcp.tool()
async def batch_query_rows(
    table_name: str,
    keys: list[dict[str, Any]],
    output_fields: Optional[list[str]] = None,
    retrieve_vector: bool = False,
    read_consistency: str = "EVENTUAL",
    ctx: Context = None,
) -> str:
    """
    Batch query rows by primary keys.

    keys must be a list of objects shaped like
    {"primary_key": {"id": "row_1"}} or
    {"primary_key": {"id": "row_1"}, "partition_key": {"tenant": "t1"}}.
    Do not pass raw primary-key dictionaries such as {"id": "row_1"}.
    """
    result = await _connector(ctx).batch_query_rows(
        table_name=table_name,
        keys=keys,
        output_fields=output_fields,
        retrieve_vector=retrieve_vector,
        read_consistency=read_consistency,
    )
    return _format_rows_response(f"Batch query rows results for '{table_name}':", result)


@mcp.tool()
async def select_table_rows(
    table_name: str,
    filter_expr: Optional[str] = None,
    limit: int = 10,
    output_fields: Optional[list[str]] = None,
    read_consistency: str = "EVENTUAL",
    ctx: Context = None,
) -> str:
    """Select rows with an optional filter expression.

    String literals in Mochow filter expressions must use single quotes, for
    example id = 'row_1' or category = 'book'.
    """
    result = await _connector(ctx).select_rows(
        table_name=table_name,
        filter_expr=filter_expr,
        limit=limit,
        output_fields=output_fields,
        read_consistency=read_consistency,
    )
    return _format_rows_response(f"Select rows results for '{table_name}':", result)


@mcp.tool()
async def delete_table_rows(table_name: str, filter_expr: str, ctx: Context = None) -> str:
    """Delete rows with a filter expression.

    String literals in Mochow filter expressions must use single quotes, for
    example id = 'row_1' or category = 'book'.
    """
    await _connector(ctx).delete_rows(table_name, filter_expr)
    return f"Delete rows with filter expression '{filter_expr}' successfully."


@mcp.tool()
async def delete_rows_by_key(
    table_name: str,
    primary_key: dict[str, Any],
    partition_key: Optional[dict[str, Any]] = None,
    ctx: Context = None,
) -> str:
    """Delete a row by primary key in the Mochow instance."""
    await _connector(ctx).delete_rows_by_key(table_name, primary_key, partition_key)
    return f"Deleted row by primary key from table '{table_name}' successfully."


@mcp.tool()
async def vector_search(
    table_name: str,
    vector: Any,
    vector_field: str = "vector",
    filter_expr: Optional[str] = None,
    limit: int = 10,
    output_fields: Optional[list[str]] = None,
    params: Optional[dict[str, Any]] = None,
    offset: Optional[int] = None,
    vector_type: str = "FLOAT",
    ctx: Context = None,
) -> str:
    """Perform topK vector similarity search."""
    result = await _connector(ctx).vector_search(
        table_name=table_name,
        vector=vector,
        vector_field=vector_field,
        limit=limit,
        output_fields=output_fields,
        filter_expr=filter_expr,
        params=params,
        offset=offset,
        vector_type=vector_type,
    )
    return _format_rows_response(f"Vector search results for '{table_name}':", result)


@mcp.tool()
async def vector_range_search(
    table_name: str,
    vector: Any,
    distance_near: float,
    distance_far: float,
    vector_field: str = "vector",
    filter_expr: Optional[str] = None,
    limit: int = 10,
    output_fields: Optional[list[str]] = None,
    params: Optional[dict[str, Any]] = None,
    offset: Optional[int] = None,
    vector_type: str = "FLOAT",
    ctx: Context = None,
) -> str:
    """Perform vector range search by distance boundaries."""
    result = await _connector(ctx).vector_range_search(
        table_name=table_name,
        vector=vector,
        distance_near=distance_near,
        distance_far=distance_far,
        vector_field=vector_field,
        limit=limit,
        output_fields=output_fields,
        filter_expr=filter_expr,
        params=params,
        offset=offset,
        vector_type=vector_type,
    )
    return _format_rows_response(f"Vector range search results for '{table_name}':", result)


@mcp.tool()
async def fulltext_search(
    table_name: str,
    index_name: str,
    search_text: str,
    filter_expr: Optional[str] = None,
    limit: int = 10,
    output_fields: Optional[list[str]] = None,
    ctx: Context = None,
) -> str:
    """Perform BM25 full text search."""
    result = await _connector(ctx).fulltext_search(
        table_name=table_name,
        index_name=index_name,
        search_text=search_text,
        limit=limit,
        output_fields=output_fields,
        filter_expr=filter_expr,
    )
    return _format_rows_response(f"Full text search results for '{table_name}':", result)


@mcp.tool()
async def hybrid_search(
    table_name: str,
    vector: Any,
    index_name: str,
    search_text: str,
    vector_field: str = "vector",
    filter_expr: Optional[str] = None,
    limit: int = 10,
    output_fields: Optional[list[str]] = None,
    vector_weight: float = 0.5,
    bm25_weight: float = 0.5,
    params: Optional[dict[str, Any]] = None,
    vector_type: str = "FLOAT",
    ctx: Context = None,
) -> str:
    """Perform hybrid vector and BM25 search."""
    result = await _connector(ctx).hybrid_search(
        table_name=table_name,
        vector=vector,
        index_name=index_name,
        search_text=search_text,
        vector_field=vector_field,
        limit=limit,
        output_fields=output_fields,
        filter_expr=filter_expr,
        vector_weight=vector_weight,
        bm25_weight=bm25_weight,
        params=params,
        vector_type=vector_type,
    )
    return _format_rows_response(f"Hybrid search results for '{table_name}':", result)


def parse_arguments():
    """Parse arguments from command line."""
    parser = argparse.ArgumentParser(description="Mochow MCP Server")
    parser.add_argument("--endpoint", type=str, default="http://127.0.0.1:8287", help="Mochow server endpoint")
    parser.add_argument("--user", type=str, default="root", help="Mochow authentication user")
    parser.add_argument("--api-key", type=str, default="mochow", help="Mochow authentication api key")
    parser.add_argument(
        "--transport",
        type=str,
        choices=["stdio", "sse"],
        default="stdio",
        help="MCP transport to use",
    )
    parser.add_argument("--host", type=str, default=None, help="Host for SSE transport")
    parser.add_argument("--port", type=int, default=None, help="Port for SSE transport")
    parser.add_argument("--sse-path", type=str, default=None, help="SSE endpoint path")
    parser.add_argument("--message-path", type=str, default=None, help="SSE message endpoint path")
    parser.add_argument("--log-level", type=str, default=None, help="Uvicorn log level for SSE transport")
    return parser.parse_args()


def _configure_runtime(args: argparse.Namespace) -> str:
    """Apply CLI and environment runtime configuration."""
    transport = _env_or_default("MOCHOW_MCP_TRANSPORT", args.transport).lower()
    if transport not in {"stdio", "sse"}:
        raise ValueError("MOCHOW_MCP_TRANSPORT must be stdio or sse")

    mcp.config = {
        "endpoint": _env_or_default("MOCHOW_ENDPOINT", args.endpoint),
        "user": _env_or_default("MOCHOW_USER", args.user),
        "api_key": _env_or_default("MOCHOW_API_KEY", args.api_key),
    }

    host = _env_or_none("MOCHOW_MCP_HOST") or args.host
    if host is not None:
        mcp.settings.host = host

    port = _optional_int(_env_or_none("MOCHOW_MCP_PORT"), "MOCHOW_MCP_PORT")
    if port is None:
        port = _optional_int(args.port, "--port")
    if port is not None:
        mcp.settings.port = port

    sse_path = _env_or_none("MOCHOW_MCP_SSE_PATH") or args.sse_path
    if sse_path is not None:
        mcp.settings.sse_path = sse_path

    message_path = _env_or_none("MOCHOW_MCP_MESSAGE_PATH") or args.message_path
    if message_path is not None:
        mcp.settings.message_path = message_path

    log_level = _env_or_none("MOCHOW_MCP_LOG_LEVEL") or args.log_level
    if log_level is not None:
        mcp.settings.log_level = log_level.upper()

    return transport


def main() -> None:
    """Run the Mochow MCP server."""
    load_dotenv()
    args = parse_arguments()
    transport = _configure_runtime(args)
    mcp.run(transport)


if __name__ == "__main__":
    main()
