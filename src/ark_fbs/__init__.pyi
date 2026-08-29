from __future__ import annotations

from typing import List, Union

__version__: str

_ReadableBuffer = Union[bytes, bytearray, memoryview]

class Error(ValueError):
    """Base class for all ark_fbs errors."""

class SchemaError(Error):
    """Schema could not be loaded/parsed, or has no usable root type."""

class JsonParseError(Error):
    """JSON text could not be parsed against the schema."""

class VerifyError(Error):
    """Binary buffer failed verification or could not be rendered as JSON."""

class Options:
    strict_json: bool
    natural_utf8: bool
    defaults_json: bool
    size_prefixed: bool
    output_enum_identifiers: bool

    def __init__(
        self,
        *,
        strict_json: bool = True,
        natural_utf8: bool = True,
        defaults_json: bool = True,
        size_prefixed: bool = False,
        output_enum_identifiers: bool = True,
    ) -> None: ...

class Schema:
    @staticmethod
    def from_fbs_file(
        schema_path: str,
        include_paths: List[str] = ...,
        options: Options = ...,
        root_type_override: str = ...,
    ) -> Schema: ...
    @staticmethod
    def from_fbs_text(
        schema_text: str,
        include_paths: List[str] = ...,
        options: Options = ...,
        source_filename: str = ...,
        root_type_override: str = ...,
    ) -> Schema: ...
    @staticmethod
    def from_bfbs(
        bfbs: _ReadableBuffer,
        options: Options = ...,
        root_type_override: str = ...,
    ) -> Schema: ...
    def binary_to_json(
        self,
        data: _ReadableBuffer,
        *,
        verify: bool = True,
        max_depth: int = 64,
        max_tables: int = 1_000_000,
    ) -> str: ...
    def json_to_binary(self, json: str) -> bytes: ...
    def serialize_schema_bfbs(self) -> bytes: ...
    @property
    def root_type(self) -> str: ...
    @property
    def file_identifier(self) -> str: ...
