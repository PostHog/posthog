use super::*;
use meep_wire::table::{self, Table};
use serde_json::Value;
use std::ops::Range;

const PAGE: usize = 40;
const SOURCE_CHARS: usize = 80_000;

struct Lines {
    index: Vec<(usize, Range<usize>)>,
    page: usize,
    records: Vec<serde_json::Result<Value>>,
}

impl Lines {
    fn new(source: &str) -> Self {
        let mut index = Vec::new();
        let mut offset = 0;
        for (i, line) in source.split_inclusive('\n').enumerate() {
            let end = offset + line.len();
            if !line.trim().is_empty() {
                index.push((i + 1, offset..end));
            }
            offset = end;
        }
        let mut lines = Self {
            index,
            page: 0,
            records: Vec::new(),
        };
        lines.load(0, source);
        lines
    }

    fn load(&mut self, page: usize, source: &str) {
        self.page = page;
        self.records = self
            .index
            .iter()
            .skip(page * PAGE)
            .take(PAGE)
            .map(|(_, range)| {
                serde_json::from_str(source[range.clone()].trim_end_matches(['\r', '\n']))
            })
            .collect();
    }
}

enum Data {
    Document(Value),
    Lines(Lines),
    Grid,
    Invalid(String),
}

#[derive(Clone, Copy, PartialEq)]
enum Mode {
    Report,
    Table,
    Tree,
    Records,
    Source,
}

impl Mode {
    fn label(self) -> &'static str {
        match self {
            Self::Report => "Report",
            Self::Table => "Table",
            Self::Tree => "Tree",
            Self::Records => "Records",
            Self::Source => "Source",
        }
    }
}

pub(super) struct Explorer {
    source: String,
    language: String,
    data: Data,
    table: Option<Table>,
    report: Option<String>,
    mode: Mode,
    expanded: HashSet<String>,
    pages: BTreeMap<String, usize>,
}

impl Explorer {
    pub(super) fn new(path: &str, source: &str) -> Self {
        let source_text = source.trim_start_matches('\u{feff}');
        let ext = table::extension(path);
        let language = match ext.as_str() {
            "jsonl" | "ndjson" => "json",
            "yml" => "yaml",
            _ => &ext,
        }
        .to_owned();
        let mut table = None;
        let mut report = None;
        let data = match ext.as_str() {
            "jsonl" | "ndjson" => Data::Lines(Lines::new(source_text)),
            "csv" | "tsv" => match table::read(path, source_text.as_bytes()) {
                Ok(grid) => {
                    table = Some(grid);
                    Data::Grid
                }
                Err(e) => Data::Invalid(e.to_string()),
            },
            ext => {
                let parsed = if matches!(ext, "yml" | "yaml") {
                    serde_saphyr::from_multiple::<Value>(source_text)
                        .map(|mut docs| {
                            if docs.len() == 1 {
                                docs.remove(0)
                            } else {
                                Value::Array(docs)
                            }
                        })
                        .map_err(|e| e.to_string())
                } else {
                    serde_json::from_str(source_text).map_err(|e| e.to_string())
                };
                match parsed {
                    Ok(value) => {
                        let value = if path.starts_with("Routine results/") {
                            routine_payload(&value).unwrap_or_else(|| {
                                report = super::previews::routine_report(&value);
                                value
                            })
                        } else {
                            value
                        };
                        table = Table::try_from(&value)
                            .ok()
                            .filter(|t| !t.columns.is_empty());
                        Data::Document(value)
                    }
                    Err(error) => Data::Invalid(error),
                }
            }
        };
        let mode = if report.is_some() {
            Mode::Report
        } else if table.is_some() {
            Mode::Table
        } else {
            match data {
                Data::Lines(_) => Mode::Records,
                Data::Document(_) => Mode::Tree,
                _ => Mode::Source,
            }
        };
        Self {
            source: source_text.to_owned(),
            language,
            report,
            data,
            table,
            mode,
            expanded: HashSet::new(),
            pages: BTreeMap::new(),
        }
    }

