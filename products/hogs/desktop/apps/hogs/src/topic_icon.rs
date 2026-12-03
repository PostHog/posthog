use super::*;
use hogs_ui::gpui_kit::component::{Icon, Selectable, button::ButtonVariants, popover::Popover};
use std::sync::LazyLock;

macro_rules! hedgehogs {
    ($($slug:literal => $label:literal, $terms:literal;)*) => {
        &[$(($slug, $label, $terms, include_bytes!(concat!(env!("CARGO_MANIFEST_DIR"), "/assets/topic-icons/", $slug, ".png")))),*]
    };
}
const ART: &[(&str, &str, &str, &[u8])] =
    include!("../../../../packages/hogs-topic/src/hedgehogs.in");
macro_rules! maxes {
    ($($slug:literal => $label:literal, $terms:literal;)*) => {
        &[$((
            $slug,
            $label,
            $terms,
            [
                include_bytes!(concat!(env!("CARGO_MANIFEST_DIR"), "/../../../assets/max/", $slug, ".png")).as_slice(),
                include_bytes!(concat!(env!("CARGO_MANIFEST_DIR"), "/../../../assets/max/", $slug, "-glance.png")).as_slice(),
                include_bytes!(concat!(env!("CARGO_MANIFEST_DIR"), "/../../../assets/max/", $slug, "-blink.png")).as_slice(),
                include_bytes!(concat!(env!("CARGO_MANIFEST_DIR"), "/../../../assets/max/", $slug, "-left.png")).as_slice(),
                include_bytes!(concat!(env!("CARGO_MANIFEST_DIR"), "/../../../assets/max/", $slug, "-up.png")).as_slice(),
                include_bytes!(concat!(env!("CARGO_MANIFEST_DIR"), "/../../../assets/max/", $slug, "-down.png")).as_slice(),
                include_bytes!(concat!(env!("CARGO_MANIFEST_DIR"), "/../../../assets/max/", $slug, "-cross.png")).as_slice(),
            ],
        )),*]
    };
}
type MaxArt = (
    &'static str,
    &'static str,
    &'static str,
    [&'static [u8]; FRAMES],
);
const MAX: &[MaxArt] = {
    macro_rules! hedgehogs {
        ($($t:tt)*) => { maxes!($($t)*) };
    }
    include!("../../../../packages/hogs-topic/src/max.in")
};
const COLUMNS: usize = 8;
const CELL: f32 = 34.;
const GAP: f32 = 6.;

fn search_key(text: &str) -> String {
    text.chars()
        .filter(char::is_ascii_alphanumeric)
        .map(|c| c.to_ascii_lowercase())
        .collect()
}

fn search_terms(query: &str) -> Vec<String> {
    query
        .split_whitespace()
        .map(search_key)
        .filter(|word| !word.is_empty())
        .collect()
}

fn matches_search(slug: &str, label: &str, aliases: &str, terms: &[String]) -> bool {
    terms.iter().all(|term| {
        [slug, label]
            .into_iter()
            .chain(aliases.split(", "))
            .any(|name| search_key(name).contains(term))
    })
}

static IMAGES: LazyLock<BTreeMap<&str, Arc<Image>>> = LazyLock::new(|| {
    ART.iter()
        .map(|&(slug, _, _, bytes)| {
            (
                slug,
                Arc::new(Image::from_bytes(ImageFormat::Png, bytes.to_vec())),
            )
        })
        .collect()
});

pub(super) fn art(slug: &str) -> Arc<Image> {
    IMAGES.get(slug).unwrap_or(&IMAGES["wizard-1"]).clone()
}

pub(super) fn hero(slug: &str, size: f32) -> Div {
    const BLEED: f32 = 2.;
    div()
        .flex_none()
        .relative()
        .size(px(size))
        .overflow_hidden()
        .child(
            img(art(slug))
                .absolute()
                .left(px(-BLEED))
                .top(px(-BLEED))
                .size(px(size + 2. * BLEED))
                .object_fit(ObjectFit::Contain),
        )
}

static FLOAT_FRAMES: LazyLock<[Arc<Image>; 8]> = LazyLock::new(|| {
    let png = |bytes: &[u8]| Arc::new(Image::from_bytes(ImageFormat::Png, bytes.to_vec()));
    [
        png(include_bytes!("../../../../assets/needs/float-1.png")),
        png(include_bytes!("../../../../assets/needs/float-2.png")),
        png(include_bytes!("../../../../assets/needs/float-3.png")),
        png(include_bytes!("../../../../assets/needs/float-4.png")),
        png(include_bytes!("../../../../assets/needs/float-5.png")),
        png(include_bytes!("../../../../assets/needs/float-6.png")),
        png(include_bytes!("../../../../assets/needs/float-7.png")),
        png(include_bytes!("../../../../assets/needs/float-8.png")),
    ]
});

const FLOAT_SEQUENCE: [usize; 20] = [0, 1, 2, 3, 0, 1, 2, 3, 0, 1, 2, 3, 4, 4, 5, 5, 5, 6, 7, 7];

pub(super) fn float_loop(id: &'static str, size: f32, reduced: bool) -> Div {
    let frames = &*FLOAT_FRAMES;
    let mut stage = div().flex_none().relative().size(px(size));
    for (n, frame) in frames.iter().enumerate() {
        let image = img(frame.clone())
            .absolute()
            .left_0()
            .top_0()
            .size(px(size))
            .object_fit(ObjectFit::Contain);
        stage = stage.child(if reduced {
            image
                .opacity(if n == 0 { 1. } else { 0. })
                .into_any_element()
        } else {
            image
                .with_animation(
                    SharedString::from(format!("{id}-{n}")),
                    Animation::new(std::time::Duration::from_millis(
                        170 * FLOAT_SEQUENCE.len() as u64,
                    ))
                    .repeat(),
                    move |el, t| {
                        let step = ((t * FLOAT_SEQUENCE.len() as f32) as usize)
                            .min(FLOAT_SEQUENCE.len() - 1);
                        el.opacity(if FLOAT_SEQUENCE[step] == n { 1. } else { 0. })
                    },
                )
                .into_any_element()
        });
    }
    stage
}

pub(super) fn bob(id: impl Into<ElementId>, el: Div, reduced: bool) -> AnyElement {
    if reduced {
        return el.into_any_element();
    }
    el.with_animation(
        id,
        Animation::new(std::time::Duration::from_millis(3600)).repeat(),
        |el, t| el.mt(px((t * std::f32::consts::TAU).sin() * 3.)),
    )
    .into_any_element()
}

static MAX_FRAMES: LazyLock<BTreeMap<&str, [Arc<Image>; FRAMES]>> = LazyLock::new(|| {
    MAX.iter()
        .map(|(slug, _, _, frames)| {
            (
                *slug,
                frames.map(|bytes| Arc::new(Image::from_bytes(ImageFormat::Png, bytes.to_vec()))),
            )
        })
        .collect()
});

fn max_frames(slug: &str) -> [Arc<Image>; FRAMES] {
    MAX_FRAMES.get(slug).cloned().unwrap_or_else(|| {
        let index = slug
            .bytes()
            .fold(0usize, |h, b| h.wrapping_mul(31).wrapping_add(b.into()));
        MAX_FRAMES[MAX[index % MAX.len()].0].clone()
    })
}

const FRAMES: usize = 7;
const REST: usize = 0;
const RIGHT: usize = 1;
const BLINK: usize = 2;
const LEFT: usize = 3;
const UP: usize = 4;
const DOWN: usize = 5;
const CROSS: usize = 6;
const PAUSE_MS: u32 = 1400;

const SEQUENCES: [&[(u32, usize)]; 10] = [
    &[(120, REST), (260, BLINK), (900, REST)],
    &[
        (100, REST),
        (220, BLINK),
        (360, REST),
        (480, BLINK),
        (1000, REST),
    ],
    &[
        (120, REST),
        (950, RIGHT),
        (1100, REST),
        (1240, BLINK),
        (1700, REST),
    ],
    &[
        (120, REST),
        (950, LEFT),
        (1100, REST),
        (1240, BLINK),
        (1700, REST),
    ],
    &[
        (120, REST),
        (900, UP),
        (1050, REST),
        (1180, BLINK),
        (1600, REST),
    ],
    &[(150, REST), (800, DOWN), (1500, UP), (1800, REST)],
    &[
        (120, REST),
        (650, LEFT),
        (1200, RIGHT),
        (1400, REST),
        (1520, BLINK),
        (1900, REST),
    ],
    &[
        (200, REST),
        (950, CROSS),
        (1080, REST),
        (1210, BLINK),
        (1700, REST),
    ],
    &[(150, REST), (700, BLINK), (1300, REST)],
    &[
        (100, REST),
        (1500, LEFT),
        (1620, REST),
        (1760, BLINK),
        (2100, REST),
    ],
];

fn pick_sequence(previous: Option<usize>, salt: u64) -> usize {
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |d| d.subsec_nanos() as u64);
    let roll = (nanos ^ salt.wrapping_mul(0x9e37_79b9_7f4a_7c15)) as usize;
    match previous {
        Some(prev) => (prev + 1 + roll % (SEQUENCES.len() - 1)) % SEQUENCES.len(),
        None => roll % SEQUENCES.len(),
    }
}

