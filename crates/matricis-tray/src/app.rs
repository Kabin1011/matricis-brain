//! Window and tray icon of the app (Windows only).
//!
//! The window shows the page of the daemon in WebView2, a part of Windows 11. The app makes the
//! window at each opening and removes it at each closing, so a closed window uses no memory.

use crate::supervisor::{self, Order, State};
use crate::theme::Theme;
use crate::updates::{News, Updates};
use crate::win32::*;
use matricis_cli::{daemon, open_dashboard, update};
use raw_window_handle::{
    HandleError, HasWindowHandle, RawWindowHandle, Win32WindowHandle, WindowHandle,
};
use std::cell::{Cell, RefCell};
use std::collections::VecDeque;
use std::mem::{size_of, zeroed};
use std::num::NonZeroIsize;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::ptr::{null, null_mut};
use std::sync::mpsc::{channel, Sender};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use wry::{WebContext, WebView, WebViewBuilder, WebViewBuilderExtWindows, WebViewExtWindows};

const ID_OPEN: usize = 10;
const ID_PAUSE: usize = 11;
const ID_CONNECT: usize = 12;
const ID_SETTINGS: usize = 13;
const ID_LOG: usize = 14;
const ID_QUIT: usize = 15;
const ID_UPDATE: usize = 16;
const ID_VERSION: usize = 17;
const ID_APPEARANCE: usize = 18;
/// The first of the three modes. The next modes have the next numbers.
const ID_THEME: usize = 20;
const ID_LAST_THEME: usize = ID_THEME + Theme::ALL.len() - 1;
const TIMER: usize = 1;
/// The build script puts the icon in the program with this number.
const APP_ICON: usize = 1;
const WM_TRAY: u32 = WM_APP + 1;
const WM_SHOW: u32 = WM_APP + 2;
const WM_ORDER: u32 = WM_APP + 3;
const WM_NEWS: u32 = WM_APP + 4;
const STARTING: &str = "<!doctype html><meta charset=utf-8><meta name=color-scheme content='dark light'><body style='margin:0;height:100vh;display:grid;place-items:center;background:light-dark(#fff,#1e1e1e);color:light-dark(#1d1d1d,#fff);font:14px Segoe UI,system-ui'>Matricis starts.";
const BOT_SETTINGS: &str = include_str!("../../../proto/intake/bot.example.json");

struct App {
    tray: HWnd,
    shared: Arc<Mutex<State>>,
    orders: Sender<Order>,
    worker: RefCell<Option<JoinHandle<()>>>,
    icon: RefCell<Notify>,
    icons: [HIcon; 3],
    window: Cell<HWnd>,
    window_class: Vec<u16>,
    view: RefCell<Option<WebView>>,
    context: RefCell<WebContext>,
    /// Address that the window shows. Empty while the daemon starts.
    shown: RefCell<String>,
    /// Messages of the page that wait for `WM_ORDER`.
    page_messages: RefCell<VecDeque<String>>,
    updates: Updates,
    theme: Cell<Theme>,
    theme_file: Option<PathBuf>,
    /// Message that Explorer sends after a restart. The icon is then gone.
    taskbar_created: u32,
}

thread_local! {
    static APP: RefCell<Option<&'static App>> = const { RefCell::new(None) };
}

/// Call a function with the app. Before the start is complete, do nothing.
fn with_app(call: impl FnOnce(&'static App)) {
    if let Some(app) = APP.with(|app| *app.borrow()) {
        call(app);
    }
}

struct Handle(HWnd);

impl HasWindowHandle for Handle {
    fn window_handle(&self) -> Result<WindowHandle<'_>, HandleError> {
        let handle = NonZeroIsize::new(self.0 as isize).ok_or(HandleError::Unavailable)?;
        // SAFETY: the window exists as long as the view. WM_DESTROY removes the view first.
        Ok(unsafe {
            WindowHandle::borrow_raw(RawWindowHandle::Win32(Win32WindowHandle::new(handle)))
        })
    }
}

