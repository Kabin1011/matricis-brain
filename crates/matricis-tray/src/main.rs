#![cfg_attr(windows, windows_subsystem = "windows")]

#[cfg(not(windows))]
fn main() {
    println!("matricis-tray runs only on Windows.");
}

#[cfg(windows)]
mod windows_tray {
    use matricis_cli::{daemon, install, open_dashboard};
    use std::ffi::c_void;
    use std::mem::{size_of, zeroed};
    use std::path::PathBuf;
    use std::ptr::{null, null_mut};

    type Handle = *mut c_void;
    type HInstance = Handle;
    type HIcon = Handle;
    type HWnd = Handle;
    type HMenu = Handle;
    type LResult = isize;

    #[repr(C)]
    struct Point {
        x: i32,
        y: i32,
    }
    #[repr(C)]
    struct Msg {
        hwnd: HWnd,
        message: u32,
        wparam: usize,
        lparam: isize,
        time: u32,
        point: Point,
    }
    #[repr(C)]
    struct WndClass {
        style: u32,
        proc: Option<unsafe extern "system" fn(HWnd, u32, usize, isize) -> LResult>,
        extra: i32,
        wnd_extra: i32,
        instance: HInstance,
        icon: HIcon,
        cursor: Handle,
        brush: Handle,
        menu: *const u16,
        name: *const u16,
    }
    #[repr(C)]
    struct Notify {
        cb: u32,
        hwnd: HWnd,
        id: u32,
        flags: u32,
        callback: u32,
        icon: HIcon,
        tip: [u16; 128],
        state: u32,
        state_mask: u32,
        info: [u16; 256],
        timeout: u32,
        title: [u16; 64],
        version: u32,
    }
    #[repr(C)]
    struct IconInfo {
        f_icon: i32,
        x_hotspot: u32,
        y_hotspot: u32,
        mask: Handle,
        color: Handle,
    }

    #[link(name = "user32")]
    extern "system" {
        fn RegisterClassW(class: *const WndClass) -> u16;
        fn CreateWindowExW(
            ex: u32,
            class: *const u16,
            title: *const u16,
            style: u32,
            x: i32,
            y: i32,
            w: i32,
            h: i32,
            parent: HWnd,
            menu: HMenu,
            instance: HInstance,
            param: *mut c_void,
        ) -> HWnd;
        fn DefWindowProcW(hwnd: HWnd, msg: u32, w: usize, l: isize) -> LResult;
        fn GetMessageW(msg: *mut Msg, hwnd: HWnd, min: u32, max: u32) -> i32;
        fn TranslateMessage(msg: *const Msg) -> i32;
        fn DispatchMessageW(msg: *const Msg) -> LResult;
        fn PostQuitMessage(code: i32);
        fn SetTimer(
            hwnd: HWnd,
            id: usize,
            ms: u32,
            proc: Option<unsafe extern "system" fn(HWnd, u32, usize, u32)>,
        ) -> usize;
        fn CreatePopupMenu() -> HMenu;
        fn AppendMenuW(menu: HMenu, flags: u32, id: usize, text: *const u16) -> i32;
        fn TrackPopupMenu(
            menu: HMenu,
            flags: u32,
            x: i32,
            y: i32,
            r: i32,
            hwnd: HWnd,
            rect: *const c_void,
        ) -> i32;
        fn DestroyMenu(menu: HMenu) -> i32;
        fn GetCursorPos(point: *mut Point) -> i32;
        fn MessageBoxW(hwnd: HWnd, text: *const u16, title: *const u16, kind: u32) -> i32;
    }
    #[link(name = "shell32")]
    extern "system" {
        fn Shell_NotifyIconW(action: u32, data: *mut Notify) -> i32;
    }
    #[link(name = "kernel32")]
    extern "system" {
        fn CreateMutexW(attrs: *mut c_void, owner: i32, name: *const u16) -> Handle;
        fn GetLastError() -> u32;
        fn GetModuleHandleW(name: *const u16) -> HInstance;
    }
    #[link(name = "user32")]
    extern "system" {
        fn CreateIconIndirect(info: *const c_void) -> HIcon;
    }
    #[link(name = "gdi32")]
    extern "system" {
        fn CreateBitmap(
            width: i32,
            height: i32,
            planes: u32,
            bits: u32,
            data: *const c_void,
        ) -> Handle;
    }

    const WM_DESTROY: u32 = 2;
    const WM_COMMAND: u32 = 0x0111;
    const WM_TIMER: u32 = 0x0113;
    const WM_TRAY: u32 = 0x0400 + 1;
    const NIM_ADD: u32 = 0;
    const NIM_MODIFY: u32 = 1;
    const NIM_DELETE: u32 = 2;
    const NIF_MESSAGE: u32 = 1;
    const NIF_ICON: u32 = 2;
    const NIF_TIP: u32 = 4;
    const MF_STRING: u32 = 0;
    const MF_SEPARATOR: u32 = 0x800;
    const TPM_RIGHTBUTTON: u32 = 2;
    const ID_OPEN: usize = 10;
    const ID_START: usize = 11;
    const ID_STOP: usize = 12;
    const ID_QUIT: usize = 13;
    const TIMER: usize = 1;

