param()
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
# Protect the owner's foreground focus: Form.Show alone can activate a window.
Add-Type -ReferencedAssemblies 'System.Windows.Forms' -TypeDefinition @'
using System.Windows.Forms;
public sealed class OwnedReadOnlyProbeForm : Form {
    protected override bool ShowWithoutActivation { get { return true; } }
    protected override CreateParams CreateParams {
        get {
            CreateParams p = base.CreateParams;
            p.ExStyle |= 0x08000000; // WS_EX_NOACTIVATE
            return p;
        }
    }
}
'@
$form = $null
$started = [System.Diagnostics.Stopwatch]::StartNew()
try {
    $form = [OwnedReadOnlyProbeForm]::new()
    $form.Text = 'AIYE Owned UIA Probe'
    $form.Name = 'AiyeOwnedProbe'
    $form.Size = [System.Drawing.Size]::new(420, 220)
    $form.ShowInTaskbar = $false
    $panel = [System.Windows.Forms.Panel]::new(); $panel.Name = 'ProbePanel'; $panel.Dock = 'Fill'
    $label = [System.Windows.Forms.Label]::new(); $label.Name = 'ProbeStatusLabel'; $label.Text = 'Owned test process ready'; $label.Location = [System.Drawing.Point]::new(20,20); $label.AutoSize = $true
    $button = [System.Windows.Forms.Button]::new(); $button.Name = 'ProbeReadOnlyButton'; $button.Text = 'Read only target'; $button.Location = [System.Drawing.Point]::new(20,60); $button.Size = [System.Drawing.Size]::new(160,30)
    $text = [System.Windows.Forms.TextBox]::new(); $text.Name = 'ProbeTextBox'; $text.Text = 'owned-probe-value'; $text.Location = [System.Drawing.Point]::new(20,105); $text.Size = [System.Drawing.Size]::new(220,24)
    [void]$panel.Controls.Add($label); [void]$panel.Controls.Add($button); [void]$panel.Controls.Add($text); [void]$form.Controls.Add($panel)
    [void]$form.Handle
    # Show only the disposable process-owned form; do not activate or focus it.
    $form.Show(); [System.Windows.Forms.Application]::DoEvents()
    $pidValue = [System.Diagnostics.Process]::GetCurrentProcess().Id
    $root = [System.Windows.Automation.AutomationElement]::FromHandle($form.Handle)
    if ($null -eq $root) { throw 'UIA_FROM_HANDLE_FAILED' }
    if ($root.Current.ProcessId -ne $pidValue) { throw 'UIA_ROOT_PROCESS_MISMATCH' }
    $nodes = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
    $elements = @()
    for ($i=0; $i -lt $nodes.Count; $i++) {
        $node = $nodes.Item($i)
        if ($node.Current.ProcessId -ne $pidValue) { throw 'UIA_DESCENDANT_PROCESS_MISMATCH' }
        $elements += [ordered]@{name=$node.Current.Name; automation_id=$node.Current.AutomationId; control_type=$node.Current.ControlType.ProgrammaticName; process_id=$node.Current.ProcessId}
    }
    $expected = @('Owned test process ready','Read only target','owned-probe-value')
    $names = @($elements | ForEach-Object { $_.name }); $missing = @($expected | Where-Object { $_ -notin $names }); $started.Stop()
    [ordered]@{status=if($missing.Count -eq 0){'SUCCEEDED'}else{'FAILED'}; provenance='real_windows_uia'; synthetic=$false; process_id=$pidValue; window_handle=$form.Handle.ToInt64(); root_name=$root.Current.Name; root_process_id=$root.Current.ProcessId; hierarchy=[ordered]@{root_control_type=$root.Current.ControlType.ProgrammaticName; descendant_count=$elements.Count; elements=$elements}; expected_names=$expected; missing_names=$missing; latency_ms=[Math]::Round($started.Elapsed.TotalMilliseconds,3); safety=[ordered]@{scope='owned_window_handle_subtree_only'; root_element_enumeration=$false; screenshots=$false; input_events=$false; mouse_or_keyboard=$false; privilege_escalation=$false}} | ConvertTo-Json -Depth 8 -Compress
} catch {
    [ordered]@{status='BLOCKED'; provenance='real_windows_uia'; synthetic=$false; error_code=$_.Exception.Message} | ConvertTo-Json -Compress
    exit 2
} finally { if ($null -ne $form) { $form.Close(); $form.Dispose() } }
