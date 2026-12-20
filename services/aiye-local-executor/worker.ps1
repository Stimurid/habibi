param([Parameter(Mandatory=$true)][string]$ConfigBase64)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new()
chcp 65001 | Out-Null
$cfg = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($ConfigBase64)) | ConvertFrom-Json
$job = [string]$cfg.job_dir
$out = Join-Path $job 'stdout.log'; $err = Join-Path $job 'stderr.log'
$status = Join-Path $job 'status.json'; $pidFile = Join-Path $job 'pid'
$env:PATH = "$env:APPDATA\npm;$env:PATH"
foreach($p in $cfg.env.PSObject.Properties){ [Environment]::SetEnvironmentVariable($p.Name,[string]$p.Value,'Process') }
function Save-State($state,$code,$reason,$childPid){
  @{state=$state;exit_code=$code;reason=$reason;pid=$childPid;at=[DateTime]::UtcNow.ToString('o')} |
    ConvertTo-Json -Compress | Set-Content -LiteralPath $status -Encoding utf8
}
try {
  $psi = [Diagnostics.ProcessStartInfo]::new()
  $psi.FileName = [string]$cfg.argv[0]; $psi.UseShellExecute = $false
  $psi.RedirectStandardOutput = $true; $psi.RedirectStandardError = $true
  $psi.RedirectStandardInput = [bool]$cfg.stdin_prompt
  $psi.WorkingDirectory = $job
  foreach($a in @($cfg.argv | Select-Object -Skip 1)){ [void]$psi.ArgumentList.Add([string]$a) }
  New-Item -ItemType File -Force -LiteralPath $out | Out-Null
  New-Item -ItemType File -Force -LiteralPath $err | Out-Null
  $p = [Diagnostics.Process]::new(); $p.StartInfo = $psi
  $p.add_OutputDataReceived({ param($sender,$e) if($null -ne $e.Data){ Add-Content -LiteralPath $out -Value $e.Data -Encoding utf8 } })
  $p.add_ErrorDataReceived({ param($sender,$e) if($null -ne $e.Data){ Add-Content -LiteralPath $err -Value $e.Data -Encoding utf8 } })
  [void]$p.Start(); $p.BeginOutputReadLine(); $p.BeginErrorReadLine()
  $p.Id | Set-Content -LiteralPath $pidFile -Encoding ascii
  if($cfg.stdin_prompt){ $p.StandardInput.Write((Get-Content -Raw -LiteralPath (Join-Path $job 'prompt.txt'))); $p.StandardInput.Close() }
  $deadline = [DateTime]::UtcNow.AddSeconds([int]$cfg.max_seconds)
  while(-not $p.HasExited){
    if(Test-Path -LiteralPath (Join-Path $job 'cancel.request')){ taskkill /PID $p.Id /T /F | Out-Null; Save-State 'CANCELLED' $null 'cancellation requested' $p.Id; break }
    if([DateTime]::UtcNow -ge $deadline){ taskkill /PID $p.Id /T /F | Out-Null; Save-State 'TIMED_OUT' $null 'wall-clock limit reached' $p.Id; break }
    Start-Sleep -Milliseconds 500
  }
  $p.WaitForExit()
  if(-not (Test-Path -LiteralPath $status)){
    $code=$p.ExitCode; Save-State $(if($code -eq 0){'SUCCEEDED'}else{'FAILED'}) $code $(if($code -eq 0){'exit=0'}else{'agent exited nonzero'}) $p.Id
  }
} catch {
  $_ | Out-String | Set-Content -LiteralPath $err -Encoding utf8
  Save-State 'FAILED' $null ("worker error: " + $_.Exception.Message) $null
}
