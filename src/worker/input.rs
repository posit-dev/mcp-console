use std::collections::VecDeque;
use std::ffi::{c_int, c_uchar};
use std::io;
#[cfg(unix)]
use std::os::fd::{AsRawFd, IntoRawFd, RawFd};
use std::sync::Mutex;
#[cfg(unix)]
use std::sync::OnceLock;

use super::core;
use crate::worker_protocol::ServerMessage;

#[cfg(unix)]
static INTERRUPT_WAKEUP: OnceLock<io::PipeReader> = OnceLock::new();

#[cfg(unix)]
pub(super) fn initialize_interrupt_wakeup() -> io::Result<c_int> {
    let (reader, writer) = io::pipe()?;
    for descriptor in [reader.as_raw_fd(), writer.as_raw_fd()] {
        if unsafe { libc::fcntl(descriptor, libc::F_SETFL, libc::O_NONBLOCK) } < 0 {
            return Err(io::Error::last_os_error());
        }
    }
    INTERRUPT_WAKEUP
        .set(reader)
        .map_err(|_| io::Error::other("interrupt wakeup already initialized"))?;
    // The signal handler retains this descriptor for the worker lifetime.
    Ok(writer.into_raw_fd())
}

#[cfg(unix)]
pub(super) fn interrupt_wakeup_fd() -> RawFd {
    INTERRUPT_WAKEUP
        .get()
        .expect("interrupt wakeup initialized")
        .as_raw_fd()
}

#[cfg(unix)]
pub(super) fn drain_interrupt_wakeup() -> io::Result<()> {
    let mut bytes = [0u8; 64];
    loop {
        let count = unsafe {
            libc::read(
                interrupt_wakeup_fd(),
                bytes.as_mut_ptr().cast(),
                bytes.len(),
            )
        };
        if count > 0 {
            continue;
        }
        let error = io::Error::last_os_error();
        if count < 0 && error.kind() == io::ErrorKind::Interrupted {
            continue;
        }
        if count < 0 && error.kind() == io::ErrorKind::WouldBlock {
            return Ok(());
        }
        return Err(io::Error::other("worker interrupt wakeup closed"));
    }
}

static CONSOLE_STDIN: Mutex<ConsoleStdin> = Mutex::new(ConsoleStdin {
    pushback: VecDeque::new(),
    line_prefix: Vec::new(),
});
struct ConsoleStdin {
    pushback: VecDeque<ConsoleStdinChunk>,
    line_prefix: Vec<u8>,
}

struct ConsoleStdinChunk {
    bytes: Vec<u8>,
    offset: usize,
}

impl ConsoleStdin {
    unsafe fn copy_pushback(&mut self, destination: *mut u8, capacity: usize) -> usize {
        let mut copied = 0;
        while copied < capacity {
            let Some(chunk) = self.pushback.front_mut() else {
                break;
            };
            debug_assert!(chunk.offset <= chunk.bytes.len());
            let remaining = &chunk.bytes[chunk.offset..];
            let line_length = remaining
                .iter()
                .position(|byte| *byte == b'\n')
                .map_or(remaining.len(), |index| index + 1);
            let length = line_length.min(capacity - copied);
            let complete = remaining[length - 1] == b'\n';
            unsafe {
                std::ptr::copy_nonoverlapping(remaining.as_ptr(), destination.add(copied), length);
            }
            copied += length;
            chunk.offset += length;
            if chunk.offset == chunk.bytes.len() {
                self.pushback.pop_front();
            }
            if complete {
                break;
            }
        }
        if self.pushback.is_empty() {
            self.pushback = VecDeque::new();
        }
        copied
    }

    fn record_chunk(&mut self, chunk: &[u8]) {
        if chunk.last() == Some(&b'\n') {
            self.line_prefix = Vec::new();
        } else {
            self.line_prefix.extend_from_slice(chunk);
        }
    }

    fn preserve_line(&mut self, chunk: &[u8]) {
        if self.line_prefix.is_empty() && chunk.is_empty() {
            return;
        }
        if !chunk.is_empty() {
            self.pushback.push_front(ConsoleStdinChunk {
                bytes: chunk.to_vec(),
                offset: 0,
            });
        }
        if !self.line_prefix.is_empty() {
            self.pushback.push_front(ConsoleStdinChunk {
                bytes: std::mem::take(&mut self.line_prefix),
                offset: 0,
            });
        }
    }