#[derive(Default)]
struct Hover {
    on: bool,
    round: u32,
    sequence: Option<usize>,
}

#[derive(IntoElement)]
pub(super) struct MaxIcon {
    id: ElementId,
    frames: [Arc<Image>; FRAMES],
    size: f32,
}

impl RenderOnce for MaxIcon {
    fn render(self, w: &mut Window, cx: &mut App) -> impl IntoElement {
        let hover = w.use_keyed_state(self.id.clone(), cx, |_, _| Hover::default());
        let (on, round, sequence) = {
            let h = hover.read(cx);
            (h.on, h.round, h.sequence.unwrap_or(0))
        };
        let reduced = cx.reduce_motion();
        let size = self.size;
        let salt = self.frames.as_ptr().addr() as u64;
        let frame = |image: &Arc<Image>| {
            img(image.clone())
                .absolute()
                .left_0()
                .top_0()
                .size(px(size))
                .object_fit(ObjectFit::Contain)
        };
        let mut stage = div()
            .id(self.id.clone())
            .relative()
            .flex_none()
            .size(px(size))
            .on_hover(move |hovered: &bool, _, cx| {
                hover.update(cx, |h, cx| {
                    if *hovered && !h.on {
                        h.round += 1;
                        h.sequence = Some(pick_sequence(h.sequence, salt ^ u64::from(h.round)));
                    }
                    h.on = *hovered;
                    cx.notify();
                })
            })
            .child(frame(&self.frames[REST]));
        if on && !reduced {
            let steps = SEQUENCES[sequence];
            let length = steps.last().map_or(1000, |(end, _)| *end) + PAUSE_MS;
            for n in 1..FRAMES {
                if !steps.iter().any(|(_, f)| *f == n) {
                    continue;
                }
                stage = stage.child(frame(&self.frames[n]).opacity(0.).with_animation(
                    ElementId::Name(format!("{:?}-hover-{round}-{n}", self.id).into()),
                    Animation::new(std::time::Duration::from_millis(length.into())).repeat(),
                    move |el, t| {
                        let ms = (t * length as f32) as u32;
                        let shown = steps
                            .iter()
                            .find(|(end, _)| ms <= *end)
                            .map_or(REST, |(_, f)| *f);
                        el.opacity(if shown == n { 1. } else { 0. })
                    },
                ));
            }
        }
        stage
    }
}

