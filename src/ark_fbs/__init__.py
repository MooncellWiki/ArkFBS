from importlib.metadata import PackageNotFoundError, version

from ._ark_fbs import Error, JsonParseError, Options, Schema, SchemaError, VerifyError

try:
    __version__ = version("ark-fbs")
except PackageNotFoundError:  # pragma: no cover - source checkout without metadata
    __version__ = "0.0.0"

__all__ = [
    "Error",
    "JsonParseError",
    "Options",
    "Schema",
    "SchemaError",
    "VerifyError",
    "__version__",
]
