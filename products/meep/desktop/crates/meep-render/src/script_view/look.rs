use super::*;
use gpui_kit::component::button::{Button, ButtonCustomVariant, ButtonVariants};
use std::sync::atomic::{AtomicBool, Ordering};

static NEW_YORK: AtomicBool = AtomicBool::new(false);

#[cfg_attr(not(target_os = "macos"), allow(unused_variables))]
pub(crate) fn register_fonts(cx: &mut App) {
    #[cfg(target_os = "macos")]
    if let Ok(bytes) = std::fs::read("/System/Library/Fonts/NewYork.ttf")
        && cx.text_system().add_fonts(vec![bytes.into()]).is_ok()
    {
        NEW_YORK.store(true, Ordering::Relaxed);
    }
}

pub(super) fn serif() -> &'static str {
    if NEW_YORK.load(Ordering::Relaxed) {
        ".New York"
    } else {
        "Georgia"
    }
}

pub(super) const INK: usize = 0;
pub(super) const SECONDARY: usize = 1;
pub(super) const TERTIARY: usize = 2;
pub(super) const CANVAS: usize = 3;
pub(super) const INSET: usize = 4;
pub(super) const RULE: usize = 5;
pub(super) const SELECTED: usize = 7;
pub(super) const DANGER: usize = 8;
pub(super) const POSITIVE: usize = 9;
pub(super) const ACCENT: usize = 10;
pub(super) const ORANGE: usize = 11;
pub(super) const PURPLE: usize = 12;

#[derive(Clone, Copy, Default)]
pub(super) struct Ambient {
    pub(super) tone: Option<u32>,
    pub(super) report: bool,
    pub(super) list: bool,
    pub(super) scroll: bool,
}

pub(super) fn role(index: usize) -> u32 {
    ui::theme::get(index)
}
pub(super) fn c(index: usize) -> Hsla {
    rgb(role(index)).into()
}
pub(super) fn mix(from: u32, to: u32, amount: f32) -> u32 {
    let channel = |shift: u32| {
        let a = ((from >> shift) & 0xff) as f32;
        let b = ((to >> shift) & 0xff) as f32;
        ((a + (b - a) * amount).round() as u32).min(255) << shift
    };
    channel(16) | channel(8) | channel(0)
}
fn dark() -> bool {
    ui::theme::is_dark()
}
pub(super) fn field_fill() -> Hsla {
    let toward = if dark() { 0x000000 } else { 0xffffff };
    rgb(mix(role(CANVAS), toward, 0.02)).into()
}
pub(super) fn tint(color: u32) -> Hsla {
    let amount = if dark() { 0.12 } else { 0.09 };
    rgb(mix(role(CANVAS), color, amount)).into()
}
pub(super) fn wash() -> Hsla {
    let alpha = if dark() { 0x0a } else { 0x0b };
    rgba((role(INK) << 8) | alpha).into()
}
pub(super) fn ink_alpha(alpha: u32) -> Hsla {
    rgba((role(INK) << 8) | (alpha & 0xff)).into()
}
pub(super) fn track() -> Hsla {
    rgb(mix(role(CANVAS), role(INK), 0.13)).into()
}
pub(super) fn over_canvas(index: usize, amount: f32) -> Hsla {
    rgb(mix(role(CANVAS), role(index), amount)).into()
}
pub(super) fn tone(name: &str) -> Option<u32> {
    let index = match name {
        "accent" => ACCENT,
        "positive" => POSITIVE,
        "danger" => DANGER,
        "orange" => ORANGE,
        "purple" => PURPLE,
        _ => return None,
    };
    Some(role(index))
}
pub(super) fn ring() -> Vec<BoxShadow> {
    vec![BoxShadow {
        color: rgba((role(ACCENT) << 8) | 0x61).into(),
        offset: point(px(0.), px(0.)),
        blur_radius: px(0.),
        spread_radius: px(3.5),
        inset: false,
    }]
}

