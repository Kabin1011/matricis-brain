//! Put the programs of the app and the icon in the setup program.
//!
//! `MATRICIS_PROGRAMS` is the full path of the folder with the release build of the programs. Without this variable,
//! the setup program has no programs and refuses to run, so `cargo test` needs no release build.

use std::path::{Path, PathBuf};

const PROGRAMS: [&str; 4] = [
    "matricisd.exe",
    "matricis-hook.exe",
    "matricis.exe",
    "matricis-tray.exe",
];

fn main() {
    println!("cargo:rerun-if-env-changed=MATRICIS_PROGRAMS");
    let mut list = String::new();
    if let Some(folder) = std::env::var_os("MATRICIS_PROGRAMS") {
        for name in PROGRAMS {
            let file = Path::new(&folder).join(name);
            let file = std::path::absolute(&file).unwrap_or(file);
            assert!(file.is_file(), "{} is missing", file.display());
            println!("cargo:rerun-if-changed={}", file.display());
            list.push_str(&format!("({name:?}, include_bytes!({file:?})),"));
        }
    }
    let out = PathBuf::from(std::env::var_os("OUT_DIR").expect("cargo sets OUT_DIR"));
    std::fs::write(out.join("programs.rs"), format!("&[{list}]")).expect("OUT_DIR is writable");

    let windows = std::env::var("CARGO_CFG_TARGET_OS").is_ok_and(|os| os == "windows");
    if windows && cfg!(windows) {
        let mut resource = winresource::WindowsResource::new();
        resource.set_icon("../matricis-tray/matricis.ico");
        resource.set("FileDescription", "Matricis Setup");
        resource.set("ProductName", "Matricis");
        if let Err(error) = resource.compile() {
            println!("cargo:warning=The setup program gets no icon: {error}");
        }
    }
}
