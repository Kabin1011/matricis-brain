//! Put the icon in the program. Without the Windows SDK, the program has the default icon.

fn main() {
    println!("cargo:rerun-if-changed=matricis.ico");
    let windows = std::env::var("CARGO_CFG_TARGET_OS").is_ok_and(|os| os == "windows");
    if !windows || !cfg!(windows) {
        return;
    }
    let mut resource = winresource::WindowsResource::new();
    resource.set_icon("matricis.ico");
    resource.set("FileDescription", "Matricis");
    resource.set("ProductName", "Matricis");
    if let Err(error) = resource.compile() {
        println!("cargo:warning=The program gets no icon: {error}");
    }
}
