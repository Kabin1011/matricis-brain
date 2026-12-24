//! Add the folder of the programs to the PATH of the user, and remove it.

use std::path::Path;

fn clean_path_entry(value: &str) -> String {
    let mut value = value.trim().replace('/', "\\");
    while value.len() > 3 && value.ends_with('\\') {
        value.pop();
    }
    value
}

/// Add the bin folder to PATH when it is not already present.
pub fn add_entry(path: &str, bin_dir: &Path) -> String {
    let wanted = clean_path_entry(&bin_dir.to_string_lossy());
    let entries: Vec<&str> = path.split(';').filter(|entry| !entry.is_empty()).collect();
    if entries
        .iter()
        .any(|entry| clean_path_entry(entry).eq_ignore_ascii_case(&wanted))
    {
        return path.to_owned();
    }
    if path.is_empty() {
        wanted
    } else {
        format!("{path};{wanted}")
    }
}

/// Remove only the Matricis bin folder from PATH.
pub fn remove_entry(path: &str, bin_dir: &Path) -> String {
    let wanted = clean_path_entry(&bin_dir.to_string_lossy());
    path.split(';')
        .filter(|entry| !clean_path_entry(entry).eq_ignore_ascii_case(&wanted))
        .collect::<Vec<_>>()
        .join(";")
}

#[cfg(windows)]
pub fn update(bin_dir: &Path, remove: bool) -> Result<bool, String> {
    use std::ptr::null_mut;
    type Hkey = *mut std::ffi::c_void;
    #[link(name = "advapi32")]
    extern "system" {
        fn RegOpenKeyExW(
            key: Hkey,
            subkey: *const u16,
            options: u32,
            access: u32,
            result: *mut Hkey,
        ) -> i32;
        fn RegQueryValueExW(
            key: Hkey,
            name: *const u16,
            reserved: *mut u32,
            kind: *mut u32,
            data: *mut u8,
            size: *mut u32,
        ) -> i32;
        fn RegSetValueExW(
            key: Hkey,
            name: *const u16,
            reserved: u32,
            kind: u32,
            data: *const u8,
            size: u32,
        ) -> i32;
        fn RegCloseKey(key: Hkey) -> i32;
    }
    const HKCU: Hkey = 0x80000001usize as Hkey;
    const KEY_QUERY_VALUE: u32 = 1;
    const KEY_SET_VALUE: u32 = 2;
    const REG_EXPAND_SZ: u32 = 2;
    let subkey = wide("Environment");
    let name = wide("Path");
    let mut key = null_mut();
    let error = unsafe {
        RegOpenKeyExW(
            HKCU,
            subkey.as_ptr(),
            0,
            KEY_QUERY_VALUE | KEY_SET_VALUE,
            &mut key,
        )
    };
    if error != 0 {
        return Err(format!(
            "Cannot open the user environment registry key: error {error}"
        ));
    }
    let mut kind = 0;
    let mut size = 0;
    let query = unsafe {
        RegQueryValueExW(
            key,
            name.as_ptr(),
            null_mut(),
            &mut kind,
            null_mut(),
            &mut size,
        )
    };
    let current = if query == 0 && size >= 2 {
        let mut data = vec![0u8; size as usize];
        let mut length = size;
        let result = unsafe {
            RegQueryValueExW(
                key,
                name.as_ptr(),
                null_mut(),
                &mut kind,
                data.as_mut_ptr(),
                &mut length,
            )
        };
        if result == 0 {
            let units: Vec<u16> = data[..length as usize]
                .as_chunks::<2>()
                .0
                .iter()
                .map(|part| u16::from_le_bytes(*part))
                .take_while(|unit| *unit != 0)
                .collect();
            String::from_utf16_lossy(&units)
        } else {
            String::new()
        }
    } else {
        String::new()
    };
    let next = if remove {
        remove_entry(&current, bin_dir)
    } else {
        add_entry(&current, bin_dir)
    };
    if next == current {
        return Ok(false);
    }
    let mut value: Vec<u16> = next.encode_utf16().chain([0]).collect();
    let result = unsafe {
        RegSetValueExW(
            key,
            name.as_ptr(),
            0,
            REG_EXPAND_SZ,
            value.as_mut_ptr() as *const u8,
            (value.len() * 2) as u32,
        )
    };
    unsafe {
        RegCloseKey(key);
    }
    if result != 0 {
        return Err(format!("Cannot update the user PATH: error {result}"));
    }
    broadcast_environment_change();
    Ok(true)
}

#[cfg(windows)]
fn wide(text: &str) -> Vec<u16> {
    text.encode_utf16().chain([0]).collect()
}

#[cfg(windows)]
fn broadcast_environment_change() {
    use std::ptr::null_mut;
    #[link(name = "user32")]
    extern "system" {
        fn SendMessageTimeoutW(
            hwnd: *mut std::ffi::c_void,
            message: u32,
            wparam: usize,
            lparam: isize,
            flags: u32,
            timeout: u32,
            result: *mut usize,
        ) -> usize;
    }
    let mut result = 0;
    let text: Vec<u16> = "Environment\0".encode_utf16().collect();
    unsafe {
        SendMessageTimeoutW(
            null_mut(),
            0x001A,
            0,
            text.as_ptr() as isize,
            0x0002,
            5000,
            &mut result,
        );
    }
}

#[cfg(not(windows))]
pub fn update(_bin_dir: &Path, _remove: bool) -> Result<bool, String> {
    Ok(false)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn path_merge_adds_once_and_removes_only_ours() {
        let bin = Path::new("C:\\Users\\x\\matricis\\bin");
        let path = r"C:\Tools;C:\Users\X\MATRICIS\BIN\;C:\Other";
        assert_eq!(add_entry(path, bin), path);
        assert_eq!(
            add_entry(r"C:\Tools", bin),
            r"C:\Tools;C:\Users\x\matricis\bin"
        );
        assert_eq!(remove_entry(path, bin), r"C:\Tools;C:\Other");
    }
}
