//! Load YAML nodes with Saphyr, then convert the JSON-compatible subset.
//! Scalar resolution belongs to the loader; custom tags are annotations.

use std::borrow::Cow;

use saphyr::{LoadableYamlNode, MarkedYaml, Scalar, Tag, YamlData, YamlLoader};
use saphyr_parser::{Event, Parser, SpannedEventReceiver};
use serde_json::Value;

pub(crate) fn load(source: &str) -> Result<Value, String> {
    // Saphyr's node loader currently keeps the last value for duplicate keys.
    let documents = MarkedYaml::load_from_str(source).map_err(|error| error.to_string())?;
    let [document] = documents.as_slice() else {
        return Err("expected one mapping document".into());
    };
    let value = to_json(document)?;
    if !value.is_object() {
        return Err("expected one mapping document".into());
    }
    Ok(value)
}

const INVALID_CEILING: &str = "expected one YAML or JSON mapping";

pub(crate) fn load_ceiling(source: &str) -> Result<Value, &'static str> {
    // The node loader resolves scalars and aliases, but its maps discard repeated
    // keys. Preserve each map as a tagged sequence of its original key/value pairs.
    // As in to_json, input collection tags are annotations and do not affect shape.
    let mapping = Tag {
        handle: "!".into(),
        suffix: "mapping".into(),
    };
    let mut loader = YamlLoader::<MarkedYaml>::default();
    for next in Parser::new_from_str(source) {
        let (event, span) = next.map_err(|_| INVALID_CEILING)?;
        let event = match event {
            Event::MappingStart(anchor, _) => {
                Event::SequenceStart(anchor, Some(Cow::Borrowed(&mapping)))
            }
            Event::MappingEnd => Event::SequenceEnd,
            Event::SequenceStart(anchor, _) => Event::SequenceStart(anchor, None),
            other => other,
        };
        loader.on_event(event, span);
    }
    let documents = loader.into_documents();
    let [document] = documents.as_slice() else {
        return Err(INVALID_CEILING);
    };
    let value = ceiling_json(document)?;
    value.is_object().then_some(value).ok_or(INVALID_CEILING)
}

fn ceiling_json(node: &MarkedYaml<'_>) -> Result<Value, &'static str> {
    match &node.data {
        YamlData::Tagged(_, inner) if let YamlData::Sequence(pairs) = &inner.data => {
            let mut mapping = serde_json::Map::new();
            let (pairs, []) = pairs.as_chunks::<2>() else {
                return Err(INVALID_CEILING);
            };
            for [key, value] in pairs {
                let Value::String(key) = to_json(key).map_err(|_| INVALID_CEILING)? else {
                    return Err(INVALID_CEILING);
                };
                if mapping.insert(key, ceiling_json(value)?).is_some() {
                    return Err("duplicate mapping key");
                }
            }
            Ok(Value::Object(mapping))
        }
        YamlData::Sequence(values) => values.iter().map(ceiling_json).collect(),
        _ => to_json(node).map_err(|_| INVALID_CEILING),
    }
}

pub(super) fn quoted(source: &str) -> Result<Value, String> {
    let documents = MarkedYaml::load_from_str(source).map_err(|error| error.to_string())?;
    let [document] = documents.as_slice() else {
        return Err("expected one quoted string".into());
    };
    to_json(document)
}

pub(super) fn scalar(value: &Scalar<'_>) -> Result<Value, String> {
    Ok(match value {
        Scalar::Null => Value::Null,
        Scalar::Boolean(value) => (*value).into(),
        Scalar::Integer(value) => (*value).into(),
        Scalar::FloatingPoint(value) => serde_json::Number::from_f64(value.0)
            .ok_or("non-finite numbers are unsupported")?
            .into(),
        Scalar::String(value) => value.as_ref().into(),
    })
}

fn to_json(node: &MarkedYaml<'_>) -> Result<Value, String> {
    let error = |message: &str| {
        format!(
            "line {}, column {}: {message}",
            node.span.start.line(),
            node.span.start.col() + 1
        )
    };
    match &node.data {
        YamlData::Value(value) => scalar(value).map_err(|message| error(&message)),
        YamlData::Sequence(values) => values.iter().map(to_json).collect(),
        YamlData::Mapping(values) => values
            .iter()
            .map(|(key, value)| {
                let Value::String(key) = to_json(key)? else {
                    return Err(error("mapping keys must be strings"));
                };
                Ok((key, to_json(value)?))
            })
            .collect::<Result<serde_json::Map<_, _>, _>>()
            .map(Value::Object),
        YamlData::Tagged(_, value) => to_json(value),
        _ => Err(error("invalid or unresolved YAML value")),
    }
}