pub(super) fn serif_type(size: f32, line: f32) -> Div {
    div()
        .font_family(serif())
        .font_weight(FontWeight::NORMAL)
        .text_size(px(size))
        .line_height(px(line))
        .text_color(c(INK))
}
pub(super) fn caption_style() -> Div {
    div()
        .text_size(px(12.))
        .line_height(px(16.))
        .text_color(c(SECONDARY))
}
pub(super) fn mono_style() -> Div {
    div()
        .font_family(ui::mono_font())
        .text_size(px(12.))
        .line_height(px(16.))
        .text_color(c(INK))
}
pub(super) fn heading_style(p: &Value, ambient: Ambient) -> Div {
    match p["level"].as_str() {
        Some("display") => serif_type(34., 40.),
        Some("title") => serif_type(26., 32.),
        _ if ambient.report => serif_type(22., 28.),
        _ => div()
            .text_size(px(15.))
            .line_height(px(20.))
            .font_weight(FontWeight::SEMIBOLD),
    }
}
pub(super) fn overline(label: &str, color: Option<u32>) -> Div {
    div()
        .text_size(px(10.5))
        .line_height(px(14.))
        .font_weight(FontWeight::SEMIBOLD)
        .text_color(color.map_or_else(|| c(TERTIARY), |color| rgb(color).into()))
        .child(label.to_uppercase())
}

pub(super) fn page() -> Div {
    ui::page()
        .px(px(40.))
        .pt(px(36.))
        .pb(px(48.))
        .text_size(px(13.5))
        .line_height(px(20.))
}
pub(super) fn reading() -> Div {
    ui::column()
        .w_full()
        .max_w(px(640.))
        .flex_1()
        .min_h_0()
        .gap(px(12.))
        .text_size(px(15.))
        .line_height(px(24.))
}
pub(super) fn card(p: &Value) -> Div {
    let fill = match p["tone"].as_str().and_then(tone) {
        Some(color) => tint(color),
        None if p["border"] == true => c(CANVAS),
        None => c(INSET),
    };
    ui::column()
        .gap(px(8.))
        .px(px(20.))
        .py(px(18.))
        .rounded(px(16.))
        .bg(fill)
}

pub(super) fn header(id: ElementId, p: &Value, actions: Vec<AnyElement>) -> Div {
    let overline_text = text(p, "overline");
    let subtitle = text(p, "subtitle");
    let title = text(p, "title");
    ui::row()
        .w_full()
        .gap(px(16.))
        .pb(px(28.))
        .child(
            ui::column()
                .flex_1()
                .gap(px(0.))
                .when(!overline_text.is_empty(), |el| {
                    el.child(overline(&overline_text, None).mb(px(6.)))
                })
                .child(
                    serif_type(26., 32.)
                        .id(id)
                        .role(Role::Heading)
                        .aria_label(title.clone())
                        .child(title),
                )
                .when(!subtitle.is_empty(), |el| {
                    el.child(
                        div()
                            .mt(px(4.))
                            .text_size(px(13.))
                            .line_height(px(18.))
                            .text_color(c(SECONDARY))
                            .child(subtitle),
                    )
                }),
        )
        .child(ui::row().flex_shrink_0().gap(px(8.)).children(actions))
}

