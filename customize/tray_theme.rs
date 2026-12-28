//! Tray icon that follows the taskbar: white mark on a dark one, black mark on a
//! light one. Linux desktops paint it themselves, in the color of their bar.

use hbb_common::log;
use image::{imageops::FilterType, DynamicImage};

#[cfg(not(target_os = "macos"))]
const WHITE: &[u8] = include_bytes!("../res/tray-white.png");
const BLACK: &[u8] = include_bytes!("../res/tray-black.png");

#[cfg(target_os = "macos")]
pub fn load_icon() -> Option<DynamicImage> {
    // A template image: macOS only reads its alpha and colors it itself.
    image::load_from_memory(BLACK).ok()
}

#[cfg(not(target_os = "macos"))]
pub fn load_icon() -> Option<DynamicImage> {
    render(platform::is_light_taskbar())
}

#[cfg(not(target_os = "macos"))]
fn render(light: bool) -> Option<DynamicImage> {
    let size = platform::icon_size();
    match image::load_from_memory(if light { BLACK } else { WHITE }) {
        Ok(image) => Some(image.resize_exact(size, size, FilterType::Lanczos3)),
        Err(err) => {
            log::error!("Failed to load the tray icon: {}", err);
            None
        }
    }
}

/// Watches the taskbar theme from its own thread, so that a desktop slow to
/// answer never blocks the tray menu.
#[cfg(not(target_os = "macos"))]
pub struct Watcher {
    themes: std::sync::mpsc::Receiver<bool>,
}

#[cfg(not(target_os = "macos"))]
impl Watcher {
    pub fn start() -> Self {
        let (sender, themes) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let mut last = platform::is_light_taskbar();
            // The theme may have changed between load_icon and this first read.
            while sender.send(last).is_ok() {
                loop {
                    std::thread::sleep(std::time::Duration::from_secs(3));
                    let light = platform::is_light_taskbar();
                    if light != last {
                        last = light;
                        break;
                    }
                }
            }
        });
        Self { themes }
    }

    pub fn apply(&self, tray: &std::sync::Mutex<Option<tray_icon::TrayIcon>>) {
        let mut tray = tray.lock().unwrap();
        let Some(tray) = tray.as_mut() else {
            return;
        };
        let Some(light) = self.themes.try_iter().last() else {
            return;
        };
        #[cfg(target_os = "linux")]
        if platform::set_symbolic_icon(tray, light) {
            return;
        }
        let Some(image) = render(light) else {
            return;
        };
        let image = image.into_rgba8();
        let (width, height) = image.dimensions();
        match tray_icon::Icon::from_rgba(image.into_raw(), width, height) {
            Ok(icon) => {
                if let Err(err) = tray.set_icon(Some(icon)) {
                    log::error!("Failed to update the tray icon: {}", err);
                }
            }
            Err(err) => log::error!("Failed to build the tray icon: {}", err),
        }
    }
}

#[cfg(windows)]
mod platform {
    use winapi::um::winuser::{GetSystemMetrics, SM_CXSMICON};
    use winreg::{enums::HKEY_CURRENT_USER, RegKey};

    /// The exact size of the notification area, which scales larger icons badly.
    pub fn icon_size() -> u32 {
        unsafe { GetSystemMetrics(SM_CXSMICON) }.max(16) as u32
    }

    /// The taskbar has its own theme, apart from the one of the apps. The value is
    /// missing where the taskbar can only be dark.
    pub fn is_light_taskbar() -> bool {
        RegKey::predef(HKEY_CURRENT_USER)
            .open_subkey("Software\\Microsoft\\Windows\\CurrentVersion\\Themes\\Personalize")
            .and_then(|key| key.get_value::<u32, _>("SystemUsesLightTheme"))
            .map_or(false, |light| light != 0)
    }
}

#[cfg(target_os = "linux")]
mod platform {
    use dbus::{
        arg::{RefArg, Variant},
        blocking::Connection,
    };
    use std::time::Duration;

    const TIMEOUT: Duration = Duration::from_secs(2);
    const SYMBOLIC: &str = include_str!("../res/tray-symbolic.svg");

    /// The color of the bar cannot be told from the theme, extensions change it.
    /// GNOME repaints a file named `-symbolic.svg` in the color of its bar, KDE one
    /// with a `ColorScheme-Text` style. `light` is for desktops that do neither.
    pub fn set_symbolic_icon(tray: &tray_icon::TrayIcon, light: bool) -> bool {
        let Some(dir) = std::env::var_os("XDG_RUNTIME_DIR") else {
            return false;
        };
        let (name, color) = if light {
            ("light", "#000000")
        } else {
            ("dark", "#ffffff")
        };
        let app = crate::get_app_name().to_lowercase();
        let path = std::path::Path::new(&dir).join(format!("{app}-tray-{name}-symbolic.svg"));
        if let Err(err) = std::fs::write(&path, SYMBOLIC.replace("#000000", color)) {
            hbb_common::log::error!("Failed to write the tray icon: {}", err);
            return false;
        }
        // The crate only takes pixels, the indicator behind it takes a path.
        unsafe {
            let indicator = tray.app_indicator().cast_mut();
            (*indicator).set_icon_full(&path.to_string_lossy(), "tray icon");
        }
        true
    }

    pub fn icon_size() -> u32 {
        48
    }

    pub fn is_light_taskbar() -> bool {
        let Ok(conn) = Connection::new_session() else {
            return false;
        };
        is_light(color_scheme(&conn), is_gnome(&conn), is_ubuntu())
    }

    /// 1 is dark, 2 is light, 0 is no preference.
    fn is_light(color_scheme: Option<u64>, gnome: bool, ubuntu: bool) -> bool {
        match (gnome, ubuntu) {
            // Ubuntu has a light top bar unless the dark style is chosen.
            (true, true) => matches!(color_scheme, Some(0) | Some(2)),
            // The top bar of GNOME is always dark.
            (true, false) => false,
            _ => color_scheme == Some(2),
        }
    }

    fn color_scheme(conn: &Connection) -> Option<u64> {
        let (value,): (Variant<Box<dyn RefArg>>,) = conn
            .with_proxy(
                "org.freedesktop.portal.Desktop",
                "/org/freedesktop/portal/desktop",
                TIMEOUT,
            )
            .method_call(
                "org.freedesktop.portal.Settings",
                "Read",
                ("org.freedesktop.appearance", "color-scheme"),
            )
            .ok()?;
        value.as_u64()
    }

    fn is_gnome(conn: &Connection) -> bool {
        conn.with_proxy("org.freedesktop.DBus", "/org/freedesktop/DBus", TIMEOUT)
            .method_call(
                "org.freedesktop.DBus",
                "NameHasOwner",
                ("org.gnome.Shell",),
            )
            .map_or(false, |(owned,): (bool,)| owned)
    }

    fn is_ubuntu() -> bool {
        std::fs::read_to_string("/etc/os-release")
            .map_or(false, |release| release.lines().any(|line| line == "ID=ubuntu"))
    }
}
