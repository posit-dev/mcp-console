//! Compare explicit proxy grants for launch warnings. The native proxy owns
//! validation and enforces its policy independently of this advisory result.

use std::collections::{BTreeSet, HashSet};
use std::fmt::Write as _;
use std::net::Ipv6Addr;

use regex_automata::dfa::{Automaton, StartKind, dense};
use regex_automata::{Anchored, Input, MatchKind, nfa::thompson, util::syntax};

pub(super) fn narrowed(
    requested_allow: &[String],
    requested_deny: &[String],
    ceiling_allow_only: Option<&[String]>,
    ceiling_deny: &[String],
) -> Option<bool> {
    let allow_unchanged = ceiling_allow_only.is_none_or(|allow| {
        allow == requested_allow || allow.iter().any(|pattern| pattern.trim() == "*")
    });
    if requested_allow.is_empty()
        || (allow_unchanged && (ceiling_deny.is_empty() || ceiling_deny == requested_deny))
    {
        return Some(false);
    }
    let groups = [
        requested_allow,
        requested_deny,
        ceiling_allow_only.unwrap_or_default(),
        ceiling_deny,
    ];
    // The advisory cannot delay a launch indefinitely. For unusually large
    // inputs or automata, leave the comparison inconclusive.
    if groups
        .iter()
        .flat_map(|group| group.iter())
        .map(|s| s.len() + 1)
        .sum::<usize>()
        > 16 * 1024
    {
        return None;
    }
    let mut addresses = BTreeSet::new();
    let mut expressions = Vec::from(groups.map(|group| {
        if group.is_empty() {
            return "[a&&b]".to_owned(); // Empty byte class.
        }
        let alternatives = group
            .iter()
            .map(|pattern| expression(pattern, &mut addresses))
            .collect::<Vec<_>>();
        format!("(?:{})\\z", alternatives.join("|"))
    }));
    // A wildcard consumes a byte, but the completed hostname must be UTF-8.
    // DNS normalization removes trailing dots. A zone identifier can end in one.
    expressions.push(r"(?u:.*[^.])\z".to_owned());
    const BYTES: usize = 1 << 20;
    let Ok(dfa) = dense::Builder::new()
        .configure(
            dense::Config::new()
                .start_kind(StartKind::Anchored)
                .match_kind(MatchKind::All)
                .dfa_size_limit(Some(BYTES))
                .determinize_size_limit(Some(BYTES)),
        )
        .thompson(
            thompson::Config::new()
                .utf8(false)
                .nfa_size_limit(Some(BYTES)),
        )
        .syntax(syntax::Config::new().unicode(false).utf8(false))
        .build_many(&expressions)
    else {
        return None;
    };
    let start = dfa
        .start_state_forward(&Input::new("").anchored(Anchored::Yes))
        .expect("anchored automaton");
    let matches = |state| {
        let end = dfa.next_eoi_state(state);
        let mut mask = 0u8;
        if dfa.is_match_state(end) {
            for i in 0..dfa.match_len(end) {
                mask |= 1 << dfa.match_pattern(end, i).as_usize();
            }
        }
        mask
    };
    let conflict = |mask: u8| {
        let [allow, deny, ceiling_allow, ceiling_deny] =
            [0, 1, 2, 3].map(|bit| mask & (1u8 << bit) != 0);
        allow && !deny && (ceiling_deny || (ceiling_allow_only.is_some() && !ceiling_allow))
    };
    // One representative per byte class suffices for every outgoing transition.
    let alphabet = |zone: bool| {
        let mut classes = HashSet::new();
        (b'!'..=u8::MAX)
            .filter(|&b| {
                (if zone {
                    b.is_ascii_alphanumeric() || b"-._~".contains(&b)
                } else {
                    !b.is_ascii_uppercase() && !b"#%/:<>?@[\\]^|".contains(&b)
                }) && classes.insert(dfa.byte_classes().get(b))
            })
            .collect::<Vec<_>>()
    };
    let hosts = alphabet(false);
    let zones = alphabet(true);
    let mut pending: Vec<_> = hosts
        .iter()
        .map(|&b| (dfa.next_state(start, b), None))
        .collect();
    for address in addresses {
        let bare = address
            .to_string()
            .bytes()
            .fold(start, |state, b| dfa.next_state(state, b));
        let inherited = matches(bare);
        if conflict(inherited) {
            return Some(true);
        }
        // A scoped candidate matches either its full spelling or the bare IP.
        let prefix = dfa.next_state(bare, b'%');
        pending.extend(
            zones
                .iter()
                .map(|&b| (dfa.next_state(prefix, b), Some(inherited))),
        );
    }
    let mut seen = HashSet::new();
    while let Some((state, inherited)) = pending.pop() {
        if !seen.insert((state, inherited)) {
            continue;
        }
        if seen.len() > 4096 {
            return None;
        }
        let mask = matches(state);
        if (inherited.is_some() || mask & (1 << 4) != 0) && conflict(mask | inherited.unwrap_or(0))
        {
            return Some(true);
        }
        if !dfa.is_dead_state(state) {
            let alphabet = if inherited.is_some() { &zones } else { &hosts };
            pending.extend(
                alphabet
                    .iter()
                    .map(|&b| (dfa.next_state(state, b), inherited)),
            );
        }
    }
    Some(false)
}

fn expression(pattern: &str, addresses: &mut BTreeSet<Ipv6Addr>) -> String {
    let pattern = pattern.trim();
    let (prefix, body) = if let Some(body) = pattern.strip_prefix("**.") {
        (r"(?:.+\.)?", body)
    } else if let Some(body) = pattern.strip_prefix("*.") {
        (r".+\.", body)
    } else {
        ("", pattern)
    };
    let bracketed = body.strip_prefix('[').and_then(|s| s.strip_suffix(']'));
    let host = bracketed.unwrap_or(body);
    let (bare, zone) = host.split_once('%').map_or((host, None), |(ip, scope)| {
        (
            ip,
            Some(if bracketed.is_some() {
                scope.strip_prefix("25").unwrap_or(scope)
            } else {
                scope
            }),
        )
    });
    let normalized = if let Ok(ip) = bare.parse::<Ipv6Addr>() {
        addresses.insert(ip);
        match zone {
            Some(zone) => format!("{ip}%{zone}"),
            None => ip.to_string(),
        }
    } else {
        host.trim_end_matches('.').to_ascii_lowercase()
    };
    let mut regex = prefix.to_owned();
    for byte in normalized.bytes() {
        match byte {
            b'*' => regex.push_str(".*"),
            b'?' => regex.push('.'),
            _ => write!(&mut regex, "\\x{byte:02x}").expect("write into String"),
        }
    }
    regex
}
