use super::*;
use anyhow::Context as _;
use gpui_webview::WebView;
use meep_shell::visuals::TurnVisual;
use meep_ui::gpui_kit::component::{Icon, button::ButtonVariants as _};
use serde_json::{Value, json};
use std::collections::HashMap;

#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub(super) struct ReplyLink {
    pub task: TaskId,
    pub ask: String,
}

pub(super) type ReplyVisuals = std::cell::RefCell<HashMap<ReplyLink, Option<Vec<TurnVisual>>>>;

pub(super) struct VisualModal {
    visuals: Vec<TurnVisual>,
    index: usize,
    page: AppPage,
    html: HashMap<String, String>,
    content_height: Option<f32>,
}

enum AppPage {
    Loading,
    Ready(Entity<WebView>),
    Failed(String),
}

fn call_result(result: &Value) -> Value {
    let mut result = result.clone();
    match result.get("content") {
        Some(Value::Array(_)) => {}
        Some(other) => {
            let text = other
                .as_str()
                .map(str::to_owned)
                .unwrap_or_else(|| other.to_string());
            result["content"] = json!([{ "type": "text", "text": text }]);
        }
        None if result.is_object() => result["content"] = json!([]),
        None => result = json!({ "content": [{ "type": "text", "text": result.to_string() }] }),
    }
    result
}

fn bridge_script(visual: &TurnVisual, dark: bool) -> String {
    let data = json!({
        "input": if visual.input.is_object() { visual.input.clone() } else { json!({}) },
        "result": call_result(&visual.result),
        "theme": if dark { "dark" } else { "light" },
    });
    format!(
        r#"(() => {{
  const DATA = {data};
  const post = window.postMessage.bind(window);
  let delivering = false;
  const deliver = (message) => {{
    delivering = true;
    try {{ post(message, "*"); }} finally {{ delivering = false; }}
  }};
  const reply = (id, result) => deliver({{ jsonrpc: "2.0", id, result }});
  const notify = (method, params) => deliver({{ jsonrpc: "2.0", method, params }});
  const handle = (m) => {{
    if (!m || m.jsonrpc !== "2.0" || !m.method) return;
    switch (m.method) {{
      case "ui/initialize":
        reply(m.id, {{
          protocolVersion: (m.params && m.params.protocolVersion) || "2026-01-26",
          hostInfo: {{ name: "meep", version: "1" }},
          hostCapabilities: {{ openLinks: {{}} }},
          hostContext: {{ theme: DATA.theme, displayMode: "inline", availableDisplayModes: ["inline"], platform: "desktop" }},
        }});
        return;
      case "ui/notifications/initialized":
        notify("ui/notifications/tool-input", {{ arguments: DATA.input }});
        notify("ui/notifications/tool-result", DATA.result);
        return;
      case "ui/notifications/size-changed":
        if (m.params && m.params.height > 0) window.ipc.postMessage(JSON.stringify({{ height: m.params.height }}));
        return;
      case "ui/open-link":
        window.ipc.postMessage(JSON.stringify({{ open: m.params && m.params.url }}));
        reply(m.id, {{}});
        return;
      default:
        if (m.id !== undefined) deliver({{ jsonrpc: "2.0", id: m.id, error: {{ code: -32601, message: "Not available in Meep" }} }});
    }}
  }};
  window.postMessage = function (message, origin, transfer) {{
    if (delivering) return post(message, origin, transfer);
    handle(message);
  }};
}})();"#
    )
}

fn page_messages(
    heights: tokio::sync::mpsc::UnboundedSender<f32>,
) -> impl Fn(wry::http::Request<String>) + 'static {
    move |request| {
        let Ok(message) = serde_json::from_str::<Value>(request.body()) else {
            return;
        };
        if let Some(height) = message["height"].as_f64() {
            let _ = heights.send(height as f32);
        }
        if let Some(url) = message["open"].as_str()
            && (url.starts_with("https://") || url.starts_with("http://"))
        {
            let _ = open::that(url);
        }
    }
}

impl Desktop {
    pub(super) fn open_visual(
        &mut self,
        visuals: Vec<TurnVisual>,
        index: usize,
        w: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let html = self.visual.take().map(|m| m.html).unwrap_or_default();
        self.visual = Some(VisualModal {
            visuals,
            index,
            page: AppPage::Loading,
            html,
            content_height: None,
        });
        self.load_visual(w, cx);
    }