    fn pager(&self, path: &str, page: usize, total: usize, cx: &Context<Self>) -> Div {
        let mut bar = ui::row().justify_end().child(ui::caption(format!(
            "{}–{} of {total}",
            page * PAGE + 1,
            ((page + 1) * PAGE).min(total)
        )));
        for (label, icon, next) in [
            ("Previous page", Glyph::ChevronLeft, page.checked_sub(1)),
            (
                "Next page",
                Glyph::ChevronRight,
                ((page + 1) * PAGE < total).then_some(page + 1),
            ),
        ] {
            let Some(next) = next else { continue };
            let path = path.to_owned();
            bar = bar.child(
                ui::icon_button(format!("{label}-{path}"), icon, label)
                    .tooltip(label)
                    .on_click(cx.listener(move |s, _, _, cx| {
                        if let Data::Lines(lines) = &mut s.data
                            && path.is_empty()
                        {
                            lines.load(next, &s.source);
                            s.expanded.clear();
                            s.pages.clear();
                        } else {
                            s.pages.insert(path.clone(), next);
                        }
                        cx.notify();
                    })),
            );
        }
        bar
    }

    fn children(&self, value: &Value, path: &str, cx: &Context<Self>) -> Div {
        let mut group = ui::column().gap_0();
        let page = self.pages.get(path).copied().unwrap_or_default();
        let len = match value {
            Value::Array(items) => {
                for (index, child) in items.iter().enumerate().skip(page * PAGE).take(PAGE) {
                    group = group.child(self.node(
                        index.to_string(),
                        child,
                        format!("{path}/{index}"),
                        cx,
                    ));
                }
                items.len()
            }
            Value::Object(fields) => {
                for (key, child) in fields.iter().skip(page * PAGE).take(PAGE) {
                    let escaped = key.replace('~', "~0").replace('/', "~1");
                    group =
                        group.child(self.node(key.clone(), child, format!("{path}/{escaped}"), cx));
                }
                fields.len()
            }
            _ => return group,
        };
        if len > PAGE {
            group = group.child(self.pager(path, page, len, cx));
        }
        group
    }

    fn node(&self, label: String, value: &Value, path: String, cx: &Context<Self>) -> Div {
        let branch = match value {
            Value::Object(fields) => !fields.is_empty(),
            Value::Array(items) => !items.is_empty(),
            _ => false,
        };
        let preview = summary(value);
        let expandable = branch || value.as_str().is_some_and(|s| !s.is_empty());
        let open = self.expanded.contains(&path);
        let mut row = ui::row()
            .gap(px(8.))
            .text_size(px(13.))
            .min_h(px(32.))
            .py(px(4.))
            .px(px(6.))
            .border_b_1()
            .border_color(ui::ink(16));
        row = row.child(if expandable {
            ui::nav::glyph(
                if open {
                    Glyph::ChevronDown
                } else {
                    Glyph::ChevronRight
                },
                false,
            )
        } else {
            div().w(px(16.)).flex_none()
        });
        row = row
            .child(
                div()
                    .max_w(relative(0.45))
                    .truncate()
                    .font_weight(FontWeight::MEDIUM)
                    .child(label.clone()),
            )
            .child(
                ui::caption(preview)
                    .font_family("Menlo")
                    .min_w_0()
                    .truncate()
                    .text_color(rgb(ui::theme::named(match value {
                        Value::String(_) => "positive",
                        Value::Number(_) => "accent",
                        Value::Bool(_) => "purple",
                        _ => "secondary",
                    })
                    .unwrap_or(ui::SECONDARY))),
            );
        let mut node = ui::column().gap_0();
        if expandable {
            let id = path.clone();
            node = node.child(
                ui::button(format!("field-{path}"), "")
                    .w_full()
                    .p_0()
                    .child(row.w_full())
                    .accessibility_label(format!(
                        "{} {label}",
                        if open { "Collapse" } else { "Expand" }
                    ))
                    .on_click(cx.listener(move |s, _, _, cx| {
                        if !s.expanded.remove(&id) {
                            s.expanded.insert(id.clone());
                        }
                        cx.notify();
                    })),
            );
        } else {
            node = node.child(row);
        }
        if open {
            let body = if branch {
                self.children(value, &path, cx)
            } else {
                div()
                    .p(px(8.))
                    .child(value.as_str().unwrap_or_default().to_owned())
            };
            node = node.child(
                div()
                    .ml(px(11.))
                    .border_l_1()
                    .border_color(ui::ink(28))
                    .pl(px(7.))
                    .child(body),
            );
        }
        node
    }

