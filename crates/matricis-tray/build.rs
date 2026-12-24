//! Put the icon and the version in the program.

#[path = "../windows_resource.rs"]
mod windows_resource;

fn main() {
    println!("cargo:rerun-if-changed=../windows_resource.rs");
    windows_resource::add("Matricis", "matricis.ico");
}
