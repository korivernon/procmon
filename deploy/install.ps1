# procmon for this Windows machine, linked to the hub that handed out this script (link.py). Paste the line the hub's
# dashboard shows under "Add a machine" into PowerShell; it carries a one-time code. Re-running upgrades in place.
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$Hub = '__HUB__'
$Code = '__CODE__'
$Root = if ($env:PROCMON_ROOT) { $env:PROCMON_ROOT } else { Join-Path $env:USERPROFILE "Servers" }
$Name = if ($env:PROCMON_NODE_NAME) { $env:PROCMON_NODE_NAME } else { $env:COMPUTERNAME }
if ((($Name + $env:COMPUTERNAME).ToLower() -replace '[^a-z0-9]', '') -like '*kvmdprovider*') {
    Write-Output "procmon is never installed on KVMDPROVIDER (it shows patient records)."; return
}
Write-Output "== procmon for $Name, linked to $Hub"
$tmp = Join-Path $env:TEMP ("procmon-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force -Path $tmp | Out-Null
try {
    $zip = Join-Path $tmp "procmon.zip"
    Invoke-WebRequest -UseBasicParsing "$Hub/node-link/bundle?code=$Code" -OutFile $zip
    Expand-Archive $zip -DestinationPath (Join-Path $tmp "x") -Force
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $tmp "x\projects\procmon\deploy\windows\setup.ps1") -Bundle $zip -Root $Root
    if ($LASTEXITCODE) { throw "setup failed ($LASTEXITCODE)" }

    Write-Output "== Linking to the hub"
    Push-Location $Root
    & (Join-Path $Root "procmon\.venv\Scripts\python.exe") -m procmon.link join $Hub $Code (Join-Path $Root "procmon\.env") $Name
    $ok = $LASTEXITCODE
    Pop-Location
    if ($ok) { throw "joining the hub failed" }

    # procmon reads .env at start: stop it (its apps keep running) and start it again through its login task
    Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" | Where-Object { $_.CommandLine -like '*-m procmon.app*' } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
    Start-Sleep 2
    schtasks /Run /TN "procmon-node-start" | Out-Null

    $menu = Join-Path ([Environment]::GetFolderPath("Programs")) "procmon.url"
    "[InternetShortcut]`r`nURL=$Hub/#machines`r`n" | Set-Content -Encoding ASCII $menu
    Write-Output "== Done: $Name shows on $Hub under Other machines within a minute. Start menu: procmon"
} finally {
    Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
}