fn notice_icon(name: Option<&str>) -> &'static str {
    match name {
        Some("positive") => "circle-check",
        Some("danger") => "circle-alert",
        Some("orange") => "triangle-alert",
        _ => "info",
    }
}
pub(super) fn notice(title: String, detail: String, tone_name: Option<&str>) -> Div {
    let color = tone_name.and_then(tone);
    let icon_color = color.map_or_else(|| c(SECONDARY), |color| rgb(color).into());
    ui::row()
        .w_full()
        .items_start()
        .gap(px(12.))
        .px(px(16.))
        .py(px(14.))
        .rounded(px(16.))
        .bg(color.map_or_else(|| c(INSET), tint))
        .child(
            div()
                .flex_none()
                .size(px(24.))
                .rounded(px(8.))
                .bg(c(CANVAS))
                .flex()
                .items_center()
                .justify_center()
                .child(
                    Icon::new(icon_name(notice_icon(tone_name)))
                        .size(px(14.))
                        .text_color(icon_color),
                ),
        )
        .child(
            ui::column()
                .flex_1()
                .gap(px(2.))
                .pt(px(2.))
                .when(!title.is_empty(), |el| {
                    el.child(
                        div()
                            .text_size(px(13.5))
                            .line_height(px(20.))
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(c(INK))
                            .child(title),
                    )
                })
                .when(!detail.is_empty(), |el| {
                    el.child(
                        div()
                            .text_size(px(13.))
                            .line_height(px(19.))
                            .text_color(c(SECONDARY))
                            .child(detail),
                    )
                }),
        )
}
pub(super) fn empty(title: String, detail: String) -> Div {
    ui::column()
        .w_full()
        .items_center()
        .gap(px(0.))
        .px(px(16.))
        .py(px(28.))
        .child(
            div()
                .size(px(44.))
                .rounded(px(14.))
                .bg(c(INSET))
                .flex()
                .items_center()
                .justify_center()
                .mb(px(14.))
                .child(
                    Icon::new(icon_name("inbox"))
                        .size(px(20.))
                        .text_color(c(SECONDARY)),
                ),
        )
        .child(serif_type(20., 26.).text_center().child(title))
        .when(!detail.is_empty(), |el| {
            el.child(
                div()
                    .mt(px(4.))
                    .max_w(px(300.))
                    .text_center()
                    .text_size(px(13.))
                    .line_height(px(19.))
                    .text_color(c(SECONDARY))
                    .child(detail),
            )
        })
}
pub(super) fn badge(p: &Value) -> Div {
    let tone_name = p["tone"].as_str();
    let solid = tone_name == Some("solid");
    let color = tone_name.and_then(tone);
    let (fill, ink): (Hsla, Hsla) = match color {
        _ if solid => (c(INK), c(CANVAS)),
        Some(color) => (tint(color), rgb(color).into()),
        None => (c(INSET), c(SECONDARY)),
    };
    let ink = props::color(&p["color"]).unwrap_or(ink);
    ui::row()
        .flex_shrink_0()
        .gap(px(5.))
        .h(px(20.))
        .px(px(8.))
        .rounded(px(10.))
        .bg(fill)
        .text_color(ink)
        .text_size(px(11.5))
        .font_weight(FontWeight::MEDIUM)
        .when(p["dot"] == true, |el| {
            el.child(div().flex_none().size(px(6.)).rounded_full().bg(ink))
        })
        .child(div().whitespace_nowrap().child(text(p, "text")))
}
pub(super) fn link(id: ElementId, p: &Value) -> Stateful<Div> {
    let external = p["url"].as_str().is_some_and(|url| !url.is_empty());
    ui::row()
        .id(id)
        .group("meep-link")
        .gap(px(2.))
        .items_baseline()
        .cursor_pointer()
        .child(
            div()
                .text_color(c(INK))
                .text_decoration_1()
                .text_decoration_color(ink_alpha(0x40))
                .group_hover("meep-link", |s| s.text_decoration_color(c(INK)))
                .child(text(p, "text")),
        )
        .when(external, |el| {
            el.child(div().text_size(px(11.)).text_color(c(TERTIARY)).child("↗"))
        })
}