pub(super) fn sidebar_tile(id: impl Into<ElementId>, icon: &TopicIcon) -> Div {
    tile(id, icon, 34.)
}

pub(super) fn small_sidebar_tile(id: impl Into<ElementId>, icon: &TopicIcon, size: f32) -> Div {
    tile(id, icon, size)
}

pub(super) fn tile(id: impl Into<ElementId>, icon: &TopicIcon, size: f32) -> Div {
    div().flex_none().size(px(size)).child(MaxIcon {
        id: id.into(),
        frames: max_frames(&icon.hedgehog),
        size,
    })
}

pub(super) fn picker(topic: TopicId, icon: &TopicIcon, cx: &Context<Desktop>) -> Popover {
    let owner = cx.entity().downgrade();
    Popover::new(SharedString::from(format!("topic-icon-picker-{topic}")))
        .trigger(
            Button::new("change-topic-icon")
                .ghost()
                .compact()
                .p_0()
                .size(px(28.))
                .accessibility_label("Change Hog icon")
                .tooltip("Change Hog icon")
                .child(tile("topic-icon-trigger", icon, 20.)),
        )
        .content(move |_, w, cx| {
            let Some(desktop) = owner.upgrade() else {
                return div();
            };
            let Some(topic) = desktop
                .read(cx)
                .states
                .iter()
                .find(|s| s.topic.id == topic)
                .map(|s| &s.topic)
            else {
                return div();
            };
            let id = topic.id;
            let icon = topic.display_icon();
            let search = w.use_keyed_state("topic-hedgehog-search", cx, |w, cx| {
                InputState::new(w, cx).placeholder("Search")
            });
            let query = search_terms(&search.read(cx).value());
            let results: Vec<_> = MAX
                .iter()
                .filter(|(slug, label, aliases, _)| matches_search(slug, label, aliases, &query))
                .collect();
            let choice = |value: &'static str, label: &'static str, image: Div, selected: bool| {
                let owner = owner.clone();
                Button::new(value)
                    .ghost()
                    .compact()
                    .p_0()
                    .size(px(CELL))
                    .cursor_pointer()
                    .accessibility_label(label)
                    .tooltip(label)
                    .selected(selected)
                    .child(
                        div()
                            .size_full()
                            .flex()
                            .items_center()
                            .justify_center()
                            .rounded(px(10.))
                            .when(selected, |cell| {
                                cell.border_2().border_color(rgb(ui::theme::color(ui::INK)))
                            })
                            .child(image),
                    )
                    .on_click(cx.listener(move |_, _, _, cx| {
                        let _ = owner.update(cx, |s, cx| {
                            if let Some(topic) = s.states.iter().find(|state| state.topic.id == id)
                            {
                                let mut icon = topic.topic.display_icon();
                                if icon.hedgehog != value {
                                    icon.hedgehog = value.into();
                                    s.issue(id, Command::SetTopicIcon { icon });
                                    cx.notify();
                                }
                            }
                        });
                        cx.notify();
                    }))
            };
            let mut hogs = ui::column().gap(px(GAP));
            for row in results.chunks(COLUMNS) {
                hogs = hogs.child(ui::row().flex_none().gap(px(GAP)).children(row.iter().map(
                    |&&(slug, label, _, _)| {
                        let preview = TopicIcon {
                            hedgehog: slug.into(),
                            color: icon.color.clone(),
                        };
                        choice(
                            slug,
                            label,
                            tile(SharedString::from(format!("pick-{slug}")), &preview, 28.),
                            slug == icon.hedgehog,
                        )
                    },
                )));
            }
            if results.is_empty() {
                hogs = hogs.child(ui::caption("Nothing matches your search.").py(px(8.)));
            }
            div().child(
                ui::column()
                    .w(px(COLUMNS as f32 * CELL + (COLUMNS - 1) as f32 * GAP))
                    .gap(px(8.))
                    .child(
                        Input::new(&search)
                            .aria_label("Search Hog icons")
                            .prefix(Icon::new(Glyph::Search).size(px(14.)))
                            .cleanable(true),
                    )
                    .child(
                        div()
                            .id(SharedString::from(format!(
                                "topic-hedgehogs-{}",
                                query.join(" ")
                            )))
                            .max_h(px(220.))
                            .overflow_y_scroll()
                            .child(hogs),
                    ),
            )
        })
}

