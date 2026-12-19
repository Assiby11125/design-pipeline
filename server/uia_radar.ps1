param(
  [string]$WindowTitle = "",
  [string]$Query = "",
  [int]$MaxItems = 40,
  [switch]$ListWindows
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class DeskDiveDpiHelper {
    [DllImport("user32.dll")]
    public static extern bool SetProcessDpiAwarenessContext(IntPtr value);
    [DllImport("user32.dll")]
    public static extern int GetSystemMetrics(int nIndex);
}
"@
try { [void][DeskDiveDpiHelper]::SetProcessDpiAwarenessContext([IntPtr](-4)) } catch {}

$screenW = [double][DeskDiveDpiHelper]::GetSystemMetrics(0)
$screenH = [double][DeskDiveDpiHelper]::GetSystemMetrics(1)
if ($screenW -le 0) { $screenW = 1920.0 }
if ($screenH -le 0) { $screenH = 1080.0 }

Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

$root = [System.Windows.Automation.AutomationElement]::RootElement

if ($ListWindows) {
  $wins = $root.FindAll([System.Windows.Automation.TreeScope]::Children, [System.Windows.Automation.Condition]::TrueCondition)
  $result = @()
  foreach ($w in $wins) {
    try {
      $name = $w.Current.Name
      $rect = $w.Current.BoundingRectangle
      if (-not $name -or $rect.Width -le 20 -or $rect.Height -le 20 -or [double]::IsInfinity($rect.X)) { continue }
      $result += [PSCustomObject]@{
        title = $name
        class = $w.Current.ClassName
        rect  = @([int]$rect.X, [int]$rect.Y, [int]$rect.Width, [int]$rect.Height)
      }
      if ($result.Count -ge $MaxItems) { break }
    } catch {}
  }
  [PSCustomObject]@{
    screen  = @([int]$screenW, [int]$screenH)
    windows = $result
  } | ConvertTo-Json -Depth 5 -Compress
  exit 0
}

$target = $null
if ($WindowTitle) {
  $wins = $root.FindAll([System.Windows.Automation.TreeScope]::Children, [System.Windows.Automation.Condition]::TrueCondition)
  foreach ($w in $wins) {
    try {
      if (($w.Current.Name -and $w.Current.Name -like "*$WindowTitle*") -or ($w.Current.ClassName -and $w.Current.ClassName -like "*$WindowTitle*")) {
        $target = $w
        break
      }
    } catch {}
  }
} else {
  $focused = [System.Windows.Automation.AutomationElement]::FocusedElement
  $walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
  $cur = $focused
  while ($null -ne $cur) {
    $parent = $walker.GetParent($cur)
    if ($null -eq $parent -or $parent.Equals($root)) {
      $target = $cur
      break
    }
    $cur = $parent
  }
}

if ($null -eq $target) {
  [PSCustomObject]@{
    ok       = $false
    error    = "未找到匹配的目标窗口"
    screen   = @([int]$screenW, [int]$screenH)
    controls = @()
  } | ConvertTo-Json -Depth 4 -Compress
  exit 0
}

$cond = New-Object System.Windows.Automation.OrCondition(
  (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Button)),
  (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::MenuItem)),
  (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Edit)),
  (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::TabItem)),
  (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::CheckBox)),
  (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::ComboBox)),
  (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::ListItem))
)

$controls = @()
$seen = @{}
$els = $target.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
foreach ($e in $els) {
  try {
    if ($e.Current.IsOffscreen) { continue }
    $name = $e.Current.Name
    if (-not $name) { continue }
    if ($Query -and ($name -notlike "*$Query*")) { continue }
    $r = $e.Current.BoundingRectangle
    if ($r.Width -le 2 -or $r.Height -le 2 -or [double]::IsInfinity($r.X) -or [double]::IsInfinity($r.Y)) { continue }
    $cx = [Math]::Round(($r.X + $r.Width / 2.0) / $screenW, 4)
    $cy = [Math]::Round(($r.Y + $r.Height / 2.0) / $screenH, 4)
    if ($cx -lt 0 -or $cx -gt 1 -or $cy -lt 0 -or $cy -gt 1) { continue }
    $type = $e.Current.ControlType.ProgrammaticName.Replace('ControlType.', '')
    $key = "$type|$name|$cx|$cy"
    if ($seen.ContainsKey($key)) { continue }
    $seen[$key] = $true
    $controls += [PSCustomObject]@{
      type = $type
      name = $name
      x    = $cx
      y    = $cy
      rect = @([int]$r.X, [int]$r.Y, [int]$r.Width, [int]$r.Height)
    }
    if ($controls.Count -ge $MaxItems) { break }
  } catch {}
}

[PSCustomObject]@{
  ok       = $true
  window   = $target.Current.Name
  screen   = @([int]$screenW, [int]$screenH)
  count    = $controls.Count
  controls = $controls
} | ConvertTo-Json -Depth 5 -Compress