pub(super) fn button(
    id: ElementId,
    label: String,
    variant: Option<&str>,
    small: bool,
    disabled: bool,
    cx: &App,
) -> Button {
    let height = if small { 26. } else { 32. };
    let filled = matches!(variant, Some("primary" | "secondary"));
    let pad = match (small, filled) {
        (true, _) => 10.,
        (false, true) => 14.,
        (false, false) => 12.,
    };
    let button = Button::new(id)
        .small()
        .h(px(height))
        .px(px(pad))
        .text_size(px(if small { 12.5 } else { 13. }))
        .font_weight(FontWeight::MEDIUM)
        .rounded(px(height / 2.))
        .label(label);
    if disabled {
        use gpui_kit::component::Disableable as _;
        return button
            .ghost()
            .bg(c(INSET))
            .text_color(c(TERTIARY))
            .disabled(true);
    }
    let (ink, canvas) = (role(INK), role(CANVAS));
    let (fill, fg, hover, active): (Hsla, Hsla, Hsla, Hsla) = match variant {
        Some("primary") => (
            rgb(ink).into(),
            rgb(canvas).into(),
            rgb(mix(canvas, ink, 0.86)).into(),
            rgb(mix(canvas, ink, 0.78)).into(),
        ),
        Some("secondary") => (field_fill(), c(INK), c(INSET), c(SELECTED)),
        _ => (
            gpui_kit::transparent_black(),
            c(SECONDARY),
            wash(),
            ink_alpha(0x14),
        ),
    };
    let variant_style = ButtonCustomVariant::new(cx)
        .color(fill)
        .foreground(fg)
        .hover(hover)
        .active(active);
    button
        .custom(variant_style)
        .bg(fill)
        .text_color(fg)
        .when(variant == Some("secondary"), |b| {
            b.border_1().border_color(c(RULE))
        })
}
pub(super) fn icon_button(
    id: ElementId,
    icon: IconName,
    label: String,
    primary: bool,
    small: bool,
    disabled: bool,
    cx: &App,
) -> Button {
    use gpui_kit::component::Disableable as _;
    let size = if small { 26. } else { 32. };
    let (ink, canvas) = (role(INK), role(CANVAS));
    let base = ButtonCustomVariant::new(cx);
    let (fill, fg, hover, active): (Hsla, Hsla, Hsla, Hsla) = match (primary, disabled) {
        (true, true) => (c(SELECTED), c(TERTIARY), c(SELECTED), c(SELECTED)),
        (true, false) => (
            rgb(ink).into(),
            rgb(canvas).into(),
            rgb(mix(canvas, ink, 0.86)).into(),
            rgb(mix(canvas, ink, 0.78)).into(),
        ),
        (false, true) => (
            gpui_kit::transparent_black(),
            c(TERTIARY),
            gpui_kit::transparent_black(),
            gpui_kit::transparent_black(),
        ),
        (false, false) => (
            gpui_kit::transparent_black(),
            c(SECONDARY),
            wash(),
            ink_alpha(0x14),
        ),
    };
    let variant = base.color(fill).foreground(fg).hover(hover).active(active);
    Button::new(id)
        .small()
        .custom(variant)
        .size(px(size))
        .rounded(px(size / 2.))
        .icon(Icon::new(icon).size(px(if small { 13. } else { 15. })))
        .accessibility_label(label.clone())
        .tooltip(label)
        .bg(fill)
        .text_color(fg)
        .disabled(disabled)
}

