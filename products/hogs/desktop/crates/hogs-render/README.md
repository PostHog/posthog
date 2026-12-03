# hogs-render

Copy this directory into your macOS project and add the path dependency below. It includes the script engine, workflow interpreter, fonts and marks supplied by the packages, and the patched GPUI family. Build with the Rust and Xcode toolchains used for GPUI.

```toml
[dependencies]
hogs-render = { path = "hogs-render" }
```

Use `hogs_render::gpui_kit` to open your window, call `hogs_render::init` once on the app, and pass the source and a `ViewContext` to `hogs_render::mount`. Implement `ViewHost::request` to expose the operations your script can use. The example mounts a counter and services its asynchronous increment entirely in memory.

```sh
cargo run --example counter
cargo test --features ui-tests --test embedded
```

The default feature enables the full surface. The `widgets` feature with defaults disabled exposes the design system without a JavaScript engine. Copy `../../../packages/hogs-script/` alone for native validation or `hogs-workflows/` alone for a headless workflow runner. The wasm backend is intended for trusted preview content.
