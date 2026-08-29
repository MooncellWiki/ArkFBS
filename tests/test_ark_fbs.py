import base64
import hashlib
import json

import pytest

import ark_fbs

BASIC_FBS = """
namespace t;
table Inner { name:string; vals:[int]; }
table A { x:int; y:int; inner:Inner; s:string; }
root_type A;
"""
BASIC_JSON = {"x": 1, "y": 2, "inner": {"name": "hi", "vals": [1, 2, 3]}, "s": "abc"}

# Deterministic "random" garbage so the suite never flakes.
GARBAGE_64 = (hashlib.sha256(b"ark-fbs").digest() * 2)[:64]


@pytest.fixture
def schema():
    return ark_fbs.Schema.from_fbs_text(BASIC_FBS)


@pytest.fixture
def buf(schema):
    return schema.json_to_binary(json.dumps(BASIC_JSON))


# --- basics -----------------------------------------------------------------


def test_roundtrip(schema, buf):
    assert json.loads(schema.binary_to_json(buf)) == BASIC_JSON


def test_version_and_all():
    assert isinstance(ark_fbs.__version__, str)
    for name in ark_fbs.__all__:
        assert hasattr(ark_fbs, name)


def test_exception_hierarchy():
    assert issubclass(ark_fbs.Error, ValueError)
    for exc in (ark_fbs.SchemaError, ark_fbs.JsonParseError, ark_fbs.VerifyError):
        assert issubclass(exc, ark_fbs.Error)


def test_root_type_and_file_identifier_properties(schema):
    assert schema.root_type == "A"
    assert schema.file_identifier == ""
    s = ark_fbs.Schema.from_fbs_text(BASIC_FBS, root_type_override="Inner")
    assert s.root_type == "Inner"
    s = ark_fbs.Schema.from_fbs_text(
        'namespace t; table A { x:int; } root_type A; file_identifier "ABCD";'
    )
    assert s.file_identifier == "ABCD"


# --- binary_to_json must never crash ----------------------------------------


def test_mismatched_schema_raises_verify_error(buf):
    old = ark_fbs.Schema.from_fbs_text(
        "namespace t; table Inner { name:string; } "
        "table A { x:int; y:int; inner:string; s:[Inner]; } root_type A;"
    )
    with pytest.raises(ark_fbs.VerifyError, match="root type 'A'"):
        old.binary_to_json(buf)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\x01\x02",
        b"\x00\x00\x00\x00",
        b"\xff\xff\xff\x7f" + b"\x00" * 16,
        GARBAGE_64,
    ],
    ids=["empty", "two-bytes", "zero-root", "root-out-of-range", "garbage"],
)
def test_garbage_input_raises_verify_error(schema, data):
    with pytest.raises(ark_fbs.VerifyError):
        schema.binary_to_json(data)


