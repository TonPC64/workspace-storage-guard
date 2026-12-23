use eframe::egui::{
    self, Align, Color32, CornerRadius, FontId, Frame, Margin, Pos2, Rect, RichText, Stroke,
    TextureHandle, Vec2,
};
use serde::Deserialize;
use std::path::PathBuf;
use std::process::Command;
use std::sync::mpsc::{self, Receiver, Sender};
use std::thread;
use tray_icon::menu::{Menu, MenuEvent, MenuId, MenuItem, PredefinedMenuItem};
use tray_icon::{Icon, TrayIcon, TrayIconBuilder};

const GIB: f64 = 1024.0 * 1024.0 * 1024.0;
const TRAY_REFRESH_INTERVAL: std::time::Duration = std::time::Duration::from_secs(30);
const APP_ICON_PNG: &[u8] = include_bytes!("../assets/app-icon.png");

// Vintage 80s Comic Book Design Tokens
const BG_CANVAS: Color32 = Color32::from_rgb(0xF5, 0xEC, 0xD7); // Newsprint Cream
const BG_SURFACE: Color32 = Color32::from_rgb(0xFA, 0xF5, 0xE8); // Warm Paper
const INK_PRIMARY: Color32 = Color32::from_rgb(0x1A, 0x1A, 0x1A); // Ink Black
const BRAND_RED: Color32 = Color32::from_rgb(0xD6, 0x3A, 0x2F); // Comic Red
const BRAND_BLUE: Color32 = Color32::from_rgb(0x2B, 0x5B, 0x84); // Hero Blue
const BRAND_YELLOW: Color32 = Color32::from_rgb(0xF2, 0xC1, 0x4E); // Burst Yellow
const STATUS_SAFE: Color32 = Color32::from_rgb(0x2E, 0x7D, 0x32); // Shield Green

#[derive(Debug, Clone, Deserialize)]
struct GuardResponse {
    #[serde(default)]
    free_bytes: u64,
    #[serde(default)]
    min_free_bytes: u64,
    #[serde(default)]
    target_free_bytes: u64,
    #[serde(default)]
    mode: String,
    #[serde(default)]
    error: bool,
    #[serde(default)]
    message: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Tab {
    Dashboard,
    StorageScan,
    CacheAudit,
    HooksMcp,
    Config,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum QueueFilter {
    All,
    Eligible,
    Protected,
}

#[derive(Debug, Clone)]
struct QueueEntry {
    selected: bool,
    eligible: bool,
    badge: String,
    label: String,
    detail: String,
}

struct TaskResult {
    kind: TaskKind,
    result: Result<GuardResponse, String>,
}

#[derive(Debug, Clone, Copy)]
enum TaskKind {
    Status,
    DryRun,
    Clean,
    Caches,
    WorkspaceScan,
    Suggest,
    CheckUpdates,
    UpdateCli,
    UpdateDesktop,
}

#[derive(Debug, Clone)]
struct UpdateInfo {
    cli_latest: Option<String>,
    cli_needs_update: bool,
    desktop_asset_url: Option<String>,
    desktop_needs_update: bool,
    summary: String,
}

struct TrayState {
    tray: TrayIcon,
    open_id: MenuId,
    refresh_id: MenuId,
    dry_run_id: MenuId,
    clean_id: MenuId,
    updates_id: MenuId,
    quit_id: MenuId,
}

struct CleanReport {
    success: bool,
    elapsed_secs: f32,
    free_before_gib: Option<f64>,
    free_after_gib: Option<f64>,
    summary_message: String,
}

struct StorageGuardApp {
    active_tab: Tab,
    dry_run_mode: bool,
    queue_filter: QueueFilter,
    status: Option<GuardResponse>,
    queue_entries: Vec<QueueEntry>,
    preview_raw: String,
    caches_output: String,
    workspace_output: String,
    suggest_output: String,
    update_notice: Option<UpdateInfo>,
    config_text: String,
    config_feedback: Option<(bool, String)>,
    last_error: Option<String>,
    busy: bool,
    confirm_clean: bool,
    cleaning_in_progress: bool,
    cleaning_started_at: Option<std::time::Instant>,
    clean_free_before_gib: Option<f64>,
    clean_report: Option<CleanReport>,
    last_auto_refresh: std::time::Instant,
    quitting: bool,
    logo_texture: Option<TextureHandle>,
    tray_state: Option<TrayState>,
    tray_rx: Receiver<MenuEvent>,
    tx: Sender<TaskResult>,
    rx: Receiver<TaskResult>,
}

fn load_icon_rgba(target_size: u32) -> Option<(Vec<u8>, u32, u32)> {
    let img = image::load_from_memory(APP_ICON_PNG).ok()?;
    let resized = img.resize_exact(target_size, target_size, image::imageops::FilterType::Lanczos3);
    let rgba = resized.to_rgba8();
    Some((rgba.into_raw(), target_size, target_size))
}

fn make_status_dot_icon(rgb: (u8, u8, u8)) -> Result<Icon, String> {
    let size: u32 = 32;
    let center = (size as f32 - 1.0) / 2.0;
    let radius = 10.5_f32;
    let mut rgba = Vec::with_capacity((size * size * 4) as usize);
    for y in 0..size {
        for x in 0..size {
            let dx = x as f32 - center;
            let dy = y as f32 - center;
            let dist = (dx * dx + dy * dy).sqrt();
            let alpha = ((radius + 0.75 - dist) / 1.5).clamp(0.0, 1.0);
            rgba.push(rgb.0);
            rgba.push(rgb.1);
            rgba.push(rgb.2);
            rgba.push((alpha * 255.0).round() as u8);
        }
    }
    Icon::from_rgba(rgba, size, size).map_err(|e| e.to_string())
}

fn make_tray_icon() -> Result<Icon, String> {
    make_status_dot_icon((148, 163, 184))
}

fn make_window_icon() -> Option<egui::IconData> {
    let (rgba, width, height) = load_icon_rgba(256)?;
    Some(egui::IconData {
        rgba,
        width,
        height,
    })
}

#[cfg(target_os = "macos")]
static SHOULD_QUIT: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

#[cfg(target_os = "macos")]
fn install_macos_quit_interceptor() {
    use objc2::runtime::{AnyClass, AnyObject, Imp, Sel};
    use objc2_app_kit::{NSApplication, NSApplicationActivationPolicy};
    use objc2_foundation::MainThreadMarker;
    use std::sync::{Once, atomic::Ordering};

    static ONCE: Once = Once::new();
    ONCE.call_once(|| {
        extern "C-unwind" fn should_terminate(
            _this: *mut AnyObject,
            _sel: Sel,
            _sender: *mut AnyObject,
        ) -> usize {
            if SHOULD_QUIT.load(Ordering::Acquire) {
                return 1; // NSTerminateNow
            }
            if let Some(mtm) = MainThreadMarker::new() {
                let app = NSApplication::sharedApplication(mtm);
                for win in app.windows().iter() {
                    win.orderOut(None);
                }
                app.setActivationPolicy(NSApplicationActivationPolicy::Accessory);
            }
            0 // NSTerminateCancel
        }

        if let Some(mtm) = MainThreadMarker::new() {
            let app = NSApplication::sharedApplication(mtm);
            if let Some(delegate) = app.delegate() {
                let delegate_obj: &AnyObject = objc2::runtime::ProtocolObject::as_ref(&*delegate);
                let cls: &AnyClass = delegate_obj.class();
                let sel = objc2::sel!(applicationShouldTerminate:);
                let imp: Imp = unsafe {
                    std::mem::transmute::<
                        extern "C-unwind" fn(*mut AnyObject, Sel, *mut AnyObject) -> usize,
                        Imp,
                    >(should_terminate)
                };
                unsafe {
                    let cls_ptr = (cls as *const AnyClass) as *mut AnyClass;
                    objc2::ffi::class_replaceMethod(
                        cls_ptr.cast(),
                        sel,
                        imp,
                        c"Q@:@".as_ptr(),
                    );
                }
            }
        }
    });
}

#[cfg(not(target_os = "macos"))]
fn install_macos_quit_interceptor() {}

#[cfg(target_os = "macos")]
fn set_macos_dock_visible(visible: bool) {
    use objc2_app_kit::{NSApplication, NSApplicationActivationPolicy};
    use objc2_foundation::MainThreadMarker;

    if let Some(mtm) = MainThreadMarker::new() {
        let app = NSApplication::sharedApplication(mtm);
        if visible {
            app.setActivationPolicy(NSApplicationActivationPolicy::Regular);
            for win in app.windows().iter() {
                win.makeKeyAndOrderFront(None);
            }
            #[allow(deprecated)]
            app.activateIgnoringOtherApps(true);
        } else {
            app.setActivationPolicy(NSApplicationActivationPolicy::Accessory);
        }
    }
}

#[cfg(not(target_os = "macos"))]
fn set_macos_dock_visible(_visible: bool) {}

#[cfg(target_os = "linux")]
fn init_linux_gtk() -> bool {
    if gtk::is_initialized() {
        return true;
    }
    gtk::init().is_ok()
}

#[cfg(not(target_os = "linux"))]
fn init_linux_gtk() -> bool {
    true
}

#[cfg(target_os = "linux")]
fn pump_linux_gtk_events() {
    if gtk::is_initialized() {
        while gtk::events_pending() {
            gtk::main_iteration_do(false);
        }
    }
}

#[cfg(not(target_os = "linux"))]
fn pump_linux_gtk_events() {}

fn show_desktop_window(ctx: &egui::Context) {
    set_macos_dock_visible(true);
    ctx.send_viewport_cmd(egui::ViewportCommand::Visible(true));
    ctx.send_viewport_cmd(egui::ViewportCommand::Focus);
}

fn build_tray() -> Option<TrayState> {
    if !init_linux_gtk() {
        return None;
    }
    let menu = Menu::new();
    let open_item = MenuItem::new("Open Window", true, None);
    let refresh_item = MenuItem::new("Refresh Status", true, None);
    let dry_run_item = MenuItem::new("Dry Run Preview", true, None);
    let clean_item = MenuItem::new("Clean Safe...", true, None);
    let updates_item = MenuItem::new("Check for Updates...", true, None);
    let quit_item = MenuItem::new("Quit", true, None);

    let open_id = open_item.id().clone();
    let refresh_id = refresh_item.id().clone();
    let dry_run_id = dry_run_item.id().clone();
    let clean_id = clean_item.id().clone();
    let updates_id = updates_item.id().clone();
    let quit_id = quit_item.id().clone();

    let _ = menu.append(&open_item);
    let _ = menu.append(&PredefinedMenuItem::separator());
    let _ = menu.append(&refresh_item);
    let _ = menu.append(&dry_run_item);
    let _ = menu.append(&clean_item);
    let _ = menu.append(&PredefinedMenuItem::separator());
    let _ = menu.append(&updates_item);
    let _ = menu.append(&quit_item);

    let icon = make_tray_icon().ok()?;
    let tray = TrayIconBuilder::new()
        .with_menu(Box::new(menu))
        .with_tooltip("Workspace Storage Guard")
        .with_title("WSG")
        .with_icon(icon)
        .build()
        .ok()?;

    Some(TrayState {
        tray,
        open_id,
        refresh_id,
        dry_run_id,
        clean_id,
        updates_id,
        quit_id,
    })
}

fn local_config_path() -> PathBuf {
    let home = std::env::var("HOME").unwrap_or_default();
    let xdg = std::env::var("XDG_CONFIG_HOME").unwrap_or_else(|_| format!("{home}/.config"));
    PathBuf::from(xdg).join("workspace-storage-guard/config.json")
}

fn read_local_config_text() -> String {
    let path = local_config_path();
    std::fs::read_to_string(&path).unwrap_or_else(|e| format!("Could not read {}: {e}", path.display()))
}

fn save_local_config_text(raw: &str) -> Result<PathBuf, String> {
    let parsed: serde_json::Value =
        serde_json::from_str(raw).map_err(|e| format!("Invalid JSON: {e}"))?;
    if !parsed.is_object() {
        return Err("config.json must be a JSON object.".to_string());
    }
    let path = local_config_path();
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).map_err(|e| format!("Failed to create dir: {e}"))?;
    }
    let formatted = format!(
        "{}\n",
        serde_json::to_string_pretty(&parsed).map_err(|e| e.to_string())?
    );
    std::fs::write(&path, formatted).map_err(|e| format!("Failed to write {}: {e}", path.display()))?;
    Ok(path)
}

