use super::SandboxSettings;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeSet;

#[derive(Default, Deserialize, Serialize)]
#[serde(default, deny_unknown_fields)]
pub(super) struct Network {
    #[serde(
        deserialize_with = "super::super::sandbox::mapping",
        skip_serializing_if = "Domains::is_empty"
    )]
    domains: Domains,
    deny_local_binding: bool,
}

impl Network {
    pub(super) fn is_empty(&self) -> bool {
        self.domains.is_empty() && !self.deny_local_binding
    }

    pub(super) fn validate(&self) -> Result<(), String> {
        for (access, domains) in [
            (
                "allow_only",
                self.domains.allow_only.as_deref().unwrap_or_default(),
            ),
            ("deny", self.domains.deny.as_slice()),
        ] {
            for (index, domain) in domains.iter().enumerate() {
                validate_pattern(domain, access == "allow_only").map_err(|message| {
                    format!(
                        "sandbox permission ceiling network.domains.{access}[{index}]: {message}"
                    )
                })?;
            }
        }
        Ok(())
    }
}

#[derive(Default, Deserialize, Serialize)]
#[serde(default, deny_unknown_fields)]
struct Domains {
    #[serde(skip_serializing_if = "Option::is_none")]
    allow_only: Option<Vec<String>>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    deny: Vec<String>,
}

impl Domains {
    fn is_empty(&self) -> bool {
        self.allow_only.is_none() && self.deny.is_empty()
    }
}

#[cfg(target_os = "macos")]
fn append_seatbelt(settings: &mut SandboxSettings, rules: &str) -> Result<(), String> {
    let extension = settings
        .entry("macos_seatbelt_profile_extension")
        .or_insert_with(|| Value::String(String::new()));
    let Value::String(profile) = extension else {
        return Err("sandbox permission ceiling requires a valid Seatbelt extension".into());
    };
    profile.push('\n');
    profile.push_str(rules);
    Ok(())
}

pub(crate) struct NetworkRoute {
    destinations: Destinations,
    #[cfg(target_os = "macos")]
    deny_binding: bool,
}

enum Destinations {
    Configured,
    RestrictedOnly,
    Closed,
    Managed(SandboxSettings),
}

impl NetworkRoute {
    pub(crate) fn for_settings(settings: &SandboxSettings) -> Result<Self, &'static str> {
        let network = &settings.get(super::POLICY).unwrap_or(&Value::Null)["network"];
        let deny_binding = network["deny_local_binding"] == true;
        if deny_binding && !cfg!(target_os = "macos") {
            return Err(
                "sandbox permission ceiling: deny_local_binding is supported only on macOS",
            );
        }
        Ok(Self {
            destinations: destinations(settings, &network["domains"])?,
            #[cfg(target_os = "macos")]
            deny_binding,
        })
    }

    pub(crate) fn requires_restricted_client_network(&self) -> bool {
        matches!(self.destinations, Destinations::RestrictedOnly)
    }

    pub(super) fn apply(self, settings: &mut SandboxSettings) -> Result<(), String> {
        match self.destinations {
            Destinations::Configured | Destinations::RestrictedOnly => {}
            Destinations::Closed => {
                settings.insert("network".into(), "restricted".into());
                settings.remove("proxy");
            }
            Destinations::Managed(domains) => {
                settings.get_mut("proxy").expect("configured proxy")["domains"] =
                    Value::Object(domains);
            }
        }
        #[cfg(target_os = "macos")]
        if self.deny_binding {
            append_seatbelt(
                settings,
                concat!(
                    "\n(deny network-bind network-inbound)\n",
                    "(deny network-bind network-inbound (local ip \"*:*\"))\n",
                    "(deny network-bind network-inbound (local unix-socket))\n",
                ),
            )?;
        }
        Ok(())
    }
}

fn validate_pattern(value: &str, allow_global: bool) -> Result<(), &'static str> {
    let value = value.trim();
    if value == "*" {
        return if allow_global {
            Ok(())
        } else {
            Err("unsupported global wildcard domain pattern")
        };
    }
    if (!value.starts_with('[') || value.contains(':')) && crate::settings::is_ip_literal(value) {
        return Ok(());
    }
    if value.contains(['[', ']']) {
        return Err("brackets are only supported for IPv6 literals");
    }
    if dns_pattern(value).is_some() {
        Ok(())
    } else {
        Err("expected a DNS name, a leading *. or **. DNS pattern, or an IP literal")
    }
}

fn suffix(pattern: &str) -> &str {
    pattern
        .strip_prefix("**.")
        .or_else(|| pattern.strip_prefix("*."))
        .unwrap_or(pattern)
}

