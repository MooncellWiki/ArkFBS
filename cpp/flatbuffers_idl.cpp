#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include <cerrno>
#include <cstdint>
#include <cstring>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

#include "flatbuffers/idl.h"
#include "flatbuffers/reflection.h"
#include "flatbuffers/reflection_generated.h"
#include "flatbuffers/util.h"
#include "flatbuffers/verifier.h"

namespace py = pybind11;

namespace {

// ---------------------------------------------------------------------------
// Exceptions. `Error` is registered as a subclass of ValueError so existing
// `except ValueError` call sites keep working.
// ---------------------------------------------------------------------------
struct Error : std::runtime_error {
  using std::runtime_error::runtime_error;
};
// Schema could not be loaded / parsed, or has no usable root type.
struct SchemaError : Error {
  using Error::Error;
};
// JSON text could not be parsed against the schema.
struct JsonParseError : Error {
  using Error::Error;
};
// Binary buffer failed verification or could not be rendered as JSON.
struct VerifyError : Error {
  using Error::Error;
};

struct Options {
  bool strict_json = true;
  bool natural_utf8 = true;
  bool defaults_json = true;
  bool size_prefixed = false;
  bool output_enum_identifiers = true;
};

flatbuffers::IDLOptions ToIdlOptions(const Options &o) {
  flatbuffers::IDLOptions opts;
  opts.strict_json = o.strict_json;
  opts.natural_utf8 = o.natural_utf8;
  opts.output_default_scalars_in_json = o.defaults_json;
  opts.size_prefixed = o.size_prefixed;
  opts.output_enum_identifiers = o.output_enum_identifiers;
  opts.lang_to_generate = flatbuffers::IDLOptions::kJson;
  return opts;
}

// Borrow a contiguous byte view from any object implementing the buffer
// protocol (bytes, bytearray, memoryview, numpy arrays, ...). No copy is made;
// the returned buffer_info keeps the underlying object alive while in scope.
py::buffer_info RequestContiguousBytes(const py::buffer &b) {
  py::buffer_info info = b.request();
  const bool contiguous =
      info.ndim == 0 ||
      (info.ndim == 1 && (info.size == 0 || info.strides[0] == info.itemsize));
  if (!contiguous) {
    throw py::type_error("expected a contiguous 1-D byte buffer");
  }
  return info;
}

// Thread-safety: a Schema instance is NOT safe for concurrent use from
// multiple threads. json_to_binary() reuses the parser's internal
// FlatBufferBuilder, so the GIL is deliberately held for the whole call.
class Schema {
 public:
  static Schema FromFbsFile(const std::string &schema_path,
                            const std::vector<std::string> &include_paths,
                            const Options &options,
                            const std::string &root_type_override) {
    std::string schema_text;
    errno = 0;
    if (!flatbuffers::LoadFile(schema_path.c_str(), /*binary=*/false,
                               &schema_text)) {
      if (errno == 0 && flatbuffers::DirExists(schema_path.c_str())) {
        errno = EISDIR;
      }
      if (errno != 0) {
        // Maps to FileNotFoundError / PermissionError / IsADirectoryError...
        PyErr_SetFromErrnoWithFilename(PyExc_OSError, schema_path.c_str());
        throw py::error_already_set();
      }
      throw SchemaError("could not load schema file: " + schema_path);
    }
    return FromFbsText(schema_text, include_paths, options, schema_path,
                       root_type_override);
  }

  static Schema FromFbsText(const std::string &schema_text,
                            const std::vector<std::string> &include_paths,
                            const Options &options,
                            const std::string &source_filename,
                            const std::string &root_type_override) {
    Schema s;
    s.parser_ = std::make_unique<flatbuffers::Parser>();
    s.parser_->opts = ToIdlOptions(options);

    // Parser expects a nullptr-terminated array of include directories.
    std::vector<const char *> c_includes;
    c_includes.reserve(include_paths.size() + 1);
    for (const auto &p : include_paths) c_includes.push_back(p.c_str());
    c_includes.push_back(nullptr);

    const char *filename =
        source_filename.empty() ? nullptr : source_filename.c_str();
    if (!s.parser_->Parse(schema_text.c_str(), c_includes.data(), filename)) {
      throw SchemaError(s.parser_->error_);
    }
    s.Finalize(root_type_override);
    return s;
  }

