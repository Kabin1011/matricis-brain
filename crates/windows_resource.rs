//! Icon and version in the file properties of a program. The build scripts of the app and of the
//! setup program share this file.

use winresource::{VersionInfo, WindowsResource};

/// Without the Windows SDK, the program has the default icon and no properties.
pub fn add(description: &str, icon: &str) {
    println!("cargo:rerun-if-changed={icon}");
    println!("cargo:rerun-if-env-changed=MATRICIS_VERSION");
    let windows = std::env::var("CARGO_CFG_TARGET_OS").is_ok_and(|os| os == "windows");
    if !windows || !cfg!(windows) {
        return;
    }
    let mut resource = WindowsResource::new();
    resource.set_icon(icon);
    resource.set("FileDescription", description);
    resource.set("ProductName", "Matricis");
    // Without this variable, the properties have the version of the crate.
    if let Ok(version) = std::env::var("MATRICIS_VERSION") {
        resource.set("FileVersion", &version);
        resource.set("ProductVersion", &version);
        // Windows keeps four numbers of 16 bits. The last one is not used.
        let number = version.split('.').fold(0, |number: u64, part| {
            (number << 16) | part.parse::<u64>().unwrap_or(0)
        }) << 16;
        resource.set_version_info(VersionInfo::FILEVERSION, number);
        resource.set_version_info(VersionInfo::PRODUCTVERSION, number);
    }
    if let Err(error) = resource.compile() {
        println!("cargo:warning=The program gets no icon: {error}");
    }
}