    fn finish_operation(&mut self) {
        // A later callback cannot be assumed to continue this operation.
        self.preserve_line(&[]);
    }
}

fn console_eof(buf: *mut c_uchar) -> c_int {
    unsafe {
        *buf = 0;
    }
    0
}

pub(super) fn read_console_stdin(
    buf: *mut c_uchar,
    buflen: c_int,
    interrupted: impl Fn() -> bool,
) -> Result<c_int, String> {
    let capacity = (buflen as usize) - 1;
    if interrupted() {
        return cancel_console_stdin_read(buf, 0);
    }
    let mut stdin = CONSOLE_STDIN
        .lock()
        .map_err(|_| "R worker console stdin lock poisoned".to_string())?;
    // SAFETY: callers provide buflen writable bytes, reserving one for NUL.
    let mut length = unsafe { stdin.copy_pushback(buf, capacity) };
    drop(stdin);

    while length < capacity && (length == 0 || unsafe { *buf.add(length - 1) } != b'\n') {
        if interrupted() {
            return cancel_console_stdin_read(buf, length);
        }
        let byte = unsafe { buf.add(length) };
        #[cfg(unix)]
        let count = {
            let wakeup = INTERRUPT_WAKEUP
                .get()
                .expect("interrupt wakeup initialized");
            let mut descriptors = [
                libc::pollfd {
                    fd: libc::STDIN_FILENO,
                    events: libc::POLLIN,
                    revents: 0,
                },
                libc::pollfd {
                    fd: wakeup.as_raw_fd(),
                    events: libc::POLLIN,
                    revents: 0,
                },
            ];
            let ready = unsafe { libc::poll(descriptors.as_mut_ptr(), 2, -1) };
            if ready == 0 {
                continue;
            }
            if ready < 0 {
                let error = io::Error::last_os_error();
                if error.kind() == io::ErrorKind::Interrupted {
                    continue;
                }
                return Err(format!("R worker stdin poll failed: {error}"));
            }
            if descriptors[1].revents != 0 {
                let mut bytes = [0u8; 64];
                unsafe { libc::read(wakeup.as_raw_fd(), bytes.as_mut_ptr().cast(), bytes.len()) };
            }
            let descriptor = &descriptors[0];
            if descriptor.revents == 0 {
                continue;
            }
            if descriptor.revents & libc::POLLNVAL != 0 {
                return Err("R worker stdin descriptor is invalid".to_string());
            }
            if descriptor.revents & (libc::POLLIN | libc::POLLHUP) == 0 {
                return Err(format!(
                    "R worker stdin poll returned unexpected events {}",
                    descriptor.revents
                ));
            }
            if interrupted() {
                return cancel_console_stdin_read(buf, length);
            }
            unsafe { libc::read(libc::STDIN_FILENO, byte.cast(), 1) }
        };
        #[cfg(windows)]
        let count = {
            wait_windows_stdin().map_err(|error| format!("worker stdin wait failed: {error}"))?;
            if interrupted() {
                return cancel_console_stdin_read(buf, length);
            }
            unsafe { libc::read(0, byte.cast(), 1) as isize }
        };
        if count == 1 {
            length += 1;
            if unsafe { *byte } == b'\n' {
                break;
            }
            continue;
        }
        if count == 0 {
            core::mark_shutting_down();
            return Ok(console_eof(buf));
        }

        let error = io::Error::last_os_error();
        if error.kind() == io::ErrorKind::Interrupted {
            continue;
        }
        return Err(format!("R worker stdin read failed: {error}"));
    }
    unsafe {
        *buf.add(length) = 0;
    }
    record_console_stdin_chunk(buf, length)?;
    Ok(length as c_int)
}

fn record_console_stdin_chunk(buf: *const c_uchar, length: usize) -> Result<(), String> {
    let chunk = unsafe { std::slice::from_raw_parts(buf, length) };
    let mut stdin = CONSOLE_STDIN
        .lock()
        .map_err(|_| "R worker console stdin lock poisoned".to_string())?;
    stdin.record_chunk(chunk);
    Ok(())
}

fn cancel_console_stdin_read(buf: *const c_uchar, length: usize) -> Result<c_int, String> {
    let chunk = unsafe { std::slice::from_raw_parts(buf, length) };
    let mut stdin = CONSOLE_STDIN
        .lock()
        .map_err(|_| "R worker console stdin lock poisoned".to_string())?;
    stdin.preserve_line(chunk);
    Ok(-1)
}