fn merge_suggested_into_config(current: &str, suggested: &str) -> Result<(String, usize), String> {
    let mut current_val: serde_json::Value = serde_json::from_str(current)
        .map_err(|e| format!("Current config.json is not valid JSON: {e}"))?;
    let current_obj = current_val
        .as_object_mut()
        .ok_or_else(|| "Current config.json must be a JSON object.".to_string())?;

    let suggested_val: serde_json::Value = serde_json::from_str(suggested)
        .map_err(|e| format!("Suggested output is not valid JSON: {e}"))?;
    let suggested_obj = suggested_val
        .as_object()
        .ok_or_else(|| "Suggested output must be a JSON object.".to_string())?;

    let mut added = 0usize;
    for (key, val) in suggested_obj {
        match (current_obj.get_mut(key), val) {
            (Some(serde_json::Value::Array(existing)), serde_json::Value::Array(new_items)) => {
                for item in new_items {
                    if !existing.contains(item) {
                        existing.push(item.clone());
                        added += 1;
                    }
                }
            }
            (None, serde_json::Value::Array(new_items)) => {
                added += new_items.len();
                current_obj.insert(key.clone(), serde_json::Value::Array(new_items.clone()));
            }
            (None, other) => {
                added += 1;
                current_obj.insert(key.clone(), other.clone());
            }
            _ => {}
        }
    }

    let formatted = format!(
        "{}\n",
        serde_json::to_string_pretty(&current_val).map_err(|e| e.to_string())?
    );
    Ok((formatted, added))
}

fn parse_queue_entries(message: &str) -> Vec<QueueEntry> {
    let mut entries = Vec::new();
    for line in message.lines() {
        let trimmed = line.trim();
        if !trimmed.starts_with("- ") {
            continue;
        }
        let body = &trimmed[2..];
        let (eligible, badge) = if body.starts_with("Would ") {
            (true, "ELIGIBLE".to_string())
        } else if body.contains("A process is working") || body.contains("Active ") || body.contains("idle") {
            (false, "ACTIVE BUILD".to_string())
        } else if body.contains("24 hours") {
            (false, "24H IDLE".to_string())
        } else if body.contains("local changes") || body.contains("CACHEDIR.TAG") || body.contains("tracked") {
            (false, "DIRTY GIT".to_string())
        } else {
            (false, "SKIPPED".to_string())
        };
        let (label, detail) = match body.split_once(": ") {
            Some((l, d)) => (l.to_string(), d.to_string()),
            None => (body.to_string(), String::new()),
        };
        entries.push(QueueEntry {
            selected: eligible,
            eligible,
            badge,
            label,
            detail,
        });
    }
    entries
}

impl StorageGuardApp {
    fn new(cc: &eframe::CreationContext<'_>) -> Self {
        let mut visuals = egui::Visuals::light();
        visuals.panel_fill = BG_CANVAS;
        visuals.window_fill = BG_SURFACE;
        visuals.extreme_bg_color = BG_SURFACE;
        visuals.override_text_color = Some(INK_PRIMARY);
        visuals.widgets.noninteractive.bg_fill = BG_SURFACE;
        visuals.widgets.noninteractive.bg_stroke = Stroke::new(2.0_f32, INK_PRIMARY);
        visuals.widgets.noninteractive.corner_radius = CornerRadius::same(2);
        cc.egui_ctx.set_visuals(visuals);

        let logo_texture = load_icon_rgba(96).map(|(rgba, w, h)| {
            let color_img = egui::ColorImage::from_rgba_unmultiplied([w as usize, h as usize], &rgba);
            cc.egui_ctx
                .load_texture("wsg_emblem", color_img, egui::TextureOptions::LINEAR)
        });

        let (tx, rx) = mpsc::channel();
        let (tray_tx, tray_rx) = mpsc::channel();
        let tray_state = build_tray();
        if tray_state.is_some() {
            let tray_ctx = cc.egui_ctx.clone();
            thread::spawn(move || {
                while let Ok(event) = MenuEvent::receiver().recv() {
                    let _ = tray_tx.send(event);
                    tray_ctx.request_repaint();
                }
            });
        }
        let mut app = Self {
            active_tab: Tab::Dashboard,
            dry_run_mode: true,
            queue_filter: QueueFilter::All,
            status: None,
            queue_entries: Vec::new(),
            preview_raw: "Click \"Preview --dry-run\" to populate the cleanup queue.".into(),
            caches_output: "Click \"Scan Caches\" to audit developer & AI caches.".into(),
            workspace_output: "Click \"Scan Workspace\" to rank workspace directories.".into(),
            suggest_output: "Click \"Suggest Config\" to discover Cargo & disposable paths.".into(),
            update_notice: None,
            config_text: read_local_config_text(),
            config_feedback: None,
            last_error: None,
            busy: false,
            confirm_clean: false,
            cleaning_in_progress: false,
            cleaning_started_at: None,
            clean_free_before_gib: None,
            clean_report: None,
            last_auto_refresh: std::time::Instant::now(),
            quitting: false,
            logo_texture,
            tray_state,
            tray_rx,
            tx,
            rx,
        };
        app.run_command(TaskKind::Status, &["status"]);
        app
    }

    fn run_command(&mut self, kind: TaskKind, args: &[&str]) {
        if self.busy {
            return;
        }
        self.busy = true;
        self.last_error = None;
        if matches!(kind, TaskKind::Clean) {
            self.cleaning_in_progress = true;
            self.cleaning_started_at = Some(std::time::Instant::now());
            self.clean_free_before_gib = self
                .status
                .as_ref()
                .map(|s| s.free_bytes as f64 / (1024.0 * 1024.0 * 1024.0));
            self.clean_report = None;
        }
        let tx = self.tx.clone();
        let owned_args: Vec<String> = args.iter().map(|s| (*s).to_string()).collect();

        thread::spawn(move || {
            let result = invoke_core(&owned_args);
            let _ = tx.send(TaskResult { kind, result });
        });
    }

