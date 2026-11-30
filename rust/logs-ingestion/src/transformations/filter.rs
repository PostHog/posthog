//! Port of `transformations/log-transformation-filter.ts`.

use crate::filter_group::{match_filter_group, FilterGroupNode};
use crate::js::JsValue;
use crate::record::LogRecord;

#[derive(Debug, Clone)]
pub enum LogFilter {
    All,
    None,
    Group(FilterGroupNode),
}

fn prop<'a>(value: &'a JsValue, name: &str) -> Option<&'a JsValue> {
    match value {
        JsValue::Object(o) => o.get(name),
        _ => None,
    }
}

/// Arrays are objects in JavaScript, so `hasLeaf` counts them as leaves.
fn has_leaf(node: &JsValue) -> bool {
    match node {
        JsValue::Object(_) | JsValue::Array(_) => {}
        _ => return false,
    }
    match (prop(node, "type"), prop(node, "values")) {
        (Some(JsValue::String(t)), Some(JsValue::Array(values))) if t == "AND" || t == "OR" => {
            values.iter().any(has_leaf)
        }
        _ => true,
    }
}

impl LogFilter {
    /// A group that does not parse, or throws while parsing, matches no record.
    pub fn compile(filters: &JsValue) -> Self {
        let raw = prop(filters, "filter_group").unwrap_or(&JsValue::Null);
        if !has_leaf(raw) {
            return LogFilter::All;
        }
        match crate::sampling::parse_filter_group(raw) {
            Ok(Some(group)) => LogFilter::Group(group),
            _ => LogFilter::None,
        }
    }

    /// A throw while matching skips the record, like the TypeScript catch.
    pub fn matches(&self, record: &LogRecord) -> bool {
        match self {
            LogFilter::All => true,
            LogFilter::None => false,
            LogFilter::Group(group) => match_filter_group(group, record).unwrap_or(false),
        }
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use super::*;
    use crate::avro::{AvroMap, AvroValue};
    use crate::js::json_parse;

    fn record(attrs: &[(&str, &str)]) -> LogRecord {
        LogRecord::from_value(AvroValue::Record(vec![
            (Arc::from("body"), AvroValue::String("hello".into())),
            (Arc::from("severity_text"), AvroValue::Null),
            (
                Arc::from("attributes"),
                AvroValue::Map(AvroMap::from_strings(attrs.iter().copied())),
            ),
        ]))
    }

    fn compile(json: &str) -> LogFilter {
        LogFilter::compile(&json_parse(json).unwrap())
    }

    #[test]
    fn compiles_like_the_typescript_filter() {
        let r = record(&[("level", "\"warn\"")]);
        for all in [
            "null",
            "{}",
            r#"{"filter_group":null}"#,
            r#"{"filter_group":{"type":"AND","values":[{"type":"AND","values":[]}]}}"#,
        ] {
            assert!(compile(all).matches(&r), "{all}");
        }
        for none in [
            r#"{"filter_group":[{"key":"level","operator":"exact","value":"warn"}]}"#,
            r#"{"filter_group":{"type":"AND","values":[{"type":"AND","values":[{"key":"__defineGetter__","operator":"is_set"}]}]}}"#,
            r#"{"filter_group":{"type":"AND","values":[{"type":"AND","values":[{"key":"level","operator":"exact","value":"error"}]}]}}"#,
        ] {
            assert!(!compile(none).matches(&r), "{none}");
        }
        let group = r#"{"filter_group":{"type":"AND","values":[{"type":"AND","values":[{"key":"level","operator":"exact","value":"warn"}]}]}}"#;
        assert!(compile(group).matches(&r));
    }
}