pub(super) fn finish_console_stdin_operation() -> Result<(), String> {
    let mut stdin = CONSOLE_STDIN
        .lock()
        .map_err(|_| "R worker console stdin lock poisoned".to_string())?;
    if core::kernel_session() {
        stdin.pushback.clear();
    } else {
        stdin.finish_operation();
    }
    Ok(())
}

enum KernelRead {
    Answer(String),
    Interrupted,
    Shutdown,
}

/// A kernel reply belongs to one read, even after a signal has cancelled
/// it. Never enqueue it on the generation-long stdin stream.
fn kernel_read(prompt: &str, interrupted: impl Fn() -> bool) -> Result<KernelRead, String> {
    use std::sync::atomic::{AtomicU64, Ordering};
    static NEXT_PROMPT: AtomicU64 = AtomicU64::new(1);
    let prompt_id = NEXT_PROMPT.fetch_add(1, Ordering::Relaxed);
    core::send_input_requested(prompt, Some(prompt_id))?;
    while !interrupted() {
        let Some(message) = kernel_input_message()? else {
            core::observe_stdin_shutdown()?;
            if core::is_shutting_down() {
                return Ok(KernelRead::Shutdown);
            }
            continue;
        };
        match message {
            ServerMessage::KernelInput {
                prompt_id: id,
                data,
            } if id == prompt_id => {
                if interrupted() {
                    break;
                }
                if !data.ends_with('\n') {
                    return Err("kernel input is missing its line terminator".into());
                }
                core::send_input_received()?;
                return Ok(KernelRead::Answer(data));
            }
            // The reply was already sent when an earlier read was cancelled.
            ServerMessage::KernelInput { .. } => continue,
            ServerMessage::Shutdown => {
                core::mark_shutting_down();
                return Ok(KernelRead::Shutdown);
            }
            _ => return Err("worker received an unexpected command during kernel input".into()),
        }
    }
    core::send_input_cancelled()?;
    Ok(KernelRead::Interrupted)
}

#[cfg(unix)]
fn kernel_input_message() -> Result<Option<ServerMessage>, String> {
    use super::activity::{CommandReadiness, next_command};
    match next_command()? {
        CommandReadiness::Ready(message) => Ok(Some(message)),
        CommandReadiness::Waiting(fd) if super::interrupt::wait_for_activity(fd)? => {
            core::receive_server_message().map(Some)
        }
        CommandReadiness::Waiting(_) => Ok(None),
    }
}

#[cfg(windows)]
fn kernel_input_message() -> Result<Option<ServerMessage>, String> {
    let message = core::worker_reader()?
        .receive_or_wake(super::interrupt::windows_wakeup(), false)
        .map_err(|error| format!("worker sideband read failed: {error}"))?;
    super::interrupt::finish_windows_publication().map_err(|error| error.to_string())?;
    Ok(message)
}

/// R can make several console callbacks to consume one line. Keep the
/// remaining chunks of that line private to this operation.
pub(super) fn read_kernel_console(
    prompt: &str,
    buf: *mut c_uchar,
    buflen: c_int,
    interrupted: impl Fn() -> bool,
) -> Result<c_int, String> {
    let mut stdin = CONSOLE_STDIN.lock().expect("console stdin");
    if stdin.pushback.is_empty() {
        drop(stdin);
        let mut data = match kernel_read(prompt, interrupted)? {
            KernelRead::Answer(data) => data,
            KernelRead::Interrupted => return Ok(-1),
            KernelRead::Shutdown => return Ok(console_eof(buf)),
        };
        // R's console callback returns at most one line per answer.
        if let Some(end) = data.find('\n') {
            data.truncate(end + 1);
        }
        stdin = CONSOLE_STDIN.lock().expect("console stdin");
        stdin.pushback.push_back(ConsoleStdinChunk {
            bytes: data.into_bytes(),
            offset: 0,
        });
    }
    // SAFETY: the R callback supplies buflen writable bytes, including the NUL.
    unsafe {
        let length = stdin.copy_pushback(buf, buflen as usize - 1);
        *buf.add(length) = 0;
    }
    Ok(1)
}

pub(crate) enum PythonInput {
    Line(Vec<u8>),
    Disabled,
    Interrupted,
    Eof,
}

