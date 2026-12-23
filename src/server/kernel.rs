//! Process-owned Console session with an optional Python Jupyter transport.
mod controller;

use std::path::Path;
use std::process::{Command, ExitCode};
use std::sync::Arc;

use super::startup::{Owner, Runtime, Startup};
use crate::cell::{Language, Languages};
use crate::worker_client::{BuiltinSettings, Client, ClientConfiguration, SessionPool};

pub(crate) fn launch(
    language: Language,
    connection_file: &Path,
    python: Option<&Path>,
    overrides: &crate::cli::ConfigOverrides,
    no_sandbox: bool,
) -> Result<ExitCode, Box<dyn std::error::Error>> {
    let default_python = if cfg!(windows) { "python" } else { "python3" };
    let mut command = Command::new(python.unwrap_or_else(|| Path::new(default_python)));
    command
        .args([
            "-I",
            "-u",
            "-c",
            include_str!("../jupyter.py"),
            "--language",
            Languages::field(language),
        ])
        .arg("--connection-file")
        .arg(connection_file)
        .arg("--binary")
        .arg(std::env::current_exe()?)
        .arg("--");
    overrides.forward(&mut command, no_sandbox);
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        Err(command.exec().into())
    }
    #[cfg(windows)]
    {
        let mut child = command.stdin(std::process::Stdio::piped()).spawn()?;
        // Child::wait closes stdin by default. Hold the write end for the
        // launcher's lifetime so the adapter can detect parent termination.
        let _lifetime = child.stdin.take().expect("piped adapter stdin");
        Ok(if child.wait()?.success() {
            ExitCode::SUCCESS
        } else {
            ExitCode::FAILURE
        })
    }
}

pub(crate) fn run(
    language: Language,
    overrides: &crate::cli::ConfigOverrides,
    no_sandbox: bool,
) -> Result<(), Box<dyn std::error::Error>> {
    let directory = std::env::current_dir()?;
    let settings = crate::settings::discover(&directory, overrides)?;
    let languages = match settings.languages {
        Some(languages) => languages,
        None => Languages::from_environment()?,
    };
    if !languages.enables(language) {
        return Err(format!(
            "kernel language {} is disabled by configuration",
            Languages::field(language)
        )
        .into());
    }
    if no_sandbox && (settings.sandbox_requested || settings.resolver_sandbox_requested) {
        return Err("explicit sandbox or resolver.sandbox permissions require sandboxing".into());
    }
    let sandbox = crate::server::SandboxConfiguration {
        no_sandbox,
        profile: settings.profile,
        network_explicit: settings.network_explicit,
        policy: settings.policy,
        resolver: settings.resolver,
        cache: settings.cache,
        writable_roots: Vec::new(),
        directory: directory.clone(),
    }
    .configure(None, settings.python.as_ref())?;
    let pool = SessionPool::new(None);
    let runtime = Arc::new(Runtime {
        worker: Client::pending(pool.default_slot()),
        transcript: crate::transcript::Transcript::pending(directory),
    });
    let events = runtime.worker.kernel_events();
    // The first execution owns discovery and bootstrap, including managed input.
    let discovery = std::sync::OnceLock::new();
    let startup = Startup::new(
        Owner::Kernel,
        runtime,
        false,
        pool,
        move |started, diagnostics| {
            ClientConfiguration::builtin(
                sandbox.no_sandbox,
                sandbox.policy.clone(),
                BuiltinSettings {
                    python: settings.python.clone(),
                    r: settings.r.clone().unwrap_or_default(),
                    startup: settings.startup.clone(),
                    languages: settings.languages,
                },
                sandbox.resolver.clone(),
                &discovery,
                diagnostics,
                started,
            )
        },
    );
    let executor = tokio::runtime::Builder::new_current_thread()
        .enable_time()
        .build()?;
    let result = executor.block_on(controller::run(language, startup, events));
    // A closed transport must not retain a process through a blocking stdio task.
    // The controller has already settled native resources and recordings.
    executor.shutdown_background();
    result.map_err(Into::into)
}
