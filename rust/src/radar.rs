#[derive(Debug, Clone)]
pub struct RadarOptions {
    pub list_windows: bool,
    pub window: String,
    pub query: String,
    pub max_items: usize,
}

impl Default for RadarOptions {
    fn default() -> Self {
        Self {
            list_windows: false,
            window: String::new(),
            query: String::new(),
            max_items: 40,
        }
    }
}

fn parse_args(args: &[String]) -> Result<RadarOptions, String> {
    let mut options = RadarOptions::default();
    let mut index = 0;
    while index < args.len() {
        let token = args[index].as_str();
        match token {
            "--list-windows" | "-ListWindows" => {
                options.list_windows = true;
                index += 1;
            }
            "--window" | "-WindowTitle" => {
                index += 1;
                let value = args
                    .get(index)
                    .ok_or_else(|| format!("参数 {} 缺少窗口关键词", token))?;
                options.window = value.clone();
                index += 1;
            }
            "--query" | "-Query" => {
                index += 1;
                let value = args
                    .get(index)
                    .ok_or_else(|| format!("参数 {} 缺少查询关键词", token))?;
                options.query = value.clone();
                index += 1;
            }
            "--max-items" | "-MaxItems" => {
                index += 1;
                let value = args
                    .get(index)
                    .ok_or_else(|| format!("参数 {} 缺少数值", token))?;
                options.max_items = value
                    .parse::<usize>()
                    .map_err(|_| format!("参数 {} 需要非负整数：{}", token, value))?;
                index += 1;
            }
            other => return Err(format!("未知参数：{}", other)),
        }
    }
    Ok(options)
}

#[cfg(not(windows))]
fn run_platform(_options: &RadarOptions) -> String {
    json!({"ok": false, "error": "UIA radar 仅支持 Windows"}).to_string()
}

#[cfg(windows)]
mod platform {
    use super::RadarOptions;
    use serde_json::{json, Value};
    use std::collections::HashSet;
    use windows::Win32::Foundation::{HWND, LPARAM, RECT};
    use windows::Win32::System::Com::{
        CoCreateInstance, CoInitializeEx, CoUninitialize, CLSCTX_INPROC_SERVER, COINIT_MULTITHREADED,
    };
    use windows::Win32::UI::Accessibility::{
        CUIAutomation, IUIAutomation, IUIAutomationCondition, IUIAutomationElement, TreeScope_Children,
        TreeScope_Descendants, UIA_ButtonControlTypeId, UIA_CheckBoxControlTypeId,
        UIA_ComboBoxControlTypeId, UIA_ControlTypePropertyId, UIA_EditControlTypeId,
        UIA_ListItemControlTypeId, UIA_MenuItemControlTypeId, UIA_TabItemControlTypeId,
    };
    use windows::Win32::UI::HiDpi::{
        SetProcessDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
    };
    use windows::Win32::UI::WindowsAndMessaging::{
        EnumWindows, GetClassNameW, GetSystemMetrics, GetWindowRect, GetWindowTextW, IsWindowVisible,
        SM_CXSCREEN, SM_CYSCREEN,
    };

    fn set_dpi_awareness() {
        unsafe {
            let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
        }
    }

    fn screen_size() -> (i64, i64) {
        unsafe {
            let width = GetSystemMetrics(SM_CXSCREEN);
            let height = GetSystemMetrics(SM_CYSCREEN);
            (
                if width > 0 { width as i64 } else { 1920 },
                if height > 0 { height as i64 } else { 1080 },
            )
        }
    }

    fn wide_to_string(buffer: &[u16]) -> String {
        let end = buffer.iter().position(|item| *item == 0).unwrap_or(buffer.len());
        String::from_utf16_lossy(&buffer[..end])
    }

    struct WindowRecord {
        title: String,
        class: String,
        rect: [i64; 4],
    }

    unsafe extern "system" fn enum_window_proc(
        hwnd: HWND,
        lparam: LPARAM,
    ) -> windows::Win32::Foundation::BOOL {
        let records = &mut *(lparam.0 as *mut Vec<WindowRecord>);
        if !IsWindowVisible(hwnd).as_bool() {
            return windows::Win32::Foundation::BOOL(1);
        }
        let mut title_buffer = [0u16; 512];
        let title_len = GetWindowTextW(hwnd, &mut title_buffer);
        if title_len <= 0 {
            return windows::Win32::Foundation::BOOL(1);
        }
        let title = wide_to_string(&title_buffer[..title_len as usize]);
        if title.is_empty() {
            return windows::Win32::Foundation::BOOL(1);
        }
        let mut rect = RECT::default();
        if GetWindowRect(hwnd, &mut rect).is_err() {
            return windows::Win32::Foundation::BOOL(1);
        }
        let width = rect.right.saturating_sub(rect.left) as i64;
        let height = rect.bottom.saturating_sub(rect.top) as i64;
        if width <= 20 || height <= 20 {
            return windows::Win32::Foundation::BOOL(1);
        }
        let mut class_buffer = [0u16; 256];
        let class_len = GetClassNameW(hwnd, &mut class_buffer).max(0) as usize;
        let class = wide_to_string(&class_buffer[..class_len]);
        records.push(WindowRecord {
            title,
            class,
            rect: [rect.left as i64, rect.top as i64, width, height],
        });
        windows::Win32::Foundation::BOOL(1)
    }

