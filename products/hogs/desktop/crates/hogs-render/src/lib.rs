//! The host's GPUI design system and view contract. Script views render
//! through these blocks; nothing is loaded as a separate module.
#[cfg(feature = "widgets")]
pub mod brands;
pub use hogs_script::design;
pub mod emoji;
pub use hogs_workflows::{FailureKind, HostError};
pub mod icons;
pub use hogs_script::links;

#[cfg(feature = "ui")]
pub mod sdk;

#[cfg(feature = "widgets")]
pub use gpui_kit;
pub use hogs_script::theme;
#[cfg(feature = "widgets")]
pub use hogs_ui::components as ui;
pub use serde_json;

#[cfg(all(feature = "ui", not(target_family = "wasm")))]
use hogs_script::script;
pub use hogs_script::{datasets, scene, script_contract, script_engine};
#[cfg(all(feature = "ui", target_family = "wasm"))]
mod script {
    pub use hogs_script::browser::*;
    pub use hogs_script::script_contract::*;
}
#[cfg(feature = "ui")]
pub mod block_editor;
pub mod image_source;
#[cfg(feature = "ui")]
mod script_motion;
#[cfg(feature = "ui")]
pub mod script_view;

#[cfg(all(feature = "ui", not(target_family = "wasm")))]
pub use script_view::mount;

/// Initialize the toolkit and register the script surface's keyboard bindings.
#[cfg(feature = "ui")]
pub fn init(cx: &mut gpui_kit::App) {
    gpui_kit::init(cx);
    script_view::bind_keys(cx);
    script_view::register_fonts(cx);
    block_editor::bind_keys(cx);
}