    static mut ICON_ON: HIcon = null_mut();
    static mut ICON_OFF: HIcon = null_mut();
    static mut ICON_WARNING: HIcon = null_mut();
    static mut DATA: Option<Notify> = None;

    fn wide(text: &str) -> Vec<u16> {
        text.encode_utf16().chain([0]).collect()
    }
    fn state_tooltip(running: bool, sessions: usize, mismatch: bool, hook_errors: bool) -> String {
        if mismatch {
            return "Matricis: token mismatch".into();
        }
        if hook_errors {
            return "Matricis: hook errors".into();
        }
        if running {
            format!("Matricis: running, {sessions} sessions")
        } else {
            "Matricis: off".into()
        }
    }

    fn make_icon(colour: u32) -> HIcon {
        let mut pixels = [0u32; 256];
        for y in 0..16 {
            for x in 0..16 {
                let dx = x as i32 - 7;
                let dy = y as i32 - 7;
                if dx * dx + dy * dy <= 36 {
                    pixels[y * 16 + x] = colour;
                }
            }
        }
        let mask = [0u8; 32];
        unsafe {
            let mask_bitmap = CreateBitmap(16, 16, 1, 1, mask.as_ptr() as *const c_void);
            let colour_bitmap = CreateBitmap(16, 16, 1, 32, pixels.as_ptr() as *const c_void);
            let info = IconInfo {
                f_icon: 1,
                x_hotspot: 0,
                y_hotspot: 0,
                mask: mask_bitmap,
                color: colour_bitmap,
            };
            CreateIconIndirect(&info as *const IconInfo as *const c_void)
        }
    }

    fn target() -> Option<daemon::Target> {
        daemon::Target::from_env().ok()
    }
    fn daemon_exe() -> Option<PathBuf> {
        let own = std::env::current_exe()
            .ok()
            .and_then(|path| path.parent().map(PathBuf::from));
        let bin = install::Paths::from_env().ok().map(|paths| paths.bin_dir);
        daemon::find_daemon_exe(own.as_deref(), bin.as_deref())
    }
    /// Time of the last watchdog restart.
    static LAST_RESTART: std::sync::Mutex<Option<std::time::Instant>> = std::sync::Mutex::new(None);

    fn refresh(hwnd: HWnd) {
        let Some(target) = target() else { return };
        // Watchdog: a hook handler that does not end blocks the daemon. Restart it.
        if let Ok(health) = target.health() {
            let mut last = LAST_RESTART.lock().unwrap_or_else(|e| e.into_inner());
            daemon::restart_if_stuck(&target, &health, daemon_exe(), &mut last);
        }
        let running = target.healthy();
        let health = target.health().ok();
        let mismatch = health
            .as_ref()
            .and_then(|value| value.get("token_fingerprint"))
            .and_then(|value| value.as_str())
            .is_some_and(|remote| {
                target
                    .token()
                    .ok()
                    .is_some_and(|token| daemon::token_fingerprint(&token) != remote)
            });
        let hook_errors = matricis_cli::daemon::hook_error_count(
            &target.dir,
            std::time::Duration::from_secs(10 * 60),
        ) > 0;
        let sessions = if running {
            target
                .call("GET", "/v0/status", None, daemon::SHORT_TIMEOUT)
                .ok()
                .and_then(|v| v.get("sessions").and_then(|v| v.as_array()).map(Vec::len))
                .unwrap_or(0)
        } else {
            0
        };
        let text = wide(&state_tooltip(running, sessions, mismatch, hook_errors));
        unsafe {
            if let Some(ref mut data) = DATA {
                data.icon = if mismatch || hook_errors {
                    ICON_WARNING
                } else if running {
                    ICON_ON
                } else {
                    ICON_OFF
                };
                data.tip = [0; 128];
                data.tip[..text.len().min(128)].copy_from_slice(&text[..text.len().min(128)]);
                Shell_NotifyIconW(NIM_MODIFY, data);
            }
        }
        let _ = hwnd;
    }

    fn open(hwnd: HWnd) {
        if let Some(target) = target() {
            if let Err(error) = open_dashboard(&target, false, daemon_exe().as_deref()) {
                let text = wide(&error);
                let title = wide("Matricis");
                unsafe {
                    MessageBoxW(hwnd, text.as_ptr(), title.as_ptr(), 0);
                }
            }
        }
    }