#[cfg(test)]
mod tests {
    use super::{ART, matches_search, search_terms};

    #[test]
    fn search_finds_pictured_details_without_knowing_the_icon_name() {
        let matching_slugs = |query: &str| {
            let terms = search_terms(query);
            ART.iter()
                .filter(|(slug, label, aliases, _)| matches_search(slug, label, aliases, &terms))
                .map(|&(slug, _, _, _)| slug)
                .collect::<Vec<_>>()
        };

        assert_eq!(matching_slugs("skeleton HOSPITAL"), ["x-ray"]);
        assert_eq!(matching_slugs("xray"), ["x-ray"]);
        assert!(matching_slugs("can watering").contains(&"gardener-1"));
        assert!(matching_slugs("skeleton watering").is_empty());
    }
}

pub(super) const VIEW_PROPS: &[(&str, &[u8])] = &[
    (
        "anchor",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/anchor.png"
        )),
    ),
    (
        "balloon",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/balloon.png"
        )),
    ),
    (
        "bell",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/bell.png"
        )),
    ),
    (
        "book",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/book.png"
        )),
    ),
    (
        "bug",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/bug.png"
        )),
    ),
    (
        "calendar",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/calendar.png"
        )),
    ),
    (
        "camera",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/camera.png"
        )),
    ),
    (
        "chart",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/chart.png"
        )),
    ),
    (
        "chat-bubble",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/chat-bubble.png"
        )),
    ),
    (
        "clock",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/clock.png"
        )),
    ),
    (
        "cloud",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/cloud.png"
        )),
    ),
    (
        "coffee",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/coffee.png"
        )),
    ),
    (
        "coin",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/coin.png"
        )),
    ),
    (
        "compass",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/compass.png"
        )),
    ),
    (
        "credit-card",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/credit-card.png"
        )),
    ),
    (
        "crown",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/crown.png"
        )),
    ),
    (
        "dice",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/dice.png"
        )),
    ),
    (
        "envelope",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/envelope.png"
        )),
    ),
    (
        "film",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/film.png"
        )),
    ),
    (
        "fire",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/fire.png"
        )),
    ),
    (
        "flag",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/flag.png"
        )),
    ),
    (
        "flask",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/flask.png"
        )),
    ),
    (
        "gear",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/gear.png"
        )),
    ),
    (
        "gift",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/gift.png"
        )),
    ),
    (
        "globe",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/globe.png"
        )),
    ),
    (
        "headphones",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/headphones.png"
        )),
    ),
    (
        "heart",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/heart.png"
        )),
    ),
    (
        "hourglass",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/hourglass.png"
        )),
    ),
    (
        "house",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/house.png"
        )),
    ),
    (
        "key",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/key.png"
        )),
    ),
    (
        "laptop",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/laptop.png"
        )),
    ),
    (
        "leaf",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/leaf.png"
        )),
    ),
    (
        "lightbulb",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/lightbulb.png"
        )),
    ),
    (
        "lightning",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/lightning.png"
        )),
    ),
    (
        "lock",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/lock.png"
        )),
    ),
    (
        "magnifier",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/magnifier.png"
        )),
    ),
    (
        "map",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/map.png"
        )),
    ),
    (
        "megaphone",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/megaphone.png"
        )),
    ),
    (
        "microphone",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/microphone.png"
        )),
    ),
    (
        "moon",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/moon.png"
        )),
    ),
    (
        "music-note",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/music-note.png"
        )),
    ),
    (
        "paintbrush",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/paintbrush.png"
        )),
    ),
    (
        "paper-plane",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/paper-plane.png"
        )),
    ),
    (
        "pencil",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/pencil.png"
        )),
    ),
    (
        "phone",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/phone.png"
        )),
    ),
    (
        "piggy-bank",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/piggy-bank.png"
        )),
    ),
    (
        "puzzle",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/puzzle.png"
        )),
    ),
    (
        "rocket",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/rocket.png"
        )),
    ),
    (
        "rocket-ship-launch",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/rocket-ship-launch.png"
        )),
    ),
    (
        "seedling",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/seedling.png"
        )),
    ),
    (
        "shield",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/shield.png"
        )),
    ),
    (
        "shopping-bag",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/shopping-bag.png"
        )),
    ),
    (
        "star",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/star.png"
        )),
    ),
    (
        "sun",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/sun.png"
        )),
    ),
    (
        "target",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/target.png"
        )),
    ),
    (
        "trophy",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/trophy.png"
        )),
    ),
    (
        "umbrella",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/umbrella.png"
        )),
    ),
    (
        "user",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/user.png"
        )),
    ),
    (
        "users",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/users.png"
        )),
    ),
    (
        "wrench",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/props/wrench.png"
        )),
    ),
];