pub(super) type Change = Rc<dyn Fn(bool, &mut Window, &mut App)>;
pub(super) fn checkbox(
    id: ElementId,
    checked: bool,
    label: String,
    disabled: bool,
    change: Option<Change>,
    window: &mut Window,
    cx: &mut App,
) -> Stateful<Div> {
    let focus = window
        .use_keyed_state(
            ElementId::NamedChild(id.clone().into(), "focus".into()),
            cx,
            |_, cx| cx.focus_handle(),
        )
        .read(cx)
        .clone();
    let focused = focus.is_focused(window);
    let mark = div()
        .flex_none()
        .size(px(16.))
        .rounded(px(5.))
        .flex()
        .items_center()
        .justify_center()
        .map(|el| match (checked, disabled) {
            (_, true) => el.bg(c(INSET)).border_1().border_color(c(RULE)),
            (true, false) => el.bg(c(INK)),
            (false, false) => el
                .bg(field_fill())
                .border_1()
                .border_color(over_canvas(INK, 0.28)),
        })
        .when(focused, |el| {
            el.border_1().border_color(c(ACCENT)).shadow(ring())
        })
        .when(checked, |el| {
            el.child(
                Icon::new(IconName::Check)
                    .size(px(11.))
                    .text_color(if disabled { c(TERTIARY) } else { c(CANVAS) }),
            )
        });
    let toggle = move |window: &mut Window, cx: &mut App| {
        if let Some(change) = change.as_ref().filter(|_| !disabled) {
            change(!checked, window, cx);
        }
    };
    let toggle = Rc::new(toggle);
    let on_key = toggle.clone();
    let click_focus = focus.clone();
    ui::row()
        .id(id)
        .role(Role::CheckBox)
        .aria_label(label.clone())
        .aria_toggled(if checked {
            gpui_kit::accesskit::Toggled::True
        } else {
            gpui_kit::accesskit::Toggled::False
        })
        .track_focus(&focus.tab_index(0).tab_stop(true))
        .gap(px(8.))
        .when(!disabled, |el| el.cursor_pointer())
        .child(mark)
        .when(!label.is_empty(), |el| {
            el.child(
                div()
                    .text_size(px(13.5))
                    .line_height(px(20.))
                    .text_color(if disabled { c(TERTIARY) } else { c(INK) })
                    .child(label),
            )
        })
        .on_click(move |_, window, cx| {
            click_focus.focus(window, cx);
            toggle(window, cx)
        })
        .on_key_down(move |event, window, cx| {
            if event.keystroke.key == "space" {
                cx.stop_propagation();
                on_key(window, cx);
            }
        })
}

pub(super) fn progress(value: f32, fill: Hsla) -> Div {
    div()
        .w_full()
        .h(px(6.))
        .flex_shrink_0()
        .rounded(px(3.))
        .bg(c(INSET))
        .overflow_hidden()
        .child(div().h_full().rounded(px(3.)).w(relative(value)).bg(fill))
}

pub(super) fn list_row(
    id: ElementId,
    title: String,
    subtitle: String,
    bleed: bool,
) -> Stateful<Div> {
    ui::row()
        .id(id)
        .role(Role::ListItem)
        .aria_label(title.clone())
        .aria_description(subtitle.clone())
        .h(px(56.))
        .px(px(12.))
        .rounded(px(12.))
        .gap(px(16.))
        .map(|el| if bleed { el.mx(px(-12.)) } else { el.w_full() })
        .child(
            ui::column()
                .flex_1()
                .gap(px(2.))
                .child(
                    div()
                        .text_size(px(13.5))
                        .line_height(px(20.))
                        .font_weight(FontWeight::MEDIUM)
                        .text_color(c(INK))
                        .truncate()
                        .child(title),
                )
                .when(!subtitle.is_empty(), |el| {
                    el.child(caption_style().truncate().child(subtitle))
                }),
        )
}

