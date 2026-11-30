use super::*;
use meep_ui::gpui_kit::component::input::Textarea;
use std::path::PathBuf;

pub(super) enum AttachmentSource {
    File(PathBuf),
    Image { name: String, bytes: Vec<u8> },
}

impl From<PathBuf> for AttachmentSource {
    fn from(path: PathBuf) -> Self {
        Self::File(path)
    }
}

impl AttachmentSource {
    pub(super) fn name(&self) -> Option<&str> {
        match self {
            Self::File(path) => path.file_name()?.to_str(),
            Self::Image { name, .. } => Some(name),
        }
    }

    pub(super) fn matches(&self, cached: &[u8]) -> bool {
        match self {
            Self::File(path) => std::fs::read(path).is_ok_and(|bytes| bytes == cached),
            Self::Image { bytes, .. } => bytes == cached,
        }
    }

    pub(super) async fn read(self) -> anyhow::Result<Vec<u8>> {
        match self {
            Self::File(path) => tokio::task::spawn_blocking(move || std::fs::read(path))
                .await?
                .map_err(|e| anyhow::anyhow!("Could not read the file to attach: {e}")),
            Self::Image { bytes, .. } => Ok(bytes),
        }
    }
}

fn clipboard_photos(item: &ClipboardItem) -> Vec<AttachmentSource> {
    let mut photos = Vec::new();
    for entry in &item.entries {
        match entry {
            ClipboardEntry::Image(image) => photos.push(AttachmentSource::Image {
                name: format!("Pasted image-{:x}.{}", image.id, image.format.extension()),
                bytes: image.bytes.clone(),
            }),
            ClipboardEntry::ExternalPaths(paths) => {
                photos.extend(
                    paths
                        .paths()
                        .iter()
                        .filter(|path| {
                            mime_guess::from_path(path)
                                .first_raw()
                                .is_some_and(|mime| mime.starts_with("image/"))
                        })
                        .cloned()
                        .map(AttachmentSource::File),
                );
            }
            ClipboardEntry::String(_) => {}
        }
    }
    photos
}

impl Desktop {
    pub(super) fn attachment_input(
        &self,
        input: &Entity<TextareaState>,
        label: &'static str,
        view: Option<Uuid>,
        cx: &Context<Self>,
    ) -> Textarea {
        let desktop = cx.weak_entity();
        meep_ui::composer::input(input, label).on_paste(move |item, w, cx| {
            let photos = clipboard_photos(item);
            if photos.is_empty() {
                return false;
            }
            desktop
                .update(cx, |s, cx| match view {
                    Some(view) => s.upload_view_files(view, photos, w, cx),
                    None => s.upload_chat_files(photos, w, cx),
                })
                .is_ok()
        })
    }
}

#[cfg(test)]
mod tests {
    use super::{AttachmentSource, ClipboardEntry, ClipboardItem, ExternalPaths, clipboard_photos};
    use meep_ui::gpui_kit::gpui;

    #[test]
    fn paste_preserves_the_image_format_and_leaves_text_to_the_editor() {
        assert!(clipboard_photos(&ClipboardItem::new_string("draft".into())).is_empty());
        let image = gpui::Image::from_bytes(gpui::ImageFormat::Jpeg, vec![0xff, 0xd8, 0xff, 0xd9]);
        let photos = clipboard_photos(&ClipboardItem::new_image(&image));
        assert_eq!(photos.len(), 1);
        assert!(photos[0].name().unwrap().ends_with(".jpg"));
        assert!(photos[0].matches(&image.bytes));
    }

    #[test]
    fn finder_paste_keeps_each_photo_path() {
        let item = ClipboardItem {
            entries: vec![ClipboardEntry::ExternalPaths(ExternalPaths(
                vec!["one.png".into(), "notes.txt".into(), "two.jpg".into()].into(),
            ))],
        };
        let photos = clipboard_photos(&item);
        assert_eq!(
            photos
                .iter()
                .filter_map(AttachmentSource::name)
                .collect::<Vec<_>>(),
            ["one.png", "two.jpg"]
        );
    }
}
