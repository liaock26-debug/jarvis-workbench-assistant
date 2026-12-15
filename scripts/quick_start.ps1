# Run from Windows PowerShell. Keep this window open while using the console.
$ErrorActionPreference = "Stop"
$opened = $false
$workspace = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
wsl.exe -d Ubuntu-D --cd $workspace -- bash -lc 'source /opt/ros/humble/setup.bash && source install/setup.bash && exec python3 -u scripts/chat_demo.py --quick' |
    ForEach-Object {
        Write-Host $_
        if (-not $opened -and $_ -match 'http://localhost:[0-9]+/quick') {
            $opened = $true
            Start-Process -FilePath $Matches[0]
        }
    }
exit $LASTEXITCODE