pub(super) fn section(title: String, detail: String) -> Div {
    ui::column()
        .w_full()
        .gap(px(4.))
        .pb(px(2.))
        .child(overline(&title, None))
        .when(!detail.is_empty(), |el| {
            el.child(caption_style().child(detail))
        })
}
pub(super) struct FieldParts {
    pub(super) label: String,
    pub(super) hint: Option<String>,
    pub(super) error: Option<String>,
    pub(super) optional: bool,
    pub(super) focus: Option<FocusHandle>,
}
pub(super) fn field(id: ElementId, parts: FieldParts, control: AnyElement) -> Stateful<Div> {
    let label_id = ElementId::NamedChild(id.clone().into(), "label".into());
    let error_id = ElementId::NamedChild(id.clone().into(), "error".into());
    ui::column()
        .id(id)
        .w_full()
        .gap(px(6.))
        .child(
            ui::row()
                .gap(px(6.))
                .child(
                    div()
                        .id(label_id)
                        .text_size(px(12.5))
                        .line_height(px(16.))
                        .font_weight(FontWeight::MEDIUM)
                        .text_color(c(INK))
                        .child(parts.label)
                        .when_some(parts.focus, |el, focus| {
                            el.cursor_text().on_click(move |_, window, cx| {
                                cx.stop_propagation();
                                focus.focus(window, cx);
                            })
                        }),
                )
                .when(parts.optional, |el| {
                    el.child(
                        div()
                            .text_size(px(12.5))
                            .text_color(c(TERTIARY))
                            .child("Optional"),
                    )
                }),
        )
        .child(div().w_full().min_w_0().child(control))
        .map(|el| match (parts.error, parts.hint) {
            (Some(error), _) => el.child(
                ui::row()
                    .id(error_id)
                    .role(Role::Alert)
                    .gap(px(4.))
                    .text_size(px(12.))
                    .line_height(px(16.))
                    .font_weight(FontWeight::MEDIUM)
                    .text_color(c(DANGER))
                    .child(Icon::new(IconName::CircleAlert).size(px(12.)))
                    .child(error),
            ),
            (None, Some(hint)) => el.child(
                div()
                    .text_size(px(12.))
                    .line_height(px(16.))
                    .text_color(c(TERTIARY))
                    .child(hint),
            ),
            (None, None) => el,
        })
}
pub(super) fn actions(status: String, controls: Vec<AnyElement>) -> Div {
    ui::row()
        .w_full()
        .flex_wrap()
        .gap(px(12.))
        .mt(px(6.))
        .pt(px(12.))
        .when(!status.is_empty(), |el| {
            el.child(
                ui::row()
                    .gap(px(6.))
                    .child(div().flex_none().size(px(6.)).rounded_full().bg(c(ORANGE)))
                    .child(caption_style().child(status)),
            )
        })
        .child(div().flex_1())
        .child(ui::row().flex_shrink_0().gap(px(8.)).children(controls))
}
pub(super) fn read_only(id: ElementId, label: String, value: String) -> Div {
    let value_id = ElementId::NamedChild(id.clone().into(), "value".into());
    let copy = value.clone();
    ui::row()
        .w_full()
        .h(px(32.))
        .gap(px(12.))
        .child(
            div()
                .flex_none()
                .w(px(108.))
                .truncate()
                .text_size(px(12.5))
                .text_color(c(SECONDARY))
                .child(label.clone()),
        )
        .child(
            mono_style()
                .id(value_id)
                .flex_1()
                .min_w_0()
                .truncate()
                .child(value),
        )
        .child(ui::copy_button(id, format!("Copy {label}"), copy).compact(26., 13., 13.))
}

fn stat(p: &Value) -> Div {
    let trend = p["trend"].as_str().unwrap_or("flat");
    let good = p["good"].as_str().unwrap_or("up");
    let flat = trend == "flat";
    let favourable = trend == good;
    let color = match (flat, favourable) {
        (true, _) => c(SECONDARY),
        (false, true) => c(POSITIVE),
        (false, false) => c(DANGER),
    };
    let arrow = match trend {
        "up" => "arrow-up",
        "down" => "arrow-down",
        _ => "arrow-right",
    };
    let delta = text(p, "delta");
    ui::column()
        .gap(px(6.))
        .min_w_0()
        .child(overline(&text(p, "label"), None))
        .child(serif_type(28., 34.).child(text(p, "value")))
        .when(!delta.is_empty(), |el| {
            el.child(
                ui::row()
                    .gap(px(4.))
                    .text_size(px(12.))
                    .font_weight(FontWeight::MEDIUM)
                    .text_color(color)
                    .child(Icon::new(icon_name(arrow)).size(px(12.)).text_color(color))
                    .child(delta),
            )
        })
}

fn source_stack(sources: &[String]) -> Div {
    ui::row()
        .gap(px(0.))
        .flex_none()
        .children(sources.iter().enumerate().map(|(i, service)| {
            div()
                .size(px(20.))
                .rounded_full()
                .bg(c(CANVAS))
                .border_1()
                .border_color(c(RULE))
                .flex()
                .items_center()
                .justify_center()
                .overflow_hidden()
                .when(i > 0, |el| el.ml(px(-3.)))
                .child(crate::brands::logo(service, 12.))
        }))
}

