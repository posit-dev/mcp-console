use super::{Network, SandboxSettings};
use serde_json::{Value, json};

impl Network {
    pub(super) fn narrowed_fields(
        &self,
        requested: &Value,
    ) -> (Vec<&'static str>, Option<&'static str>) {
        let mut fields = Vec::new();
        let mut uncompared = None;
        if !self.domains.is_empty() {
            if requested == "enabled" {
                fields.push("network");
            }
            let domains = &requested["proxy"]["domains"];
            if let Some(allow) = domains["allow"].as_array() {
                let names = |values: &[Value]| {
                    values
                        .iter()
                        .filter_map(Value::as_str)
                        .map(str::to_owned)
                        .collect::<Vec<_>>()
                };
                let deny = domains["deny"]
                    .as_array()
                    .map(Vec::as_slice)
                    .unwrap_or_default();
                const FIELD: &str = "network.proxy.domains.allow";
                match super::domains::narrowed(
                    &names(allow),
                    &names(deny),
                    self.domains.allow_only.as_deref(),
                    &self.domains.deny,
                ) {
                    Some(true) => fields.push(FIELD),
                    Some(false) => {}
                    None => uncompared = Some(FIELD),
                }
            }
            if requested["proxy"]["allow_upstream_proxy"] == true {
                fields.push("network.proxy.allow_upstream_proxy");
            }
            let sockets = &requested["sockets"]["unix_sockets"];
            if sockets == "dangerously_allow_all"
                || sockets.as_array().is_some_and(|paths| !paths.is_empty())
            {
                fields.push("network.sockets.unix_sockets");
            }
        }
        if self.deny_local_binding && requested["allow_local_binding"] == true {
            fields.push("network.allow_local_binding");
        }
        (fields, uncompared)
    }
}

/// How the ceiling changes the ordinary network route for this launch.
pub(crate) enum NetworkRoute {
    Configured,
    FilterThroughProxy,
    #[cfg(windows)]
    Closed,
}

impl NetworkRoute {
    pub(crate) fn for_settings(settings: &SandboxSettings) -> Result<Self, &'static str> {
        let Some(network) = settings
            .get("permission_ceiling")
            .and_then(|ceiling| ceiling.get("network"))
        else {
            return Ok(Self::Configured);
        };

        #[cfg(windows)]
        {
            if network["deny_local_binding"] == true {
                return Err(
                    "sandbox permission ceiling: Windows MXC cannot prohibit socket binding",
                );
            }
            if network["domains"]["allow_only"]
                .as_array()
                .is_some_and(Vec::is_empty)
            {
                return Ok(Self::Closed);
            }
        }
        if network.get("domains").is_none() {
            return Ok(Self::Configured);
        }

        if let Some(proxy) = settings.get("proxy") {
            if proxy["allowUpstreamProxy"] == true {
                return Err(
                    "sandbox permission ceiling: domain rules cannot be enforced with an upstream proxy",
                );
            }
            if proxy["dangerouslyAllowAllUnixSockets"] == true
                || proxy["unixSockets"]
                    .as_object()
                    .is_some_and(|sockets| !sockets.is_empty())
            {
                return Err(
                    "sandbox permission ceiling: domain rules cannot be enforced with host Unix-socket proxy access",
                );
            }
        }
        let enabled = settings
            .get("network")
            .is_some_and(|value| value == "enabled");
        #[cfg(windows)]
        if enabled || settings.contains_key("proxy") {
            return Err(
                "sandbox permission ceiling: Windows MXC cannot enforce selective domain filtering with an enabled network or managed proxy",
            );
        }
        Ok(if enabled {
            Self::FilterThroughProxy
        } else {
            Self::Configured
        })
    }

    pub(super) fn apply(self, settings: &mut SandboxSettings) {
        match self {
            Self::Configured => {}
            #[cfg(windows)]
            Self::Closed => {
                // The runner validates the ordinary proxy, then closes the
                // network without starting it.
                settings.insert("network".into(), "restricted".into());
            }
            Self::FilterThroughProxy => {
                settings.insert("network".into(), "restricted".into());
                // Direct access permitted private destinations too. The proxy
                // preserves that baseline and applies the independent domain
                // filter. The native sandbox enforces bind/listen separately.
                settings.entry("proxy").or_insert_with(|| json!({
                    "enabled": true, "mode": "full", "enableSocks5": true, "enableSocks5Udp": false,
                    "allowUpstreamProxy": false, "domains": {"*": "allow"},
                    "unixSockets": null, "dangerouslyAllowAllUnixSockets": false,
                    "allowLocalBinding": true,
                }));
            }
        }
    }
}