  static Schema FromBfbs(const py::buffer &bfbs, const Options &options,
                         const std::string &root_type_override) {
    Schema s;
    s.parser_ = std::make_unique<flatbuffers::Parser>();
    s.parser_->opts = ToIdlOptions(options);

    const py::buffer_info info = RequestContiguousBytes(bfbs);
    // Parser::Deserialize verifies the bfbs and copies everything it needs.
    if (!s.parser_->Deserialize(static_cast<const uint8_t *>(info.ptr),
                                static_cast<size_t>(info.size * info.itemsize))) {
      throw SchemaError("failed to deserialize bfbs schema");
    }
    s.Finalize(root_type_override);
    return s;
  }

  std::string binary_to_json(const py::buffer &data, bool verify,
                             uint32_t max_depth, uint32_t max_tables) const {
    EnsureReady();
    const py::buffer_info info = RequestContiguousBytes(data);
    const auto *buf = static_cast<const uint8_t *>(info.ptr);
    const auto size = static_cast<size_t>(info.size * info.itemsize);

    if (verify) VerifyBuffer(buf, size, max_depth, max_tables);

    std::string out;
    const char *err = flatbuffers::GenerateText(*parser_, buf, &out);
    if (err) throw VerifyError(std::string("GenerateText failed: ") + err);
    return out;
  }

  py::bytes json_to_binary(const std::string &json) {
    EnsureReady();
    // Parser::ParseJson takes a C string; refuse to silently truncate.
    if (std::strlen(json.c_str()) != json.size()) {
      throw JsonParseError("JSON text contains an embedded NUL byte");
    }
    parser_->builder_.Clear();
    if (!parser_->ParseJson(json.c_str())) {
      throw JsonParseError(parser_->error_);
    }
    return py::bytes(
        reinterpret_cast<const char *>(parser_->builder_.GetBufferPointer()),
        static_cast<py::ssize_t>(parser_->builder_.GetSize()));
  }

  py::bytes serialize_schema_bfbs() const {
    if (!parser_) throw SchemaError("schema is not initialized");
    return py::bytes(reinterpret_cast<const char *>(bfbs_.data()),
                     static_cast<py::ssize_t>(bfbs_.size()));
  }

  std::string root_type() const {
    return parser_ && parser_->root_struct_def_
               ? parser_->root_struct_def_->name
               : std::string();
  }

  std::string file_identifier() const {
    return parser_ ? parser_->file_identifier_ : std::string();
  }

 private:
  // Apply the root type override, validate the root, and cache the serialized
  // reflection schema that binary_to_json() verifies buffers against.
  void Finalize(const std::string &root_type_override) {
    if (!root_type_override.empty()) {
      if (!parser_->SetRootType(root_type_override.c_str())) {
        throw SchemaError("unknown root type: " + root_type_override);
      }
    }
    // The .fbs parser rejects `root_type SomeStruct;` itself, but
    // SetRootType() does not, and ParseJson() crashes on a struct root.
    if (parser_->root_struct_def_ && parser_->root_struct_def_->fixed) {
      throw SchemaError("root type must be a table, but '" +
                        parser_->root_struct_def_->name + "' is a struct");
    }

    // NOTE: Parser::Serialize() honours opts.size_prefixed, so the bfbs is
    // size-prefixed whenever the data buffers are.
    parser_->Serialize();
    bfbs_ = parser_->builder_.Release();
    const bool sp = parser_->opts.size_prefixed;
    flatbuffers::Verifier v(bfbs_.data(), bfbs_.size());
    const bool ok = sp ? reflection::VerifySizePrefixedSchemaBuffer(v)
                       : reflection::VerifySchemaBuffer(v);
    if (!ok) {
      throw SchemaError("internal error: serialized schema failed to verify");
    }
    reflection_ = sp ? reflection::GetSizePrefixedSchema(bfbs_.data())
                     : reflection::GetSchema(bfbs_.data());
  }

  void EnsureReady() const {
    if (!parser_) throw SchemaError("schema is not initialized");
    if (!parser_->root_struct_def_) {
      throw SchemaError(
          "no root type set (schema missing 'root_type' and no override "
          "provided)");
    }
  }