impl App {
    fn state(&self) -> State {
        self.shared
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone()
    }

    fn order(&self, order: Order) {
        let _ = self.orders.send(order);
    }

    fn refresh(&self) {
        let state = self.state();
        self.update_icon(&state, NIM_MODIFY);
        if self.window.get().is_null() || !self.shown.borrow().is_empty() {
            return;
        }
        if let (Some(url), Some(view)) = (&state.url, self.view.borrow().as_ref()) {
            if view.load_url(url).is_ok() {
                *self.shown.borrow_mut() = url.clone();
            }
        }
    }

    fn update_icon(&self, state: &State, action: u32) {
        let mut icon = self.icon.borrow_mut();
        icon.icon = self.icons[match (&state.url, &state.problem) {
            (None, _) => 0,
            (_, Some(_)) => 2,
            _ => 1,
        }];
        let mut text = wide(&state.tooltip());
        text.truncate(icon.tip.len() - 1);
        icon.tip = [0; 128];
        icon.tip[..text.len()].copy_from_slice(&text);
        // SAFETY: the structure lives during the call and `cb` has its size.
        unsafe { Shell_NotifyIconW(action, &mut *icon) };
    }

    /// Show the window. Make it if it does not exist.
    fn show(&self) {
        let window = self.window.get();
        // SAFETY: all handles come from this thread and are open.
        unsafe {
            if !window.is_null() {
                if IsIconic(window) != 0 {
                    ShowWindow(window, SW_RESTORE);
                }
                SetForegroundWindow(window);
                return;
            }
            // Put the window in the middle of the screen part that the taskbar does not use.
            let mut area = Rect::default();
            SystemParametersInfoW(SPI_GETWORKAREA, 0, (&raw mut area).cast(), 0);
            let scale = |size: i32| size * GetDpiForSystem() as i32 / 96;
            let width = scale(1280).min((area.right - area.left).max(640));
            let height = scale(880).min((area.bottom - area.top).max(480));
            let title = wide("Matricis");
            let window = CreateWindowExW(
                0,
                self.window_class.as_ptr(),
                title.as_ptr(),
                WS_OVERLAPPEDWINDOW,
                (area.left + area.right - width) / 2,
                (area.top + area.bottom - height) / 2,
                width,
                height,
                null_mut(),
                null_mut(),
                GetModuleHandleW(null()),
                null_mut(),
            );
            if window.is_null() {
                self.open_browser();
                return;
            }
            self.theme.get().color_title(window);
            self.window.set(window);
            // Windows ignores the value of the first call when the parent process selected a value.
            ShowWindow(window, SW_SHOW);
            ShowWindow(window, SW_SHOW);
            SetForegroundWindow(window);
            if let Err(error) = self.fill(window) {
                DestroyWindow(window);
                self.tell(&format!(
                    "The window cannot start: {error}\nThe page opens in the browser."
                ));
                self.open_browser();
            }
        }
    }

    fn fill(&self, window: HWnd) -> Result<(), String> {
        let url = self.state().url;
        let origin = daemon::Target::from_env()
            .map(|target| format!("http://127.0.0.1:{}/", target.port))
            .unwrap_or_default();
        let page = origin.clone();
        let mut context = self.context.try_borrow_mut().map_err(|e| e.to_string())?;
        let builder = WebViewBuilder::new_with_web_context(&mut context)
            .with_theme(self.theme.get().into())
            .with_background_color(self.background())
            // Only the page of the daemon can give an order. A dialog in this call would stop the
            // view, so do the work later.
            .with_ipc_handler(move |request| {
                if request.uri().to_string().starts_with(&page) {
                    with_app(|app| {
                        app.page_messages
                            .borrow_mut()
                            .push_back(request.into_body());
                        // SAFETY: the window of the icon lives as long as the app.
                        unsafe { PostMessageW(app.tray, WM_ORDER, 0, 0) };
                    });
                }
            })
            // The window shows only the page of the daemon and the text at the start.
            .with_navigation_handler(move |url| {
                url.starts_with(&origin) || url.starts_with("data:") || url.starts_with("about:")
            });
        let builder = match &url {
            Some(url) => builder.with_url(url),
            None => builder.with_html(STARTING),
        };
        let view = builder.build(&Handle(window)).map_err(|e| e.to_string())?;
        // The build handles messages. The user can close the window during this time.
        if self.window.get().is_null() {
            return Ok(());
        }
        let _ = view.focus();
        *self.shown.borrow_mut() = url.unwrap_or_default();
        *self.view.borrow_mut() = Some(view);
        // The owner can also select a different mode during this time.
        self.recolor();
        Ok(())
    }

