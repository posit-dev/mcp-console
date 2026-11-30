//! Compare missing macOS filename components that may differ only in Unicode spelling.

use std::ffi::c_void;
use std::ptr::NonNull;

const UTF8: u32 = 0x0800_0100;
const CASE_INSENSITIVE: usize = 1;
const NONLITERAL: usize = 16;

#[link(name = "CoreFoundation", kind = "framework")]
unsafe extern "C" {
    fn CFStringCreateWithBytes(
        allocator: *const c_void,
        bytes: *const u8,
        length: isize,
        encoding: u32,
        external_representation: u8,
    ) -> *mut c_void;
    fn CFStringCompare(left: *const c_void, right: *const c_void, options: usize) -> isize;
    fn CFRelease(value: *const c_void);
}

struct StringRef(NonNull<c_void>);

impl StringRef {
    fn new(bytes: &[u8]) -> Option<Self> {
        // SAFETY: CoreFoundation copies the supplied bytes and returns an owned
        // CFString or null if it cannot decode the UTF-8.
        let value = unsafe {
            CFStringCreateWithBytes(
                std::ptr::null(),
                bytes.as_ptr(),
                bytes.len() as isize,
                UTF8,
                0,
            )
        };
        NonNull::new(value).map(Self)
    }
}

impl Drop for StringRef {
    fn drop(&mut self) {
        // SAFETY: The wrapper owns exactly one reference from the create call.
        unsafe { CFRelease(self.0.as_ptr()) };
    }
}

pub(super) fn could_match(left: &[u8], right: &[u8], case_sensitive: bool) -> bool {
    let (Some(left), Some(right)) = (StringRef::new(left), StringRef::new(right)) else {
        // Missing names with unrecognized encoding have no identity to disambiguate them.
        return true;
    };
    let options = if case_sensitive {
        NONLITERAL
    } else {
        NONLITERAL | CASE_INSENSITIVE
    };
    // SAFETY: Both strings remain owned until after the comparison returns.
    unsafe { CFStringCompare(left.0.as_ptr(), right.0.as_ptr(), options) == 0 }
}
