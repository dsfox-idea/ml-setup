# Windows: installs uv when it is missing, updates this checkout, runs the wizard on Python 3.12.
#   Run on its own (irm .../setup.ps1 | iex), it first clones the repository into ~\ml-setup. That branch
#   runs in the caller's session, so it neither changes $ErrorActionPreference nor calls exit.
#   That clone follows the stable channel: the newest release tag vX.Y.Z, the version that passed the Windows suites
#   (git -C ~\ml-setup config ml-setup.channel main follows main instead). Any other copy pulls its branch.
$self = $MyInvocation.MyCommand.Path
if (-not $self -or -not (Test-Path (Join-Path (Split-Path -Parent $self) "ml_setup"))) {
    $target = if ($env:ML_SETUP_HOME) { $env:ML_SETUP_HOME } else { Join-Path $HOME "ml-setup" }
    $url = if ($env:ML_SETUP_URL) { $env:ML_SETUP_URL } else { "https://github.com/dsfox-idea/ml-setup.git" }
    $ready = Test-Path (Join-Path $target "ml_setup")
    if (-not $ready -and -not (Get-Command git -ErrorAction SilentlyContinue)) {
        Write-Host "The setup needs git. Install it (winget install --id Git.Git -e) and run this command again."
    } else {
        if (-not $ready) {
            Write-Host "Downloading the setup into $target..."
            git clone --quiet $url $target
            if ($LASTEXITCODE -eq 0) {
                git -C $target config ml-setup.channel stable
                $release = git -C $target tag -l 'v[0-9]*' --sort=-v:refname | Select-Object -First 1
                if ($release) { git -C $target checkout --quiet --detach $release *> $null }
            }
        }
        if ($LASTEXITCODE -eq 0 -or $ready) {
            powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $target "setup.ps1") @args
        }
    }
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
    # git writes "no upstream" to stderr; under "Stop" Windows PowerShell 5.1 would turn that into a terminating error.
    $ErrorActionPreference = "Continue"
    $channel = git -C $repo config --get ml-setup.channel
    # A copy the launcher made before the channel existed follows it from now on.
    $home_copy = if ($env:ML_SETUP_HOME) { $env:ML_SETUP_HOME } else { Join-Path $HOME "ml-setup" }
    if (-not $channel -and (Test-Path $home_copy) -and ((Resolve-Path $home_copy).Path.TrimEnd('\') -eq (Resolve-Path $repo).Path.TrimEnd('\'))) {
        $channel = "stable"
        git -C $repo config ml-setup.channel stable
    }
    $release = $null
    if ($channel -eq "stable") {
        git -C $repo fetch --quiet --tags origin *> $null
        if ($LASTEXITCODE -eq 0) {
            $release = git -C $repo tag -l 'v[0-9]*' --sort=-v:refname | Select-Object -First 1
        } else {
            Write-Host "Could not update the setup repository; continuing with the local copy."
        }
    }
    $local_release = git -C $repo tag -l 'v[0-9]*' --sort=-v:refname | Select-Object -First 1
    if ($release) {
        # Forward only: a copy already past the newest release waits for the next one.
        git -C $repo merge-base --is-ancestor HEAD $release *> $null
        $forward = $LASTEXITCODE -eq 0
        if ($forward -and (git -C $repo rev-parse HEAD) -ne (git -C $repo rev-parse "$release^{commit}")) {
            git -C $repo checkout --quiet --detach $release *> $null
            if ($LASTEXITCODE -ne 0) { Write-Host "Could not move the setup to $release; continuing with the local copy." }
        }
    } elseif ($channel -ne "stable" -or -not $local_release) {
        git -C $repo rev-parse --abbrev-ref '@{upstream}' *> $null
        if ($LASTEXITCODE -eq 0) {
            git -C $repo pull --ff-only --quiet *> $null
            if ($LASTEXITCODE -ne 0) { Write-Host "Could not update the setup repository; continuing with the local copy." }
        }
    }
    $ErrorActionPreference = "Stop"
}

Set-Location $repo
$env:PYTHONUTF8 = "1"
uv run --no-project --python 3.12 python -m ml_setup @args
exit $LASTEXITCODE