    /// The canvas is gray, so its three color values are equal.
    fn background(&self) -> wry::RGBA {
        let gray = self.theme.get().canvas() as u8;
        (gray, gray, gray, 0xff)
    }

    fn select_theme(&self, theme: Theme) {
        self.theme.set(theme);
        self.recolor();
        if let Some(Err(error)) = self.theme_file.as_ref().map(|file| theme.save(file)) {
            self.tell(&format!(
                "The app cannot store this selection, so it is lost after a restart: {error}"
            ));
        }
    }

    /// Give the open window the colors of the mode.
    fn recolor(&self) {
        let window = self.window.get();
        if window.is_null() {
            return;
        }
        self.theme.get().color_title(window);
        if let Some(view) = self.view.borrow().as_ref() {
            let _ = view.set_theme(self.theme.get().into());
            let _ = view.set_background_color(self.background());
        }
    }

    /// Give an order of the page to the bot. A session and a change in Notion need an answer in a Windows dialog,
    /// because a script in the page cannot press its buttons.
    fn page_order(&self) {
        let Some(text) = self.page_messages.borrow_mut().pop_front() else {
            return;
        };
        // The page can only open the menu. The owner selects the command.
        if text == "menu" {
            self.menu();
            return;
        }
        if let Some(link) = supervisor::web_link(&text) {
            self.open_in_browser(link);
            return;
        }
        let Some(order) = supervisor::page_order(&text) else {
            // Without this, the page waits for a dialog that never opens.
            self.tell("Matricis cannot do this order, and nothing changed. Look for an update of the app.");
            if let Some(view) = self.view.borrow().as_ref() {
                let _ = view.evaluate_script("orderStopped()");
            }
            return;
        };
        let state = self.state();
        let refused = if state.bot_paused {
            self.tell(
                "The bot is paused. Start it in the menu of the Matricis icon beside the clock.",
            );
            true
        } else {
            order.question.as_ref().is_some_and(|question| {
                let kind = MB_YESNO | MB_DEFBUTTON2;
                message_over(self.window.get(), question, kind) != IDYES
            })
        };
        let id = order.id.clone();
        let answer = if refused {
            "orderStopped"
        } else {
            self.order(Order::Bot(order));
            "orderSent"
        };
        if let Some(view) = self.view.borrow().as_ref() {
            // `page_order` permits only letters, digits and hyphens in the id.
            let _ = view.evaluate_script(&format!("{answer}('{id}')"));
        }
    }

    fn open_browser(&self) {
        let result = daemon::Target::from_env()
            .and_then(|target| open_dashboard(&target, false, supervisor::daemon_exe().as_deref()));
        if let Err(error) = result {
            self.tell(&error);
        }
    }

    /// Give only an address with https that this program or `web_link` checked.
    fn open_in_browser(&self, link: &str) {
        let (verb, link) = (wide("open"), wide(link));
        // SAFETY: the texts live during the call.
        unsafe {
            ShellExecuteW(
                self.window.get(),
                verb.as_ptr(),
                link.as_ptr(),
                null(),
                null(),
                SW_SHOW,
            )
        };
    }

    fn tell(&self, text: &str) {
        message(text, 0);
    }

