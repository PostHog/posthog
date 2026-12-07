// The Flight service is generated from the vendored `protos/Flight.proto` with the
// workspace's tonic-build, so the router shares tonic 0.12 with `common-grpc`.
// The `arrow-flight` crate would bring tonic 0.14 and prost 0.14 instead.
fn main() -> Result<(), Box<dyn std::error::Error>> {
    println!("cargo:rerun-if-changed=protos");
    tonic_build::configure()
        .build_server(true)
        .build_client(true)
        .compile_protos(&["protos/Flight.proto"], &["protos"])?;
    Ok(())
}
