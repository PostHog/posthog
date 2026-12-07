# Vendored protos

- `Flight.proto`: Apache Arrow Flight, from `format/Flight.proto` in [apache/arrow-rs](https://github.com/apache/arrow-rs) at tag `58.4.0`, the arrow version of the workspace. Apache License 2.0.
- `google/protobuf/timestamp.proto`: from [protocolbuffers/protobuf](https://github.com/protocolbuffers/protobuf) at `v28.3`, the protoc version CI installs. BSD 3-Clause License.

Both are unchanged copies. `build.rs` compiles them with this directory as the only include path, so the build needs no system protobuf includes.