    fn step_visual(&mut self, by: isize, w: &mut Window, cx: &mut Context<Self>) {
        let Some(modal) = &mut self.visual else {
            return;
        };
        let n = modal.visuals.len() as isize;
        modal.index = (modal.index as isize + by).rem_euclid(n) as usize;
        modal.page = AppPage::Loading;
        modal.content_height = None;
        self.load_visual(w, cx);
    }

    pub(super) fn close_visual(&mut self, cx: &mut Context<Self>) {
        self.visual = None;
        cx.notify();
    }

    fn load_visual(&mut self, w: &mut Window, cx: &mut Context<Self>) {
        let Some(modal) = &self.visual else {
            return;
        };
        let visual = modal.visuals[modal.index].clone();
        if let Some(html) = modal.html.get(&visual.resource_uri).cloned() {
            self.show_visual(visual, html, w, cx);
            return;
        }
        let client = self.client().clone();
        let uri = visual.resource_uri.clone();
        self.job(
            async move {
                let html = client
                    .view_source(Uuid::nil(), json!({ "source": "posthog", "resource": uri }))
                    .await?;
                html.as_str()
                    .map(str::to_owned)
                    .context("The app page is empty")
            },
            w,
            cx,
            move |s, res, w, cx| {
                let Some(modal) = &mut s.visual else {
                    return;
                };
                if modal.visuals[modal.index].id != visual.id {
                    return;
                }
                match res {
                    Ok(html) => {
                        modal.html.insert(visual.resource_uri.clone(), html.clone());
                        s.show_visual(visual, html, w, cx);
                    }
                    Err(e) => modal.page = AppPage::Failed(format!("Couldn't load this app: {e}")),
                }
            },
        );
        cx.notify();
    }

    fn show_visual(
        &mut self,
        visual: TurnVisual,
        html: String,
        w: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let (heights, mut reported) = tokio::sync::mpsc::unbounded_channel();
        let builder = wry::WebViewBuilder::new()
            .with_html(html)
            .with_initialization_script(bridge_script(&visual, ui::theme::is_dark()))
            .with_ipc_handler(page_messages(heights))
            .with_transparent(false);
        let shown = visual.id.clone();
        cx.spawn(async move |this, cx| {
            while let Some(height) = reported.recv().await {
                let applied = this.update(cx, |s, cx| {
                    if let Some(modal) = &mut s.visual
                        && modal.visuals[modal.index].id == shown
                    {
                        modal.content_height = Some(height);
                        cx.notify();
                    }
                });
                if applied.is_err() {
                    break;
                }
            }
        })
        .detach();
        let page = match WebView::build(builder, w, cx) {
            Ok(view) => {
                let _ = view.set_theme(if ui::theme::is_dark() {
                    wry::Theme::Dark
                } else {
                    wry::Theme::Light
                });
                AppPage::Ready(cx.new(|_| view))
            }
            Err(e) => AppPage::Failed(format!("Couldn't show this app: {e}")),
        };
        if let Some(modal) = &mut self.visual {
            modal.page = page;
        }
        cx.notify();
    }

    pub(super) fn reply_visuals(
        &self,
        topic: TopicId,
        link: &Option<ReplyLink>,
        cx: &mut Context<Self>,
    ) -> Vec<TurnVisual> {
        let Some(link) = link.clone() else {
            return vec![];
        };
        if let Some(known) = self.chat_visuals.borrow().get(&link) {
            return known.clone().unwrap_or_default();
        }
        self.chat_visuals.borrow_mut().insert(link.clone(), None);
        let client = self.client().clone();
        let task = link.task;
        let load = self
            .rt
            .spawn(async move { client.task_conversation(topic, task).await });
        cx.spawn(async move |this, cx| {
            let visuals = match load.await {
                Ok(Ok(conversation)) => {
                    meep_shell::visuals::answer_visuals(&conversation.messages, &link.ask)
                }
                _ => vec![],
            };
            let _ = this.update(cx, |s, cx| {
                s.chat_visuals.borrow_mut().insert(link, Some(visuals));
                if let Some(chat) = s.chat_list.borrow().as_ref() {
                    chat.list.remeasure();
                }
                cx.notify();
            });
        })
        .detach();
        vec![]
    }

