//! The part of the Win32 interface that the app uses.

use std::ffi::c_void;

pub type HWnd = *mut c_void;
pub type HIcon = *mut c_void;
pub type WndProc = unsafe extern "system" fn(HWnd, u32, usize, isize) -> isize;

#[repr(C)]
pub struct Point {
    pub x: i32,
    pub y: i32,
}
#[repr(C)]
#[derive(Default)]
pub struct Rect {
    pub left: i32,
    pub top: i32,
    pub right: i32,
    pub bottom: i32,
}
#[repr(C)]
pub struct Msg {
    hwnd: HWnd,
    message: u32,
    wparam: usize,
    lparam: isize,
    time: u32,
    point: Point,
}
#[repr(C)]
pub struct WndClass {
    pub style: u32,
    pub proc: Option<WndProc>,
    pub extra: i32,
    pub wnd_extra: i32,
    pub instance: *mut c_void,
    pub icon: HIcon,
    pub cursor: *mut c_void,
    pub brush: *mut c_void,
    pub menu: *const u16,
    pub name: *const u16,
}
#[repr(C)]
pub struct Notify {
    pub cb: u32,
    pub hwnd: HWnd,
    pub id: u32,
    pub flags: u32,
    pub callback: u32,
    pub icon: HIcon,
    pub tip: [u16; 128],
    state: u32,
    state_mask: u32,
    pub info: [u16; 256],
    timeout: u32,
    pub title: [u16; 64],
    info_flags: u32,
}
#[repr(C)]
pub struct IconInfo {
    pub icon: i32,
    pub x: u32,
    pub y: u32,
    pub mask: *mut c_void,
    pub colour: *mut c_void,
}

#[link(name = "user32")]
extern "system" {
    pub fn RegisterClassW(class: *const WndClass) -> u16;
    pub fn CreateWindowExW(
        ex: u32,
        class: *const u16,
        title: *const u16,
        style: u32,
        x: i32,
        y: i32,
        w: i32,
        h: i32,
        parent: HWnd,
        menu: *mut c_void,
        instance: *mut c_void,
        param: *mut c_void,
    ) -> HWnd;
    pub fn DestroyWindow(hwnd: HWnd) -> i32;
    pub fn ShowWindow(hwnd: HWnd, command: i32) -> i32;
    pub fn IsIconic(hwnd: HWnd) -> i32;
    pub fn SetForegroundWindow(hwnd: HWnd) -> i32;
    pub fn AllowSetForegroundWindow(process: u32) -> i32;
    pub fn FindWindowW(class: *const u16, title: *const u16) -> HWnd;
    pub fn PostMessageW(hwnd: HWnd, msg: u32, w: usize, l: isize) -> i32;
    pub fn RegisterWindowMessageW(name: *const u16) -> u32;
    pub fn DefWindowProcW(hwnd: HWnd, msg: u32, w: usize, l: isize) -> isize;
    pub fn GetMessageW(msg: *mut Msg, hwnd: HWnd, min: u32, max: u32) -> i32;
    pub fn TranslateMessage(msg: *const Msg) -> i32;
    pub fn DispatchMessageW(msg: *const Msg) -> isize;
    pub fn PostQuitMessage(code: i32);
    pub fn SetTimer(hwnd: HWnd, id: usize, ms: u32, proc: Option<WndProc>) -> usize;
    pub fn CreatePopupMenu() -> *mut c_void;
    pub fn AppendMenuW(menu: *mut c_void, flags: u32, id: usize, text: *const u16) -> i32;
    pub fn CheckMenuRadioItem(
        menu: *mut c_void,
        first: u32,
        last: u32,
        selected: u32,
        flags: u32,
    ) -> i32;
    pub fn SetMenuDefaultItem(menu: *mut c_void, item: u32, by_position: u32) -> i32;
    pub fn TrackPopupMenu(
        menu: *mut c_void,
        flags: u32,
        x: i32,
        y: i32,
        reserved: i32,
        hwnd: HWnd,
        rect: *const c_void,
    ) -> i32;
    pub fn DestroyMenu(menu: *mut c_void) -> i32;
    pub fn GetCursorPos(point: *mut Point) -> i32;
    pub fn MessageBoxW(hwnd: HWnd, text: *const u16, title: *const u16, kind: u32) -> i32;
    pub fn CreateIconIndirect(info: *const IconInfo) -> HIcon;
    pub fn LoadIconW(instance: *mut c_void, name: *const u16) -> HIcon;
    pub fn LoadCursorW(instance: *mut c_void, name: *const u16) -> *mut c_void;
    pub fn GetDpiForSystem() -> u32;
    pub fn SystemParametersInfoW(action: u32, w: u32, value: *mut c_void, flags: u32) -> i32;
    pub fn SetProcessDpiAwarenessContext(context: isize) -> i32;
}
#[link(name = "shell32")]
extern "system" {
    pub fn Shell_NotifyIconW(action: u32, data: *mut Notify) -> i32;
    pub fn ShellExecuteW(
        hwnd: HWnd,
        verb: *const u16,
        file: *const u16,
        arguments: *const u16,
        folder: *const u16,
        show: i32,
    ) -> isize;
}
#[link(name = "kernel32")]
extern "system" {
    pub fn CreateMutexW(attributes: *mut c_void, owner: i32, name: *const u16) -> *mut c_void;
    pub fn GetLastError() -> u32;
    pub fn GetModuleHandleW(name: *const u16) -> *mut c_void;
    pub fn LoadLibraryExW(name: *const u16, file: *mut c_void, flags: u32) -> *mut c_void;
    pub fn GetProcAddress(library: *mut c_void, name: *const u8) -> *mut c_void;
}
#[link(name = "gdi32")]
extern "system" {
    pub fn CreateBitmap(w: i32, h: i32, planes: u32, bits: u32, data: *const c_void) -> HIcon;
    pub fn CreateSolidBrush(colour: u32) -> *mut c_void;
    pub fn DeleteObject(object: *mut c_void) -> i32;
}
#[link(name = "advapi32")]
extern "system" {
    pub fn RegGetValueW(
        key: *mut c_void,
        path: *const u16,
        name: *const u16,
        flags: u32,
        kind: *mut u32,
        value: *mut c_void,
        size: *mut u32,
    ) -> i32;
}
#[link(name = "dwmapi")]
extern "system" {
    pub fn DwmSetWindowAttribute(hwnd: HWnd, id: u32, value: *const c_void, size: u32) -> i32;
}

