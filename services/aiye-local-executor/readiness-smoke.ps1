param([string[]]$Agents = @('cursor', 'opencode'))
$py = 'C:\Users\<user>\AppData\Local\Programs\Python\Python314\python.exe'
$EX = 'C:\projects\aorus-ecosystem-live\services\aiye-local-executor\executor.py'
$root = 'C:\AI\llm\aiye-executor'
$active = (& $py $EX list | ConvertFrom-Json) | Where-Object { $_.state -in 'QUEUED', 'RUNNING' }
if ($active) { "ABORT: queue busy: $($active.job_id -join ',')"; exit 1 }
& $py $EX stop | Out-Null
$deadline = (Get-Date).AddSeconds(30)
do { Start-Sleep 1; $sv = Get-Content "$root\supervisor.json" -Raw | ConvertFrom-Json } while ($sv.status -ne 'STOPPED' -and (Get-Date) -lt $deadline)
$prompt = "$root\smoke-readiness.txt"
'Reply with exactly the single word READY. Do not read, create or modify any files.' | Set-Content $prompt -Encoding utf8
$ids = foreach ($a in $Agents) {
  (& $py $EX submit --agent $a --mode audit --prompt-file $prompt --max-seconds 240 --max-turns 2 --client CLAUDE-AUDIT --purpose readiness-smoke | ConvertFrom-Json).job_id
}
"supervisor: " + (Get-Content "$root\supervisor.json" -Raw | ConvertFrom-Json).pid
$deadline = (Get-Date).AddSeconds(520)
do {
  Start-Sleep 5
  $st = $ids | ForEach-Object { (Get-Content "$root\jobs\$_\status.json" -Raw | ConvertFrom-Json).state }
} while (($st | Where-Object { $_ -in 'QUEUED', 'RUNNING' }) -and (Get-Date) -lt $deadline)
foreach ($id in $ids) {
  $r = Get-Content "$root\jobs\$id\receipt.json" -Raw | ConvertFrom-Json
  $out = [string](Get-Content "$root\jobs\$id\stdout.log" -Raw)
  $ready = $out -match '\bREADY\b'
  "{0} {1,-8} state={2} exit={3} READY_in_output={4} stdout_bytes={5}" -f $id, $r.agent, $r.state, $r.exit_code, $ready, $out.Length
}
