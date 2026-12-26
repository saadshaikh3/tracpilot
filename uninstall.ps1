# Removes TracPilot from this computer.
#   irm https://raw.githubusercontent.com/saadshaikh3/tracpilot/main/uninstall.ps1 | iex
# Options go in TRACPILOT_UNINSTALL, for example: $env:TRACPILOT_UNINSTALL = '--yes --keep-data'
& {
    $ErrorActionPreference = 'Continue'
    $problems = @()
    $bin = Join-Path $HOME '.local\bin'
    if ($env:Path -split ';' -notcontains $bin) { $env:Path = "$bin;$env:Path" }
    $uv = Get-Command uv -ErrorAction SilentlyContinue
    $appFolder = if ($env:TRACPILOT_HOME) { $env:TRACPILOT_HOME } else { Join-Path $env:LOCALAPPDATA 'tracpilot' }

    # The data folder's place is written in a file that is about to be removed.
    $data = $null
    foreach ($file in "$appFolder\app.json", "$appFolder\config\app.json") {
        if (Test-Path $file) { try { $data = (Get-Content $file -Raw | ConvertFrom-Json).data_dir } catch { } }
    }

    $options = @("$env:TRACPILOT_UNINSTALL" -split '\s+' | Where-Object { $_ })
    if ($uv) { $env:Path = "$(uv tool dir --bin);$env:Path" }
    $tracpilot = Get-Command tracpilot -ErrorAction SilentlyContinue
    $done = $false
    if ($tracpilot) {
        & $tracpilot.Source uninstall --by-script @options
        if ($LASTEXITCODE -eq 4) { return }  # the answer was no
        $done = $LASTEXITCODE -eq 0
    }
    if (-not $done) {
        if (-not $tracpilot -and $options -notcontains '--yes') {
            if ((Read-Host 'Remove what is left of TracPilot from this computer? (y/n)') -ne 'y') { return }
        }
        Write-Host 'Cleaning up what is left...'
        Write-Host "The browser it downloaded may be left in Playwright's folder, which other programs may use."
        if ($data) { Write-Host "Your data is not deleted here. Its folder is: $data" }
    }

    # From here on, everything is checked again, in case the program was broken.
    if (-not $env:TRACPILOT_HOME) {
        schtasks /Query /TN TracPilot 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) {
            schtasks /Delete /TN TracPilot /F 2>$null | Out-Null
            if ($LASTEXITCODE -ne 0) { $problems += 'the scheduled task "TracPilot"' }
        }
        foreach ($line in (cmdkey /list)) {
            if ($line -match 'target=((?:[a-z_.0-9]+@)?tracpilot)\s*$') {
                cmdkey "/delete:$($Matches[1])" | Out-Null
                if ($LASTEXITCODE -ne 0) { $problems += "the saved login $($Matches[1]) in Credential Manager" }
            }
        }
    }
    if (Test-Path $appFolder) {
        Remove-Item $appFolder -Recurse -Force -ErrorAction SilentlyContinue
        if (Test-Path $appFolder) { $problems += $appFolder }
    }
    if ($uv -and ((uv tool list 2>$null) -match '^tracpilot ')) {
        uv tool uninstall tracpilot
        if ($LASTEXITCODE -ne 0) { $problems += 'the program. Close every TracPilot window, then run: uv tool uninstall tracpilot' }
    }

    if ($problems) {
        Write-Host 'These could not be removed:' -ForegroundColor Red
        $problems | ForEach-Object { Write-Host "  - $_" }
        throw 'TracPilot was only partly removed.'
    }
    Write-Host 'TracPilot has been removed.' -ForegroundColor Green
    Write-Host 'uv and Claude Code were kept, because other programs may use them.'
}
