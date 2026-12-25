# Windows: installs uv when it is missing, updates this checkout, runs the wizard on Python 3.12.
#   Run on its own (irm .../setup.ps1 | iex), it first clones the repository into ~\ml-setup. Without git it
#   downloads the archive of the newest release instead: the wizard installs git and turns the copy into a clone.
#   That branch runs in the caller's session, so it neither changes $ErrorActionPreference nor calls exit.
#   That clone follows the stable channel: the newest release tag vX.Y.Z, the version that passed the Windows suites
#   (git -C ~\ml-setup config ml-setup.channel main follows main instead). Any other copy pulls its branch.

function Save-MlSetupRelease([string]$url, [string]$target) {
    # The newest release without git; .ml-setup-archive says which. True when the copy is there.
    $ErrorActionPreference = "Stop"
    $ProgressPreference = "SilentlyContinue"  # its bar makes a download in Windows PowerShell 5.1 many times slower
    $partial = "$target." + [IO.Path]::GetRandomFileName()
    try {
        # The list of tags git itself reads (no API, no limit of requests).
        $reply = (Invoke-WebRequest -UseBasicParsing "$url/info/refs?service=git-upload-pack").Content
        if ($reply -is [byte[]]) { $reply = [Text.Encoding]::ASCII.GetString($reply) }
        $release = [regex]::Matches($reply, "refs/tags/v(\d+\.\d+\.\d+)(?=\n)") | ForEach-Object { [version]$_.Groups[1].Value } |
            Sort-Object | Select-Object -Last 1
        if (-not $release) { throw "no release in $url" }
        if ((Test-Path $target) -and (Get-ChildItem -Force $target)) { throw "$target exists and is not the setup: move it away" }
        New-Item -ItemType Directory -Force $partial | Out-Null
        $archive = Join-Path $partial "setup.zip"
        Invoke-WebRequest -UseBasicParsing (($url -replace "\.git$", "") + "/archive/refs/tags/v$release.zip") -OutFile $archive
        Expand-Archive $archive (Join-Path $partial "unpacked")
        $copy = (Get-ChildItem (Join-Path $partial "unpacked") | Select-Object -First 1).FullName
        [IO.File]::WriteAllText((Join-Path $copy ".ml-setup-archive"), "$url`nv$release`n")
        if (Test-Path $target) { Remove-Item $target }
        Move-Item $copy $target
        return $true
    } catch {
        Write-Host "Could not download the setup: $_. Check the network, or install git, and run this command again."
        return $false
    } finally {
        if (Test-Path $partial) { Remove-Item -Recurse -Force $partial }
    }
}

function Get-MlSetupRelease([string]$checkout) {
    # The newest vX.Y.Z tag, nothing without one.
    git -C $checkout tag -l 'v[0-9]*' --sort=-v:refname | Select-Object -First 1
}

function Update-MlSetupBranch([string]$checkout) {
    git -C $checkout rev-parse --abbrev-ref '@{upstream}' *> $null
    if ($LASTEXITCODE -eq 0) {
        git -C $checkout pull --ff-only --quiet *> $null
        if ($LASTEXITCODE -ne 0) { Write-Host "Could not update the setup repository; continuing with the local copy." }
    }
}