  void VerifyBuffer(const uint8_t *buf, size_t size, uint32_t max_depth,
                    uint32_t max_tables) const {
    const bool sp = parser_->opts.size_prefixed;

    // reflection::Verify() reads the root offset unconditionally, so the
    // minimum size must be checked before calling it.
    const size_t min_size = sizeof(flatbuffers::uoffset_t) * (sp ? 2 : 1);
    if (size < min_size) {
      throw VerifyError("buffer too small (" + std::to_string(size) +
                        " bytes) to be a FlatBuffer");
    }
    if (sp) {
      const auto prefixed = flatbuffers::ReadScalar<flatbuffers::uoffset_t>(buf);
      if (prefixed != size - sizeof(flatbuffers::uoffset_t)) {
        throw VerifyError(
            "size prefix (" + std::to_string(prefixed) +
            ") does not match buffer length (" + std::to_string(size) +
            "); is Options.size_prefixed set correctly?");
      }
    }
    const std::string &fid = parser_->file_identifier_;
    if (!fid.empty() &&
        !flatbuffers::BufferHasIdentifier(buf, fid.c_str(), sp)) {
      throw VerifyError("buffer does not carry the expected file_identifier '" +
                        fid + "'");
    }

    const reflection::Object *root = reflection_->root_table();
    const bool ok =
        sp ? flatbuffers::VerifySizePrefixed(*reflection_, *root, buf, size,
                                             max_depth, max_tables)
           : flatbuffers::Verify(*reflection_, *root, buf, size, max_depth,
                                 max_tables);
    if (!ok) {
      throw VerifyError("buffer (" + std::to_string(size) +
                        " bytes) failed verification against root type '" +
                        parser_->root_struct_def_->name +
                        "': schema mismatch, corrupt data, or max_depth/"
                        "max_tables exceeded");
    }
  }

  std::unique_ptr<flatbuffers::Parser> parser_;
  flatbuffers::DetachedBuffer bfbs_;
  const reflection::Schema *reflection_ = nullptr;  // points into bfbs_
};

}  // namespace

PYBIND11_MODULE(_ark_fbs, m) {
  m.doc() = "FlatBuffers schema parsing + JSON<->binary helpers (C++ Parser)";

  auto base = py::register_exception<Error>(m, "Error", PyExc_ValueError);
  py::register_exception<SchemaError>(m, "SchemaError", base);
  py::register_exception<JsonParseError>(m, "JsonParseError", base);
  py::register_exception<VerifyError>(m, "VerifyError", base);

  py::class_<Options>(m, "Options")
      .def(
          py::init([](bool strict_json, bool natural_utf8, bool defaults_json,
                      bool size_prefixed, bool output_enum_identifiers) {
            Options options;
            options.strict_json = strict_json;
            options.natural_utf8 = natural_utf8;
            options.defaults_json = defaults_json;
            options.size_prefixed = size_prefixed;
            options.output_enum_identifiers = output_enum_identifiers;
            return options;
          }),
          py::kw_only(),
          py::arg("strict_json") = true,
          py::arg("natural_utf8") = true,
          py::arg("defaults_json") = true,
          py::arg("size_prefixed") = false,
          py::arg("output_enum_identifiers") = true)
      .def_readwrite("strict_json", &Options::strict_json)
      .def_readwrite("natural_utf8", &Options::natural_utf8)
      .def_readwrite("defaults_json", &Options::defaults_json)
      .def_readwrite("size_prefixed", &Options::size_prefixed)
      .def_readwrite("output_enum_identifiers",
                     &Options::output_enum_identifiers);

  py::class_<Schema>(m, "Schema")
      .def_static(
          "from_fbs_file",
          &Schema::FromFbsFile,
          py::arg("schema_path"),
          py::arg("include_paths") = std::vector<std::string>{},
          py::arg("options") = Options{},
          py::arg("root_type_override") = std::string{})
      .def_static(
          "from_fbs_text",
          &Schema::FromFbsText,
          py::arg("schema_text"),
          py::arg("include_paths") = std::vector<std::string>{},
          py::arg("options") = Options{},
          py::arg("source_filename") = std::string{},
          py::arg("root_type_override") = std::string{})
      .def_static(
          "from_bfbs",
          &Schema::FromBfbs,
          py::arg("bfbs"),
          py::arg("options") = Options{},
          py::arg("root_type_override") = std::string{})
      .def("binary_to_json", &Schema::binary_to_json, py::arg("data"),
           py::kw_only(),
           py::arg("verify") = true,
           py::arg("max_depth") = 64,
           py::arg("max_tables") = 1000000)
      .def("json_to_binary", &Schema::json_to_binary, py::arg("json"))
      .def("serialize_schema_bfbs", &Schema::serialize_schema_bfbs)
      .def_property_readonly("root_type", &Schema::root_type)
      .def_property_readonly("file_identifier", &Schema::file_identifier);
}