const VIEW_TILES: &[(&str, &[u8])] = &[
    (
        "blue",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/tiles/blue.png"
        )),
    ),
    (
        "pink",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/tiles/pink.png"
        )),
    ),
    (
        "mint",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/tiles/mint.png"
        )),
    ),
    (
        "butter",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/tiles/butter.png"
        )),
    ),
    (
        "peach",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/tiles/peach.png"
        )),
    ),
    (
        "lilac",
        include_bytes!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/assets/felt/tiles/lilac.png"
        )),
    ),
];

const VIEW_EMOJI: &[(&str, &str)] = &[
    ("✨", "star"),
    ("⭐", "star"),
    ("🚀", "rocket"),
    ("📊", "chart"),
    ("📈", "chart"),
    ("📉", "chart"),
    ("🗂️", "book"),
    ("📚", "book"),
    ("📖", "book"),
    ("📌", "flag"),
    ("🚩", "flag"),
    ("📅", "calendar"),
    ("🗓️", "calendar"),
    ("🌿", "leaf"),
    ("🍃", "leaf"),
    ("🌱", "seedling"),
    ("📝", "pencil"),
    ("✏️", "pencil"),
    ("💡", "lightbulb"),
    ("🔭", "magnifier"),
    ("🔍", "magnifier"),
    ("🔎", "magnifier"),
    ("🧭", "compass"),
    ("🎯", "target"),
    ("🐛", "bug"),
    ("🐞", "bug"),
    ("💰", "coin"),
    ("🪙", "coin"),
    ("🐷", "piggy-bank"),
    ("🔒", "lock"),
    ("🔐", "lock"),
    ("🔑", "key"),
    ("⚙️", "gear"),
    ("🔧", "wrench"),
    ("🛠️", "wrench"),
    ("🏠", "house"),
    ("🛒", "shopping-bag"),
    ("🛍️", "shopping-bag"),
    ("💳", "credit-card"),
    ("❤️", "heart"),
    ("🔔", "bell"),
    ("⏰", "clock"),
    ("🕐", "clock"),
    ("⏳", "hourglass"),
    ("🎨", "paintbrush"),
    ("📷", "camera"),
    ("🎬", "film"),
    ("🎵", "music-note"),
    ("🎧", "headphones"),
    ("🎤", "microphone"),
    ("📞", "phone"),
    ("📱", "phone"),
    ("💬", "chat-bubble"),
    ("👥", "users"),
    ("👤", "user"),
    ("☁️", "cloud"),
    ("☀️", "sun"),
    ("🌙", "moon"),
    ("⚡", "lightning"),
    ("🔥", "fire"),
    ("☂️", "umbrella"),
    ("⚓", "anchor"),
    ("🧪", "flask"),
    ("🎲", "dice"),
    ("👑", "crown"),
    ("🎈", "balloon"),
    ("🏆", "trophy"),
    ("🛡️", "shield"),
    ("🧩", "puzzle"),
    ("🌍", "globe"),
    ("🌎", "globe"),
    ("🎁", "gift"),
    ("✉️", "envelope"),
    ("📧", "envelope"),
    ("📣", "megaphone"),
    ("📢", "megaphone"),
    ("💻", "laptop"),
    ("☕", "coffee"),
    ("🗺️", "map"),
    ("✈️", "paper-plane"),
];