    fn run_update_check(&mut self) {
        if self.busy {
            return;
        }
        self.busy = true;
        self.last_error = None;
        let tx = self.tx.clone();
        thread::spawn(move || {
            let result = check_all_updates();
            let _ = tx.send(TaskResult {
                kind: TaskKind::CheckUpdates,
                result,
            });
        });
    }

    fn run_cli_ota(&mut self, version: String) {
        if self.busy {
            return;
        }
        self.busy = true;
        self.last_error = None;
        let tx = self.tx.clone();
        thread::spawn(move || {
            let result = ota_update_cli(&version);
            let _ = tx.send(TaskResult {
                kind: TaskKind::UpdateCli,
                result,
            });
        });
    }

    fn run_desktop_ota(&mut self, url: String) {
        if self.busy {
            return;
        }
        self.busy = true;
        self.last_error = None;
        let tx = self.tx.clone();
        thread::spawn(move || {
            let result = ota_update_desktop(&url);
            let _ = tx.send(TaskResult {
                kind: TaskKind::UpdateDesktop,
                result,
            });
        });
    }

    fn update_tray(&self) {
        if let (Some(tray_state), Some(st)) = (&self.tray_state, &self.status) {
            let free_gib = st.free_bytes as f64 / GIB;
            let rgb = if st.free_bytes >= st.min_free_bytes {
                (34, 197, 94)
            } else {
                (239, 68, 68)
            };
            if let Ok(icon) = make_status_dot_icon(rgb) {
                let _ = tray_state.tray.set_icon(Some(icon));
            }
            tray_state.tray.set_title(Some(format!("{free_gib:.1}G")));
        }
    }

    fn poll_results(&mut self) {
        while let Ok(item) = self.rx.try_recv() {
            self.busy = false;
            match item.result {
                Ok(resp) => {
                    if resp.error && resp.mode != "guard" {
                        self.last_error = Some(resp.message.clone());
                    }
                    match item.kind {
                        TaskKind::Status => {
                            self.status = Some(resp);
                            self.update_tray();
                        }
                        TaskKind::DryRun => {
                            self.queue_entries = parse_queue_entries(&resp.message);
                            self.preview_raw = resp.message.clone();
                            self.status = Some(resp);
                            self.update_tray();
                        }
                        TaskKind::Clean => {
                            let elapsed_secs = self
                                .cleaning_started_at
                                .take()
                                .map(|t| t.elapsed().as_secs_f32())
                                .unwrap_or(0.0);
                            self.cleaning_in_progress = false;
                            let report = CleanReport {
                                success: !resp.error,
                                elapsed_secs,
                                free_before_gib: self.clean_free_before_gib.take(),
                                free_after_gib: Some(
                                    resp.free_bytes as f64 / (1024.0 * 1024.0 * 1024.0),
                                ),
                                summary_message: resp.message.clone(),
                            };
                            self.clean_report = Some(report);
                            self.queue_entries = parse_queue_entries(&resp.message);
                            self.preview_raw = resp.message.clone();
                            self.status = Some(resp);
                            self.update_tray();
                        }
                        TaskKind::Caches => self.caches_output = resp.message,
                        TaskKind::WorkspaceScan => self.workspace_output = resp.message,
                        TaskKind::Suggest => self.suggest_output = resp.message,
                        TaskKind::CheckUpdates => {
                            self.update_notice = serde_json::from_str::<UpdateInfoPayload>(&resp.message)
                                .ok()
                                .map(|p| UpdateInfo {
                                    cli_latest: p.cli_latest,
                                    cli_needs_update: p.cli_needs_update,
                                    desktop_asset_url: p.desktop_asset_url,
                                    desktop_needs_update: p.desktop_needs_update,
                                    summary: p.summary,
                                });
                        }
                        TaskKind::UpdateCli => {
                            self.update_notice = Some(UpdateInfo {
                                cli_latest: None,
                                cli_needs_update: false,
                                desktop_asset_url: None,
                                desktop_needs_update: false,
                                summary: resp.message,
                            });
                        }
                        TaskKind::UpdateDesktop => {
                            self.quitting = true;
                            std::process::exit(0);
                        }
                    }
                }
                Err(err) => {
                    if matches!(item.kind, TaskKind::Clean) {
                        let elapsed_secs = self
                            .cleaning_started_at
                            .take()
                            .map(|t| t.elapsed().as_secs_f32())
                            .unwrap_or(0.0);
                        self.cleaning_in_progress = false;
                        self.clean_report = Some(CleanReport {
                            success: false,
                            elapsed_secs,
                            free_before_gib: self.clean_free_before_gib.take(),
                            free_after_gib: None,
                            summary_message: err.clone(),
                        });
                    }
                    self.last_error = Some(err);
                }
            }
        }
    }

    fn poll_tray_events(&mut self, ctx: &egui::Context) {
        pump_linux_gtk_events();
        let mut action = None;
        if let Some(tray_state) = &self.tray_state {
            while let Ok(event) = self.tray_rx.try_recv() {
                if event.id == tray_state.open_id {
                    action = Some("open");
                } else if event.id == tray_state.refresh_id {
                    action = Some("refresh");
                } else if event.id == tray_state.dry_run_id {
                    action = Some("dry_run");
                } else if event.id == tray_state.clean_id {
                    action = Some("clean");
                } else if event.id == tray_state.updates_id {
                    action = Some("updates");
                } else if event.id == tray_state.quit_id {
                    action = Some("quit");
                }
            }
        }
        match action {
            Some("open") => {
                show_desktop_window(ctx);
            }
            Some("refresh") if !self.cleaning_in_progress => {
                self.run_command(TaskKind::Status, &["status"]);
            }
            Some("dry_run") if !self.cleaning_in_progress => {
                show_desktop_window(ctx);
                self.active_tab = Tab::Dashboard;
                self.run_command(TaskKind::DryRun, &["guard", "--dry-run"]);
            }
            Some("clean") if !self.cleaning_in_progress => {
                show_desktop_window(ctx);
                self.confirm_clean = true;
            }
            Some("updates") if !self.cleaning_in_progress => {
                show_desktop_window(ctx);
                self.run_update_check();
            }
            Some("quit") => {
                self.quitting = true;
                #[cfg(target_os = "macos")]
                SHOULD_QUIT.store(true, std::sync::atomic::Ordering::Release);
                ctx.send_viewport_cmd(egui::ViewportCommand::Visible(true));
                ctx.send_viewport_cmd(egui::ViewportCommand::Close);
            }
            _ => {}
        }
    }
}

fn find_executable(name: &str, extra_candidates: &[PathBuf]) -> PathBuf {
    for candidate in extra_candidates {
        if candidate.is_file() {
            return candidate.clone();
        }
    }
    PathBuf::from(name)
}

fn resolve_storage_guard_bin() -> (PathBuf, Vec<&'static str>) {
    if let Ok(custom) = std::env::var("WSG_BIN") {
        return (PathBuf::from(custom), vec![]);
    }
    if PathBuf::from("../.venv/bin/python").is_file()
        && PathBuf::from("../storage_guard.py").is_file()
    {
        return (PathBuf::from("../.venv/bin/python"), vec!["../storage_guard.py"]);
    }
    let home = std::env::var("HOME").unwrap_or_default();
    let bin = find_executable(
        "storage-guard",
        &[
            PathBuf::from(&home).join(".local/bin/storage-guard"),
            PathBuf::from("/opt/homebrew/bin/storage-guard"),
            PathBuf::from("/usr/local/bin/storage-guard"),
        ],
    );
    (bin, vec![])
}

fn resolve_uv_bin() -> PathBuf {
    let home = std::env::var("HOME").unwrap_or_default();
    find_executable(
        "uv",
        &[
            PathBuf::from(&home).join(".local/bin/uv"),
            PathBuf::from("/opt/homebrew/bin/uv"),
            PathBuf::from("/usr/local/bin/uv"),
        ],
    )
}

fn invoke_core(subcommand_args: &[String]) -> Result<GuardResponse, String> {
    let (bin, prefix_args) = resolve_storage_guard_bin();
    let mut cmd = Command::new(&bin);
    for arg in prefix_args {
        cmd.arg(arg);
    }

    cmd.arg("--json");
    for arg in subcommand_args {
        cmd.arg(arg);
    }

    let output = cmd
        .output()
        .map_err(|e| format!("Failed to launch storage-guard core service: {e}"))?;

    let stdout = String::from_utf8_lossy(&output.stdout);
    if let Ok(parsed) = serde_json::from_str::<GuardResponse>(stdout.trim()) {
        return Ok(parsed);
    }

    let stderr = String::from_utf8_lossy(&output.stderr);
    let detail = if stderr.trim().is_empty() {
        stdout.trim()
    } else {
        stderr.trim()
    };
    if detail.contains("unrecognized arguments: --json") {
        return Err(
            "Installed storage-guard CLI is older than v0.5.10 (missing --json). \
             Use tray menu -> Check for Updates... to upgrade the CLI."
                .into(),
        );
    }
    Err(format!("Core exited with {}: {}", output.status, detail))
}

fn installed_cli_version() -> Option<String> {
    let out = Command::new(resolve_uv_bin()).args(["tool", "list"]).output().ok()?;
    let text = String::from_utf8_lossy(&out.stdout);
    for line in text.lines() {
        if let Some(rest) = line.strip_prefix("workspace-storage-guard v") {
            return Some(rest.trim().to_string());
        }
    }
    None
}

