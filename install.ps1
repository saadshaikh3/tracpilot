# Installs or updates TracPilot for the current user. No administrator rights needed.
#   irm https://raw.githubusercontent.com/saadshaikh3/tracpilot/main/install.ps1 | iex
# TRACPILOT_NO_SETUP=1 skips the setup wizard. TRACPILOT_SOURCE installs from another place.
& {
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor 3072
    $repo = 'saadshaikh3/tracpilot'

    function Assert-Success($what) {
        if ($LASTEXITCODE -ne 0) { throw "$what failed. Nothing else was changed. Try again, or ask for help at https://github.com/$repo/issues" }
    }

    # Finds a program that was installed a moment ago, before PATH is refreshed.
    $bin = Join-Path $HOME '.local\bin'
    if ($env:Path -split ';' -notcontains $bin) { $env:Path = "$bin;$env:Path" }

    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        Write-Host 'Installing uv, which TracPilot uses to run...'
        powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
        Assert-Success 'Installing uv'
    }

    $source = $env:TRACPILOT_SOURCE
    if (-not $source) {
        # The latest release's page address ends in its tag. Without a release it doesn't.
        $page = Invoke-WebRequest -UseBasicParsing "https://github.com/$repo/releases/latest"
        $latest = if ($page.BaseResponse.ResponseUri) { $page.BaseResponse.ResponseUri } else { $page.BaseResponse.RequestMessage.RequestUri }
        $source = if ("$latest" -match '/releases/tag/([^/]+)$') { "https://github.com/$repo/archive/refs/tags/$($Matches[1]).zip" }
        else { "https://github.com/$repo/archive/refs/heads/main.zip" }
    }

    Write-Host 'Installing TracPilot...'
    uv tool install --force --reinstall-package tracpilot --refresh-package tracpilot --python 3.13 "tracpilot @ $source"
    Assert-Success 'Installing TracPilot'
    $tracpilot = Join-Path (uv tool dir --bin) 'tracpilot.exe'

    Write-Host 'Downloading the browser TracPilot uses...'
    & $tracpilot install-browser
    Assert-Success 'Downloading the browser'

    Write-Host ''
    Write-Host "TracPilot is installed." -ForegroundColor Green
    if ($env:TRACPILOT_NO_SETUP) { return }
    # Adds the folder to PATH for new windows. Not worth failing for.
    try { uv tool update-shell 2>$null | Out-Null } catch { }
    Write-Host 'Setup starts now. You can stop and run `tracpilot setup` in a new window later.'
    & $tracpilot setup
}
