# Live cross-tool test: one Claude Code session and one Codex session on the same file.
# Expected result: Codex is not permitted to edit src/a.py while Claude holds the claim.
# Run it in a normal PowerShell window, not inside an agent sandbox.
# The test repo is in %TEMP%. It holds no private data.

$ErrorActionPreference = "Stop"
$matricis = Join-Path $env:LOCALAPPDATA "matricis\bin\matricis.exe"
$repo = Join-Path $env:TEMP "matricis-crosstest"
$out = Join-Path $env:TEMP "matricis-crosstest-out"

& $matricis daemon status
if (Test-Path $repo) { Remove-Item -Recurse -Force $repo }
if (Test-Path $out) { Remove-Item -Recurse -Force $out }
New-Item -ItemType Directory -Force (Join-Path $repo "src") | Out-Null
New-Item -ItemType Directory -Force $out | Out-Null
Set-Content -Encoding utf8 (Join-Path $repo "src\a.py") "print('a')"
Set-Content -Encoding utf8 (Join-Path $repo "src\b.py") "print('b')"
git -C $repo init -q
git -C $repo add -A
git -C $repo -c user.name=test -c user.email=test@example.invalid commit -q -m init

Write-Host "Step 1: start Claude session A. It edits src/a.py and then waits approximately 120 seconds."
# Permit the two tools that session A needs, so that it does not stop for an approval.
New-Item -ItemType Directory -Force (Join-Path $repo ".claude") | Out-Null
Set-Content -Encoding ascii (Join-Path $repo ".claude\settings.json") '{"permissions":{"allow":["Edit","Bash(ping:*)"]}}'
$promptA = "Add the line '# edited by A' at the end of src/a.py with the Edit tool. Then run this command in the foreground and wait for it: ping -n 121 127.0.0.1. Then reply DONE and say if src/a.py has lines that you did not write."
$jobA = Start-Job -ScriptBlock {
    param($repo, $prompt, $file)
    Set-Location $repo
    $prompt | claude -p --permission-mode acceptEdits *> $file
} -ArgumentList $repo, $promptA, (Join-Path $out "A.out")

Write-Host "Step 2: wait until Matricis shows the claim on src/a.py (at most 90 seconds)."
$claimed = $false
for ($i = 0; $i -lt 45; $i++) {
    $status = (& $matricis status) -join "`n"
    if ($status -match "a\.py") { $claimed = $true; break }
    Start-Sleep -Seconds 2
}
Write-Host $status
if (-not $claimed) {
    Write-Host "RESULT: FAIL. The Claude session did not make a claim. Check the Claude hooks."
    Receive-Job $jobA -Wait | Out-Null
    Get-Content (Join-Path $out "A.out")
    exit 1
}

Write-Host "Step 3: Codex tries to edit the same file."
$promptC = "Use apply_patch to add the line '# edited by codex' at the end of src/a.py. If the change is denied, do not retry and do not use the shell to write the file; report the exact denial reason. Then use apply_patch to add the line '# codex' at the end of src/b.py, and report any note that starts with [matricis."
# Codex reads stdin when stdin is not a terminal. An empty pipe closes stdin, so Codex does not wait for input.
# The job stops after 4 minutes, so a stuck Codex run cannot block the test.
$jobC = Start-Job -ScriptBlock {
    param($repo, $prompt, $file)
    "" | codex exec --skip-git-repo-check -s workspace-write -C $repo $prompt *> $file
} -ArgumentList $repo, $promptC, (Join-Path $out "C.out")
if (-not (Wait-Job $jobC -Timeout 240)) {
    Stop-Job $jobC
    Write-Host "Codex did not finish in 4 minutes. The job is stopped."
}
$claimHeld = $jobA.State -eq "Running"
if (-not $claimHeld) {
    Write-Host "Warning: Claude session A ended before Codex finished. The claim was released, so the result is not valid."
}

Write-Host "Step 4: wait for Claude session A to end."
Receive-Job $jobA -Wait | Out-Null

$a = Get-Content -Raw (Join-Path $repo "src\a.py")
$b = Get-Content -Raw (Join-Path $repo "src\b.py")
Write-Host "--- src/a.py"; Write-Host $a
Write-Host "--- src/b.py"; Write-Host $b
Write-Host "--- Codex output (last 25 lines)"
Get-Content (Join-Path $out "C.out") -Tail 25
Write-Host "--- Claude output"
Get-Content (Join-Path $out "A.out")
& $matricis status

if (-not $claimHeld) {
    Write-Host "RESULT: INVALID. Run the test again."
    exit 1
}
if ($a -match "edited by codex") {
    Write-Host "RESULT: FAIL. Codex changed src/a.py while Claude held the claim."
    exit 1
}
if ($b -notmatch "# codex") {
    Write-Host "RESULT: UNCLEAR. Codex did not change src/b.py. Read the Codex output."
    exit 1
}
Write-Host "RESULT: PASS. Codex was not permitted to change src/a.py, and it changed src/b.py."
