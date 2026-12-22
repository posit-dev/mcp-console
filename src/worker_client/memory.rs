//! Sample the owned launcher's process tree from outside the worker sandbox.
//! The callback requests retirement through the existing generation owner; the
//! sampler never signals discovered PIDs or claims descendant cleanup.

use std::collections::{HashMap, HashSet};
use std::sync::mpsc;
use std::thread;
use std::time::Duration;

#[cfg(not(any(target_os = "linux", target_os = "macos")))]
use sysinfo::{MemoryRefreshKind, System};
#[cfg(not(any(target_os = "linux", target_os = "macos")))]
use sysinfo::{ProcessRefreshKind, ProcessesToUpdate};

#[cfg(target_os = "linux")]
mod linux;
#[cfg(target_os = "macos")]
mod macos;

const CHECK_INTERVAL: Duration = Duration::from_secs(5);
const MIB: u64 = 1024 * 1024;

struct ProcessMemory {
    parent: Option<u32>,
    resident_bytes: u64,
}

pub(super) struct MemoryMonitor {
    cancellation: mpsc::Sender<()>,
    thread: Option<thread::JoinHandle<()>>,
}

impl MemoryMonitor {
    pub(super) fn start(root_pid: u32, on_limit: impl FnOnce(String) + Send + 'static) -> Self {
        let (cancellation, cancelled) = mpsc::channel();
        let thread = thread::spawn(move || {
            loop {
                match cancelled.recv_timeout(CHECK_INTERVAL) {
                    Err(mpsc::RecvTimeoutError::Timeout) => {}
                    Ok(()) | Err(mpsc::RecvTimeoutError::Disconnected) => return,
                }
                // A Windows process record can retain an unavailable handle.
                // Start each sample fresh so a transient failure can recover.
                #[cfg(not(any(target_os = "linux", target_os = "macos")))]
                let mut system = System::new();
                #[cfg(not(any(target_os = "linux", target_os = "macos")))]
                let total = {
                    system.refresh_memory_specifics(MemoryRefreshKind::nothing().with_ram());
                    system.total_memory()
                };
                #[cfg(target_os = "macos")]
                let total = macos::total_memory();
                #[cfg(target_os = "linux")]
                let total = linux::total_memory().unwrap_or(0);
                #[cfg(target_os = "linux")]
                let snapshot = linux::snapshot(root_pid, &cancelled);
                #[cfg(target_os = "macos")]
                let snapshot = macos::snapshot(root_pid, &cancelled);
                #[cfg(any(target_os = "linux", target_os = "macos"))]
                let processes = match snapshot {
                    Ok(Some(processes)) => processes,
                    Ok(None) => return,
                    Err(error) => {
                        on_limit(format!(
                            "Session stopped because the memory guard could not read process memory: {error}."
                        ));
                        return;
                    }
                };
                #[cfg(not(any(target_os = "linux", target_os = "macos")))]
                let processes: HashMap<u32, ProcessMemory> = {
                    system.refresh_processes_specifics(
                        ProcessesToUpdate::All,
                        true,
                        ProcessRefreshKind::nothing().with_memory().without_tasks(),
                    );
                    system
                        .processes()
                        .iter()
                        .map(|(pid, process)| {
                            (
                                pid.as_u32(),
                                ProcessMemory {
                                    // Windows preserves the creator PID even after reuse.
                                    parent: process
                                        .parent()
                                        .filter(|parent| {
                                            system.process(*parent).is_some_and(|creator| {
                                                #[cfg(windows)]
                                                if creator.start_time() == process.start_time() {
                                                    return matches!(
                                                        (creation_time(parent.as_u32()), creation_time(pid.as_u32())),
                                                        (Some(parent), Some(child)) if parent <= child
                                                    );
                                                }
                                                creator.start_time() <= process.start_time()
                                            })
                                        })
                                        .map(|parent| parent.as_u32()),
                                    resident_bytes: process.memory(),
                                },
                            )
                        })
                        .collect()
                };
                // An unreadable root is not evidence of exit. The retirement
                // owner cancels sampling before reaping the launcher.
                if !processes.contains_key(&root_pid) {
                    continue;
                }

                if total == 0 {
                    on_limit(
                        "Session stopped because the memory guard could not read host RAM."
                            .to_string(),
                    );
                    return;
                }
                let mut children: HashMap<u32, Vec<u32>> = HashMap::new();
                for (pid, process) in &processes {
                    if let Some(parent) = process.parent {
                        children.entry(parent).or_default().push(*pid);
                    }
                }
                let mut pending = vec![root_pid];
                let mut seen = HashSet::new();
                let mut used = 0_u64;
                while let Some(pid) = pending.pop() {
                    if !seen.insert(pid) {
                        continue;
                    }
                    if let Some(process) = processes.get(&pid) {
                        used = used.saturating_add(process.resident_bytes);
                    }
                    if let Some(descendants) = children.get(&pid) {
                        pending.extend(descendants);
                    }
                }
                if u128::from(used) * 10 <= u128::from(total) * 9 {
                    continue;
                }
                // Cancellation can arrive during the process snapshot.
                if cancelled.try_recv() != Err(mpsc::TryRecvError::Empty) {
                    return;
                }
                on_limit(format!(
                    "Session stopped by the memory guard: worker process tree used {} MiB, exceeding 90% of host RAM ({} MiB). Session objects were lost. Use a smaller dataset or process it in chunks before trying again.",
                    used / MIB,
                    total / MIB,
                ));
                return;
            }
        });
        Self {
            cancellation,
            thread: Some(thread),
        }
    }

    pub(super) fn cancel_and_join(&mut self) -> Result<(), String> {
        let _ = self.cancellation.send(());
        self.thread.take().map_or(Ok(()), |thread| {
            thread
                .join()
                .map_err(|_| "worker memory monitor thread panicked".to_string())
        })
    }
}

impl Drop for MemoryMonitor {
    fn drop(&mut self) {
        let _ = self.cancel_and_join();
    }
}

// sysinfo reports whole seconds. Resolve ties at FILETIME precision.
#[cfg(windows)]
fn creation_time(pid: u32) -> Option<u64> {
    use std::os::windows::io::AsRawHandle;
    use windows_sys::Win32::{Foundation::FILETIME, System::Threading::GetProcessTimes};

    let handle = crate::windows::process_handle(pid).ok()?;
    let [mut creation, mut exit, mut kernel, mut user] = [FILETIME::default(); 4];
    // SAFETY: the owned process handle remains open and each output is distinct.
    let ok = unsafe {
        GetProcessTimes(
            handle.as_raw_handle(),
            &mut creation,
            &mut exit,
            &mut kernel,
            &mut user,
        )
    };
    (ok != 0)
        .then_some((u64::from(creation.dwHighDateTime) << 32) | u64::from(creation.dwLowDateTime))
}