    fn menu(&self) {
        let state = self.state();
        let update = self.updates.newer().map_or_else(
            || "Check for an update".into(),
            |version| format!("Update to {version}"),
        );
        let version = format!("Version {}", matricis_core::VERSION);
        let pause = if state.bot_paused {
            "Start the bot"
        } else {
            "Pause the bot"
        };
        // SAFETY: the menu exists during the calls, and the texts live until the end of each call.
        unsafe {
            let themes = CreatePopupMenu();
            for (place, (_, _, text)) in Theme::ALL.into_iter().enumerate() {
                AppendMenuW(themes, MF_STRING, ID_THEME + place, wide(text).as_ptr());
            }
            CheckMenuRadioItem(
                themes,
                ID_THEME as u32,
                ID_LAST_THEME as u32,
                (ID_THEME + self.theme.get().place()) as u32,
                0,
            );
            let menu = CreatePopupMenu();
            for (id, text) in [
                (ID_OPEN, "Open Matricis"),
                (0, ""),
                (ID_PAUSE, pause),
                (ID_CONNECT, "Connect Telegram"),
                (ID_SETTINGS, "Bot settings"),
                (ID_LOG, "Bot log"),
                (0, ""),
                (ID_APPEARANCE, "Appearance"),
                (0, ""),
                (ID_VERSION, &version),
                (ID_UPDATE, &update),
                (0, ""),
                (ID_QUIT, "Quit Matricis"),
            ] {
                let (kind, id) = match id {
                    0 => (MF_SEPARATOR, 0),
                    ID_VERSION => (MF_STRING | MF_GRAYED, id),
                    // This entry opens the menu of the modes. Windows deletes both menus together.
                    ID_APPEARANCE => (MF_POPUP, themes as usize),
                    _ => (MF_STRING, id),
                };
                AppendMenuW(menu, kind, id, wide(text).as_ptr());
            }
            SetMenuDefaultItem(menu, ID_OPEN as u32, 0);
            self.theme.get().color_menus();
            let mut point = Point { x: 0, y: 0 };
            GetCursorPos(&mut point);
            // Without this call, the menu does not close when the user selects a different window.
            SetForegroundWindow(self.tray);
            TrackPopupMenu(
                menu,
                TPM_RIGHTBUTTON,
                point.x,
                point.y,
                0,
                self.tray,
                null(),
            );
            DestroyMenu(menu);
        }
    }

    fn command(&self, id: usize) {
        match id {
            ID_OPEN => self.show(),
            ID_PAUSE => {
                let paused = self.state().bot_paused;
                if paused || self.may_stop_the_bot() {
                    self.order(Order::PauseBot(!paused));
                }
            }
            ID_CONNECT => self.with_bot(|script, data| {
                if data.join("telegram.json").is_file()
                    && !ask("Telegram is connected already. Do you want to connect a different bot?\nThe old connection file stays as telegram.old.json.")
                {
                    return Ok(());
                }
                if self.state().busy {
                    return Err("The bot works on a task now. Try again later.".into());
                }
                let file = data.join("telegram.json");
                if file.is_file() {
                    std::fs::rename(&file, data.join("telegram.old.json")).map_err(|e| e.to_string())?;
                }
                self.order(Order::RestartBot);
                connect(&script, &data)
            }),
            ID_SETTINGS => self.with_bot(|_, data| {
                let file = data.join("bot.json");
                if !file.is_file() {
                    std::fs::create_dir_all(&data)
                        .and_then(|()| std::fs::write(&file, BOT_SETTINGS))
                        .map_err(|e| e.to_string())?;
                }
                notepad(&file)?;
                self.tell("Save the file, then press OK. The bot then starts with the new settings.");
                if self.may_stop_the_bot() {
                    self.order(Order::RestartBot);
                }
                Ok(())
            }),
            ID_LOG => self.with_bot(|_, data| notepad(&data.join("bot.log"))),
            ID_UPDATE => self.update(),
            ID_THEME..=ID_LAST_THEME => self.select_theme(Theme::ALL[id - ID_THEME].0),
            ID_QUIT if self.may_stop_the_bot() => {
                // SAFETY: the window belongs to this thread.
                unsafe { DestroyWindow(self.tray) };
            }
            _ => {}
        }
    }