pub(crate) fn read_python_input(prompt: &str) -> Result<PythonInput, String> {
    if core::reject_disabled_input() {
        return Ok(PythonInput::Disabled);
    }
    (|| -> Result<PythonInput, String> {
        if core::kernel_session() {
            return Ok(match kernel_read(prompt, super::interrupt::pending)? {
                KernelRead::Interrupted => PythonInput::Interrupted,
                KernelRead::Shutdown => PythonInput::Eof,
                KernelRead::Answer(mut data) => {
                    // The adapter supplies the line terminator. An EOT ends
                    // only this read, without closing the transport.
                    data.pop();
                    if data == "\x04" {
                        PythonInput::Eof
                    } else {
                        PythonInput::Line(data.into_bytes())
                    }
                }
            });
        }
        core::send_input_requested(prompt, None)?;
        let mut line = Vec::new();
        loop {
            let mut buffer = [0u8; 4096];
            let length = read_console_stdin(
                buffer.as_mut_ptr(),
                buffer.len() as c_int,
                super::interrupt::pending,
            )?;
            if length < 0 {
                core::send_input_cancelled()?;
                return Ok(PythonInput::Interrupted);
            }
            if length == 0 {
                core::send_input_received()?;
                return Ok(PythonInput::Eof);
            }
            line.extend_from_slice(&buffer[..length as usize]);
            if line.last() == Some(&b'\n') {
                line.pop();
                core::send_input_received()?;
                return Ok(PythonInput::Line(line));
            }
        }
    })()
    .inspect_err(|error| core::record_worker_failure(error.clone()))
}

#[cfg(unix)]
pub(crate) fn python_interrupt_wakeup() -> Result<io::PipeReader, String> {
    INTERRUPT_WAKEUP
        .get()
        .expect("interrupt wakeup initialized")
        .try_clone()
        .map_err(|error| error.to_string())
}

#[cfg(windows)]
static WINDOWS_STDIN: std::sync::OnceLock<(crate::windows::Event, crate::windows::Event)> =
    std::sync::OnceLock::new();

#[cfg(windows)]
pub(super) fn initialize_windows_stdin(
    interrupt: crate::windows::Event,
) -> Result<(), Box<dyn std::error::Error>> {
    let handle = std::env::var("MCP_CONSOLE_INPUT_READY_HANDLE")?.parse::<usize>()?;
    if handle == 0 || handle == usize::MAX {
        return Err("invalid stdin wakeup handle".into());
    }
    let ready = unsafe { crate::windows::Event::from_inherited(handle as _)? };
    unsafe {
        std::env::remove_var("MCP_CONSOLE_INPUT_READY_HANDLE");
    }
    WINDOWS_STDIN
        .set((ready, interrupt))
        .map_err(|_| "stdin wakeup already initialized")?;
    Ok(())
}

#[cfg(windows)]
fn wait_windows_stdin() -> io::Result<()> {
    use std::os::windows::io::AsRawHandle;
    use windows_sys::Win32::Foundation::{ERROR_BROKEN_PIPE, WAIT_OBJECT_0};
    use windows_sys::Win32::System::Threading::{INFINITE, WaitForMultipleObjects};
    let (ready, interrupt) = WINDOWS_STDIN
        .get()
        .ok_or_else(|| io::Error::other("stdin wakeup is unavailable"))?;
    loop {
        // Reset before inspecting the pipe, so a concurrent writer cannot lose
        // the wakeup between the inspection and the blocking wait.
        ready.reset();
        // R's subprocess helpers can clear GetStdHandle; the CRT still owns
        // the inherited descriptor used by R and Python's raw stdin reads.
        match crate::windows::available(unsafe { libc::get_osfhandle(0) } as _) {
            Ok(bytes) if bytes > 0 => return Ok(()),
            Err(error) if error.raw_os_error() == Some(ERROR_BROKEN_PIPE as i32) => return Ok(()),
            Err(error) => return Err(error),
            _ => {}
        }
        let handles = [interrupt.as_raw_handle(), ready.as_raw_handle()];
        match unsafe { WaitForMultipleObjects(2, handles.as_ptr(), 0, INFINITE) } {
            WAIT_OBJECT_0 => return Ok(()),
            result if result == WAIT_OBJECT_0 + 1 => {}
            _ => return Err(io::Error::last_os_error()),
        }
    }
}