impl Build {
    pub(super) fn stat(&self, node: &Rc<Node>) -> AnyElement {
        style(stat(&node.p), node).into_any_element()
    }
    pub(super) fn report(&self, node: &Rc<Node>, window: &mut Window, cx: &mut App) -> AnyElement {
        let p = &node.p;
        let build = Build {
            ambient: Ambient {
                report: true,
                ..self.ambient
            },
            ..self.clone()
        };
        let accent = p["tone"].as_str().and_then(tone).unwrap_or(role(ACCENT));
        let sources: Vec<String> = p["sources"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|s| s.as_str().map(str::to_owned))
            .collect();
        let (byline, time, dek) = (text(p, "byline"), text(p, "time"), text(p, "dek"));
        let has_byline = !sources.is_empty() || !byline.is_empty() || !time.is_empty();
        let overline_text = text(p, "overline");
        let mut body = ui::column()
            .w_full()
            .max_w(px(680.))
            .gap(px(0.))
            .when(!overline_text.is_empty(), |el| {
                el.child(overline(&overline_text, Some(accent)).mb(px(10.)))
            })
            .child(
                serif_type(40., 46.)
                    .id(ElementId::Name(format!("{}-title", node.key).into()))
                    .role(Role::Heading)
                    .child(text(p, "title")),
            )
            .when(!dek.is_empty(), |el| {
                el.child(
                    serif_type(17., 26.)
                        .mt(px(12.))
                        .max_w(px(600.))
                        .text_color(c(SECONDARY))
                        .child(dek),
                )
            })
            .when(has_byline, |el| {
                el.child(
                    ui::row()
                        .mt(px(18.))
                        .gap(px(8.))
                        .when(!sources.is_empty(), |el| el.child(source_stack(&sources)))
                        .when(!byline.is_empty(), |el| {
                            el.child(
                                div()
                                    .text_size(px(12.5))
                                    .text_color(c(SECONDARY))
                                    .child(byline),
                            )
                        })
                        .when(!time.is_empty(), |el| {
                            el.child(mono_style().text_color(c(TERTIARY)).child(time))
                        }),
                )
            });
        let mut figures: Vec<AnyElement> = Vec::new();
        let mut blocks: Vec<AnyElement> = Vec::new();
        let flush = |figures: &mut Vec<AnyElement>, blocks: &mut Vec<AnyElement>| {
            if figures.is_empty() {
                return;
            }
            let count = figures.len();
            let cells = figures.drain(..).enumerate().map(|(i, figure)| {
                div()
                    .flex_1()
                    .min_w_0()
                    .px(px(18.))
                    .when(i == 0, |el| el.pl(px(0.)))
                    .when(i + 1 < count, |el| el.border_r_1().border_color(c(RULE)))
                    .when(i + 1 == count, |el| el.pr(px(0.)))
                    .child(figure)
            });
            blocks.push(
                ui::row()
                    .w_full()
                    .items_start()
                    .gap(px(0.))
                    .py(px(18.))
                    .border_t_1()
                    .border_b_1()
                    .border_color(c(RULE))
                    .children(cells)
                    .into_any_element(),
            );
        };
        for child in &node.children {
            let element = build.node(child, window, cx);
            if child.kind == "stat" {
                figures.push(element);
            } else {
                flush(&mut figures, &mut blocks);
                blocks.push(element);
            }
        }
        flush(&mut figures, &mut blocks);
        if !blocks.is_empty() {
            body = body.child(
                ui::column()
                    .w_full()
                    .mt(px(28.))
                    .gap(px(32.))
                    .children(blocks),
            );
        }
        style(div().w_full().flex().justify_center().child(body), node).into_any_element()
    }
}