    /// Install the newer version after a question. If no newer version is known, ask GitHub first.
    fn update(&self) {
        let Some(version) = self.updates.newer() else {
            self.updates.check();
            return;
        };
        if ask(&format!(
            "Do you want to install version {version} now?\n\nMatricis closes, and opens again after some seconds. If the new version does not start, this version comes back."
        )) {
            self.updates.download();
        }
    }

    /// Handle one result of the thread that speaks to GitHub.
    fn news(&self) {
        match self.updates.next() {
            Some(News::Found(version)) => self.balloon(
                "A new version of Matricis",
                &format!("Select this message to install version {version}."),
            ),
            Some(News::Ask) => self.update(),
            Some(News::Newest) => self.tell(&format!(
                "Version {} is the newest version.",
                matricis_core::VERSION
            )),
            Some(News::Failed(error)) => {
                if ask(&format!(
                    "The update is not possible now.\n\n{error}\n\nDo you want to open the download page? There you can get MatricisSetup.exe and start it."
                )) {
                    self.open_in_browser(update::PAGE);
                }
            }
            Some(News::Ready(setup)) => {
                if !self.may_stop_the_bot() {
                    return;
                }
                // The owner agreed to stop the bot, so the setup program must not refuse.
                match Command::new(&setup).arg("--force").spawn() {
                    // SAFETY: the window belongs to this thread.
                    Ok(_) => unsafe {
                        DestroyWindow(self.tray);
                    },
                    Err(error) => self.tell(&format!("Cannot start the setup program: {error}")),
                }
            }
            None => {}
        }
    }

    /// Show a notification of Windows.
    fn balloon(&self, title: &str, text: &str) {
        let mut icon = self.icon.borrow_mut();
        let copy = |target: &mut [u16], text: &str| {
            target.fill(0);
            // The last place stays zero.
            for (place, unit) in target
                .iter_mut()
                .rev()
                .skip(1)
                .rev()
                .zip(text.encode_utf16())
            {
                *place = unit;
            }
        };
        copy(&mut icon.title, title);
        copy(&mut icon.info, text);
        icon.flags |= NIF_INFO;
        // SAFETY: the structure lives during the call and `cb` has its size.
        unsafe { Shell_NotifyIconW(NIM_MODIFY, &mut *icon) };
        // The next change of the icon must not show the message again.
        icon.flags &= !NIF_INFO;
    }

    fn may_stop_the_bot(&self) -> bool {
        !self.state().busy
            || ask("The bot works on a task now. If it stops, this step is lost.\nDo you want to stop it?")
    }

    fn with_bot(&self, call: impl FnOnce(PathBuf, PathBuf) -> Result<(), String>) {
        let paths = daemon::Target::from_env()
            .ok()
            .and_then(|target| supervisor::bot_paths(&target.dir));
        let result = match paths {
            Some((script, data)) => call(script, data),
            None => Err("Cannot find the folder of the bot.".into()),
        };
        if let Err(error) = result {
            self.tell(&error);
        }
    }

    /// Remove the icon, and wait until the bot and the daemon are off.
    fn end(&self) {
        // SAFETY: the structure lives during the call.
        unsafe { Shell_NotifyIconW(NIM_DELETE, &mut *self.icon.borrow_mut()) };
        self.order(Order::Quit);
        let worker = self.worker.borrow_mut().take();
        if let Some(worker) = worker {
            let _ = worker.join();
        }
    }
}

/// The token must never go through the page or a file dialog. Thus the first connection uses a
/// console window, which does not show the token.
fn connect(script: &Path, data: &Path) -> Result<(), String> {
    use std::os::windows::process::CommandExt;
    const CREATE_NEW_CONSOLE: u32 = 0x10;
    std::fs::create_dir_all(data).map_err(|e| e.to_string())?;
    let mut last = String::new();
    for (program, first) in [("python", None), ("py", Some("-3"))] {
        let result = Command::new(program)
            .args(first)
            .args(["-I", "-B", "-X", "utf8"])
            .arg(script)
            .arg("--data")
            .arg(data)
            .arg("connect")
            .creation_flags(CREATE_NEW_CONSOLE)
            .spawn();
        match result {
            Ok(_) => return Ok(()),
            Err(error) => last = error.to_string(),
        }
    }
    Err(format!("Cannot start Python: {last}"))
}