#[derive(serde::Serialize, Deserialize)]
struct UpdateInfoPayload {
    cli_latest: Option<String>,
    cli_needs_update: bool,
    desktop_latest_tag: Option<String>,
    desktop_asset_url: Option<String>,
    desktop_needs_update: bool,
    summary: String,
}

fn desktop_asset_name() -> Option<&'static str> {
    if cfg!(target_os = "macos") && cfg!(target_arch = "aarch64") {
        Some("workspace-storage-guard-desktop-macos-arm64-unsigned.zip")
    } else if cfg!(target_os = "macos") && cfg!(target_arch = "x86_64") {
        Some("workspace-storage-guard-desktop-macos-x86_64-unsigned.zip")
    } else if cfg!(target_os = "linux") && cfg!(target_arch = "x86_64") {
        Some("workspace-storage-guard-desktop-linux-x86_64.tar.gz")
    } else if cfg!(target_os = "linux") && cfg!(target_arch = "aarch64") {
        Some("workspace-storage-guard-desktop-linux-aarch64.tar.gz")
    } else {
        None
    }
}

fn check_all_updates() -> Result<GuardResponse, String> {
    let pypi_out = Command::new("curl")
        .args([
            "-fsSL",
            "--max-time",
            "8",
            "https://pypi.org/pypi/workspace-storage-guard/json",
        ])
        .output()
        .map_err(|e| format!("Could not run curl to check PyPI updates: {e}"))?;
    let cli_latest = if pypi_out.status.success() {
        serde_json::from_slice::<serde_json::Value>(&pypi_out.stdout)
            .ok()
            .and_then(|v| v["info"]["version"].as_str().map(|s| s.to_string()))
    } else {
        None
    };

    let cli_installed = installed_cli_version();
    let cli_needs_update = match (&cli_installed, &cli_latest) {
        (Some(inst), Some(lat)) => inst != lat,
        (None, Some(_)) => true,
        _ => false,
    };

    let gh_out = Command::new("curl")
        .args([
            "-fsSL",
            "--max-time",
            "8",
            "-A",
            "workspace-storage-guard-desktop",
            "-H",
            "Accept: application/vnd.github+json",
            "https://api.github.com/repos/TonPC64/workspace-storage-guard/releases/latest",
        ])
        .output()
        .ok();
    let mut desktop_latest_tag = None;
    let mut desktop_asset_url = None;
    if let Some(out) = gh_out {
        if out.status.success() {
            if let Ok(rel) = serde_json::from_slice::<serde_json::Value>(&out.stdout) {
                desktop_latest_tag = rel["tag_name"].as_str().map(|s| s.to_string());
                if let (Some(wanted), Some(assets)) = (desktop_asset_name(), rel["assets"].as_array()) {
                    for asset in assets {
                        if asset["name"].as_str() == Some(wanted) {
                            desktop_asset_url = asset["browser_download_url"].as_str().map(|s| s.to_string());
                            break;
                        }
                    }
                }
            }
        }
    }
    if desktop_latest_tag.is_none() {
        if let Ok(redir) = Command::new("curl")
            .args([
                "-fsSLI",
                "-o",
                "/dev/null",
                "-w",
                "%{url_effective}",
                "--max-time",
                "8",
                "-A",
                "workspace-storage-guard-desktop",
                "https://github.com/TonPC64/workspace-storage-guard/releases/latest",
            ])
            .output()
        {
            if redir.status.success() {
                let effective = String::from_utf8_lossy(&redir.stdout);
                if let Some((_, tag)) = effective.trim().rsplit_once("/tag/") {
                    if !tag.is_empty() {
                        let tag = tag.to_string();
                        if let Some(wanted) = desktop_asset_name() {
                            let candidate = format!(
                                "https://github.com/TonPC64/workspace-storage-guard/releases/download/{tag}/{wanted}"
                            );
                            if Command::new("curl")
                                .args(["-fsSLI", "--max-time", "8", &candidate])
                                .status()
                                .map(|s| s.success())
                                .unwrap_or(false)
                            {
                                desktop_asset_url = Some(candidate);
                            }
                        }
                        desktop_latest_tag = Some(tag);
                    }
                }
            }
        }
    }

    let desktop_current = format!("v{}", env!("CARGO_PKG_VERSION"));
    let desktop_needs_update = match &desktop_latest_tag {
        Some(tag) => tag != &desktop_current && desktop_asset_url.is_some(),
        None => false,
    };

    let cli_line = match (&cli_installed, &cli_latest) {
        (Some(inst), Some(lat)) if inst == lat => format!("CLI: up to date ({inst})"),
        (Some(inst), Some(lat)) => format!("CLI: {inst} -> {lat} available"),
        (None, Some(lat)) => format!("CLI: not installed via uv tool (latest {lat})"),
        _ => "CLI: PyPI check unavailable".into(),
    };
    let desktop_line = match (&desktop_latest_tag, &desktop_asset_url) {
        (Some(tag), _) if tag == &desktop_current => format!("Desktop: up to date ({desktop_current})"),
        (Some(tag), Some(_)) => format!("Desktop: {desktop_current} -> {tag} ready for OTA"),
        (Some(tag), None) => format!("Desktop: {desktop_current} (latest {tag}, no asset for this arch)"),
        _ => format!("Desktop: {desktop_current} (GitHub release check unavailable)"),
    };

    let payload = UpdateInfoPayload {
        cli_latest,
        cli_needs_update,
        desktop_latest_tag,
        desktop_asset_url,
        desktop_needs_update,
        summary: format!("{cli_line}\n{desktop_line}"),
    };
    let json_msg = serde_json::to_string(&payload).map_err(|e| e.to_string())?;
    Ok(GuardResponse {
        free_bytes: 0,
        min_free_bytes: 0,
        target_free_bytes: 0,
        mode: "updates".into(),
        error: false,
        message: json_msg,
    })
}

fn ota_update_cli(version: &str) -> Result<GuardResponse, String> {
    let spec = format!("workspace-storage-guard=={version}");
    let out = Command::new(resolve_uv_bin())
        .args([
            "tool",
            "install",
            "--force",
            "--refresh-package",
            "workspace-storage-guard",
            "--default-index",
            "https://pypi.org/simple",
            &spec,
        ])
        .output()
        .map_err(|e| format!("Failed to run uv tool install: {e}"))?;
    if !out.status.success() {
        return Err(format!(
            "uv tool install failed: {}",
            String::from_utf8_lossy(&out.stderr).trim()
        ));
    }
    Ok(GuardResponse {
        free_bytes: 0,
        min_free_bytes: 0,
        target_free_bytes: 0,
        mode: "updates".into(),
        error: false,
        message: format!("CLI updated to {version} via uv tool!"),
    })
}

fn ota_update_desktop(asset_url: &str) -> Result<GuardResponse, String> {
    let staging = std::env::temp_dir().join("wsg-desktop-ota");
    let _ = std::fs::remove_dir_all(&staging);
    std::fs::create_dir_all(&staging).map_err(|e| format!("Failed to create staging dir: {e}"))?;

    if cfg!(target_os = "macos") {
        let zip_path = staging.join("desktop.zip");
        let dl = Command::new("curl")
            .args(["-fsSL", "--max-time", "60", "-o"])
            .arg(&zip_path)
            .arg(asset_url)
            .output()
            .map_err(|e| format!("Download failed: {e}"))?;
        if !dl.status.success() {
            return Err(format!(
                "Download failed: {}",
                String::from_utf8_lossy(&dl.stderr).trim()
            ));
        }
        let extract = Command::new("ditto")
            .arg("-xk")
            .arg(&zip_path)
            .arg(&staging)
            .output()
            .map_err(|e| format!("Extract failed: {e}"))?;
        if !extract.status.success() {
            return Err("Failed to extract macOS .app bundle".into());
        }
        let new_app = staging.join("Workspace Storage Guard.app");
        if !new_app.is_dir() {
            return Err("Extracted archive did not contain Workspace Storage Guard.app".into());
        }
        let _ = Command::new("/usr/bin/xattr")
            .args(["-dr", "com.apple.quarantine"])
            .arg(&new_app)
            .output();

        let target_app = current_macos_app_bundle().unwrap_or_else(|| {
            let home = std::env::var("HOME").unwrap_or_default();
            PathBuf::from(home).join("Applications/Workspace Storage Guard.app")
        });
        if let Some(parent) = target_app.parent() {
            let _ = std::fs::create_dir_all(parent);
        }
        let _ = std::fs::remove_dir_all(&target_app);
        std::fs::rename(&new_app, &target_app)
            .map_err(|e| format!("Could not install to {}: {e}", target_app.display()))?;
        let _ = Command::new("open").arg("-n").arg(&target_app).spawn();
        Ok(GuardResponse {
            free_bytes: 0,
            min_free_bytes: 0,
            target_free_bytes: 0,
            mode: "updates".into(),
            error: false,
            message: format!("Updated and relaunching {}", target_app.display()),
        })
    } else {
        let tar_path = staging.join("desktop.tar.gz");
        let dl = Command::new("curl")
            .args(["-fsSL", "--max-time", "60", "-o"])
            .arg(&tar_path)
            .arg(asset_url)
            .output()
            .map_err(|e| format!("Download failed: {e}"))?;
        if !dl.status.success() {
            return Err(format!(
                "Download failed: {}",
                String::from_utf8_lossy(&dl.stderr).trim()
            ));
        }
        let extract = Command::new("tar")
            .arg("-xzf")
            .arg(&tar_path)
            .arg("-C")
            .arg(&staging)
            .output()
            .map_err(|e| format!("Extract failed: {e}"))?;
        if !extract.status.success() {
            return Err("Failed to extract Linux archive".into());
        }
        let new_bin = staging.join("workspace-storage-guard-desktop");
        let exe = std::env::current_exe().map_err(|e| format!("Cannot locate executable: {e}"))?;
        std::fs::rename(&new_bin, &exe).map_err(|e| format!("Failed to replace binary: {e}"))?;
        let _ = Command::new(&exe).spawn();
        Ok(GuardResponse {
            free_bytes: 0,
            min_free_bytes: 0,
            target_free_bytes: 0,
            mode: "updates".into(),
            error: false,
            message: "Updated and relaunching".into(),
        })
    }
}

