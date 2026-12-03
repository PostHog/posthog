use super::*;

pub(super) fn wordmark(width: f32) -> impl IntoElement {
    div()
        .text_size(px(width * 0.32))
        .font_weight(FontWeight::BOLD)
        .child("Hogs")
}

#[cfg(target_os = "macos")]
pub(super) fn install_dock_icon() {
    use objc2::{AnyThread, MainThreadMarker};
    use objc2_app_kit::{NSApplication, NSImage};
    use objc2_foundation::NSData;

    let main = MainThreadMarker::new().expect("Hogs starts on the AppKit main thread");
    let data = NSData::with_bytes(include_bytes!("../assets/brand/dock-icon.png"));
    if let Some(image) = NSImage::initWithData(NSImage::alloc(), &data) {
        unsafe { NSApplication::sharedApplication(main).setApplicationIconImage(Some(&image)) }
    }
}
