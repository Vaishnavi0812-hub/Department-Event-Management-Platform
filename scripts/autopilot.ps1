# Hands-free CI/CD: save a file, and the change ends up live on minikube.
#
#   save -> (this script) commit + push to GitHub -> (Jenkins) test, build, push to Docker Hub, deploy
#
# VS Code starts this when the folder opens (.vscode/tasks.json). To run it by hand:
#   powershell -ExecutionPolicy Bypass -File scripts\autopilot.ps1
# Stop it with Ctrl+C. While it runs, every saved change on the main branch is published to GitHub.

param(
    [int]$QuietSeconds = 15,   # wait until files have stopped changing for this long
    [int]$AppPort = 8081       # the deployed app is kept available at http://localhost:<AppPort>
)

$ErrorActionPreference = "Continue"
$env:GIT_TERMINAL_PROMPT = "0"
$branch = "main"
Set-Location (Split-Path $PSScriptRoot -Parent)

function Write-Log($text, $color = "Gray") {
    Write-Host ("[{0:HH:mm:ss}] {1}" -f (Get-Date), $text) -ForegroundColor $color
}

# Only one copy at a time, or two would race to commit.
$mutex = New-Object System.Threading.Mutex($false, "Local\event-platform-autopilot")
try { $owned = $mutex.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $owned = $true }
if (-not $owned) { Write-Log "Autopilot is already running in another window." Yellow; exit 0 }

$minikube = (Get-Command minikube -ErrorAction SilentlyContinue).Source
if (-not $minikube) { $minikube = "C:\Program Files\Kubernetes\Minikube\minikube.exe" }

function Start-Platform {
    docker info 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Log "Starting Docker Desktop..."
        Start-Process "C:\Program Files\Docker\Docker\Docker Desktop.exe"
        $deadline = (Get-Date).AddMinutes(5)
        do {
            Start-Sleep 3
            docker info 2>$null | Out-Null
        } while ($LASTEXITCODE -ne 0 -and (Get-Date) -lt $deadline)
        if ($LASTEXITCODE -ne 0) { Write-Log "Docker did not start within 5 minutes." Red; return }
    }
    & $minikube status 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Log "Starting minikube..."
        & $minikube start --driver=docker
        if ($LASTEXITCODE -ne 0) { Write-Log "minikube did not start; see the output above." Red; return }
    }
    docker inspect jenkins 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Log "Creating the Jenkins container..."
        docker compose -f jenkins/docker-compose.yml up -d --build
    } else {
        docker start jenkins | Out-Null
    }
    & "$PSScriptRoot\connect-jenkins.ps1"
    Write-Log "Docker, minikube and Jenkins are running." Green
}

# Changed files, one per line, with their modification times: differs whenever something is saved.
function Get-ChangedFiles {
    @(git -c core.quotepath=false status --porcelain --untracked-files=all --no-renames |
        ForEach-Object { $_.Substring(3).Trim('"') })
}
function Get-Fingerprint($files) {
    $lines = foreach ($f in $files) {
        $item = Get-Item -LiteralPath $f -Force -ErrorAction SilentlyContinue
        if ($item) { "$f|$($item.LastWriteTimeUtc.Ticks)" } else { "$f|deleted" }
    }
    $lines -join "`n"
}

# The repository is public, so stop before anything that looks like a credential is committed.
function Find-Secret($files) {
    foreach ($f in $files) {
        if ($f -match '(^|/)(\.env(\..+)?|id_rsa|id_ed25519|.*\.(pem|key|pfx|p12)|.*kubeconfig.*\.ya?ml)$') { return $f }
        if ((Test-Path -LiteralPath $f -PathType Leaf) -and
            (Select-String -LiteralPath $f -Quiet -Pattern 'BEGIN [A-Z ]*PRIVATE KEY-----', 'gh[pousr]_[A-Za-z0-9]{30,}',
                'github_pat_[A-Za-z0-9_]{30,}', 'dckr_pat_[A-Za-z0-9_-]{20,}', 'client-key-data: \S{20,}')) { return $f }
    }
}

function Test-GitBusy {
    foreach ($name in "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "index.lock") {
        if (Test-Path ".git\$name") { return $true }
    }
    return $false
}

function Publish-Commits {
    git push --quiet origin $branch
    if ($LASTEXITCODE -eq 0) { return $true }
    # GitHub may have commits this computer doesn't: put ours on top of them and try again.
    git fetch --quiet origin
    if ($LASTEXITCODE -ne 0) { return $false }
    git rebase --quiet "origin/$branch"
    if ($LASTEXITCODE -ne 0) {
        git rebase --abort
        Write-Log "GitHub has changes that conflict with yours. Run 'git pull' and resolve them." Red
        return $false
    }
    git push --quiet origin $branch
    return ($LASTEXITCODE -eq 0)
}