fn current_macos_app_bundle() -> Option<PathBuf> {
    let exe = std::env::current_exe().ok()?;
    for ancestor in exe.ancestors() {
        if ancestor.extension().and_then(|s| s.to_str()) == Some("app") {
            return Some(ancestor.to_path_buf());
        }
    }
    None
}

// --- Vintage 80s Comic Book Design System Helpers ---

fn comic_panel_sized(
    ui: &mut egui::Ui,
    narrator_tag: Option<&str>,
    fill: Color32,
    width: f32,
    min_height: f32,
    add_contents: impl FnOnce(&mut egui::Ui),
) {
    let inner_w = (width - 24.0_f32).max(40.0_f32);
    let inner_h = (min_height - 24.0_f32).max(0.0_f32);
    let response = Frame::new()
        .fill(fill)
        .stroke(Stroke::new(2.0_f32, INK_PRIMARY))
        .corner_radius(CornerRadius::same(2))
        .inner_margin(Margin::same(12))
        .show(ui, |ui| {
            ui.vertical(|ui| {
                ui.set_width(inner_w);
                if inner_h > 0.0_f32 {
                    ui.set_min_height(inner_h);
                }
                if let Some(tag) = narrator_tag {
                    Frame::new()
                        .fill(BRAND_YELLOW)
                        .stroke(Stroke::new(2.0_f32, INK_PRIMARY))
                        .corner_radius(CornerRadius::same(1))
                        .inner_margin(Margin::symmetric(8, 2))
                        .show(ui, |ui| {
                            ui.label(
                                RichText::new(tag.to_uppercase())
                                    .font(FontId::proportional(10.5_f32))
                                    .strong()
                                    .color(INK_PRIMARY),
                            );
                        });
                    ui.add_space(6.0_f32);
                }
                add_contents(ui);
            });
        });

    let rect = response.response.rect;
    let painter = ui.painter();
    let shadow_offset = Vec2::new(4.0_f32, 4.0_f32);
    let bottom_shadow = Rect::from_min_max(
        Pos2::new(rect.min.x + shadow_offset.x, rect.max.y),
        Pos2::new(rect.max.x + shadow_offset.x, rect.max.y + shadow_offset.y),
    );
    let right_shadow = Rect::from_min_max(
        Pos2::new(rect.max.x, rect.min.y + shadow_offset.y),
        Pos2::new(rect.max.x + shadow_offset.x, rect.max.y + shadow_offset.y),
    );
    painter.rect_filled(bottom_shadow, 0.0_f32, INK_PRIMARY);
    painter.rect_filled(right_shadow, 0.0_f32, INK_PRIMARY);
}

fn comic_panel(
    ui: &mut egui::Ui,
    narrator_tag: Option<&str>,
    fill: Color32,
    add_contents: impl FnOnce(&mut egui::Ui),
) {
    let width = (ui.available_width() - 8.0_f32).max(120.0_f32);
    comic_panel_sized(ui, narrator_tag, fill, width, 0.0_f32, add_contents);
}

fn comic_button_sized(
    ui: &mut egui::Ui,
    label: &str,
    bg_color: Color32,
    text_color: Color32,
    enabled: bool,
    min_width: Option<f32>,
) -> egui::Response {
    let desired_padding = Vec2::new(14.0_f32, 7.0_f32);
    let font = FontId::proportional(12.5_f32);
    let galley = ui
        .painter()
        .layout_no_wrap(label.to_uppercase(), font, text_color);
    let mut size = galley.size() + desired_padding * 2.0_f32;
    if let Some(mw) = min_width {
        size.x = size.x.max(mw);
    }
    let (rect, response) = ui.allocate_exact_size(
        size + Vec2::new(3.0_f32, 3.0_f32),
        if enabled {
            egui::Sense::click()
        } else {
            egui::Sense::hover()
        },
    );

    let pressed = enabled && response.is_pointer_button_down_on();
    let shift = if pressed { Vec2::new(2.0_f32, 2.0_f32) } else { Vec2::ZERO };
    let face_rect = Rect::from_min_size(rect.min + shift, size);

    let painter = ui.painter();
    if !pressed {
        let shadow_rect = Rect::from_min_size(rect.min + Vec2::new(3.0_f32, 3.0_f32), size);
        painter.rect_filled(shadow_rect, 2.0_f32, INK_PRIMARY);
    }

    let fill = if !enabled {
        Color32::from_rgb(0xD8, 0xD0, 0xC0)
    } else if response.hovered() {
        bg_color.linear_multiply(1.08_f32)
    } else {
        bg_color
    };

    painter.rect(
        face_rect,
        CornerRadius::same(2),
        fill,
        Stroke::new(2.0_f32, INK_PRIMARY),
        egui::StrokeKind::Inside,
    );
    painter.galley(
        face_rect.center() - galley.size() / 2.0_f32,
        galley,
        if enabled { text_color } else { Color32::DARK_GRAY },
    );
    response
}

fn comic_button(
    ui: &mut egui::Ui,
    label: &str,
    bg_color: Color32,
    text_color: Color32,
    enabled: bool,
) -> egui::Response {
    comic_button_sized(ui, label, bg_color, text_color, enabled, None)
}

fn shield_badge(ui: &mut egui::Ui, text: &str, fill: Color32, text_color: Color32) {
    Frame::new()
        .fill(fill)
        .stroke(Stroke::new(1.5_f32, INK_PRIMARY))
        .corner_radius(CornerRadius::same(10))
        .inner_margin(Margin::symmetric(8, 2))
        .show(ui, |ui| {
            ui.label(
                RichText::new(text)
                    .font(FontId::proportional(10.5_f32))
                    .strong()
                    .color(text_color),
            );
        });
}

fn halftone_storage_gauge(ui: &mut egui::Ui, free_gib: f64, min_gib: f64, target_gib: f64) {
    let max_scale = (target_gib * 1.25).max(free_gib + 5.0).max(1.0);
    let desired_size = Vec2::new(ui.available_width().max(240.0_f32), 28.0_f32);
    let (rect, _) = ui.allocate_exact_size(desired_size, egui::Sense::hover());
    let painter = ui.painter();

    painter.rect(
        rect,
        CornerRadius::same(2),
        BG_SURFACE,
        Stroke::new(2.0_f32, INK_PRIMARY),
        egui::StrokeKind::Inside,
    );

    let fill_ratio = (free_gib / max_scale).clamp(0.0, 1.0) as f32;
    let fill_width = (rect.width() - 4.0) * fill_ratio;
    if fill_width > 2.0 {
        let fill_rect = Rect::from_min_size(
            Pos2::new(rect.min.x + 2.0, rect.min.y + 2.0),
            Vec2::new(fill_width, rect.height() - 4.0),
        );
        let fill_color = if free_gib < min_gib {
            BRAND_RED
        } else if free_gib < target_gib {
            BRAND_YELLOW
        } else {
            BRAND_BLUE
        };
        painter.rect_filled(fill_rect, 0.0, fill_color);

        // Diagonal Ben-Day halftone dots inside filled bar
        let dot_color = Color32::from_rgba_unmultiplied(0x1A, 0x1A, 0x1A, 48);
        let step = 7.0;
        let mut x = fill_rect.min.x + 4.0;
        let mut col = 0;
        while x < fill_rect.max.x - 2.0 {
            let y_offset = if col % 2 == 0 { 5.0 } else { 8.5 };
            let mut y = fill_rect.min.y + y_offset;
            while y < fill_rect.max.y - 3.0 {
                painter.circle_filled(Pos2::new(x, y), 1.5, dot_color);
                y += step;
            }
            x += step;
            col += 1;
        }
    }

    // Threshold markers (MIN and TARGET)
    for (val, label) in [(min_gib, "MIN"), (target_gib, "TARGET")] {
        let x = rect.min.x + 2.0 + (rect.width() - 4.0) * (val / max_scale).clamp(0.0, 1.0) as f32;
        painter.line_segment(
            [Pos2::new(x, rect.min.y), Pos2::new(x, rect.max.y)],
            Stroke::new(2.0_f32, INK_PRIMARY),
        );
        painter.text(
            Pos2::new(x + 3.0, rect.min.y + 3.0),
            egui::Align2::LEFT_TOP,
            format!("{label} {val:.0}G"),
            FontId::monospace(9.5),
            INK_PRIMARY,
        );
    }
}

