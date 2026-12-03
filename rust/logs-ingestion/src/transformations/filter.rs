//! Port of `transformations/log-transformation-filter.ts`.

use crate::filter_group::{
    match_filter_group_with, FilterGroupNode, FilterNode, MAX_FILTER_GROUP_DEPTH,
};
use crate::js::JsValue;
use crate::record::LogRecord;

#[derive(Debug, Clone)]
pub enum LogFilter {
    All,
    Invalid,
    Group(FilterGroupNode),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LogFilterResult {
    Match,
    Skip,
    /// The filter cannot be evaluated. The caller fails the function instead of skipping it.
    Invalid,
}

fn prop<'a>(value: &'a JsValue, name: &str) -> Option<&'a JsValue> {
    match value {
        JsValue::Object(o) => o.get(name),
        _ => None,
    }
}

/// True only for a well-formed tree of AND/OR groups with no leaves, within the depth limit.
fn is_empty_group_tree(node: &JsValue, depth: usize) -> bool {
    if depth > MAX_FILTER_GROUP_DEPTH {
        return false;
    }
    match (prop(node, "type"), prop(node, "values")) {
        (Some(JsValue::String(t)), Some(JsValue::Array(values))) if t == "AND" || t == "OR" => {
            values
                .iter()
                .all(|child| is_empty_group_tree(child, depth + 1))
        }
        _ => false,
    }
}

fn has_empty_group(group: &FilterGroupNode) -> bool {
    group.values.is_empty()
        || group.values.iter().any(|child| match child {
            FilterNode::Group(g) => has_empty_group(g),
            FilterNode::Leaf(_) => false,
        })
}

impl LogFilter {
    pub fn compile(filters: &JsValue) -> Self {
        let raw = match prop(filters, "filter_group") {
            None | Some(JsValue::Null) => return LogFilter::All,
            Some(raw) => raw,
        };
        if is_empty_group_tree(raw, 0) {
            return LogFilter::All;
        }
        match crate::sampling::parse_filter_group(raw) {
            // An empty group next to real filters never matches, which would silently disable the function.
            Ok(Some(group)) if !has_empty_group(&group) => LogFilter::Group(group),
            _ => LogFilter::Invalid,
        }
    }

    /// A missing field matches negated operators, as in HogQL, so the filter selects what the Logs UI shows.
    pub fn evaluate(&self, record: &LogRecord) -> LogFilterResult {
        match self {
            LogFilter::All => LogFilterResult::Match,
            LogFilter::Invalid => LogFilterResult::Invalid,
            LogFilter::Group(group) => match match_filter_group_with(group, record, true) {
                Ok(true) => LogFilterResult::Match,
                Ok(false) => LogFilterResult::Skip,
                Err(_) => LogFilterResult::Invalid,
            },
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

    fn evaluate(json: &str, r: &LogRecord) -> LogFilterResult {
        LogFilter::compile(&json_parse(json).unwrap()).evaluate(r)
    }

    #[test]
    fn evaluates_like_the_typescript_filter() {
        let r = record(&[("level", "\"warn\"")]);
        let leaf = |op: &str, key: &str, value: &str| {
            format!(
                r#"{{"filter_group":{{"type":"AND","values":[{{"type":"AND","values":[{{"key":"{key}","operator":"{op}","value":"{value}"}}]}}]}}}}"#
            )
        };
        let cases = [
            ("null".to_string(), LogFilterResult::Match),
            ("{}".to_string(), LogFilterResult::Match),
            (r#"{"filter_group":null}"#.to_string(), LogFilterResult::Match),
            (
                r#"{"filter_group":{"type":"AND","values":[{"type":"OR","values":[]}]}}"#.to_string(),
                LogFilterResult::Match,
            ),
            (r#"{"filter_group":"bad"}"#.to_string(), LogFilterResult::Invalid),
            (
                r#"{"filter_group":{"type":"AND","values":[null]}}"#.to_string(),
                LogFilterResult::Invalid,
            ),
            (
                r#"{"filter_group":[{"key":"level","operator":"exact","value":"warn"}]}"#.to_string(),
                LogFilterResult::Invalid,
            ),
            (
                r#"{"filter_group":{"type":"AND","values":[{"type":"AND","values":[{"key":"__defineGetter__","operator":"is_set"}]}]}}"#.to_string(),
                LogFilterResult::Invalid,
            ),
            (
                r#"{"filter_group":{"type":"AND","values":[{"type":"OR","values":[]},{"type":"AND","values":[{"key":"level","operator":"exact","value":"warn"}]}]}}"#.to_string(),
                LogFilterResult::Invalid,
            ),
            (leaf("exact", "level", "warn"), LogFilterResult::Match),
            (leaf("exact", "level", "error"), LogFilterResult::Skip),
            (leaf("is_not", "env", "prod"), LogFilterResult::Match),
            (leaf("exact", "env", "prod"), LogFilterResult::Skip),
        ];
        for (json, expected) in cases {
            assert_eq!(evaluate(&json, &r), expected, "{json}");
        }
    }
}