fn bar(w: impl Into<Length>, h: f32) -> gpui_kit::component::skeleton::Skeleton {
    gpui_kit::component::skeleton::Skeleton::new()
        .w(w.into())
        .h(px(h))
        .rounded(px(6.))
}
fn skeleton_rows(count: usize) -> Div {
    ui::column()
        .w_full()
        .gap(px(4.))
        .children((0..count).map(|i| {
            ui::row()
                .h(px(56.))
                .px(px(12.))
                .gap(px(12.))
                .child(bar(px(32.), 32.).rounded(px(10.)))
                .child(
                    ui::column()
                        .flex_1()
                        .gap(px(8.))
                        .child(bar(relative(0.34 + (i % 3) as f32 * 0.12), 12.))
                        .child(bar(relative(0.52 - (i % 2) as f32 * 0.14), 10.)),
                )
        }))
}
fn skeleton_report() -> Div {
    ui::column()
        .w_full()
        .max_w(px(680.))
        .mx_auto()
        .gap(px(12.))
        .child(bar(px(120.), 10.))
        .child(bar(relative(0.82), 32.))
        .child(bar(relative(0.56), 32.))
        .child(bar(relative(0.7), 14.).mt(px(6.)))
        .child(
            ui::row()
                .w_full()
                .gap(px(18.))
                .py(px(18.))
                .children((0..4).map(|_| {
                    ui::column()
                        .flex_1()
                        .gap(px(10.))
                        .child(bar(px(64.), 10.))
                        .child(bar(px(96.), 26.))
                })),
        )
        .children([0.94, 0.88, 0.6].map(|w| bar(relative(w), 12.)))
}
fn skeleton_grid() -> Div {
    div()
        .grid()
        .grid_cols(3)
        .gap(px(12.))
        .w_full()
        .children((0..6).map(|_| bar(relative(1.), 140.).rounded(px(16.))))
}
fn skeleton_table() -> Div {
    ui::column()
        .w_full()
        .gap(px(6.))
        .child(bar(relative(1.), 12.).mb(px(10.)))
        .children((0..8).map(|i| {
            ui::row()
                .h(px(30.))
                .gap(px(16.))
                .child(bar(relative(0.3 - (i % 3) as f32 * 0.05), 12.))
                .child(bar(relative(0.2), 12.))
                .child(bar(relative(0.16), 12.))
                .child(bar(relative(0.12), 12.))
        }))
}
fn skeleton_split() -> Div {
    ui::row()
        .w_full()
        .items_start()
        .gap(px(28.))
        .child(div().w(px(320.)).flex_none().child(skeleton_rows(6)))
        .child(
            ui::column()
                .flex_1()
                .gap(px(12.))
                .child(bar(px(120.), 10.))
                .child(bar(relative(0.7), 28.))
                .children([0.9, 0.84, 0.66].map(|w| bar(relative(w), 12.))),
        )
}
fn skeleton_focus() -> Div {
    ui::column()
        .w_full()
        .items_center()
        .gap(px(14.))
        .py(px(48.))
        .child(bar(px(100.), 10.))
        .child(bar(px(160.), 64.).rounded(px(12.)))
        .child(bar(px(220.), 12.))
}
pub(super) fn loading(p: &Value) -> Div {
    let shape = match p["shape"].as_str() {
        Some("list") => Some(skeleton_rows(6)),
        Some("report") => Some(skeleton_report()),
        Some("grid") => Some(skeleton_grid()),
        Some("table") => Some(skeleton_table()),
        Some("split") => Some(skeleton_split()),
        Some("focus") => Some(skeleton_focus()),
        _ => None,
    };
    if let Some(shape) = shape {
        return div().w_full().child(shape);
    }
    let label = p["label"].as_str().unwrap_or("Loading").to_owned();
    ui::row()
        .w_full()
        .flex_1()
        .justify_center()
        .items_center()
        .gap(px(8.))
        .py(px(28.))
        .child(gpui_kit::component::spinner::Spinner::new().small())
        .child(
            div()
                .text_size(px(13.))
                .text_color(c(SECONDARY))
                .child(label),
        )
}