fn notepad(file: &Path) -> Result<(), String> {
    Command::new("notepad.exe")
        .arg(file)
        .spawn()
        .map(|_| ())
        .map_err(|e| e.to_string())
}

fn message(text: &str, kind: u32) -> i32 {
    message_over(null_mut(), text, kind)
}

/// Show a dialog. The user cannot use the window `owner` until the dialog closes.
fn message_over(owner: HWnd, text: &str, kind: u32) -> i32 {
    let (text, title) = (wide(text), wide("Matricis"));
    // SAFETY: both texts end with zero and live during the call.
    unsafe {
        MessageBoxW(
            owner,
            text.as_ptr(),
            title.as_ptr(),
            kind | MB_SETFOREGROUND,
        )
    }
}

fn ask(text: &str) -> bool {
    message(text, MB_YESNO) == IDYES
}

/// Make a round icon with one colour (0xAARRGGBB).
fn dot(colour: u32) -> HIcon {
    let mut pixels = [0u32; 256];
    for (index, pixel) in pixels.iter_mut().enumerate() {
        let (x, y) = (index as i32 % 16 * 2 - 15, index as i32 / 16 * 2 - 15);
        if x * x + y * y <= 170 {
            *pixel = colour;
        }
    }
    let mask = [0u8; 32];
    // SAFETY: the arrays have the size that the bitmap format needs. The icon copies the bitmaps.
    unsafe {
        let info = IconInfo {
            icon: 1,
            x: 0,
            y: 0,
            mask: CreateBitmap(16, 16, 1, 1, mask.as_ptr().cast()),
            colour: CreateBitmap(16, 16, 1, 32, pixels.as_ptr().cast()),
        };
        let icon = CreateIconIndirect(&info);
        DeleteObject(info.mask);
        DeleteObject(info.colour);
        icon
    }
}

unsafe extern "system" fn tray_proc(hwnd: HWnd, message: u32, w: usize, l: isize) -> isize {
    match message {
        WM_TIMER => with_app(App::refresh),
        WM_COMMAND => with_app(|app| app.command(w & 0xffff)),
        WM_SHOW => with_app(App::show),
        WM_ORDER => with_app(App::page_order),
        WM_NEWS => with_app(App::news),
        WM_TRAY if l as u32 == NIN_BALLOONUSERCLICK => with_app(App::update),
        WM_TRAY if l as u32 == WM_LBUTTONUP => with_app(App::show),
        WM_TRAY if l as u32 == WM_RBUTTONUP => with_app(App::menu),
        WM_DESTROY => {
            with_app(|app| {
                let window = app.window.get();
                if !window.is_null() {
                    DestroyWindow(window);
                }
                app.end();
            });
            PostQuitMessage(0);
        }
        _ => {
            with_app(|app| {
                if message == app.taskbar_created {
                    app.update_icon(&app.state(), NIM_ADD);
                }
            });
            return DefWindowProcW(hwnd, message, w, l);
        }
    }
    0
}

unsafe extern "system" fn window_proc(hwnd: HWnd, message: u32, w: usize, l: isize) -> isize {
    if message == WM_DESTROY {
        with_app(|app| {
            app.window.set(null_mut());
            app.shown.borrow_mut().clear();
            let view = app.view.borrow_mut().take();
            drop(view);
        });
        return 0;
    }
    // The page follows a change of the mode of Windows without help. The title bar does not.
    if message == WM_SETTINGCHANGE {
        with_app(App::recolor);
    }
    DefWindowProcW(hwnd, message, w, l)
}