static VIEW_PROP_IMAGES: LazyLock<BTreeMap<&str, Arc<Image>>> = LazyLock::new(|| {
    VIEW_PROPS
        .iter()
        .map(|(n, b)| {
            (
                *n,
                Arc::new(Image::from_bytes(ImageFormat::Png, b.to_vec())),
            )
        })
        .collect()
});

static VIEW_TILE_IMAGES: LazyLock<BTreeMap<&str, Arc<Image>>> = LazyLock::new(|| {
    VIEW_TILES
        .iter()
        .map(|(n, b)| {
            (
                *n,
                Arc::new(Image::from_bytes(ImageFormat::Png, b.to_vec())),
            )
        })
        .collect()
});

pub(super) fn view_prop(icon: &str) -> &'static str {
    if let Some((name, _)) = VIEW_PROPS.iter().find(|(name, _)| *name == icon) {
        return name;
    }
    if let Some((_, name)) = VIEW_EMOJI.iter().find(|(emoji, _)| *emoji == icon) {
        return name;
    }
    let index = icon
        .bytes()
        .fold(0usize, |h, b| h.wrapping_mul(31).wrapping_add(b.into()));
    VIEW_PROPS[index % VIEW_PROPS.len()].0
}

fn view_tile_color(color: &str) -> &'static str {
    match color {
        "orange" => "peach",
        "teal" | "moss" => "mint",
        "plum" => "lilac",
        "mustard" => "butter",
        "brick" => "pink",
        _ => "blue",
    }
}