# A port-forward is tied to one pod, so it has to be replaced after each deployment.
$script:forward = $null
function Update-Forward {
    if ($script:forward -and -not $script:forward.HasExited) {
        try {
            Invoke-WebRequest "http://localhost:$AppPort/health" -UseBasicParsing -TimeoutSec 5 | Out-Null
            return
        } catch { Stop-Forward }
    }
    $script:forward = Start-Process kubectl -PassThru -WindowStyle Hidden -ArgumentList `
        "--context", "minikube", "-n", "events", "port-forward", "service/event-app", "${AppPort}:80"
}
function Stop-Forward {
    if ($script:forward -and -not $script:forward.HasExited) { Stop-Process -Id $script:forward.Id -Force }
    $script:forward = $null
}

try {
    Start-Platform
    Update-Forward
    Write-Log "Website: http://localhost:$AppPort    Jenkins: http://localhost:8080" Cyan
    Write-Log "Watching for changes. Just edit and save; Ctrl+C stops." Cyan

    $last = ""; $changedAt = Get-Date; $blocked = ""; $notice = ""
    $waitingFor = $null; $pushedAt = $null
    $nextPush = Get-Date; $nextCheck = Get-Date

    while ($true) {
        Start-Sleep 2
        try {
            $now = Get-Date

            $problem = ""
            if ((git branch --show-current) -ne $branch) { $problem = "Paused: not on the $branch branch." }
            elseif (Test-GitBusy) { $problem = "Paused: another git operation is in progress." }
            if ($problem -ne $notice) { if ($problem) { Write-Log $problem Yellow }; $notice = $problem }

            if (-not $problem) {
                $files = @(Get-ChangedFiles)
                $print = Get-Fingerprint $files
                if ($print -ne $last) {
                    $last = $print; $changedAt = $now
                    if ($files) { Write-Log "Change saved: $($files -join ', ')" }
                } elseif ($files -and $print -ne $blocked -and ($now - $changedAt).TotalSeconds -ge $QuietSeconds) {
                    $secret = Find-Secret $files
                    if ($secret) {
                        Write-Log "NOT pushed: $secret looks like it holds a password or key. Remove it or add it to .gitignore." Red
                        $blocked = $print
                    } else {
                        $what = if ($files.Count -le 3) { $files -join ", " } else { "$($files.Count) files" }
                        git -c core.safecrlf=false add --all
                        git commit --quiet -m "Auto: update $what"
                        if ($LASTEXITCODE -eq 0) { Write-Log "Committed: $what"; $nextPush = $now }
                        else { Write-Log "Commit failed; will try again after the next change." Red; $blocked = $print }
                    }
                }

                if ($now -ge $nextPush -and [int](git rev-list --count "origin/$branch..HEAD") -gt 0) {
                    if (Publish-Commits) {
                        $waitingFor = git rev-parse --short HEAD; $pushedAt = $now
                        Write-Log "Pushed $waitingFor to GitHub. Jenkins picks it up within a minute." Green
                    } else {
                        Write-Log "Push failed; trying again in 30 seconds." Red
                        $nextPush = $now.AddSeconds(30)
                    }
                }
            }

            if ($now -ge $nextCheck) {
                $nextCheck = $now.AddSeconds(10)
                if ($waitingFor) {
                    $image = kubectl --context minikube -n events get deployment event-app -o "jsonpath={.spec.template.spec.containers[0].image}" 2>$null
                    if ("$image".EndsWith("-$waitingFor")) {
                        kubectl --context minikube -n events rollout status deployment/event-app --timeout=5s 2>$null | Out-Null
                        if ($LASTEXITCODE -eq 0) {
                            Stop-Forward
                            Write-Log "LIVE: $image is deployed. Refresh http://localhost:$AppPort" Green
                            $waitingFor = $null
                        }
                    } elseif (($now - $pushedAt).TotalMinutes -ge 15) {
                        Write-Log "$waitingFor is not deployed after 15 minutes. If a test failed, the old version stays live: check http://localhost:8080" Red
                        $waitingFor = $null
                    }
                }
                Update-Forward
            }
        } catch {
            Write-Log "Unexpected error, carrying on: $_" Red
        }
    }
} finally {
    Stop-Forward
    $mutex.ReleaseMutex()
}