fn register(name: &[u16], proc: WndProc, icon: HIcon, canvas: u32) {
    // SAFETY: the name lives during the call. Windows copies it.
    unsafe {
        let class = WndClass {
            style: 0,
            proc: Some(proc),
            extra: 0,
            wnd_extra: 0,
            instance: GetModuleHandleW(null()),
            icon,
            cursor: LoadCursorW(null_mut(), IDC_ARROW as *const u16),
            brush: CreateSolidBrush(canvas),
            menu: null(),
            name: name.as_ptr(),
        };
        RegisterClassW(&class);
    }
}

pub fn run(background: bool) {
    // A test with its own folder must not find the app of the user.
    let suffix = std::env::var("MATRICIS_HOME").map_or(String::new(), |home| {
        format!("-{}", daemon::token_fingerprint(&home))
    });
    let tray_class = wide(&format!("MatricisTray{suffix}"));
    let window_class = wide(&format!("MatricisWindow{suffix}"));
    let mutex = wide(&format!("Local\\MatricisTray{suffix}"));
    // SAFETY: Win32 calls with handles from this thread and texts that live during the calls.
    unsafe {
        let _mutex = CreateMutexW(null_mut(), 1, mutex.as_ptr());
        if GetLastError() == ERROR_ALREADY_EXISTS {
            if !background {
                let first = FindWindowW(tray_class.as_ptr(), null());
                AllowSetForegroundWindow(ASFW_ANY);
                PostMessageW(first, WM_SHOW, 0, 0);
            }
            return;
        }
        SetProcessDpiAwarenessContext(PER_MONITOR_V2);
        let instance = GetModuleHandleW(null());
        let icon = LoadIconW(instance, APP_ICON as *const u16);
        let folder = daemon::Target::from_env().ok().map(|target| target.dir);
        let theme_file = folder.as_ref().map(|folder| folder.join("theme.txt"));
        let theme = theme_file.as_deref().map_or(Theme::Windows, Theme::load);
        register(&tray_class, tray_proc, null_mut(), theme.canvas());
        register(&window_class, window_proc, icon, theme.canvas());
        let tray = CreateWindowExW(
            0,
            tray_class.as_ptr(),
            tray_class.as_ptr(),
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
        let mut notify: Notify = zeroed();
        notify.cb = size_of::<Notify>() as u32;
        notify.hwnd = tray;
        notify.id = 1;
        notify.flags = NIF_MESSAGE | NIF_ICON | NIF_TIP;
        notify.callback = WM_TRAY;

        let shared = Arc::new(Mutex::new(State {
            problem: Some("starts".into()),
            ..State::default()
        }));
        let (orders, receiver) = channel();
        let state = Arc::clone(&shared);
        let worker = std::thread::spawn(move || supervisor::run_always(&receiver, &state));
        let cache = folder.map(|folder| folder.join("webview"));
        let app: &'static App = Box::leak(Box::new(App {
            tray,
            shared,
            orders,
            worker: RefCell::new(Some(worker)),
            icon: RefCell::new(notify),
            icons: [dot(0xff80_8080), dot(0xff4c_b050), dot(0xffe0_9030)],
            window: Cell::new(null_mut()),
            window_class,
            view: RefCell::new(None),
            context: RefCell::new(WebContext::new(cache)),
            shown: RefCell::new(String::new()),
            page_messages: RefCell::new(VecDeque::new()),
            updates: Updates::new({
                let tray = tray as isize;
                // SAFETY: a post to a window that does not exist fails and has no other effect.
                move || {
                    PostMessageW(tray as HWnd, WM_NEWS, 0, 0);
                }
            }),
            theme: Cell::new(theme),
            theme_file,
            taskbar_created: RegisterWindowMessageW(wide("TaskbarCreated").as_ptr()),
        }));
        APP.with(|slot| *slot.borrow_mut() = Some(app));
        app.update_icon(&app.state(), NIM_ADD);
        SetTimer(tray, TIMER, 1000, None);
        if !background {
            app.show();
        }
        let mut msg: Msg = zeroed();
        while GetMessageW(&mut msg, null_mut(), 0, 0) > 0 {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
    }
}