    unsafe extern "system" fn window_proc(hwnd: HWnd, message: u32, w: usize, l: isize) -> LResult {
        match message {
            WM_TIMER => refresh(hwnd),
            WM_COMMAND => match w & 0xffff {
                ID_OPEN => open(hwnd),
                ID_START => {
                    if let Some(t) = target() {
                        let _ = daemon::start(&t, daemon_exe());
                        refresh(hwnd);
                    }
                }
                ID_STOP => {
                    if let Some(t) = target() {
                        let _ = daemon::stop(&t);
                        refresh(hwnd);
                    }
                }
                ID_QUIT => PostQuitMessage(0),
                _ => {}
            },
            WM_TRAY if l as u32 == 0x0203 => open(hwnd),
            WM_TRAY if l as u32 == 0x0205 => {
                let menu = CreatePopupMenu();
                let open_text = wide("Open dashboard");
                let start_text = wide("Start daemon");
                let stop_text = wide("Stop daemon");
                let quit_text = wide("Quit tray");
                AppendMenuW(menu, MF_STRING, ID_OPEN, open_text.as_ptr());
                AppendMenuW(menu, MF_STRING, ID_START, start_text.as_ptr());
                AppendMenuW(menu, MF_STRING, ID_STOP, stop_text.as_ptr());
                AppendMenuW(menu, MF_SEPARATOR, 0, null());
                AppendMenuW(menu, MF_STRING, ID_QUIT, quit_text.as_ptr());
                let mut point = Point { x: 0, y: 0 };
                GetCursorPos(&mut point);
                TrackPopupMenu(menu, TPM_RIGHTBUTTON, point.x, point.y, 0, hwnd, null());
                DestroyMenu(menu);
            }
            WM_DESTROY => {
                if let Some(ref mut data) = DATA {
                    Shell_NotifyIconW(NIM_DELETE, data);
                }
                PostQuitMessage(0);
            }
            _ => return DefWindowProcW(hwnd, message, w, l),
        }
        0
    }

    pub fn run() {
        let mutex_name = wide("Local\\MatricisTray");
        unsafe {
            let _mutex = CreateMutexW(null_mut(), 1, mutex_name.as_ptr());
            if GetLastError() == 183 {
                return;
            }
            let instance = GetModuleHandleW(null());
            let class_name = wide("MatricisTray");
            let class = WndClass {
                style: 0,
                proc: Some(window_proc),
                extra: 0,
                wnd_extra: 0,
                instance,
                icon: null_mut(),
                cursor: null_mut(),
                brush: null_mut(),
                menu: null(),
                name: class_name.as_ptr(),
            };
            RegisterClassW(&class);
            let hwnd = CreateWindowExW(
                0,
                class_name.as_ptr(),
                class_name.as_ptr(),
                0,
                0,
                0,
                0,
                0,
                null_mut(),
                null_mut(),
                instance,
                null_mut(),
            );
            ICON_ON = make_icon(0xff20a020u32);
            ICON_OFF = make_icon(0xff808080u32);
            ICON_WARNING = make_icon(0xff00a5ffu32);
            let mut data: Notify = zeroed();
            data.cb = size_of::<Notify>() as u32;
            data.hwnd = hwnd;
            data.id = 1;
            data.flags = NIF_MESSAGE | NIF_ICON | NIF_TIP;
            data.callback = WM_TRAY;
            data.icon = ICON_OFF;
            DATA = Some(data);
            if let Some(ref mut item) = DATA {
                Shell_NotifyIconW(NIM_ADD, item);
            }
            SetTimer(hwnd, TIMER, 3000, None);
            refresh(hwnd);
            if let Some(target) = target() {
                if !target.healthy() {
                    let _ = daemon::start(&target, daemon_exe());
                }
            }
            refresh(hwnd);
            let mut msg: Msg = zeroed();
            while GetMessageW(&mut msg, null_mut(), 0, 0) > 0 {
                TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
        }
    }
}

#[cfg(windows)]
fn main() {
    windows_tray::run();
}

#[cfg(all(test, windows))]
mod tests {
    fn state_tooltip(running: bool, sessions: usize, mismatch: bool, hook_errors: bool) -> String {
        if mismatch {
            return "Matricis: token mismatch".into();
        }
        if hook_errors {
            return "Matricis: hook errors".into();
        }
        if running {
            format!("Matricis: running, {sessions} sessions")
        } else {
            "Matricis: off".into()
        }
    }
    #[test]
    fn tooltip_has_expected_state() {
        assert_eq!(
            state_tooltip(true, 2, false, false),
            "Matricis: running, 2 sessions"
        );
        assert_eq!(state_tooltip(false, 0, false, false), "Matricis: off");
        assert_eq!(
            state_tooltip(true, 2, true, false),
            "Matricis: token mismatch"
        );
        assert_eq!(state_tooltip(true, 2, false, true), "Matricis: hook errors");
    }
}
