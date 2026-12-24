//! The light or dark mode of the app. The owner selects it in the menu; the start value follows
//! Windows. WebView2 gives the mode to the page as `prefers-color-scheme`.

use crate::win32::*;
use std::path::Path;
use std::ptr::null_mut;

/// The colors `--bg` and `--text` of `theme.css`, in the order blue, green, red of Windows.
static DARK: [u32; 2] = [0x001e_1e1e, 0x00ff_ffff];
static LIGHT: [u32; 2] = [0x00ff_ffff, 0x001d_1d1d];

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Theme {
    Windows,
    Light,
    Dark,
}

impl Theme {
    /// The names in the settings file and in the menu.
    pub const ALL: [(Self, &str, &str); 3] = [
        (Self::Windows, "windows", "Same as Windows"),
        (Self::Light, "light", "Light"),
        (Self::Dark, "dark", "Dark"),
    ];

    /// Read the selection of the owner. Without a correct file, follow Windows.
    pub fn load(file: &Path) -> Self {
        let text = std::fs::read_to_string(file).unwrap_or_default();
        Self::ALL
            .into_iter()
            .find(|(_, name, _)| *name == text.trim())
            .map_or(Self::Windows, |(theme, ..)| theme)
    }

    pub fn save(self, file: &Path) -> std::io::Result<()> {
        let (_, name, _) = Self::ALL[self.place()];
        std::fs::write(file, name)
    }

    /// The place in `ALL`, which is also the place in the menu.
    pub fn place(self) -> usize {
        self as usize
    }

    pub fn is_dark(self) -> bool {
        match self {
            Self::Windows => windows_is_dark(),
            Self::Light => false,
            Self::Dark => true,
        }
    }

    /// The color of the canvas, for a window or a page that has no content yet.
    pub fn canvas(self) -> u32 {
        self.colors()[0]
    }

    fn colors(self) -> &'static [u32; 2] {
        if self.is_dark() {
            &DARK
        } else {
            &LIGHT
        }
    }

    /// Give the title bar the color of the page.
    pub fn color_title(self, window: HWnd) {
        let (colors, dark) = (self.colors(), i32::from(self.is_dark()));
        // SAFETY: the values live during the calls, and each value has 4 bytes.
        unsafe {
            DwmSetWindowAttribute(window, DARK_TITLE, (&raw const dark).cast(), 4);
            // Windows 10 does not know these two values and ignores them.
            DwmSetWindowAttribute(window, TITLE_COLOR, (&raw const colors[0]).cast(), 4);
            DwmSetWindowAttribute(window, TITLE_TEXT_COLOR, (&raw const colors[1]).cast(), 4);
        }
    }

    /// Give the menus of this program the mode. Windows has no documented function for this. The
    /// two functions have only a number, and Windows 10 1903 and later have them. If a later
    /// Windows removes them, the menu is light, as before.
    pub fn color_menus(self) {
        const SET_PREFERRED_APP_MODE: usize = 135;
        const FLUSH_MENU_THEMES: usize = 136;
        const FORCE_DARK: i32 = 2;
        const FORCE_LIGHT: i32 = 3;
        let mode = if self.is_dark() {
            FORCE_DARK
        } else {
            FORCE_LIGHT
        };
        let name = wide("uxtheme.dll");
        // SAFETY: the name lives during the call. The two functions have these types in all
        // versions of Windows that have them, and the program checks that both are there.
        unsafe {
            let library = LoadLibraryExW(name.as_ptr(), null_mut(), LOAD_LIBRARY_SEARCH_SYSTEM32);
            if library.is_null() {
                return;
            }
            let set = GetProcAddress(library, SET_PREFERRED_APP_MODE as *const u8);
            let flush = GetProcAddress(library, FLUSH_MENU_THEMES as *const u8);
            if set.is_null() || flush.is_null() {
                return;
            }
            let set: extern "system" fn(i32) -> i32 = std::mem::transmute(set);
            let flush: extern "system" fn() = std::mem::transmute(flush);
            set(mode);
            flush();
        }
    }
}

impl From<Theme> for wry::Theme {
    fn from(theme: Theme) -> Self {
        match theme {
            Theme::Windows => Self::Auto,
            Theme::Light => Self::Light,
            Theme::Dark => Self::Dark,
        }
    }
}

/// Read the mode for apps. Without a setting, the mode is light.
fn windows_is_dark() -> bool {
    let key = wide("Software\\Microsoft\\Windows\\CurrentVersion\\Themes\\Personalize");
    let name = wide("AppsUseLightTheme");
    let (mut light, mut size) = (1u32, 4u32);
    // SAFETY: the texts and the two numbers live during the call. `size` is the size of `light`.
    unsafe {
        RegGetValueW(
            HKEY_CURRENT_USER,
            key.as_ptr(),
            name.as_ptr(),
            RRF_RT_REG_DWORD,
            null_mut(),
            (&raw mut light).cast(),
            &mut size,
        );
    }
    light == 0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_selection_stays_after_a_restart() {
        let file = std::env::temp_dir().join(format!("matricis-theme-{}", std::process::id()));
        assert_eq!(Theme::load(&file), Theme::Windows);
        for (place, (theme, ..)) in Theme::ALL.into_iter().enumerate() {
            assert_eq!(theme.place(), place);
            theme.save(&file).unwrap();
            assert_eq!(Theme::load(&file), theme);
        }
        std::fs::write(&file, "pink").unwrap();
        assert_eq!(Theme::load(&file), Theme::Windows);
        std::fs::remove_file(&file).unwrap();
    }
}