    fn records(&self, lines: &Lines, cx: &Context<Self>) -> Div {
        if lines.index.is_empty() {
            return ui::caption("This file has no records.");
        }
        let mut body = ui::column().gap_0();
        if lines.index.len() > PAGE {
            body = body.child(self.pager("", lines.page, lines.index.len(), cx));
        }
        for (i, record) in lines.records.iter().enumerate() {
            let (line, range) = &lines.index[lines.page * PAGE + i];
            let label = format!("Line {line}");
            body = body.child(match record {
                Ok(value) => self.node(label, value, format!("/{line}"), cx),
                Err(error) => ui::column()
                    .gap(px(2.))
                    .p(px(6.))
                    .border_b_1()
                    .border_color(ui::ink(16))
                    .child(
                        ui::caption(format!(
                            "{label} · Invalid JSON at column {}",
                            error.column()
                        ))
                        .text_color(rgb(ui::theme::color(ui::DANGER))),
                    )
                    .child(
                        div()
                            .font_family("Menlo")
                            .text_size(px(12.))
                            .truncate()
                            .child(short(&self.source[range.clone()])),
                    ),
            });
        }
        body
    }
}

fn short(text: &str) -> String {
    let mut chars = text.chars();
    let mut preview: String = chars.by_ref().take(90).collect();
    if chars.next().is_some() {
        preview.push('…');
    }
    preview.replace('\n', " ")
}

fn summary(value: &Value) -> String {
    match value {
        Value::Array(items) => format!("[{}]", count(items.len(), "item", "items")),
        Value::Object(fields) if fields.is_empty() => "{}".into(),
        Value::Object(fields) => {
            let mut parts = fields
                .iter()
                .take(3)
                .map(|(k, v)| {
                    let val = match v {
                        Value::Object(_) => "{…}".into(),
                        Value::Array(_) => "[…]".into(),
                        _ => summary(v),
                    };
                    format!("{}: {val}", short(k))
                })
                .collect::<Vec<_>>();
            if fields.len() > 3 {
                parts.push("…".into());
            }
            format!("{{ {} }}", parts.join(", "))
        }
        Value::String(s) => format!("{:?}", short(s)),
        other => other.to_string(),
    }
}

fn routine_payload(envelope: &Value) -> Option<Value> {
    if let Some(data) = envelope
        .get("structuredContent")
        .filter(|v| v.is_object() || v.is_array())
    {
        return Some(data.clone());
    }
    let blocks = envelope.get("content")?.as_array()?;
    let mut values = Vec::with_capacity(blocks.len());
    for block in blocks {
        if block.get("type")?.as_str()? != "text" {
            return None;
        }
        let value: Value = serde_json::from_str(block.get("text")?.as_str()?).ok()?;
        if !value.is_object() && !value.is_array() {
            return None;
        }
        values.push(value);
    }
    match values.len() {
        0 => None,
        1 => values.pop(),
        _ => Some(Value::Array(values)),
    }
}

fn count(n: usize, one: &str, many: &str) -> String {
    format!("{n} {}", if n == 1 { one } else { many })
}