pub const WM_DESTROY: u32 = 0x0002;
pub const WM_SETTINGCHANGE: u32 = 0x001a;
pub const WM_COMMAND: u32 = 0x0111;
pub const WM_TIMER: u32 = 0x0113;
pub const WM_LBUTTONUP: u32 = 0x0202;
pub const WM_RBUTTONUP: u32 = 0x0205;
pub const WM_APP: u32 = 0x8000;
pub const NIM_ADD: u32 = 0;
pub const NIM_MODIFY: u32 = 1;
pub const NIM_DELETE: u32 = 2;
pub const NIF_MESSAGE: u32 = 1;
pub const NIF_ICON: u32 = 2;
pub const NIF_TIP: u32 = 4;
pub const NIF_INFO: u32 = 0x10;
pub const NIN_BALLOONUSERCLICK: u32 = 0x0405;
pub const MF_STRING: u32 = 0;
pub const MF_GRAYED: u32 = 1;
pub const MF_POPUP: u32 = 0x10;
pub const MF_SEPARATOR: u32 = 0x800;
pub const TPM_RIGHTBUTTON: u32 = 2;
pub const MB_YESNO: u32 = 4;
pub const MB_DEFBUTTON2: u32 = 0x100;
pub const MB_SETFOREGROUND: u32 = 0x1_0000;
pub const IDYES: i32 = 6;
pub const SW_SHOW: i32 = 5;
pub const SW_RESTORE: i32 = 9;
pub const WS_OVERLAPPEDWINDOW: u32 = 0x00cf_0000;
pub const SPI_GETWORKAREA: u32 = 0x30;
pub const IDC_ARROW: usize = 32512;
pub const ASFW_ANY: u32 = u32::MAX;
pub const ERROR_ALREADY_EXISTS: u32 = 183;
pub const PER_MONITOR_V2: isize = -4;
pub const LOAD_LIBRARY_SEARCH_SYSTEM32: u32 = 0x800;
pub const HKEY_CURRENT_USER: *mut c_void = 0x8000_0001u32 as i32 as isize as *mut c_void;
pub const RRF_RT_REG_DWORD: u32 = 0x10;
/// DWMWA_USE_IMMERSIVE_DARK_MODE
pub const DARK_TITLE: u32 = 20;
pub const TITLE_COLOR: u32 = 35;
pub const TITLE_TEXT_COLOR: u32 = 36;

/// Make a text for a call of Windows.
pub fn wide(text: &str) -> Vec<u16> {
    text.encode_utf16().chain([0]).collect()
}
