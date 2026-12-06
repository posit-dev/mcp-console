use super::Operation;
use crate::resolver::ResolverStopHandle;

#[derive(Clone)]
pub(crate) struct Preparation;

#[derive(Clone)]
pub(crate) struct Snapshot;

impl Snapshot {
    pub(crate) fn resume(&self, _: crate::process_output::Diagnostics) -> Preparation {
        Preparation
    }
}

impl Preparation {
    pub(crate) fn snapshot(
        &self,
        _: &dyn Fn(ResolverStopHandle) -> Result<(), String>,
    ) -> Result<Snapshot, String> {
        Err("host resolution requires macOS, Linux, or Windows".into())
    }

    pub(crate) fn adopt(
        &self,
        _: &Snapshot,
        _: impl FnOnce(ResolverStopHandle) -> Result<(), String>,
    ) -> Result<(), String> {
        Err("host resolution requires macOS, Linux, or Windows".into())
    }

    pub(crate) fn open_local(
        _: super::Mode,
        _: Option<crate::settings::SandboxSettings>,
        _: Option<&std::ffi::OsStr>,
        _: Option<crate::local_runtime::RInstallation>,
        _: crate::process_output::Diagnostics,
        _: &dyn Fn(crate::resolver::ResolverStopHandle) -> Result<(), String>,
    ) -> Result<(Self, super::Discovery), String> {
        Err("host resolution requires macOS, Linux, or Windows".into())
    }

    pub(crate) fn call<T>(
        &self,
        _operation: Operation,
        _on_started: impl FnMut(ResolverStopHandle) -> Result<(), String>,
    ) -> Result<T, String> {
        Err("host resolution requires macOS, Linux, or Windows".into())
    }

    pub(crate) fn request_close(&self) {}

    pub(crate) fn close(&self) -> Result<(), String> {
        Ok(())
    }
}