impl Render for Explorer {
    fn render(&mut self, _: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let mut modes = Vec::new();
        if self.report.is_some() {
            modes.push(Mode::Report);
        }
        if self.table.is_some() {
            modes.push(Mode::Table);
        }
        match self.data {
            Data::Document(_) => modes.push(Mode::Tree),
            Data::Lines(_) => modes.push(Mode::Records),
            _ => {}
        }
        modes.push(Mode::Source);
        let detail = match (&self.data, self.mode) {
            (_, Mode::Table) => self.table.as_ref().map(|t| {
                if t.rows.len() > 200 {
                    "First 200 rows".into()
                } else {
                    count(t.rows.len(), "row", "rows")
                }
            }),
            (Data::Lines(lines), _) => Some(count(lines.index.len(), "record", "records")),
            (Data::Document(Value::Object(fields)), Mode::Tree) => {
                Some(count(fields.len(), "field", "fields"))
            }
            (Data::Document(Value::Array(items)), Mode::Tree) => {
                Some(count(items.len(), "item", "items"))
            }
            _ => None,
        };
        let mut view = ui::column().w_full().gap(px(12.));
        if modes.len() > 1 {
            let labels: Vec<_> = modes.iter().map(|m| m.label()).collect();
            let selected = modes
                .iter()
                .position(|m| *m == self.mode)
                .unwrap_or_default();
            view = view.child(
                ui::row()
                    .justify_between()
                    .child(
                        ui::tabs("file-modes", &labels, selected).on_click(cx.listener(
                            move |s, i, _, cx| {
                                s.mode = modes[*i];
                                cx.notify();
                            },
                        )),
                    )
                    .children(detail.map(ui::caption)),
            );
        }
        let body = match (&self.data, self.mode) {
            (_, Mode::Report) if let Some(report) = &self.report => div().w_full().child(
                meep_shell::transcript::chat_markdown("file-report".into(), report.clone()),
            ),
            (_, Mode::Table) if let Some(table) = &self.table => super::tables::render(table),
            (Data::Lines(lines), Mode::Records) => self.records(lines, cx),
            (Data::Document(value), Mode::Tree) => match value {
                Value::Array(a) if !a.is_empty() => self.children(value, "", cx),
                Value::Object(o) if !o.is_empty() => self.children(value, "", cx),
                _ => self.node("Value".into(), value, String::new(), cx),
            },
            _ => {
                let mut chars = self.source.chars();
                let shown: String = chars.by_ref().take(SOURCE_CHARS).collect();
                let mut body = ui::column().gap(px(8.));
                if let Data::Invalid(error) = &self.data {
                    body = body.child(ui::caption(format!(
                        "Couldn’t read the file structure. {error}"
                    )));
                }
                if chars.next().is_some() {
                    body = body.child(ui::caption("Showing the first 80,000 characters."));
                }
                body.child(super::previews::code_block(
                    "file-source",
                    &shown,
                    &self.language,
                ))
            }
        };
        view.child(body)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[core::prelude::v1::test]
    fn routine_tool_results_open_as_rows_and_preserve_source() {
        let result = serde_json::json!({"results":[{"name":"Sample","note":"Two\nlines"}]});
        for envelope in [
            serde_json::json!({"structuredContent":result, "content":[{"type":"text","text":"Finished"}]}),
            serde_json::json!({"content":[{"type":"text","text":result.to_string()}]}),
        ] {
            let source = envelope.to_string();
            let viewer = Explorer::new("Routine results/run/output.json", &source);
            assert!(viewer.mode == Mode::Table);
            assert_eq!(viewer.table.unwrap().rows, [["Sample", "Two\nlines"]]);
            assert!(matches!(viewer.data, Data::Document(value) if value == result));
            assert_eq!(viewer.source, source);
        }
    }

    #[core::prelude::v1::test]
    fn json_lines_keep_source_positions_and_recover_after_errors_across_pages() {
        let mut source = "true\r\n".repeat(PAGE);
        source.push_str("\r\n{bad}\r\n{\"city\":\"Málaga\"}");
        let mut viewer = Explorer::new("events.NDJSON", &source);
        let Data::Lines(lines) = &mut viewer.data else {
            panic!("expected records")
        };
        assert_eq!(lines.records.len(), PAGE);
        lines.load(1, &viewer.source);
        assert_eq!(lines.index[PAGE].0, PAGE + 2);
        assert!(lines.records[0].is_err());
        assert_eq!(lines.records[1].as_ref().unwrap()["city"], "Málaga");
    }

    #[core::prelude::v1::test]
    fn yaml_documents_keep_nested_values_and_scalar_types() {
        let viewer = Explorer::new("config.YML", "run:\n  count: 3\n---\nenabled: false\n");
        let Data::Document(value) = viewer.data else {
            panic!("expected documents")
        };
        assert_eq!(
            value,
            serde_json::json!([{"run":{"count":3}},{"enabled":false}])
        );
    }
}
