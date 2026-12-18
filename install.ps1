# NetOptimizer installer. Run this one line in PowerShell:
#
#   irm https://raw.githubusercontent.com/dhirajnofilter/NetOptimizer/main/install.ps1 | iex
#
# It installs (or updates) NetOptimizer in %LOCALAPPDATA%\NetOptimizer, adds Start menu and desktop
# shortcuts, and starts it. On an update your settings, undo journal and logs (state\, backups\,
# logs\) are kept. NetOptimizer needs Python 3.9 or newer; if it is missing, NetOptimizer.bat offers
# to install it with winget.

& {
    $ErrorActionPreference = 'Stop'
    $repo = 'dhirajnofilter/NetOptimizer'
    $branch = 'main'
    $dest = Join-Path $env:LOCALAPPDATA 'NetOptimizer'
    $keep = @('state', 'backups', 'logs')
    $files = @('NetOptimizer.bat', 'netopt.py', 'engine', 'config', 'README.md', 'LICENSE')

    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    } catch { }

    $tmp = Join-Path ([IO.Path]::GetTempPath()) ('netoptimizer-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $tmp | Out-Null
    try {
        Write-Host 'Downloading NetOptimizer...' -ForegroundColor Cyan
        $zip = Join-Path $tmp 'netoptimizer.zip'
        $progress = $ProgressPreference
        $ProgressPreference = 'SilentlyContinue'  # the progress bar makes downloads very slow in PowerShell 5.1
        try {
            Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/$repo/archive/refs/heads/$branch.zip" -OutFile $zip
        } finally {
            $ProgressPreference = $progress
        }
        Expand-Archive -Path $zip -DestinationPath $tmp -Force
        $src = Get-ChildItem -Path $tmp -Directory | Select-Object -First 1

        Write-Host "Installing to $dest" -ForegroundColor Cyan
        New-Item -ItemType Directory -Force -Path $dest | Out-Null
        # replace the program files; state\, backups\ and logs\ are never touched
        Get-ChildItem -Path $dest -Force | Where-Object { $keep -notcontains $_.Name } |
            Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
        foreach ($item in $files) {
            $p = Join-Path $src.FullName $item
            if (Test-Path $p) { Copy-Item -Path $p -Destination $dest -Recurse -Force }
        }
    } finally {
        Remove-Item -Path $tmp -Recurse -Force -ErrorAction SilentlyContinue
    }

    $bat = Join-Path $dest 'NetOptimizer.bat'
    $shell = New-Object -ComObject WScript.Shell
    foreach ($dir in @([Environment]::GetFolderPath('Programs'), [Environment]::GetFolderPath('Desktop'))) {
        if (-not $dir) { continue }
        $lnk = $shell.CreateShortcut((Join-Path $dir 'NetOptimizer.lnk'))
        $lnk.TargetPath = $bat
        $lnk.WorkingDirectory = $dest
        $lnk.Description = 'NetOptimizer - find, fix and stop lag in online games'
        $lnk.Save()
    }

    Write-Host 'NetOptimizer is installed. Start it any time from the Start menu or the desktop.' -ForegroundColor Green
    Start-Process -FilePath $bat -WorkingDirectory $dest
}
