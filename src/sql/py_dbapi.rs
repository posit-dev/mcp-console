use libr::SEXP;

const PYTHON_RUNTIME_SOURCE: &str = include_str!("dbapi.py");

pub(super) enum Provider {
    R,
    Managed,
    Handled,
}

pub(super) fn install_runtime() -> Result<bool, String> {
    crate::python::install_sql_runtime(PYTHON_RUNTIME_SOURCE)
}

pub(super) fn dispatch(source: &str) -> Result<Provider, String> {
    match crate::python::dispatch_sql(source)? {
        crate::python::SqlProvider::R => Ok(Provider::R),
        crate::python::SqlProvider::Managed => Ok(Provider::Managed),
        crate::python::SqlProvider::Handled => Ok(Provider::Handled),
    }
}

#[allow(clippy::result_large_err)]
#[harp::register]
pub extern "C-unwind" fn mcp_console_sql_use_r() -> harp::Result<SEXP> {
    crate::python::use_r_sql().map_err(|error| harp::anyhow!("{error}"))?;
    super::selection_changed();
    unsafe { Ok(libr::R_NilValue) }
}

// Opening a provider can run user code and wait for input. Keep the caller's
// interrupt context during setup, protecting just the R conversions.
#[ctor::ctor(unsafe)]
fn register_python_connection() {
    type CallMethod = unsafe extern "C-unwind" fn() -> *mut libc::c_void;
    // SAFETY: R calls this on its owning thread with one protected argument.
    unsafe {
        harp::routines::add(libr::R_CallMethodDef {
            name: c"mcp_console_sql_python_connection".as_ptr(),
            fun: Some(std::mem::transmute::<*const (), CallMethod>(
                python_connection as *const (),
            )),
            numArgs: 1,
        });
    }
}

extern "C-unwind" fn python_connection(reset: SEXP) -> SEXP {
    use super::ManagedStartup;
    use harp::object::RObject;
    harp::exec::r_unwrap(|| -> Result<SEXP, String> {
        let reset = harp::exec::r_sandbox(|| bool::try_from(RObject::view(reset)))
            .flatten()
            .map_err(|error| error.to_string())?;
        let needs_default = super::DEFAULT_PENDING.get()
            && (reset
                || (!crate::python::r_sql_connection_selected()?
                    && !crate::python::has_selected_sql_connection()?));
        let outcome = if needs_default {
            super::resolve_default()?
        } else {
            ManagedStartup::Ready
        };
        let selected = match outcome {
            // Signal the R condition only after the Rust frames have returned.
            ManagedStartup::Interrupted => return Ok(unsafe { libr::R_NilValue }),
            ManagedStartup::Reselected if reset => true,
            _ if reset => crate::python::restore_python_sql_default()?,
            _ => crate::python::has_selected_sql_connection()?,
        };
        harp::exec::r_sandbox(|| RObject::from(selected).sexp).map_err(|error| error.to_string())
    })
}

#[allow(clippy::result_large_err)]
#[harp::register]
pub extern "C-unwind" fn mcp_console_sql_r_connection_selected() -> harp::Result<SEXP> {
    let selected =
        crate::python::r_sql_connection_selected().map_err(|error| harp::anyhow!("{error}"))?;
    Ok(harp::object::RObject::from(selected).sexp)
}

#[allow(clippy::result_large_err)]
#[harp::register]
pub extern "C-unwind" fn mcp_console_sql_take_restore_request() -> harp::Result<SEXP> {
    let requested =
        crate::python::take_sql_restore_request().map_err(|error| harp::anyhow!("{error}"))?;
    Ok(harp::object::RObject::from(requested).sexp)
}