    pub(super) fn chat_visual_group(
        &self,
        key: &str,
        visuals: Vec<TurnVisual>,
        cx: &Context<Self>,
    ) -> Div {
        if visuals.is_empty() {
            return div();
        }
        let fold = format!("chat-visuals-{key}");
        let open = self.expanded.contains(&fold);
        let server = visuals[0].server.clone();
        let count = visuals.len();
        let noun = if count == 1 { "visual" } else { "visuals" };
        let mut card = ui::column()
            .w_full()
            .p(px(4.))
            .gap(px(1.))
            .rounded(px(10.))
            .border_1()
            .border_color(ui::ink(0x16))
            .bg(ui::ink(0x05));
        let toggle = fold.clone();
        card = card.child(
            Button::new(SharedString::from(fold.clone()))
                .ghost()
                .w_full()
                .h(px(32.))
                .px(px(8.))
                .rounded(px(6.))
                .accessibility_label(format!(
                    "{} {count} {noun} from {server}",
                    if open { "Hide" } else { "Show" }
                ))
                .child(
                    ui::row()
                        .flex_1()
                        .min_w_0()
                        .gap(px(10.))
                        .text_size(px(13.))
                        .child(
                            Icon::new(Glyph::ChartColumn)
                                .size(px(14.))
                                .text_color(rgb(ui::theme::color(ui::SECONDARY))),
                        )
                        .child(
                            div()
                                .flex_none()
                                .font_weight(FontWeight::MEDIUM)
                                .text_color(rgb(ui::theme::color(ui::INK)))
                                .child(format!("{count} {noun}")),
                        )
                        .child(
                            div()
                                .flex_1()
                                .min_w_0()
                                .truncate()
                                .text_size(px(12.5))
                                .text_color(rgb(ui::theme::color(ui::SECONDARY)))
                                .child(format!("from {server}")),
                        )
                        .child(
                            Icon::new(if open {
                                Glyph::ChevronDown
                            } else {
                                Glyph::ChevronRight
                            })
                            .size(px(13.))
                            .text_color(rgb(ui::theme::color(ui::TERTIARY))),
                        ),
                )
                .on_click(cx.listener(move |s, _, _, cx| {
                    cx.stop_propagation();
                    if !s.expanded.remove(&toggle) {
                        s.expanded.insert(toggle.clone());
                    }
                    cx.notify()
                })),
        );
        if !open {
            return card;
        }
        for (i, visual) in visuals.iter().enumerate() {
            let all = visuals.clone();
            card = card.child(
                Button::new(SharedString::from(format!("{fold}-{i}")))
                    .ghost()
                    .w_full()
                    .h(px(32.))
                    .px(px(8.))
                    .rounded(px(6.))
                    .accessibility_label(format!("Open {}, {}", visual.title, visual.app))
                    .child(
                        ui::row()
                            .flex_1()
                            .min_w_0()
                            .gap(px(10.))
                            .text_size(px(13.))
                            .child(
                                div()
                                    .w(px(14.))
                                    .flex_none()
                                    .text_size(px(11.5))
                                    .text_color(rgb(ui::theme::color(ui::TERTIARY)))
                                    .child(format!("{}", i + 1)),
                            )
                            .child(
                                div()
                                    .min_w(px(48.))
                                    .max_w(relative(0.6))
                                    .truncate()
                                    .text_color(rgb(ui::theme::color(ui::INK)))
                                    .child(visual.title.clone()),
                            )
                            .child(
                                div()
                                    .flex_1()
                                    .min_w_0()
                                    .truncate()
                                    .text_size(px(12.5))
                                    .text_color(rgb(ui::theme::color(ui::SECONDARY)))
                                    .child(if visual.detail.is_empty() {
                                        visual.app.clone()
                                    } else {
                                        visual.detail.clone()
                                    }),
                            )
                            .child(
                                Icon::new(Glyph::ArrowUpRight)
                                    .size(px(13.))
                                    .text_color(rgb(ui::theme::color(ui::TERTIARY))),
                            ),
                    )
                    .on_click(cx.listener(move |s, _, w, cx| {
                        cx.stop_propagation();
                        s.open_visual(all.clone(), i, w, cx)
                    })),
            );
        }
        card
    }

