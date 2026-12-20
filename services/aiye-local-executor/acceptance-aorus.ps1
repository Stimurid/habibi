# One-shot AORUS acceptance. Detached worktree only; never uses aiye-exec.
param(
  [string]$RuntimeRoot = 'C:\AI\llm\aiye-executor',
  [string]$TrackingRepo = 'OWNER/aorus-ecosystem',
  [int]$TrackingIssue = 2
)
$ErrorActionPreference = 'Stop'
$sourceRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$testDir = Join-Path $sourceRoot 'services\aiye-local-executor'
$outDir = Join-Path $RuntimeRoot 'hub-upgrade-acceptance'
New-Item -ItemType Directory -Path $outDir -Force | Out-Null
$receipt = [ordered]@{
 schema = 'AIYE_HUB_STANDALONE_ACCEPTANCE_v01'
 at_utc = [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ')
 branch_sha = ((& git -C $sourceRoot rev-parse HEAD) | Out-String).Trim()
 live_source_modified = (($(& git -C $sourceRoot status --porcelain) | Measure-Object).Count -gt 0)
 live_supervisor = 'UNKNOWN'
 active_job_count = 0
 python_tests = 'NOT_RUN'
 test_summary = ''
 claude_cli_review = 'UNAVAILABLE'
 review_verdict = 'NOT_RUN'
 gh_cli_installed = $false
 gh_authenticated = $false
 publisher_status = 'NOT_ATTEMPTED'
 script_error_code = ''
}
try {
 $superPath = Join-Path $RuntimeRoot 'supervisor.json'
 if (Test-Path $superPath) {
  $obj = Get-Content -LiteralPath $superPath -Raw -Encoding UTF8 | ConvertFrom-Json
  $receipt.live_supervisor = [string]$obj.status
 }
 $jobs = @(Get-ChildItem -Path (Join-Path $RuntimeRoot 'jobs\jx-*\status.json') -ErrorAction SilentlyContinue)
 foreach ($file in $jobs) {
  try {
   $jState = (Get-Content -LiteralPath $file.FullName -Raw -Encoding UTF8 | ConvertFrom-Json).state
   if ($jState -eq 'RUNNING' -or $jState -eq 'QUEUED') { $receipt.active_job_count++ }
  } catch { $receipt.active_job_count++ }
 }
 $py = Get-Command python -ErrorAction SilentlyContinue
 if (-not $py) { $receipt.python_tests = 'BLOCKED_PYTHON_MISSING' }
 else {
  $pyStdout = Join-Path $outDir 'tests.stdout.log'
  $pyStderr = Join-Path $outDir 'tests.stderr.log'
  $args = @('-m','unittest','discover','-s','.','-p','test_*.py','-v')
  $proc = Start-Process -FilePath $py.Source -ArgumentList $args -WorkingDirectory $testDir -Wait -PassThru -NoNewWindow -RedirectStandardOutput $pyStdout -RedirectStandardError $pyStderr
  $receipt.python_tests = if ($proc.ExitCode -eq 0) { 'PASS' } else { 'FAIL' }
  $tail = @(Get-Content -LiteralPath $pyStderr -Tail 15 -ErrorAction SilentlyContinue)
  $receipt.test_summary = (($tail | Where-Object { $_ -match 'Ran \d+ tests' -or $_ -eq 'OK' -or $_ -match '^FAILED' }) -join ' | ')
 }
 if ($receipt.python_tests -eq 'PASS') {
  $claude = Get-Command claude -ErrorAction SilentlyContinue
  if ($claude) {
   $receipt.claude_cli_review = 'ATTEMPTED'
   $prompt = @'
Independent READ-ONLY security and contract review. You DID NOT author this patch.
Inspect only the repository files under services/aiye-local-executor:
github_issue_bridge.py, test_github_issue_bridge.py, handoff_policy.py,
executor.py (only external_job_id changes), mcp_server.py (handoff changes),
github_bridge_config.example.json, HUB_GITHUB_BRIDGE_RUNBOOK.md.
Focus on authorization, secrets, idempotence, duplicate submissions, quota storms,
code approval scope, remote notifications, error/retry and regression risk.
Do not change files. Do not open unrelated private files or environments.
First line exactly REVIEW_VERDICT: PASS only if no material blockers;
otherwise REVIEW_VERDICT: BLOCKED and give file/function evidence.
'@
   $reviewLog = Join-Path $outDir 'claude-independent-review.txt'
   $prior = $ErrorActionPreference
   $ErrorActionPreference = 'Continue'
   try {
    & $claude.Source -p $prompt --output-format text --max-turns 5 --permission-mode plan --no-session-persistence --strict-mcp-config --mcp-config '{"mcpServers":{}}' --tools Read,Glob,Grep --model sonnet 2>&1 | Out-File -FilePath $reviewLog -Encoding UTF8
    $revExit = $LASTEXITCODE
   } finally { $ErrorActionPreference = $prior }
   $reviewBody = if (Test-Path $reviewLog) { Get-Content -LiteralPath $reviewLog -Raw -Encoding UTF8 } else { '' }
   if ($revExit -eq 0 -and $reviewBody -match 'REVIEW_VERDICT:\s*PASS') { $receipt.review_verdict = 'PASS_CANDIDATE' }
   elseif ($reviewBody -match 'REVIEW_VERDICT:\s*BLOCKED') { $receipt.review_verdict = 'BLOCKED' }
   else { $receipt.review_verdict = 'UNKNOWN' }
  }
 }
} catch {
 $receipt.script_error_code = $_.Exception.GetType().Name
 if ($receipt.python_tests -eq 'NOT_RUN') { $receipt.python_tests = 'BLOCKED' }
 if ($receipt.review_verdict -eq 'NOT_RUN') { $receipt.review_verdict = 'SCRIPT_EXCEPTION' }
}
$gh = Get-Command gh -ErrorAction SilentlyContinue
if ($gh) {
 $receipt.gh_cli_installed = $true
 $prior = $ErrorActionPreference
 $ErrorActionPreference = 'Continue'
 try {
  & $gh.Source auth status *> $null
  $receipt.gh_authenticated = ($LASTEXITCODE -eq 0)
 } finally { $ErrorActionPreference = $prior }
}
$receiptPath = Join-Path $outDir 'acceptance.json'
$receipt | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $receiptPath -Encoding UTF8
if ($receipt.gh_authenticated) {
 $msg = @(
  '<!-- AIYE_HUB_STAGE2_ACCEPTANCE_LOCAL_V1 -->'
  'AORUS standalone acceptance. The running hub was not changed.'
  ('Commit: ' + $receipt.branch_sha)
  ('Full AORUS tests: ' + $receipt.python_tests)
  ('Test summary: ' + $receipt.test_summary)
  ('Independent read-only CLI reviewer: ' + $receipt.review_verdict)
  ('Supervisor: ' + $receipt.live_supervisor)
  ('Existing active/queued jobs: ' + $receipt.active_job_count)
  'Deployment: NOT ATTEMPTED by this script.'
  'GH CLI auth: verified. No secrets shared.'
 ) -join [Environment]::NewLine
 $publishFile = Join-Path $outDir 'github-summary.txt'
 $msg | Set-Content -LiteralPath $publishFile -Encoding UTF8
 $prior = $ErrorActionPreference
 $ErrorActionPreference = 'Continue'
 try {
  & $gh.Source issue comment $TrackingIssue --repo $TrackingRepo --body-file $publishFile *> $null
  $receipt.publisher_status = if ($LASTEXITCODE -eq 0) { 'PUBLISHED' } else { 'FAILED' }
 } finally { $ErrorActionPreference = $prior }
 $receipt | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $receiptPath -Encoding UTF8
}
$receipt | ConvertTo-Json -Compress -Depth 5
