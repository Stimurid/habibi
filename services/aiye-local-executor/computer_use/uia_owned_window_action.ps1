param(
    [Parameter(Mandatory = $true)][string]$Capability,
    [ValidateSet('action', 'cross_pid', 'invalid_hwnd')][string]$TestCase = 'action',
    [switch]$WindowHost
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationFramework
Add-Type -AssemblyName PresentationCore
Add-Type -AssemblyName WindowsBase
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

if ($WindowHost) {
    $window = [System.Windows.Window]::new()
    $window.Title = 'Disposable owned WPF UIA probe'
    $window.Name = 'OwnedWpfActionProbe'
    $window.Width = 1
    $window.Height = 1
    $window.Left = -32000
    $window.Top = -32000
    $window.ShowActivated = $false
    Add-Type @'
using System;
using System.Runtime.InteropServices;
public class OwnedBackground {
 [DllImport("user32.dll")] static extern int GetWindowLong(IntPtr h,int i);
 [DllImport("user32.dll")] static extern int SetWindowLong(IntPtr h,int i,int v);
 public static void Guard(IntPtr h){
   SetWindowLong(h,-20,GetWindowLong(h,-20)|0x08000000);
   if((GetWindowLong(h,-20)&0x08000000)==0) throw new InvalidOperationException();
 }
}
'@
    $window.Add_SourceInitialized({
        [OwnedBackground]::Guard(([System.Windows.Interop.WindowInteropHelper]::new($window)).Handle)
    })
    $window.ShowInTaskbar = $false
    $window.WindowStyle = [System.Windows.WindowStyle]::ToolWindow
    $panel = [System.Windows.Controls.StackPanel]::new()
    $status = [System.Windows.Controls.TextBlock]::new()
    $status.Text = 'not-invoked'
    [System.Windows.Automation.AutomationProperties]::SetAutomationId($status, 'ProbeStatus')
    $button = [System.Windows.Controls.Button]::new()
    $button.Content = 'Invoke owned action'
    [System.Windows.Automation.AutomationProperties]::SetAutomationId($button, 'ProbeInvokeButton')
    $input = [System.Windows.Controls.TextBox]::new()
    $input.Text = 'before-value'
    [System.Windows.Automation.AutomationProperties]::SetAutomationId($input, 'ProbeValueInput')
    $button.Add_Click({ $status.Text = 'invoked-by-uia' })
    [void]$panel.Children.Add($status)
    [void]$panel.Children.Add($button)
    [void]$panel.Children.Add($input)
    $window.Content = $panel
    $timer = [System.Windows.Threading.DispatcherTimer]::new()
    $timer.Interval = [TimeSpan]::FromSeconds(8)
    $timer.Add_Tick({ $timer.Stop(); $window.Close() })
    $window.Add_ContentRendered({
        $handle = ([System.Windows.Interop.WindowInteropHelper]::new($window)).Handle.ToInt64()
        [Console]::Out.WriteLine(('READY {0} {1} {2}' -f [System.Diagnostics.Process]::GetCurrentProcess().Id, $handle, $Capability))
        [Console]::Out.Flush()
        $timer.Start()
    })
    [void]$window.ShowDialog()
    exit 0
}

$targetProcess = $null
$pidValue = $null
$handleValue = $null
$started = [System.Diagnostics.Stopwatch]::StartNew()
try {
    if ([string]::IsNullOrWhiteSpace($Capability)) { throw 'CAPABILITY_REQUIRED' }
    $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
    $startInfo.FileName = 'powershell.exe'
    $startInfo.Arguments = '-NoLogo -NoProfile -NonInteractive -STA -ExecutionPolicy Bypass -File "' + $PSCommandPath + '" -Capability ' + $Capability + ' -TestCase action -WindowHost'
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $true
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $targetProcess = [System.Diagnostics.Process]::Start($startInfo)
    $readyLine = $targetProcess.StandardOutput.ReadLine()
    if ($readyLine -notmatch '^READY (\d+) (\d+) ([a-f0-9]+)$') { throw 'OWNED_WINDOW_START_FAILED' }
    $pidValue = [int]$Matches[1]
    $handleValue = [long]$Matches[2]
    if ($Matches[3] -ne $Capability -or $targetProcess.Id -ne $pidValue) { throw 'CAPABILITY_TARGET_MISMATCH' }
    $requestedPid = $pidValue
    $requestedHandle = $handleValue
    if ($TestCase -eq 'cross_pid') { $requestedPid++ }
    if ($TestCase -eq 'invalid_hwnd') { $requestedHandle = 0 }
    # Exact PID/HWND authorization occurs before UIA sees a handle.
    if ($requestedPid -ne $pidValue) { throw 'FORBIDDEN_CROSS_PID' }
    if ($requestedHandle -ne $handleValue -or $requestedHandle -le 0) { throw 'FORBIDDEN_INVALID_HWND' }
    $root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]::new($handleValue))
    if ($null -eq $root) { throw 'UIA_FROM_HANDLE_FAILED' }
    if ($root.Current.ProcessId -ne $pidValue) { throw 'UIA_ROOT_PROCESS_MISMATCH' }
    if ($root.Current.NativeWindowHandle -ne $handleValue) { throw 'UIA_ROOT_HWND_MISMATCH' }
    function Find-Owned([string]$automationId) {
        $condition = [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::AutomationIdProperty, $automationId)
        $element = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $condition)
        if ($null -eq $element) { throw ('OWNED_CONTROL_MISSING:' + $automationId) }
        if ($element.Current.ProcessId -ne $pidValue) { throw 'UIA_ELEMENT_PROCESS_MISMATCH' }
        return $element
    }
    $statusElement = Find-Owned 'ProbeStatus'
    $buttonElement = Find-Owned 'ProbeInvokeButton'
    $inputElement = Find-Owned 'ProbeValueInput'
    try { $invokeObject = $buttonElement.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern) }
    catch { throw ('INVOKE_PATTERN_MISSING:' + $_.Exception.Message) }
    ([System.Windows.Automation.InvokePattern]$invokeObject).Invoke()
    try { $valueObject = $inputElement.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern) }
    catch { throw ('VALUE_PATTERN_MISSING:' + $_.Exception.Message) }
    $writtenValue = 'written-' + $Capability.Substring(0, 12)
    ([System.Windows.Automation.ValuePattern]$valueObject).SetValue($writtenValue)
    $deadline = [DateTime]::UtcNow.AddSeconds(2)
    do {
        Start-Sleep -Milliseconds 25
        $observedState = $statusElement.GetCurrentPropertyValue([System.Windows.Automation.AutomationElement]::NameProperty)
        $observedValue = ([System.Windows.Automation.ValuePattern]$inputElement.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)).Current.Value
        # WPF can transiently expose a prefixed character while the TextBox
        # provider settles. Reassert the exact requested value; never trim
        # or accept a different readback as successful.
        if ($observedValue -cne $writtenValue -and [DateTime]::UtcNow -lt $deadline) {
            ([System.Windows.Automation.ValuePattern]$valueObject).SetValue($writtenValue)
        }
    } while (($observedState -ne 'invoked-by-uia' -or $observedValue -cne $writtenValue) -and [DateTime]::UtcNow -lt $deadline)
    $started.Stop()
    [ordered]@{
        status = if ($observedState -eq 'invoked-by-uia' -and $observedValue -eq $writtenValue) { 'SUCCEEDED' } else { 'FAILED' }
        provenance = 'real_windows_uia_action'; synthetic = $false; capability_receipt = $Capability
        process_id = $pidValue; window_handle = $handleValue
        root_process_id = $root.Current.ProcessId; root_window_handle = $root.Current.NativeWindowHandle
        descendants_process_verified = $true; wpf_fixture = $true; show_without_activation = $true
        invoke = [ordered]@{ pattern = 'InvokePattern'; before = 'not-invoked'; observed = $observedState; verified = ($observedState -eq 'invoked-by-uia') }
        value = [ordered]@{ pattern = 'ValuePattern'; written = $writtenValue; observed = $observedValue; verified = ($observedValue -eq $writtenValue) }
        latency_ms = [Math]::Round($started.Elapsed.TotalMilliseconds, 3)
        safety = [ordered]@{ scope = 'exact_owned_hwnd_and_pid'; desktop_root = $false; screenshots = $false; mouse_keyboard_focus = $false; user_window_activation = $false }
    } | ConvertTo-Json -Depth 7 -Compress
}
catch {
    $message = $_.Exception.Message
    [ordered]@{
        status = if ($message.StartsWith('FORBIDDEN_')) { 'FORBIDDEN' } else { 'BLOCKED' }
        provenance = 'real_windows_uia_action'; synthetic = $false; capability_receipt = $Capability
        process_id = if ($null -ne $pidValue) { $pidValue } else { [System.Diagnostics.Process]::GetCurrentProcess().Id }
        window_handle = if ($null -ne $handleValue) { $handleValue } else { 0 }
        error = [ordered]@{ code = $message }
    } | ConvertTo-Json -Depth 5 -Compress
    exit 2
}
finally {
    if ($null -ne $targetProcess) {
        if (-not $targetProcess.HasExited) { $targetProcess.Kill() }
        [void]$targetProcess.WaitForExit(3000)
        $targetProcess.Dispose()
    }
}