    pub(super) fn visual_overlay(&self, w: &Window, cx: &Context<Self>) -> Option<Stateful<Div>> {
        let modal = self.visual.as_ref()?;
        let visual = &modal.visuals[modal.index];
        let count = modal.visuals.len();
        let viewport = w.viewport_size();
        let width = (viewport.width - px(96.)).min(px(920.));
        let header = 49.;
        let room = (f32::from(viewport.height) - 64. - header).max(160.);
        let body = modal
            .content_height
            .map_or(420., |h| h + 16.)
            .clamp(160., room);
        let height = px(header + body);
        let icon_button = |id: &str, glyph: Glyph, label: &str| {
            Button::new(SharedString::from(id.to_owned()))
                .ghost()
                .w(px(28.))
                .h(px(28.))
                .rounded(px(7.))
                .accessibility_label(label.to_owned())
                .child(
                    Icon::new(glyph)
                        .size(px(14.))
                        .text_color(rgb(ui::theme::color(ui::SECONDARY))),
                )
        };
        let header = ui::row()
            .w_full()
            .h(px(48.))
            .px(px(14.))
            .gap(px(10.))
            .border_b_1()
            .border_color(ui::ink(0x12))
            .child(
                Icon::new(Glyph::ChartColumn)
                    .size(px(15.))
                    .text_color(rgb(ui::theme::color(ui::SECONDARY))),
            )
            .child(
                div()
                    .flex_none()
                    .text_size(px(14.))
                    .font_weight(FontWeight::MEDIUM)
                    .text_color(rgb(ui::theme::color(ui::INK)))
                    .child(visual.title.clone()),
            )
            .child(
                div()
                    .flex_1()
                    .min_w_0()
                    .truncate()
                    .text_size(px(12.5))
                    .text_color(rgb(ui::theme::color(ui::SECONDARY)))
                    .child(if visual.detail.is_empty() {
                        format!("{} · {}", visual.server, visual.app)
                    } else {
                        format!("{} · {}", visual.server, visual.detail)
                    }),
            )
            .when(count > 1, |row| {
                row.child(
                    icon_button("visual-prev", Glyph::ChevronLeft, "Previous visual").on_click(
                        cx.listener(|s, _, w, cx| {
                            cx.stop_propagation();
                            s.step_visual(-1, w, cx)
                        }),
                    ),
                )
                .child(
                    div()
                        .text_size(px(12.5))
                        .text_color(rgb(ui::theme::color(ui::SECONDARY)))
                        .child(format!("{} of {count}", modal.index + 1)),
                )
                .child(
                    icon_button("visual-next", Glyph::ChevronRight, "Next visual").on_click(
                        cx.listener(|s, _, w, cx| {
                            cx.stop_propagation();
                            s.step_visual(1, w, cx)
                        }),
                    ),
                )
            })
            .when_some(visual.url.clone(), |row, url| {
                row.child(
                    Button::new("visual-open-posthog")
                        .ghost()
                        .h(px(28.))
                        .px(px(10.))
                        .rounded(px(7.))
                        .accessibility_label(format!("Open in {}", visual.server))
                        .child(
                            ui::row()
                                .gap(px(6.))
                                .text_size(px(12.5))
                                .text_color(rgb(ui::theme::color(ui::INK)))
                                .child(format!("Open in {}", visual.server))
                                .child(Icon::new(Glyph::ArrowUpRight).size(px(12.))),
                        )
                        .on_click(move |_, _, cx| {
                            cx.stop_propagation();
                            let _ = open::that(&url);
                        }),
                )
            })
            .child(
                icon_button("visual-close", Glyph::X, "Close").on_click(cx.listener(
                    |s, _, _, cx| {
                        cx.stop_propagation();
                        s.close_visual(cx)
                    },
                )),
            );
        let note = |text: String| {
            div()
                .size_full()
                .flex()
                .items_center()
                .justify_center()
                .text_size(px(13.))
                .text_color(rgb(ui::theme::color(ui::SECONDARY)))
                .child(text)
        };
        let body = match &modal.page {
            AppPage::Loading => note("Loading…".into()),
            AppPage::Failed(error) => note(error.clone()),
            AppPage::Ready(view) => div().size_full().child(view.clone()),
        };
        let panel = ui::column()
            .id("visual-modal")
            .w(width)
            .h(height)
            .rounded(px(14.))
            .overflow_hidden()
            .bg(rgb(ui::theme::color(ui::CANVAS)))
            .border_1()
            .border_color(ui::ink(0x14))
            .shadow_xl()
            .on_mouse_down(MouseButton::Left, |_, _, cx| cx.stop_propagation())
            .child(header)
            .child(div().flex_1().min_h_0().w_full().child(body));
        Some(
            div()
                .id("visual-scrim")
                .absolute()
                .inset_0()
                .flex()
                .items_center()
                .justify_center()
                .bg(rgba(0x1d1d1f47))
                .occlude()
                .on_mouse_down(
                    MouseButton::Left,
                    cx.listener(|s, _, _, cx| s.close_visual(cx)),
                )
                .on_key_down(cx.listener(|s, e: &KeyDownEvent, w, cx| {
                    match e.keystroke.key.as_str() {
                        "escape" => s.close_visual(cx),
                        "left" => s.step_visual(-1, w, cx),
                        "right" => s.step_visual(1, w, cx),
                        _ => return,
                    }
                    cx.stop_propagation()
                }))
                .child(panel),
        )
    }
}