#[derive(IntoElement)]
pub(super) struct FeltView {
    id: ElementId,
    tile: Arc<Image>,
    prop: Arc<Image>,
    size: f32,
}

impl RenderOnce for FeltView {
    fn render(self, w: &mut Window, cx: &mut App) -> impl IntoElement {
        let hover = w.use_keyed_state(self.id.clone(), cx, |_, _| Hover::default());
        let (on, round) = {
            let h = hover.read(cx);
            (h.on, h.round)
        };
        let reduced = cx.reduce_motion();
        let size = self.size;
        let prop = img(self.prop.clone())
            .absolute()
            .left(px(size * 0.22))
            .top(px(size * 0.32))
            .size(px(size * 0.56))
            .object_fit(ObjectFit::Contain);
        let prop = if on && !reduced {
            prop.with_animation(
                ElementId::Name(format!("{:?}-lift-{round}", self.id).into()),
                Animation::new(std::time::Duration::from_millis(700)),
                move |el, t| {
                    el.top(px(
                        size * 0.32 - (t * std::f32::consts::PI).sin() * size * 0.05
                    ))
                },
            )
            .into_any_element()
        } else {
            prop.into_any_element()
        };
        div()
            .id(self.id.clone())
            .relative()
            .flex_none()
            .size(px(size))
            .on_hover(move |hovered: &bool, _, cx| {
                hover.update(cx, |h, cx| {
                    if *hovered && !h.on {
                        h.round += 1;
                    }
                    h.on = *hovered;
                    cx.notify();
                })
            })
            .child(
                img(self.tile.clone())
                    .absolute()
                    .left_0()
                    .top_0()
                    .size(px(size))
                    .object_fit(ObjectFit::Contain),
            )
            .child(prop)
    }
}

pub(super) fn view_tile(id: impl Into<ElementId>, icon: &str, color: &str, size: f32) -> Div {
    div().flex_none().size(px(size)).child(FeltView {
        id: id.into(),
        tile: VIEW_TILE_IMAGES[view_tile_color(color)].clone(),
        prop: VIEW_PROP_IMAGES[view_prop(icon)].clone(),
        size,
    })
}
