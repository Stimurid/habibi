param([string]$RequestFile='', [string]$OutputFile='')
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.Encoding]::UTF8
if($RequestFile){$q=Get-Content -Raw -Encoding UTF8 -LiteralPath $RequestFile | ConvertFrom-Json}
else{$q=[Console]::In.ReadToEnd() | ConvertFrom-Json}
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes
Add-Type @'
using System;
using System.Runtime.InteropServices;
public class DesktopCU {
 [DllImport("user32.dll")] public static extern int GetWindowLong(IntPtr h,int index);
 [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern IntPtr SendMessageTimeout(IntPtr h,uint msg,IntPtr wp,string text,uint flags,uint timeout,out IntPtr result);
 [DllImport("user32.dll",CharSet=CharSet.Unicode)] static extern int GetClassName(IntPtr h,System.Text.StringBuilder text,int count);
 [DllImport("user32.dll",CharSet=CharSet.Unicode,EntryPoint="SendMessageTimeoutW")] static extern IntPtr Read(IntPtr h,uint msg,IntPtr wp,System.Text.StringBuilder text,uint flags,uint timeout,out IntPtr result);
 public static bool NativeEdit(IntPtr h,IntPtr root){
   var name=new System.Text.StringBuilder(256);
   GetClassName(h,name,256);
   return h!=IntPtr.Zero && GetAncestor(h,2)==root && (GetWindowLong(h,-16)&0x820)==0 &&
     (name.ToString()=="Edit" || name.ToString().StartsWith("WindowsForms10.EDIT."));
 }
 public static bool Matches(IntPtr h,string value){
   IntPtr result;
   var text=new System.Text.StringBuilder(value.Length+2);
   return Read(h,13,(IntPtr)text.Capacity,text,2,1500,out result)!=IntPtr.Zero && text.ToString()==value;
 }
 [StructLayout(LayoutKind.Sequential)] public struct Rect {public int Left,Top,Right,Bottom;}
 [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr h,out Rect r);
 [DllImport("user32.dll")] static extern bool SetWindowPos(IntPtr h,IntPtr after,int x,int y,int w,int height,uint flags);
 [DllImport("user32.dll")] static extern bool IsIconic(IntPtr h);
 [DllImport("user32.dll")] static extern bool IsZoomed(IntPtr h);
 public static int[] Bounds(IntPtr h){
   Rect r;
   if(!GetWindowRect(h,out r)) throw new InvalidOperationException("window unavailable");
   return new int[]{r.Left,r.Top,r.Right-r.Left,r.Bottom-r.Top};
 }
 public static bool Place(IntPtr h,int x,int y,int w,int height){
   if(IsIconic(h)||IsZoomed(h)||w<1||height<1||w>32768||height>32768) return false;
   // NOSENDCHANGING | NOOWNERZORDER | NOACTIVATE | NOZORDER | ASYNCWINDOWPOS
   return SetWindowPos(h,IntPtr.Zero,x,y,w,height,0x4614);
 }
 delegate void ForegroundEvent(IntPtr hook,uint ev,IntPtr hwnd,int obj,int child,uint thread,uint time);
 [DllImport("user32.dll")] static extern IntPtr SetWinEventHook(uint first,uint last,IntPtr module,ForegroundEvent callback,uint pid,uint thread,uint flags);
 [DllImport("user32.dll")] static extern bool UnhookWinEvent(IntPtr hook);
 [DllImport("user32.dll")] static extern bool PeekMessage(IntPtr msg,IntPtr hwnd,uint min,uint max,uint remove);
 static int changes;
 public static long Target;
 public static uint TargetPid;
 public static bool TargetSeen, RelatedSeen;
 public static void Observe(IntPtr hwnd){
   if(hwnd==IntPtr.Zero || Target==0)return;
   if(hwnd.ToInt64()==Target)TargetSeen=true;
   else {
     uint pid;
     GetWindowThreadProcessId(hwnd,out pid);
     if(pid==TargetPid)RelatedSeen=true;
   }
 }
 static readonly ForegroundEvent listener=delegate(IntPtr hook,uint ev,IntPtr hwnd,int obj,int child,uint thread,uint time){
    changes++; Observe(hwnd);
 };
 static IntPtr subscription;
 public static void Watch(){
   subscription=SetWinEventHook(3,3,IntPtr.Zero,listener,0,0,0);
   if(subscription==IntPtr.Zero) throw new InvalidOperationException("foreground monitor unavailable");
 }
 public static int Finish(){
   IntPtr msg=Marshal.AllocHGlobal(128);
   try {
     for(int i=0;i<100 && PeekMessage(msg,IntPtr.Zero,0,0,1);i++){}
     return changes;
   } finally {UnhookWinEvent(subscription);Marshal.FreeHGlobal(msg);}
 }
 [DllImport("kernel32.dll")] static extern uint GetCurrentThreadId();
 [DllImport("user32.dll")] static extern IntPtr GetThreadDesktop(uint id);
 [DllImport("user32.dll",CharSet=CharSet.Unicode)] static extern bool GetUserObjectInformation(IntPtr h,int i,System.Text.StringBuilder name,int len,out int used);
 public static string DesktopName(uint thread){
   var name=new System.Text.StringBuilder(256);int n;
   if(!GetUserObjectInformation(GetThreadDesktop(thread),2,name,512,out n))throw new InvalidOperationException("desktop unavailable");
   return name.ToString();
 }
 public static bool Isolated(IntPtr h,string name){
   uint pid;
   return name.StartsWith("CU_") && DesktopName(GetCurrentThreadId())==name && DesktopName(GetWindowThreadProcessId(h,out pid))==name;
 }
 public delegate bool Each(IntPtr h, IntPtr data);
 [DllImport("user32.dll")] static extern bool EnumWindows(Each callback, IntPtr data);
 [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
 [DllImport("user32.dll")] static extern IntPtr GetAncestor(IntPtr h, uint flag);
 public static uint Owner(IntPtr h) {
   uint pid;
   if (GetAncestor(h,2)!=h || !IsWindowVisible(h)) return 0;
   GetWindowThreadProcessId(h,out pid);
   return pid;
 }
 public static IntPtr[] Windows() {
   var handles=new System.Collections.Generic.List<IntPtr>();
   EnumWindows(delegate(IntPtr h,IntPtr data){if(IsWindowVisible(h)) handles.Add(h);return true;},IntPtr.Zero);
   return handles.ToArray();
 }
 [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
 [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
}
'@
[DesktopCU]::Target=[long]$q.hwnd
[DesktopCU]::TargetPid=[uint32]$q.pid
[DesktopCU]::Watch()
$before=[DesktopCU]::GetForegroundWindow()
$ae=[Windows.Automation.AutomationElement]
$walker=[Windows.Automation.TreeWalker]::ControlViewWalker
function Visit($node,$level){
 if($level -gt 12 -or $rows.Count -ge 250){return}
 $c=$node.Current
 if($c.IsPassword){return}
 $key=$node.GetRuntimeId() -join '.'
 $row=@{key=$key;id=$c.AutomationId;role=$c.ControlType.ProgrammaticName;enabled=$c.IsEnabled}
 if([DesktopCU]::NativeEdit([IntPtr]$c.NativeWindowHandle,$handle)){$row.native_edit=$true}
 if($q.labels){$row.name=$c.Name}
 $row.framework=$c.FrameworkId
 $row.class=$c.ClassName
 if($isolated -or $c.FrameworkId -eq 'WPF'){$row.patterns=@($node.GetSupportedPatterns() | ForEach-Object {$_.ProgrammaticName})}
 $rows.Add($row)
 if($key -eq $q.key){$hits.Add($node)}
 $child=$walker.GetFirstChild($node)
 while($child -and $rows.Count -lt 250){
   Visit $child ($level+1)
   $child=$walker.GetNextSibling($child)
 }
}
function RunDesktop {
 if($q.op -eq 'windows'){
   $procs=@{}
   foreach($p in Get-Process){$procs[$p.Id]=$p}
   $list=foreach($h in [DesktopCU]::Windows()){
     $p=$procs[[int][DesktopCU]::Owner($h)]
     if($p -and (!$q.app -or $p.ProcessName -eq $q.app)){
       if($q.title -and $ae::FromHandle($h).Current.Name -cne $q.title){continue}
       @{app=$p.ProcessName;pid=$p.Id;hwnd=$h.ToInt64()}
     }
   }
   return @{ok=$true;windows=@($list)}
 }
 $handle=[IntPtr][long]$q.hwnd
 $proc=Get-Process -Id $q.pid
 if(!$q.app -or $proc.ProcessName -ne $q.app -or [DesktopCU]::Owner($handle) -ne $q.pid){throw 'stale window'}
 $isolated=$RequestFile -and [DesktopCU]::Isolated($handle,[string]$q.session)
 if($RequestFile -and !$isolated){throw 'desktop mismatch'}
 if($q.op -eq 'bounds'){return @{ok=$true;bounds=[DesktopCU]::Bounds($handle)}}
 if($q.op -eq 'place'){
   $initial=[DesktopCU]::Bounds($handle)
   if(($initial -join ',') -ne ($q.previous -join ',')){throw 'bounds changed'}
   if($q.bounds.Count -ne 4 -or $before -eq $handle -or [DesktopCU]::GetForegroundWindow() -ne $before){throw 'invalid bounds or busy desktop'}
   $b=[int[]]$q.bounds
   if(![DesktopCU]::Place($handle,$b[0],$b[1],$b[2],$b[3])){throw 'placement refused'}
   for($i=0;$i -lt 15;$i++){
     Start-Sleep -Milliseconds 50
     $actual=[DesktopCU]::Bounds($handle)
     if(($actual -join ',') -eq ($b -join ',')){break}
   }
   return @{ok=(($actual -join ',') -eq ($b -join ','));previous=$initial;bounds=$actual}
 }
 $root=$ae::FromHandle($handle)
 if($root.Current.ProcessId -ne $q.pid){throw 'pid mismatch'}
 $rows=[Collections.Generic.List[object]]::new()
 $hits=[Collections.Generic.List[object]]::new()
 Visit $root 0
 $safe=([DesktopCU]::GetWindowLong($handle,-20) -band 0x08000000) -ne 0
 if($q.op -eq 'inspect'){return @{ok=$true;elements=$rows;limit=250;noactivate=$safe}}

 if($hits.Count -ne 1){throw 'missing or ambiguous key'}
 $el=$hits[0]
 if(!$el.Current.IsEnabled -or $el.Current.ProcessId -ne $q.pid -or $el.Current.IsPassword){throw 'invalid control'}
 if([DesktopCU]::GetForegroundWindow() -ne $before -or (!$isolated -and $before -eq $handle)){throw 'busy desktop'}
 if(!$isolated -and ($q.op -ne 'set' -or ![DesktopCU]::NativeEdit([IntPtr]$el.Current.NativeWindowHandle,$handle))){
   $q | Add-Member -Force NoteProperty before $before.ToInt64()
   $env:PYTHONUTF8='1'
   $OutputEncoding=[Text.UTF8Encoding]::new($false)
   $raw=$q | ConvertTo-Json -Compress | & "$env:LOCALAPPDATA\Programs\Python\Python314\python.exe" "$PSScriptRoot\background.py"
   if($LASTEXITCODE -or !$raw){throw 'background worker failed'}
   $reply=@{}
   ($raw | ConvertFrom-Json).PSObject.Properties | ForEach-Object {$reply[$_.Name]=$_.Value}
   return $reply
 }
 switch($q.op){
  'scroll' {
   if($null -eq $q.value -or [double]$q.value -lt 0 -or [double]$q.value -gt 100){throw 'vertical percent required'}
   $pat=$el.GetCurrentPattern([Windows.Automation.ScrollPattern]::Pattern)
   $prev=$pat.Current.VerticalScrollPercent
   $pat.SetScrollPercent(-1,[double]$q.value)
   Start-Sleep -Milliseconds 100
   $actual=$pat.Current.VerticalScrollPercent
   return @{ok=([Math]::Abs($actual-[double]$q.value) -lt 1);previous=$prev;actual=$actual}
  }
  'set' {
   $edit=[IntPtr]$el.Current.NativeWindowHandle
   if(![DesktopCU]::NativeEdit($edit,$handle)){
     if(!$isolated){throw 'use isolated session for UIA value'}
     $pat=$el.GetCurrentPattern([Windows.Automation.ValuePattern]::Pattern)
     if($pat.Current.IsReadOnly){throw 'read only'}
     $pat.SetValue([string]$q.value)
     Start-Sleep -Milliseconds 100
     return @{ok=($pat.Current.Value -ceq $q.value);checked='isolated UIA value'}
   }
   if([DesktopCU]::Owner($handle) -ne $q.pid -or [DesktopCU]::GetForegroundWindow() -ne $before){throw 'target changed'}
   $result=[IntPtr]::Zero
   if(![DesktopCU]::SendMessageTimeout($edit,12,[IntPtr]::Zero,[string]$q.value,2,1500,[ref]$result).ToInt64()){throw 'write timeout'}
   return @{ok=[DesktopCU]::Matches($edit,[string]$q.value);checked='value'}
  }
  'expand' {
   if(!$isolated){throw 'isolated session required'}
   $pat=$el.GetCurrentPattern([Windows.Automation.ExpandCollapsePattern]::Pattern)
   if($q.value -eq 'Expanded'){$pat.Expand()}elseif($q.value -eq 'Collapsed'){$pat.Collapse()}else{throw 'expected Expanded or Collapsed'}
   return @{ok=($pat.Current.ExpandCollapseState.ToString() -eq $q.value);checked='expand'}
  }
  'range' {
   if($null -eq $q.value){throw 'number required'}
   $pat=$el.GetCurrentPattern([Windows.Automation.RangeValuePattern]::Pattern)
   $pat.SetValue([double]$q.value)
   return @{ok=($pat.Current.Value -eq [double]$q.value);checked='range'}
  }
  'toggle' {
   $pat=$el.GetCurrentPattern([Windows.Automation.TogglePattern]::Pattern)
   if($q.value -notin @('On','Off')){throw 'expected On or Off'}
   if($pat.Current.ToggleState.ToString() -ne $q.value){$pat.Toggle()}
   return @{ok=($pat.Current.ToggleState.ToString() -eq $q.value);checked='toggle'}
  }
  'invoke' {
   if(!$q.expect_id){throw 'expected new automation id required'}
   $test=[Windows.Automation.PropertyCondition]::new($ae::AutomationIdProperty,[string]$q.expect_id)
   $scope=[Windows.Automation.TreeScope]::Descendants
   if($root.FindFirst($scope,$test)){throw 'already present'}
   $el.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke()
   for($i=0;$i -lt 15;$i++){
    Start-Sleep -Milliseconds 100
    if($root.FindFirst($scope,$test)){return @{ok=$true;checked='appeared'}}
   }
   return @{ok=$false;error='outcome unknown'}
  }
  default {throw 'unknown operation'}
 }
}
try {$result=RunDesktop} catch {$result=@{ok=$false;error=$_.Exception.Message}}
$result.foreground_events=[DesktopCU]::Finish()
$after=[DesktopCU]::GetForegroundWindow()
if($after -ne $before){[DesktopCU]::Observe($after)}
$result.focus_unchanged=($result.foreground_events -eq 0 -and $after -eq $before)
$result.focus_event=if($RequestFile){'isolated'}elseif([DesktopCU]::TargetSeen){'target_activated'}elseif([DesktopCU]::RelatedSeen){'same_process'}elseif(!$result.focus_unchanged){'external_change'}else{'unchanged'}
if($RequestFile){
 $result.isolated_focus_unchanged=$result.focus_unchanged
 $result.Remove('focus_unchanged')
}elseif([DesktopCU]::TargetSeen){
 $result.operation_ok=$result.ok
 $result.ok=$false
 $result.retry_safe=$false
}
$json=$result | ConvertTo-Json -Depth 6 -Compress
if($OutputFile){[IO.File]::WriteAllText($OutputFile,$json)}else{$json}