    pub fn list_windows(max_items: usize) -> String {
        set_dpi_awareness();
        let (sw, sh) = screen_size();
        let mut records: Vec<WindowRecord> = Vec::new();
        unsafe {
            let _ = EnumWindows(
                Some(enum_window_proc),
                LPARAM((&mut records as *mut Vec<WindowRecord>) as isize),
            );
        }
        let windows: Vec<Value> = records
            .into_iter()
            .take(max_items)
            .map(|item| {
                json!({
                    "title": item.title,
                    "class": item.class,
                    "rect": item.rect,
                })
            })
            .collect();
        json!({"screen": [sw, sh], "windows": windows}).to_string()
    }

    fn current_name(element: &IUIAutomationElement) -> String {
        unsafe {
            element
                .CurrentName()
                .map(|value| value.to_string())
                .unwrap_or_default()
        }
    }

    fn current_class(element: &IUIAutomationElement) -> String {
        unsafe {
            element
                .CurrentClassName()
                .map(|value| value.to_string())
                .unwrap_or_default()
        }
    }

    fn control_type_name(id: i32) -> &'static str {
        match id {
            value if value == UIA_ButtonControlTypeId.0 => "Button",
            value if value == UIA_MenuItemControlTypeId.0 => "MenuItem",
            value if value == UIA_EditControlTypeId.0 => "Edit",
            value if value == UIA_TabItemControlTypeId.0 => "TabItem",
            value if value == UIA_CheckBoxControlTypeId.0 => "CheckBox",
            value if value == UIA_ComboBoxControlTypeId.0 => "ComboBox",
            value if value == UIA_ListItemControlTypeId.0 => "ListItem",
            _ => "Unknown",
        }
    }

    fn find_window_by_keyword(
        automation: &IUIAutomation,
        keyword: &str,
    ) -> windows::core::Result<Option<IUIAutomationElement>> {
        unsafe {
            let root = automation.GetRootElement()?;
            let true_condition = automation.CreateTrueCondition()?;
            let children = root.FindAll(TreeScope_Children, &true_condition)?;
            let count = children.Length()?;
            let lowered = keyword.to_lowercase();
            for index in 0..count {
                let Ok(element) = children.GetElement(index) else {
                    continue;
                };
                let name = current_name(&element);
                let class = current_class(&element);
                if name.to_lowercase().contains(&lowered)
                    || class.to_lowercase().contains(&lowered)
                {
                    return Ok(Some(element));
                }
            }
            Ok(None)
        }
    }

    fn top_ancestor(
        automation: &IUIAutomation,
    ) -> windows::core::Result<Option<IUIAutomationElement>> {
        unsafe {
            let root = automation.GetRootElement()?;
            let Ok(focused) = automation.GetFocusedElement() else {
                return Ok(None);
            };
            let walker = automation.ControlViewWalker()?;
            let mut current = focused;
            loop {
                let parent = walker.GetParentElement(&current);
                match parent {
                    Ok(parent_element) => {
                        if automation.CompareElements(&parent_element, &root)?.as_bool() {
                            return Ok(Some(current));
                        }
                        current = parent_element;
                    }
                    Err(_) => return Ok(Some(current)),
                }
            }
        }
    }

    fn build_control_condition(
        automation: &IUIAutomation,
    ) -> windows::core::Result<IUIAutomationCondition> {
        let mut conditions: Vec<Option<IUIAutomationCondition>> = Vec::new();
        for control_type in [
            UIA_ButtonControlTypeId,
            UIA_MenuItemControlTypeId,
            UIA_EditControlTypeId,
            UIA_TabItemControlTypeId,
            UIA_CheckBoxControlTypeId,
            UIA_ComboBoxControlTypeId,
            UIA_ListItemControlTypeId,
        ] {
            unsafe {
                conditions.push(Some(automation.CreatePropertyCondition(
                    UIA_ControlTypePropertyId,
                    &windows::core::VARIANT::from(control_type.0),
                )?));
            }
        }
        unsafe { automation.CreateOrConditionFromNativeArray(&conditions) }
    }

    fn normalize_coord(value: f64) -> f64 {
        (value * 10000.0).round() / 10000.0
    }

    pub fn inspect(options: &RadarOptions) -> String {
        set_dpi_awareness();
        let (sw, sh) = screen_size();
        let initialized = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) };
        if initialized.is_err() && initialized != windows::Win32::Foundation::RPC_E_CHANGED_MODE {
            return json!({
                "ok": false,
                "error": format!("COM 初始化失败：{}", initialized.message()),
                "screen": [sw, sh],
                "controls": []
            })
            .to_string();
        }
        let should_uninitialize = initialized.is_ok();
        let result = (|| -> windows::core::Result<Value> {
            let automation: IUIAutomation = unsafe {
                CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER)?
            };
            let target = if options.window.is_empty() {
                top_ancestor(&automation)?
            } else {
                find_window_by_keyword(&automation, &options.window)?
            };
            let Some(target_element) = target else {
                return Ok(json!({
                    "ok": false,
                    "error": "未找到匹配的目标窗口",
                    "screen": [sw, sh],
                    "controls": []
                }));
            };
            let title = current_name(&target_element);
            let condition = build_control_condition(&automation)?;
            let elements = unsafe { target_element.FindAll(TreeScope_Descendants, &condition)? };
            let total = unsafe { elements.Length()? };
            let lowered_query = options.query.to_lowercase();
            let mut seen: HashSet<(String, String, i64, i64)> = HashSet::new();
            let mut controls: Vec<Value> = Vec::new();
            for index in 0..total {
                if controls.len() >= options.max_items {
                    break;
                }
                let Ok(element) = (unsafe { elements.GetElement(index) }) else {
                    continue;
                };
                let is_offscreen = unsafe { element.CurrentIsOffscreen() }
                    .map(|value| value.as_bool())
                    .unwrap_or(true);
                if is_offscreen {
                    continue;
                }
                let name = current_name(&element);
                if name.is_empty() {
                    continue;
                }
                if !lowered_query.is_empty() && !name.to_lowercase().contains(&lowered_query) {
                    continue;
                }
                let Ok(rect) = (unsafe { element.CurrentBoundingRectangle() }) else {
                    continue;
                };
                let width = (rect.right - rect.left) as f64;
                let height = (rect.bottom - rect.top) as f64;
                if width <= 2.0 || height <= 2.0 {
                    continue;
                }
                let center_x = (rect.left as f64 + width / 2.0) / sw as f64;
                let center_y = (rect.top as f64 + height / 2.0) / sh as f64;
                let x = normalize_coord(center_x);
                let y = normalize_coord(center_y);
                if !(0.0..=1.0).contains(&x) || !(0.0..=1.0).contains(&y) {
                    continue;
                }
                let control_type = unsafe { element.CurrentControlType() }
                    .map(|value| control_type_name(value.0))
                    .unwrap_or("Unknown");
                let key = (
                    control_type.to_string(),
                    name.clone(),
                    (x * 10000.0).round() as i64,
                    (y * 10000.0).round() as i64,
                );
                if !seen.insert(key) {
                    continue;
                }
                controls.push(json!({
                    "type": control_type,
                    "name": name,
                    "x": x,
                    "y": y,
                    "rect": [
                        rect.left as i64,
                        rect.top as i64,
                        (rect.right - rect.left) as i64,
                        (rect.bottom - rect.top) as i64
                    ]
                }));
            }
            let count = controls.len();
            Ok(json!({
                "ok": true,
                "window": title,
                "screen": [sw, sh],
                "count": count,
                "controls": controls
            }))
        })();
        if should_uninitialize {
            unsafe {
                CoUninitialize();
            }
        }
        match result {
            Ok(value) => value.to_string(),
            Err(error) => json!({
                "ok": false,
                "error": format!("UIA 查询失败：{}", error),
                "screen": [sw, sh],
                "controls": []
            })
            .to_string(),
        }
    }
}