impl eframe::App for StorageGuardApp {
    fn update(&mut self, ctx: &egui::Context, _frame: &mut eframe::Frame) {
        install_macos_quit_interceptor();
        self.poll_tray_events(ctx);
        self.poll_results();

        if self.last_auto_refresh.elapsed() >= TRAY_REFRESH_INTERVAL && !self.busy {
            self.last_auto_refresh = std::time::Instant::now();
            self.run_command(TaskKind::Status, &["status"]);
        }
        ctx.request_repaint_after(TRAY_REFRESH_INTERVAL);

        if self.tray_state.is_some()
            && !self.quitting
            && ctx.input(|i| i.viewport().close_requested())
        {
            ctx.send_viewport_cmd(egui::ViewportCommand::CancelClose);
            ctx.send_viewport_cmd(egui::ViewportCommand::Visible(false));
            set_macos_dock_visible(false);
        }

        if self.busy {
            ctx.request_repaint();
        }

        // Top Header Bar
        egui::TopBottomPanel::top("header")
            .frame(
                Frame::new()
                    .fill(BG_SURFACE)
                    .stroke(Stroke::new(2.0_f32, INK_PRIMARY))
                    .inner_margin(Margin::symmetric(14, 10)),
            )
            .show(ctx, |ui| {
                ui.horizontal(|ui| {
                    if let Some(tex) = &self.logo_texture {
                        ui.image((tex.id(), Vec2::new(38.0, 38.0)));
                    }
                    ui.vertical(|ui| {
                        ui.label(
                            RichText::new("WORKSPACE STORAGE GUARD")
                                .font(FontId::proportional(20.0))
                                .strong()
                                .color(INK_PRIMARY),
                        );
                        if let Some(st) = &self.status {
                            let free_gib = st.free_bytes as f64 / GIB;
                            let min_gib = st.min_free_bytes as f64 / GIB;
                            let target_gib = st.target_free_bytes as f64 / GIB;
                            ui.horizontal(|ui| {
                                ui.label(
                                    RichText::new(format!(
                                        "{:.1} GiB FREE  •  {:.0} GiB MIN  /  {:.0} GiB TARGET",
                                        free_gib, min_gib, target_gib
                                    ))
                                    .font(FontId::monospace(12.0))
                                    .strong(),
                                );
                                if st.free_bytes < st.min_free_bytes {
                                    shield_badge(ui, "LOW SPACE", BRAND_RED, Color32::WHITE);
                                } else {
                                    shield_badge(ui, "SAFE", STATUS_SAFE, Color32::WHITE);
                                }
                            });
                        } else {
                            ui.label(RichText::new("CONNECTING TO CORE SERVICE...").font(FontId::monospace(11.5)));
                        }
                    });

                    ui.with_layout(egui::Layout::right_to_left(Align::Center), |ui| {
                        let toggle_label = if self.dry_run_mode {
                            "DRY-RUN: ON"
                        } else {
                            "DRY-RUN: OFF"
                        };
                        let toggle_bg = if self.dry_run_mode {
                            BRAND_YELLOW
                        } else {
                            BG_CANVAS
                        };
                        if comic_button(ui, toggle_label, toggle_bg, INK_PRIMARY, true).clicked() {
                            self.dry_run_mode = !self.dry_run_mode;
                        }
                        if self.busy {
                            ui.spinner();
                        }
                    });
                });
            });

        // Left Sidebar Navigation
        egui::SidePanel::left("sidebar")
            .exact_width(214.0_f32)
            .frame(
                Frame::new()
                    .fill(BG_CANVAS)
                    .stroke(Stroke::new(2.0_f32, INK_PRIMARY))
                    .inner_margin(Margin::same(14)),
            )
            .show(ctx, |ui| {
                let btn_w = (ui.available_width() - 4.0_f32).max(140.0_f32);
                ui.label(
                    RichText::new("ISSUES & TOOLS")
                        .font(FontId::proportional(12.0_f32))
                        .strong(),
                );
                ui.add_space(8.0_f32);
                let nav_items = [
                    (Tab::Dashboard, "Dashboard"),
                    (Tab::StorageScan, "Storage Scan"),
                    (Tab::CacheAudit, "Cache Audit"),
                    (Tab::HooksMcp, "Agent Hooks & MCP"),
                    (Tab::Config, "Config & Suggest"),
                ];
                for (tab, label) in nav_items {
                    let selected = self.active_tab == tab;
                    let fill = if selected { BRAND_BLUE } else { BG_SURFACE };
                    let text_color = if selected { Color32::WHITE } else { INK_PRIMARY };
                    if comic_button_sized(ui, label, fill, text_color, true, Some(btn_w)).clicked() {
                        self.active_tab = tab;
                    }
                    ui.add_space(7.0_f32);
                }

                ui.add_space(12.0_f32);
                let remaining_h = (ui.available_height() - 6.0_f32).max(120.0_f32);
                comic_panel_sized(ui, Some("NARRATOR"), BG_SURFACE, btn_w, remaining_h, |ui| {
                    ui.label(
                        RichText::new(
                            "Every cleanup checks Git state, lsof open dirs, and active builds before zapping a byte!",
                        )
                        .font(FontId::proportional(12.5_f32)),
                    );
                    ui.add_space(12.0_f32);
                    ui.label(
                        RichText::new(
                            "• Use Dry-Run to preview\n• Active builds stay safe\n• Tray stays live in menu bar",
                        )
                        .font(FontId::monospace(11.0_f32)),
                    );
                });
            });

        // Confirmation Modal
        if self.confirm_clean {
            egui::Window::new("CONFIRM RESTORE STORAGE")
                .anchor(egui::Align2::CENTER_CENTER, [0.0, 0.0])
                .collapsible(false)
                .resizable(false)
                .frame(
                    Frame::new()
                        .fill(BG_SURFACE)
                        .stroke(Stroke::new(2.5_f32, INK_PRIMARY))
                        .inner_margin(Margin::same(16)),
                )
                .show(ctx, |ui| {
                    ui.label(
                        RichText::new("Run normal cleanup on eligible allowlisted targets and caches?")
                            .strong(),
                    );
                    ui.add_space(10.0);
                    ui.horizontal(|ui| {
                        if comic_button(ui, "ZAP JUNK NOW", BRAND_RED, Color32::WHITE, true).clicked()
                        {
                            self.confirm_clean = false;
                            self.active_tab = Tab::Dashboard;
                            self.run_command(TaskKind::Clean, &["guard"]);
                        }
                        if comic_button(ui, "CANCEL", BG_CANVAS, INK_PRIMARY, true).clicked() {
                            self.confirm_clean = false;
                        }
                    });
                });
        }

        // Blocking Progress Modal during Restore Storage
        if self.cleaning_in_progress {
            ctx.request_repaint_after(std::time::Duration::from_millis(80));
            let screen = ctx.screen_rect();
            egui::Area::new(egui::Id::new("restore_progress_backdrop"))
                .order(egui::Order::Foreground)
                .fixed_pos(screen.min)
                .show(ctx, |ui| {
                    let (rect, _resp) =
                        ui.allocate_exact_size(screen.size(), egui::Sense::click_and_drag());
                    ui.painter()
                        .rect_filled(rect, 0.0, Color32::from_black_alpha(125));
                });

            let elapsed = self
                .cleaning_started_at
                .map(|t| t.elapsed().as_secs_f32())
                .unwrap_or(0.0);
            egui::Window::new("RESTORING STORAGE...")
                .order(egui::Order::Foreground)
                .anchor(egui::Align2::CENTER_CENTER, [0.0, 0.0])
                .fixed_size([440.0, 170.0])
                .collapsible(false)
                .resizable(false)
                .frame(
                    Frame::new()
                        .fill(BG_SURFACE)
                        .stroke(Stroke::new(2.5_f32, INK_PRIMARY))
                        .inner_margin(Margin::same(18)),
                )
                .show(ctx, |ui| {
                    ui.horizontal(|ui| {
                        ui.spinner();
                        ui.add_space(6.0);
                        ui.label(
                            RichText::new(format!("Zapping eligible junk... ({elapsed:.1}s)"))
                                .strong()
                                .size(15.0),
                        );
                    });
                    ui.add_space(10.0);
                    let pulse = ((elapsed * 1.4) % 1.0) as f32;
                    let (bar_rect, _) =
                        ui.allocate_exact_size(egui::vec2(400.0, 18.0), egui::Sense::hover());
                    ui.painter().rect_filled(bar_rect, 2.0, BG_CANVAS);
                    let seg_w = bar_rect.width() * 0.35;
                    let start_x = bar_rect.left() + (bar_rect.width() - seg_w) * pulse;
                    let fill_rect = egui::Rect::from_min_max(
                        egui::pos2(start_x, bar_rect.top()),
                        egui::pos2(start_x + seg_w, bar_rect.bottom()),
                    );
                    ui.painter().rect_filled(fill_rect, 2.0, BRAND_RED);
                    ui.painter().rect_stroke(
                        bar_rect,
                        2.0,
                        Stroke::new(2.0_f32, INK_PRIMARY),
                        egui::StrokeKind::Outside,
                    );
                    ui.add_space(10.0);
                    ui.label(
                        RichText::new("Checking Git state, lsof open handles, and active builds.\nUI controls are locked until cleanup finishes.")
                            .size(12.0),
                    );
                });
        }

        // Report Modal after Restore Storage completes
        if !self.cleaning_in_progress && self.clean_report.is_some() {
            let screen = ctx.screen_rect();
            egui::Area::new(egui::Id::new("restore_report_backdrop"))
                .order(egui::Order::Foreground)
                .fixed_pos(screen.min)
                .show(ctx, |ui| {
                    let (rect, _resp) =
                        ui.allocate_exact_size(screen.size(), egui::Sense::click_and_drag());
                    ui.painter()
                        .rect_filled(rect, 0.0, Color32::from_black_alpha(125));
                });

            let mut close_report = false;
            if let Some(report) = &self.clean_report {
                let title = if report.success {
                    "STORAGE RESTORE REPORT"
                } else {
                    "STORAGE RESTORE REPORT (ERROR)"
                };
                egui::Window::new(title)
                    .order(egui::Order::Foreground)
                    .anchor(egui::Align2::CENTER_CENTER, [0.0, 0.0])
                    .fixed_size([560.0, 360.0])
                    .collapsible(false)
                    .resizable(false)
                    .frame(
                        Frame::new()
                            .fill(BG_SURFACE)
                            .stroke(Stroke::new(2.5_f32, INK_PRIMARY))
                            .inner_margin(Margin::same(18)),
                    )
                    .show(ctx, |ui| {
                        let status_color = if report.success { STATUS_SAFE } else { BRAND_RED };
                        let headline = match (report.free_before_gib, report.free_after_gib) {
                            (Some(before), Some(after)) => {
                                let delta = (after - before).max(0.0);
                                format!(
                                    "Completed in {:.1}s  •  Free: {:.1} GiB -> {:.1} GiB (+{:.1} GiB)",
                                    report.elapsed_secs, before, after, delta
                                )
                            }
                            _ => format!("Completed in {:.1}s", report.elapsed_secs),
                        };
                        ui.label(RichText::new(headline).strong().size(14.0).color(status_color));
                        ui.add_space(8.0);
                        egui::ScrollArea::vertical()
                            .id_salt("restore_report_scroll")
                            .max_height(230.0)
                            .show(ui, |ui| {
                                ui.add(
                                    egui::TextEdit::multiline(&mut report.summary_message.clone())
                                        .font(FontId::monospace(11.0))
                                        .desired_width(f32::INFINITY),
                                );
                            });
                        ui.add_space(10.0);
                        ui.horizontal(|ui| {
                            if comic_button(ui, "CLOSE REPORT", BRAND_BLUE, Color32::WHITE, true)
                                .clicked()
                            {
                                close_report = true;
                            }
                        });
                    });
            }
            if close_report {
                self.clean_report = None;
            }
        }

        // Main Panel
        egui::CentralPanel::default()
            .frame(
                Frame::new()
                    .fill(BG_CANVAS)
                    .inner_margin(Margin {
                        left: 16,
                        right: 20,
                        top: 14,
                        bottom: 16,
                    }),
            )
            .show(ctx, |ui| {
                if let Some(err) = &self.last_error {
                    comic_panel(ui, Some("ALERT!"), Color32::from_rgb(0xFD, 0xE2, 0xE0), |ui| {
                        ui.colored_label(BRAND_RED, RichText::new(err).strong());
                    });
                    ui.add_space(10.0);
                }

                if let Some(info) = self.update_notice.clone() {
                    comic_panel(ui, Some("UPDATE CHECK"), BG_SURFACE, |ui| {
                        ui.horizontal(|ui| {
                            ui.label(RichText::new(&info.summary).font(FontId::monospace(11.5_f32)));
                            ui.with_layout(egui::Layout::right_to_left(Align::Center), |ui| {
                                if comic_button(ui, "DISMISS", BG_CANVAS, INK_PRIMARY, true).clicked() {
                                    self.update_notice = None;
                                }
                                if info.desktop_needs_update {
                                    if let Some(url) = info.desktop_asset_url.clone() {
                                        if comic_button(
                                            ui,
                                            "UPDATE DESKTOP APP",
                                            BRAND_RED,
                                            Color32::WHITE,
                                            !self.busy,
                                        )
                                        .clicked()
                                        {
                                            self.run_desktop_ota(url);
                                        }
                                    }
                                }
                                if info.cli_needs_update {
                                    if let Some(ver) = info.cli_latest.clone() {
                                        if comic_button(
                                            ui,
                                            "UPDATE CLI NOW",
                                            BRAND_YELLOW,
                                            INK_PRIMARY,
                                            !self.busy,
                                        )
                                        .clicked()
                                        {
                                            self.run_cli_ota(ver);
                                        }
                                    }
                                }
                            });
                        });
                    });
                    ui.add_space(10.0_f32);
                }

                match self.active_tab {
                    Tab::Dashboard => {
                        let content_w = (ui.available_width() - 8.0_f32).max(400.0_f32);
                        let gap = 10.0_f32;
                        let card_w = ((content_w - gap * 3.0_f32 - 6.0_f32) / 4.0_f32).floor();
                        let total_cards_w = content_w;
                        if let Some(st) = &self.status {
                            let free_gib = st.free_bytes as f64 / GIB;
                            let min_gib = st.min_free_bytes as f64 / GIB;
                            let target_gib = st.target_free_bytes as f64 / GIB;
                            comic_panel_sized(
                                ui,
                                Some("DISK CAPACITY GAUGE"),
                                BG_SURFACE,
                                total_cards_w,
                                0.0_f32,
                                |ui| {
                                    halftone_storage_gauge(ui, free_gib, min_gib, target_gib);
                                },
                            );
                            ui.add_space(10.0_f32);
                        }

                        // 4 Equal-Size Summary Comic Cards in a Strict Grid
                        let card_h = 90.0_f32;
                        let cards = [
                            ("BUILD ARTIFACTS", "Cargo target/debug\nnode_modules, .next"),
                            ("DEV & AI CACHES", "go-modules, uv, npm\nCodex & Claude"),
                            ("GIT WORKTREES", "Codex worktrees\n.claude/worktrees"),
                            ("CONTAINER VMS", "Kiri, Docker, Podman\nfstrim & reclaim"),
                        ];
                        ui.horizontal(|ui| {
                            ui.spacing_mut().item_spacing.x = gap;
                            for (title, desc) in cards {
                                comic_panel_sized(ui, Some(title), BG_SURFACE, card_w, card_h, |ui| {
                                    ui.add(
                                        egui::Label::new(
                                            RichText::new(desc).font(FontId::monospace(11.0_f32)),
                                        )
                                        .wrap(),
                                    );
                                });
                            }
                        });
                        ui.add_space(12.0_f32);

                        // Action Bar + Queue Table filling remaining vertical space
                        let queue_h = (ui.available_height() - 6.0_f32).max(200.0_f32);
                        comic_panel_sized(
                            ui,
                            Some("INTERACTIVE CLEANUP QUEUE"),
                            BG_SURFACE,
                            total_cards_w,
                            queue_h,
                            |ui| {
                                ui.horizontal(|ui| {
                                    if comic_button(
                                        ui,
                                        "Preview --dry-run",
                                        BRAND_YELLOW,
                                        INK_PRIMARY,
                                        !self.busy,
                                    )
                                    .clicked()
                                    {
                                        self.run_command(TaskKind::DryRun, &["guard", "--dry-run"]);
                                    }
                                    let action_label = if self.dry_run_mode {
                                        "Run Preview"
                                    } else {
                                        "Restore Storage"
                                    };
                                    let action_color = if self.dry_run_mode {
                                        BRAND_BLUE
                                    } else {
                                        BRAND_RED
                                    };
                                    if comic_button(
                                        ui,
                                        action_label,
                                        action_color,
                                        Color32::WHITE,
                                        !self.busy,
                                    )
                                    .clicked()
                                    {
                                        if self.dry_run_mode {
                                            self.run_command(
                                                TaskKind::DryRun,
                                                &["guard", "--dry-run"],
                                            );
                                        } else {
                                            self.confirm_clean = true;
                                        }
                                    }
                                    if comic_button(
                                        ui,
                                        "Refresh",
                                        BG_CANVAS,
                                        INK_PRIMARY,
                                        !self.busy,
                                    )
                                    .clicked()
                                    {
                                        self.run_command(TaskKind::Status, &["status"]);
                                    }

                                    ui.with_layout(egui::Layout::right_to_left(Align::Center), |ui| {
                                        ui.selectable_value(
                                            &mut self.queue_filter,
                                            QueueFilter::Protected,
                                            "Protected",
                                        );
                                        ui.selectable_value(
                                            &mut self.queue_filter,
                                            QueueFilter::Eligible,
                                            "Eligible",
                                        );
                                        ui.selectable_value(
                                            &mut self.queue_filter,
                                            QueueFilter::All,
                                            "All",
                                        );
                                    });
                                });
                                ui.add_space(8.0_f32);

                                let scroll_h = (ui.available_height() - 4.0_f32).max(120.0_f32);
                                egui::ScrollArea::vertical().max_height(scroll_h).show(ui, |ui| {
                                    if self.queue_entries.is_empty() {
                                        ui.label(
                                            RichText::new(&self.preview_raw)
                                                .font(FontId::monospace(12.0_f32)),
                                        );
                                    } else {
                                        for entry in &mut self.queue_entries {
                                            let show = match self.queue_filter {
                                                QueueFilter::All => true,
                                                QueueFilter::Eligible => entry.eligible,
                                                QueueFilter::Protected => !entry.eligible,
                                            };
                                            if !show {
                                                continue;
                                            }
                                            ui.horizontal(|ui| {
                                                ui.checkbox(&mut entry.selected, "");
                                                let (bg, fg) = if entry.eligible {
                                                    (BRAND_YELLOW, INK_PRIMARY)
                                                } else if entry.badge == "ACTIVE BUILD"
                                                    || entry.badge == "DIRTY GIT"
                                                {
                                                    (STATUS_SAFE, Color32::WHITE)
                                                } else {
                                                    (BG_CANVAS, INK_PRIMARY)
                                                };
                                                shield_badge(ui, &entry.badge, bg, fg);
                                                ui.label(
                                                    RichText::new(&entry.label)
                                                        .font(FontId::monospace(11.5_f32))
                                                        .strong(),
                                                );
                                                if !entry.detail.is_empty() {
                                                    ui.label(
                                                        RichText::new(&entry.detail)
                                                            .font(FontId::proportional(11.5_f32)),
                                                    );
                                                }
                                            });
                                            ui.add_space(2.0_f32);
                                        }
                                    }
                                });
                            },
                        );
                    }
                    Tab::StorageScan => {
                        comic_panel(ui, Some("SCAN_STORAGE"), BG_SURFACE, |ui| {
                            if comic_button(ui, "Scan Workspace", BRAND_BLUE, Color32::WHITE, !self.busy)
                                .clicked()
                            {
                                self.run_command(TaskKind::WorkspaceScan, &["scan", "--depth", "1"]);
                            }
                            ui.add_space(8.0);
                            egui::ScrollArea::vertical().show(ui, |ui| {
                                ui.add(
                                    egui::TextEdit::multiline(&mut self.workspace_output.clone())
                                        .font(FontId::monospace(12.0))
                                        .desired_width(f32::INFINITY),
                                );
                            });
                        });
                    }
                    Tab::CacheAudit => {
                        comic_panel(ui, Some("SCAN_CACHES"), BG_SURFACE, |ui| {
                            if comic_button(ui, "Scan Caches", BRAND_BLUE, Color32::WHITE, !self.busy)
                                .clicked()
                            {
                                self.run_command(TaskKind::Caches, &["scan-caches"]);
                            }
                            ui.add_space(8.0);
                            egui::ScrollArea::vertical().show(ui, |ui| {
                                ui.add(
                                    egui::TextEdit::multiline(&mut self.caches_output.clone())
                                        .font(FontId::monospace(12.0))
                                        .desired_width(f32::INFINITY),
                                );
                            });
                        });
                    }
                    Tab::HooksMcp => {
                        comic_panel(ui, Some("AGENT HOOKS & MCP"), BG_SURFACE, |ui| {
                            ui.label(
                                RichText::new("Supported AI Coding Clients (MCP + Hooks):")
                                    .strong(),
                            );
                            ui.add_space(6.0);
                            for client in [
                                "Claude Code (~/.claude.json + SessionStart/PreToolUse hooks)",
                                "Codex (~/.codex/config.toml + hooks.json)",
                                "GitHub Copilot CLI (~/.copilot/mcp-config.json + hooks)",
                                "Hermes Agent (~/.hermes/config.yaml + pre_tool_call/pre_llm_call)",
                            ] {
                                ui.horizontal(|ui| {
                                    shield_badge(ui, "READY", STATUS_SAFE, Color32::WHITE);
                                    ui.label(RichText::new(client).font(FontId::monospace(12.0)));
                                });
                            }
                            ui.add_space(10.0);
                            if let Some(st) = &self.status {
                                ui.label(RichText::new(&st.message).font(FontId::monospace(11.5)));
                            }
                        });
                    }
                    Tab::Config => {
                        comic_panel(ui, Some("LOCAL CONFIG & SUGGEST"), BG_SURFACE, |ui| {
                            let has_valid_suggest =
                                serde_json::from_str::<serde_json::Value>(&self.suggest_output)
                                    .map(|v| v.is_object())
                                    .unwrap_or(false);
                            ui.horizontal_wrapped(|ui| {
                                if comic_button(
                                    ui,
                                    "Suggest Config",
                                    BRAND_YELLOW,
                                    INK_PRIMARY,
                                    !self.busy,
                                )
                                .clicked()
                                {
                                    self.run_command(TaskKind::Suggest, &["suggest"]);
                                }
                                if comic_button(
                                    ui,
                                    "Merge Suggested -> Config",
                                    BRAND_BLUE,
                                    Color32::WHITE,
                                    has_valid_suggest,
                                )
                                .clicked()
                                {
                                    match merge_suggested_into_config(
                                        &self.config_text,
                                        &self.suggest_output,
                                    ) {
                                        Ok((merged, added)) => {
                                            self.config_text = merged;
                                            let msg = if added > 0 {
                                                format!("Merged {added} new entries into editor — click Save config.json to write.")
                                            } else {
                                                "No new entries to merge — config.json already includes all suggestions.".to_string()
                                            };
                                            self.config_feedback = Some((true, msg));
                                        }
                                        Err(err) => {
                                            self.config_feedback = Some((false, err));
                                        }
                                    }
                                }
                                if comic_button(
                                    ui,
                                    "Save config.json",
                                    STATUS_SAFE,
                                    Color32::WHITE,
                                    true,
                                )
                                .clicked()
                                {
                                    match save_local_config_text(&self.config_text) {
                                        Ok(path) => {
                                            self.config_text = read_local_config_text();
                                            self.config_feedback = Some((
                                                true,
                                                format!("Saved {}", path.display()),
                                            ));
                                            if !self.busy {
                                                self.run_command(TaskKind::Status, &["status"]);
                                            }
                                        }
                                        Err(err) => {
                                            self.config_feedback = Some((false, err));
                                        }
                                    }
                                }
                                if comic_button(ui, "Reload config.json", BG_CANVAS, INK_PRIMARY, true)
                                    .clicked()
                                {
                                    self.config_text = read_local_config_text();
                                    self.config_feedback =
                                        Some((true, "Reloaded config.json from disk.".to_string()));
                                }
                            });
                            ui.add_space(4.0);
                            ui.label(
                                RichText::new(format!("Path: {}", local_config_path().display()))
                                    .monospace()
                                    .size(11.0)
                                    .color(Color32::from_rgb(90, 82, 72)),
                            );
                            if let Some((ok, msg)) = &self.config_feedback {
                                ui.add_space(4.0);
                                let color = if *ok { STATUS_SAFE } else { BRAND_RED };
                                ui.label(RichText::new(msg).strong().size(12.0).color(color));
                            }
                            ui.add_space(8.0);
                            ui.columns(2, |cols| {
                                cols[0].label(
                                    RichText::new("Current config.json (editable)").strong(),
                                );
                                egui::ScrollArea::vertical().id_salt("cfg").show(&mut cols[0], |ui| {
                                    ui.add(
                                        egui::TextEdit::multiline(&mut self.config_text)
                                            .font(FontId::monospace(11.0))
                                            .desired_width(f32::INFINITY),
                                    );
                                });
                                cols[1].label(RichText::new("Suggested additions").strong());
                                egui::ScrollArea::vertical().id_salt("sug").show(&mut cols[1], |ui| {
                                    ui.add(
                                        egui::TextEdit::multiline(&mut self.suggest_output.clone())
                                            .font(FontId::monospace(11.0))
                                            .desired_width(f32::INFINITY),
                                    );
                                });
                            });
                        });
                    }
                }
            });
    }
}