fn dns_pattern(value: &str) -> Option<String> {
    let value = value.trim().trim_end_matches('.').to_ascii_lowercase();
    let name = suffix(&value);
    let last = name.rsplit('.').next()?;
    (name.len() <= 253
        && last.starts_with(|c: char| c.is_ascii_alphabetic())
        && name.split('.').all(|label| {
            !label.is_empty()
                && label.len() <= 63
                && !label.starts_with('-')
                && !label.ends_with('-')
                && label
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b == b'-')
        }))
    .then_some(value)
}

fn destinations(settings: &SandboxSettings, domains: &Value) -> Result<Destinations, &'static str> {
    if domains.is_null() {
        return Ok(Destinations::Configured);
    }
    let allowed = domains["allow_only"].as_array();
    if domains["deny"].is_null()
        && allowed.is_some_and(|rules| {
            rules
                .iter()
                .any(|rule| rule.as_str().is_some_and(|host| host.trim() == "*"))
        })
    {
        return Ok(Destinations::Configured);
    }
    let closed = allowed.is_some_and(Vec::is_empty);
    let Some(proxy) = settings.get("proxy") else {
        return if closed {
            Ok(Destinations::Closed)
        } else if settings
            .get("network")
            .is_some_and(|network| network == "enabled")
        {
            Err(
                "sandbox permission ceiling: selective domain rules require an existing isolated managed proxy",
            )
        } else {
            Ok(Destinations::RestrictedOnly)
        };
    };
    if proxy["allowUpstreamProxy"] == true {
        return Err(
            "sandbox permission ceiling: domain rules cannot be enforced with an upstream proxy",
        );
    }
    if proxy["dangerouslyAllowAllUnixSockets"] == true
        || proxy["unixSockets"]
            .as_object()
            .is_some_and(|entries| entries.values().any(|v| v == "allow"))
    {
        return Err(
            "sandbox permission ceiling: domain rules cannot be enforced with host Unix-socket proxy access",
        );
    }
    let ordinary = proxy["domains"].as_object().into_iter().flatten();
    if closed {
        // Dropping the proxy also drops its native validation. Only close a
        // proxy whose ordinary patterns we can validate without starting it.
        for (host, permission) in ordinary {
            validate_pattern(host, permission == "allow")
                .map_err(|_| "sandbox permission ceiling: cannot validate the configured proxy domain rules before closing the network")?;
        }
        return Ok(Destinations::Closed);
    }
    // Linux's isolated network namespace exposes only its proxy bridge to the
    // host. The ordinary macOS and Windows routes permit additional host access.
    if !cfg!(target_os = "linux") {
        return Err(
            "sandbox permission ceiling: selective filtering of a managed proxy is supported only on Linux",
        );
    }

    let mut grants = BTreeSet::new();
    let mut effective = SandboxSettings::new();
    for (host, permission) in ordinary {
        let host = managed_pattern(host, permission == "allow")?;
        if permission == "allow" {
            grants.insert(host);
        } else {
            effective.insert(host, "deny".into());
        }
    }
    if let Some(allowed) = allowed {
        let cap = allowed
            .iter()
            .map(|rule| managed_pattern(rule.as_str().expect("domain"), true))
            .collect::<Result<BTreeSet<_>, _>>()?;
        // Exact names and DNS suffix subtrees intersect only when one contains
        // the other. Retain the narrower rule from either input.
        for host in grants
            .iter()
            .filter(|host| covered(host, &cap))
            .chain(cap.iter().filter(|host| covered(host, &grants)))
        {
            effective.entry(host.clone()).or_insert("allow".into());
        }
    } else {
        for host in grants {
            effective.entry(host).or_insert("allow".into());
        }
    }
    if let Some(denied) = domains["deny"].as_array() {
        for host in denied {
            effective.insert(
                managed_pattern(host.as_str().expect("domain"), false)?,
                "deny".into(),
            );
        }
    }
    Ok(Destinations::Managed(effective))
}

fn managed_pattern(value: &str, allow: bool) -> Result<String, &'static str> {
    if allow && value.trim() == "*" {
        return Ok("*".into());
    }
    // Making a local literal an explicit ordinary allow would grant private
    // access that an ordinary wildcard does not grant.
    dns_pattern(value).filter(|name| !allow || name != "localhost")
        .ok_or("sandbox permission ceiling: combining proxy domain rules requires DNS names or leading DNS wildcards")
}

fn covered(candidate: &str, rules: &BTreeSet<String>) -> bool {
    if rules.contains("*") || rules.contains(candidate) {
        return true;
    }
    let name = suffix(candidate);
    rules.contains(&format!("**.{name}"))
        || name.match_indices('.').any(|(index, _)| {
            let suffix = &name[index + 1..];
            rules.contains(&format!("*.{suffix}")) || rules.contains(&format!("**.{suffix}"))
        })
}