#[cfg(windows)]
use platform::{inspect, list_windows};

#[cfg(windows)]
fn run_platform(options: &RadarOptions) -> String {
    if options.list_windows {
        list_windows(options.max_items)
    } else {
        inspect(options)
    }
}

pub fn run_cli(args: &[String]) -> Result<i32, String> {
    let options = parse_args(args)?;
    let output = run_platform(&options);
    println!("{}", output);
    Ok(0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::Value;

    #[test]
    fn parses_compatible_flag_spellings() {
        let options = parse_args(&[
            "-ListWindows".to_string(),
            "-WindowTitle".to_string(),
            "Demo".to_string(),
            "-Query".to_string(),
            "OK".to_string(),
            "-MaxItems".to_string(),
            "7".to_string(),
        ])
        .expect("parse");
        assert!(options.list_windows);
        assert_eq!(options.window, "Demo");
        assert_eq!(options.query, "OK");
        assert_eq!(options.max_items, 7);
    }

    #[cfg(windows)]
    #[test]
    fn list_windows_returns_valid_screen_and_json() {
        let options = RadarOptions {
            list_windows: true,
            max_items: 5,
            ..RadarOptions::default()
        };
        let output = run_platform(&options);
        let parsed: Value = serde_json::from_str(&output).expect("valid json");
        let screen = parsed["screen"].as_array().expect("screen array");
        assert_eq!(screen.len(), 2);
        assert!(screen[0].as_i64().unwrap_or(0) > 0);
        assert!(screen[1].as_i64().unwrap_or(0) > 0);
        assert!(parsed["windows"].is_array());
    }
}