fn main() -> eframe::Result<()> {
    let mut viewport = egui::ViewportBuilder::default()
        .with_inner_size([1120.0, 700.0])
        .with_min_inner_size([860.0, 540.0]);
    if let Some(icon) = make_window_icon() {
        viewport = viewport.with_icon(std::sync::Arc::new(icon));
    }
    let options = eframe::NativeOptions {
        viewport,
        ..Default::default()
    };
    eframe::run_native(
        "Workspace Storage Guard",
        options,
        Box::new(|cc| Ok(Box::new(StorageGuardApp::new(cc)))),
    )
}

#[cfg(test)]
mod tests {
    use super::merge_suggested_into_config;

    #[test]
    fn merge_suggested_deduplicates_and_adds_new_entries() {
        let current = r#"{
  "min_free_gib": 40,
  "cargo_projects": ["Public/existing"],
  "disposable_paths": ["a/node_modules"]
}"#;
        let suggested = r#"{
  "cargo_projects": ["Public/existing", "Public/new-crate"],
  "disposable_paths": ["a/node_modules", "b/.next"]
}"#;
        let (merged, added) = merge_suggested_into_config(current, suggested).unwrap();
        assert_eq!(added, 2);
        let parsed: serde_json::Value = serde_json::from_str(&merged).unwrap();
        assert_eq!(parsed["min_free_gib"], 40);
        assert_eq!(parsed["cargo_projects"].as_array().unwrap().len(), 2);
        assert_eq!(parsed["disposable_paths"].as_array().unwrap().len(), 2);
    }

    #[test]
    fn merge_suggested_rejects_invalid_json() {
        let err = merge_suggested_into_config("{bad", "{}").unwrap_err();
        assert!(err.contains("not valid JSON"));
    }
}