def test_corrupted_buffer_raises_verify_error(schema, buf):
    with pytest.raises(ark_fbs.VerifyError):
        schema.binary_to_json(b"\xff\xff\xff\x7f" + buf[4:])
    for n in (4, 8, 12, len(buf) // 2):
        with pytest.raises(ark_fbs.VerifyError):
            schema.binary_to_json(buf[:n])


def test_union_with_invalid_type_tag():
    s = ark_fbs.Schema.from_fbs_text(
        "namespace t; table B { b:int; } table C { c:string; } union U { B, C } table A { u:U; } root_type A;"
    )
    good = s.json_to_binary('{"u_type":"C","u":{"c":"hi"}}')
    assert json.loads(s.binary_to_json(good)) == {"u_type": "C", "u": {"c": "hi"}}
    with pytest.raises(ark_fbs.VerifyError):
        s.binary_to_json(good.replace(b"\x02", b"\x03", 1))


def test_verify_can_be_disabled_for_trusted_input(schema, buf):
    assert json.loads(schema.binary_to_json(buf, verify=False)) == BASIC_JSON


def test_max_tables_and_max_depth_limits():
    s = ark_fbs.Schema.from_fbs_text(
        "namespace t; table Item {} table Root { items:[Item]; a:Root; } root_type Root;"
    )
    many = s.json_to_binary('{"items":[' + ",".join(["{}"] * 100) + "]}")
    s.binary_to_json(many)
    with pytest.raises(ark_fbs.VerifyError):
        s.binary_to_json(many, max_tables=10)
    s.binary_to_json(many, max_tables=101)

    deep = s.json_to_binary('{"a":{"a":{"a":{"a":{}}}}}')
    s.binary_to_json(deep)
    with pytest.raises(ark_fbs.VerifyError):
        s.binary_to_json(deep, max_depth=2)


def test_binary_to_json_accepts_buffer_protocol(schema, buf):
    for view in (bytearray(buf), memoryview(buf)):
        assert json.loads(schema.binary_to_json(view)) == BASIC_JSON
    with pytest.raises(TypeError):
        schema.binary_to_json("not bytes")


# --- file_identifier / size_prefixed ----------------------------------------


def test_file_identifier_is_checked():
    fbs = 'namespace t; table A { x:int; } root_type A; file_identifier "ABCD";'
    with_id = ark_fbs.Schema.from_fbs_text(fbs)
    without_id = ark_fbs.Schema.from_fbs_text(
        "namespace t; table A { x:int; } root_type A;"
    )
    b = with_id.json_to_binary('{"x":1}')
    assert b[4:8] == b"ABCD"
    assert json.loads(with_id.binary_to_json(b)) == {"x": 1}
    with pytest.raises(ark_fbs.VerifyError, match="file_identifier"):
        with_id.binary_to_json(without_id.json_to_binary('{"x":1}'))


def test_size_prefixed_roundtrip_and_mismatch():
    plain = ark_fbs.Schema.from_fbs_text(BASIC_FBS)
    sp = ark_fbs.Schema.from_fbs_text(
        BASIC_FBS, options=ark_fbs.Options(size_prefixed=True)
    )
    b_sp = sp.json_to_binary(json.dumps(BASIC_JSON))
    b_plain = plain.json_to_binary(json.dumps(BASIC_JSON))
    assert len(b_sp) == int.from_bytes(b_sp[:4], "little") + 4
    assert json.loads(sp.binary_to_json(b_sp)) == BASIC_JSON
    with pytest.raises(ark_fbs.VerifyError):
        plain.binary_to_json(b_sp)
    with pytest.raises(ark_fbs.VerifyError, match="size prefix"):
        sp.binary_to_json(b_plain)


# --- schema construction ----------------------------------------------------


def test_schema_parse_error():
    with pytest.raises(ark_fbs.SchemaError):
        ark_fbs.Schema.from_fbs_text("table A { x:int }")


def test_unknown_root_override():
    with pytest.raises(ark_fbs.SchemaError, match="unknown root type"):
        ark_fbs.Schema.from_fbs_text(BASIC_FBS, root_type_override="Nope")


def test_struct_root_override_is_rejected():
    with pytest.raises(ark_fbs.SchemaError, match="struct"):
        ark_fbs.Schema.from_fbs_text(
            "namespace t; struct P { x:int; }", root_type_override="P"
        )


def test_no_root_type():
    s = ark_fbs.Schema.from_fbs_text("namespace t; table A { x:int; }")
    assert s.root_type == ""
    with pytest.raises(ark_fbs.SchemaError, match="no root type"):
        s.json_to_binary("{}")
    with pytest.raises(ark_fbs.SchemaError, match="no root type"):
        s.binary_to_json(b"\x00" * 8)


def test_from_fbs_file(tmp_path):
    inc = tmp_path / "inc"
    inc.mkdir()
    (inc / "inner.fbs").write_text("namespace t; table Inner { name:string; }")
    main = tmp_path / "main.fbs"
    main.write_text(
        'include "inner.fbs"; namespace t; table A { inner:Inner; } root_type A;'
    )
    s = ark_fbs.Schema.from_fbs_file(str(main), include_paths=[str(inc)])
    assert json.loads(s.binary_to_json(s.json_to_binary('{"inner":{"name":"n"}}'))) == {
        "inner": {"name": "n"}
    }

    with pytest.raises(FileNotFoundError):
        ark_fbs.Schema.from_fbs_file(str(tmp_path / "missing.fbs"))
    with pytest.raises(IsADirectoryError):
        ark_fbs.Schema.from_fbs_file(str(inc))


def test_bfbs_roundtrip():
    for opts in (ark_fbs.Options(), ark_fbs.Options(size_prefixed=True)):
        s = ark_fbs.Schema.from_fbs_text(BASIC_FBS, options=opts)
        s2 = ark_fbs.Schema.from_bfbs(s.serialize_schema_bfbs(), options=opts)
        assert s2.root_type == "A"
        b = s.json_to_binary(json.dumps(BASIC_JSON))
        assert json.loads(s2.binary_to_json(b)) == BASIC_JSON
        # Re-serialised bfbs is not guaranteed byte-identical, but must still load.
        s3 = ark_fbs.Schema.from_bfbs(s2.serialize_schema_bfbs(), options=opts)
        assert json.loads(s3.binary_to_json(b)) == BASIC_JSON
    s4 = ark_fbs.Schema.from_bfbs(
        bytearray(s.serialize_schema_bfbs()), root_type_override="Inner"
    )
    assert s4.root_type == "Inner"


@pytest.mark.parametrize("data", [b"", b"garbage", GARBAGE_64])
def test_bfbs_garbage_raises_schema_error(data):
    with pytest.raises(ark_fbs.SchemaError):
        ark_fbs.Schema.from_bfbs(data)


# --- json_to_binary ---------------------------------------------------------


def test_bad_json_raises_and_state_recovers(schema):
    with pytest.raises(ark_fbs.JsonParseError):
        schema.json_to_binary('{"x": "notint"}')
    with pytest.raises(ark_fbs.JsonParseError):
        schema.json_to_binary("[1,2,3]")
    with pytest.raises(ark_fbs.JsonParseError):
        schema.json_to_binary('{"x":1} {"x":2}')
    assert json.loads(schema.binary_to_json(schema.json_to_binary('{"x":5}')))["x"] == 5


def test_embedded_nul_is_rejected(schema):
    with pytest.raises(ark_fbs.JsonParseError, match="NUL"):
        schema.json_to_binary('{"x":1}\x00{"x":2}')


def test_deeply_nested_json_is_rejected():
    s = ark_fbs.Schema.from_fbs_text("namespace t; table A { a:A; } root_type A;")
    with pytest.raises(ark_fbs.JsonParseError, match="depth"):
        s.json_to_binary('{"a":' * 1000 + "{}" + "}" * 1000)


# --- fork-specific table conventions ----------------------------------------


def mapdata_fbs(size_type="int", elem_type="ushort"):
    return (
        f"namespace t; table hg__internal__MapData {{ column_size:{size_type}; "
        f"row_size:{size_type}; map_data:[{elem_type}]; }} "
        "table A { m:hg__internal__MapData; } root_type A;"
    )


# Field names, order and element type as declared by
# OpenArknightsFBS/FBS/prts___levels.fbs (the game's C# `short[]`).
REAL_MAPDATA_FBS = (
    "namespace t; table hg__internal__MapData { row_size:int; column_size:int; matrix_data:[short]; } "
    "table A { m:hg__internal__MapData; } root_type A;"
)

INT_TYPES = ["byte", "ubyte", "short", "ushort", "int", "uint", "long", "ulong"]
INT_EXTREMES = {
    "byte": (-128, 127),
    "ubyte": (0, 255),
    "short": (-32768, 32767),
    "ushort": (0, 65535),
    "int": (-(2**31), 2**31 - 1),
    "uint": (0, 2**32 - 1),
    "long": (-(2**63), 2**63 - 1),
    "ulong": (0, 2**64 - 1),
}


@pytest.mark.parametrize("elem_type", INT_TYPES)
@pytest.mark.parametrize("size_type", ["int", "ushort", "long"])
def test_mapdata_renders_matrix(size_type, elem_type):
    s = ark_fbs.Schema.from_fbs_text(mapdata_fbs(size_type, elem_type))
    b = s.json_to_binary(
        '{"m":{"column_size":2,"row_size":3,"map_data":[1,2,3,4,5,6]}}'
    )
    assert json.loads(s.binary_to_json(b)) == {"m": [[1, 2, 3], [4, 5, 6]]}


def test_mapdata_accepts_real_prts_levels_schema():
    # Regression: 0.2.0 only accepted `[ushort]` and rejected every real level
    # file with "map_data must be a [ushort] vector".
    s = ark_fbs.Schema.from_fbs_text(REAL_MAPDATA_FBS)
    b = s.json_to_binary(
        '{"m":{"row_size":2,"column_size":3,"matrix_data":[1,2,3,4,5,6]}}'
    )
    assert json.loads(s.binary_to_json(b)) == {"m": [[1, 2, 3], [4, 5, 6]]}


@pytest.mark.parametrize("elem_type", INT_TYPES)
def test_mapdata_elements_use_schema_width_and_sign(elem_type):
    lo, hi = INT_EXTREMES[elem_type]
    s = ark_fbs.Schema.from_fbs_text(mapdata_fbs("int", elem_type))
    b = s.json_to_binary(
        f'{{"m":{{"column_size":2,"row_size":2,"map_data":[{lo},{hi},0,1]}}}}'
    )
    assert json.loads(s.binary_to_json(b)) == {"m": [[lo, hi], [0, 1]]}


def test_mapdata_inconsistent_sizes_raise():
    s = ark_fbs.Schema.from_fbs_text(mapdata_fbs())
    with pytest.raises(ark_fbs.VerifyError, match="map_data"):
        s.binary_to_json(s.json_to_binary('{"m":{"column_size":2,"row_size":2}}'))
    with pytest.raises(ark_fbs.VerifyError, match="map_data"):
        s.binary_to_json(
            s.json_to_binary(
                '{"m":{"column_size":100000,"row_size":100000,"map_data":[1]}}'
            )
        )
    with pytest.raises(ark_fbs.VerifyError, match="negative"):
        s.binary_to_json(
            s.json_to_binary('{"m":{"column_size":-1,"row_size":1,"map_data":[1]}}')
        )


def test_mapdata_wrong_field_types_raise():
    s = ark_fbs.Schema.from_fbs_text(
        "namespace t; table hg__internal__MapData { column_size:string; row_size:int; map_data:[ushort]; } "
        "table A { m:hg__internal__MapData; } root_type A;"
    )
    with pytest.raises(ark_fbs.VerifyError, match="integers"):
        s.binary_to_json(
            s.json_to_binary('{"m":{"column_size":"x","row_size":1,"map_data":[1]}}')
        )


@pytest.mark.parametrize(
    ("map_data_decl", "map_data_json"),
    [("[float]", "[1.0]"), ("[string]", '["1"]'), ("int", "1")],
)
def test_mapdata_non_integer_map_data_raises(map_data_decl, map_data_json):
    s = ark_fbs.Schema.from_fbs_text(
        "namespace t; table hg__internal__MapData { column_size:int; row_size:int; "
        f"map_data:{map_data_decl}; }} "
        "table A { m:hg__internal__MapData; } root_type A;"
    )
    with pytest.raises(ark_fbs.VerifyError, match="vector of integers"):
        s.binary_to_json(
            s.json_to_binary(
                f'{{"m":{{"column_size":1,"row_size":1,"map_data":{map_data_json}}}}}'
            )
        )


JOBJECT_FBS = "namespace t; table hg__internal__JObject { bson:string; } table A { j:hg__internal__JObject; } root_type A;"


def test_jobject_decodes_bson():
    s = ark_fbs.Schema.from_fbs_text(JOBJECT_FBS)
    bson = b"\x0c\x00\x00\x00\x10a\x00\x01\x00\x00\x00\x00"  # {"a": 1}
    b = s.json_to_binary(json.dumps({"j": {"bson": base64.b64encode(bson).decode()}}))
    assert json.loads(s.binary_to_json(b)) == {"j": {"a": 1}}


def test_jobject_missing_or_invalid_payload():
    s = ark_fbs.Schema.from_fbs_text(JOBJECT_FBS)
    assert json.loads(s.binary_to_json(s.json_to_binary('{"j":{}}'))) == {"j": None}
    with pytest.raises(ark_fbs.VerifyError, match="BSON"):
        s.binary_to_json(s.json_to_binary('{"j":{"bson":"aGVsbG8="}}'))


def test_list_table_unwraps_first_field():
    s = ark_fbs.Schema.from_fbs_text(
        "namespace t; table list_X { items:[int]; } table A { l:list_X; } root_type A;"
    )
    assert json.loads(
        s.binary_to_json(s.json_to_binary('{"l":{"items":[1,2,3]}}'))
    ) == {"l": [1, 2, 3]}


def test_list_and_dict_tables_with_too_few_fields_raise():
    s = ark_fbs.Schema.from_fbs_text(
        "namespace t; table list_X {} table A { l:list_X; } root_type A;"
    )
    with pytest.raises(ark_fbs.VerifyError, match="list_"):
        s.binary_to_json(s.json_to_binary('{"l":{}}'))
    s = ark_fbs.Schema.from_fbs_text(
        "namespace t; table dict__X { key:string; } table A { d:dict__X; } root_type A;"
    )
    with pytest.raises(ark_fbs.VerifyError, match="dict__"):
        s.binary_to_json(s.json_to_binary('{"d":{"key":"k"}}'))