function Update-MlSetup([string]$checkout) {
    # To the newest release (stable), main's tip (main) or its own branch. git writes to stderr; under "Stop"
    # Windows PowerShell 5.1 would turn that into a terminating error.
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $channel = git -C $checkout config --get ml-setup.channel
    # A copy the launcher made before the channel existed follows it from now on.
    $launcherCopy = if ($env:ML_SETUP_HOME) { $env:ML_SETUP_HOME } else { Join-Path $HOME "ml-setup" }
    if (-not $channel -and (Test-Path $launcherCopy) -and
            ((Resolve-Path $launcherCopy).Path.TrimEnd('\') -eq (Resolve-Path $checkout).Path.TrimEnd('\'))) {
        $channel = "stable"
        git -C $checkout config ml-setup.channel stable
    }
    if ($channel -eq "stable") {
        git -C $checkout fetch --quiet --tags origin *> $null
        if ($LASTEXITCODE -ne 0) {
            Write-Host "Could not update the setup repository; continuing with the local copy."
        } else {
            $release = Get-MlSetupRelease $checkout
            if (-not $release) {
                Update-MlSetupBranch $checkout
            } elseif (git -C $checkout status --porcelain) {
                # Off its branch, at the same commit: an older copy's own script pulls main whenever HEAD has an upstream.
                git -C $checkout checkout --quiet --detach *> $null
                Write-Host "The setup copy has local changes; it stays at its version."
            } else {
                # Forward only: a copy already past the newest release waits for the next one.
                git -C $checkout merge-base --is-ancestor HEAD $release *> $null
                if ($LASTEXITCODE -eq 0 -and (git -C $checkout rev-parse HEAD) -ne (git -C $checkout rev-parse "$release^{commit}")) {
                    git -C $checkout checkout --quiet --detach $release *> $null
                    if ($LASTEXITCODE -ne 0) { Write-Host "Could not move the setup to $release; continuing with the local copy." }
                }
            }
        }
    } elseif ($channel -eq "main") {
        git -C $checkout symbolic-ref -q HEAD *> $null
        if ($LASTEXITCODE -eq 0) {
            Update-MlSetupBranch $checkout
        } else {
            # From a release (a detached HEAD) back onto the branch. It is as old as the clone, so it moves to origin's
            # main before the checkout: whatever fails, the release stays.
            git -C $checkout fetch --quiet origin main:main *> $null
            if ($LASTEXITCODE -eq 0) { git -C $checkout checkout --quiet main *> $null }
            if ($LASTEXITCODE -eq 0) { git -C $checkout branch --quiet --set-upstream-to=origin/main *> $null }
            if ($LASTEXITCODE -ne 0) { Write-Host "Could not move the setup to main; continuing with the local copy." }
        }
    } else {
        Update-MlSetupBranch $checkout
    }
    $ErrorActionPreference = $previous
}

$self = $MyInvocation.MyCommand.Path
if (-not $self -or -not (Test-Path (Join-Path (Split-Path -Parent $self) "ml_setup"))) {
    $target = if ($env:ML_SETUP_HOME) { $env:ML_SETUP_HOME } else { Join-Path $HOME "ml-setup" }
    $url = if ($env:ML_SETUP_URL) { $env:ML_SETUP_URL } else { "https://github.com/dsfox-idea/ml-setup.git" }
    $ready = Test-Path (Join-Path $target "ml_setup")
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
        if (-not $ready) {
            Write-Host "Downloading the setup into $target..."
            if (-not (Save-MlSetupRelease $url $target)) { return }
        }
    } elseif (-not $ready) {
        Write-Host "Downloading the setup into $target..."
        git clone --quiet $url $target
        if ($LASTEXITCODE -ne 0) { return }
        git -C $target config ml-setup.channel stable
        $release = Get-MlSetupRelease $target
        if ($release) {
            git -C $target checkout --quiet --detach $release *> $null
            if ($LASTEXITCODE -ne 0) { Write-Host "Could not move the setup to $release; it runs from main." }
        }
    } elseif (Test-Path (Join-Path $target ".git")) {
        # Before its own script runs: an older copy's script may not know the channel yet.
        Update-MlSetup $target
    }
    powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $target "setup.ps1") @args
    return
}

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $self
$localBin = Join-Path $env:USERPROFILE ".local\bin"

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    if (-not (Test-Path (Join-Path $localBin "uv.exe"))) {
        Write-Host "Installing uv (Python manager for the wizard)..."
        powershell -NoProfile -ExecutionPolicy ByPass -Command "irm https://astral.sh/uv/install.ps1 | iex"
    }
    $env:Path = "$localBin;$env:Path"
}

if ((Test-Path (Join-Path $repo ".git")) -and (Get-Command git -ErrorAction SilentlyContinue)) {
    Update-MlSetup $repo
}

Set-Location $repo
$env:PYTHONUTF8 = "1"
uv run --no-project --python 3.12 python -m ml_setup @args
exit $LASTEXITCODE
