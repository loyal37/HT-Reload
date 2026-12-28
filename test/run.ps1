# End-to-end check against the stand-in host:
#   - a pak present at startup is left alone and a container published afterwards is mounted once,
#     on the host's main thread, followed by a collection request;
#   - a probe requested through the command file finds what refers to the superseded package;
#   - once a second version of the container is mounted, the first one is unmounted on request and
#     its files are deleted, while the second stays mounted; a container published later with a
#     lower number is not touched;
#   - replacing the core while the host runs brings up a new core that still answers commands and
#     does not mount the container a second time.
# Keep this file ASCII: Windows PowerShell 5.1 reads BOM-less scripts in the system code page.
param([switch]$Readback)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot
& (Join-Path $root 'build.ps1') -Test -Readback:$Readback

$testRoot = Join-Path $root 'build\test'
if ($Readback) {
    & (Join-Path $testRoot 'Readback.exe')
    if ($LASTEXITCODE -ne 0) { throw 'D3D12 WARP test failed' }
}
$win64 = Join-Path $testRoot 'HT\Binaries\Win64'
$paks = Join-Path $testRoot 'HT\Content\Paks'
if (Test-Path $paks) { Remove-Item -Recurse -Force $paks }
New-Item -ItemType Directory -Force (Join-Path $paks 'MOD\base'), (Join-Path $paks 'MOD\hot') | Out-Null
Set-Content (Join-Path $paks 'MOD\base\base_P.pak') 'startup pak'
Get-ChildItem $win64 -Filter 'HTReload*' | Remove-Item -Force
Remove-Item (Join-Path $win64 'host.quit') -ErrorAction SilentlyContinue
Copy-Item (Join-Path $root 'build\HTReload.asi'), (Join-Path $root 'build\HTReload.core.dll') $win64 -Force
$log = Join-Path $win64 'HTReload.log'
$report = Join-Path $win64 'HTReload.probe.txt'
$answers = Join-Path $win64 'HTReload.out.txt'

$stdout = Join-Path $testRoot 'host.out.txt'
$process = Start-Process (Join-Path $win64 'HTGame.exe') -WorkingDirectory $win64 -PassThru -NoNewWindow -RedirectStandardOutput $stdout
$null = $process.Handle  # keeps ExitCode available after the process ends

# The plugin keeps its log open for writing, so it has to be read with write sharing allowed.
function Read-Shared([string]$path) {
    if (-not (Test-Path $path)) { return '' }
    $stream = [IO.File]::Open($path, 'Open', 'Read', 'ReadWrite, Delete')
    try { (New-Object IO.StreamReader $stream, ([Text.Encoding]::UTF8)).ReadToEnd() } finally { $stream.Dispose() }
}

function Wait-Log([string]$what, [scriptblock]$condition, [int]$seconds = 30) {
    $deadline = (Get-Date).AddSeconds($seconds)
    while (-not (& $condition (Read-Shared $log))) {
        if ($process.HasExited -or (Get-Date) -gt $deadline) {
            Write-Host (Read-Shared $log)
            throw "Timed out waiting for: $what"
        }
        Start-Sleep -Milliseconds 300
    }
}

function Count([string]$text, [string]$part) { ([regex]::Matches($text, [regex]::Escape($part))).Count }

function Send-Command([string]$line) {
    $before = Count (Read-Shared $log) $line
    [IO.File]::WriteAllText((Join-Path $win64 'HTReload.cmd.txt'), "$line`r`n")
    # Each command is logged once when it starts and once when it is done.
    $deadline = (Get-Date).AddSeconds(30)
    while ((Count (Read-Shared $log) $line) -lt $before + 2) {
        if ($process.HasExited -or (Get-Date) -gt $deadline) {
            Write-Host (Read-Shared $log)
            throw "Timed out waiting for command: $line"
        }
        Start-Sleep -Milliseconds 300
    }
}

function Test-McpHost([int]$generation) {
    $python = $env:HTRELOAD_PYTHON
    if (!$python -and (Test-Path 'D:\Python312\python.exe')) { $python = 'D:\Python312\python.exe' }
    if (!$python) { $python = (Get-Command python.exe -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source) }
    if (!$python -or $python -like '*\WindowsApps\*') {
        Write-Warning 'Python unavailable, skipping MCP integration checks'
        return
    }
    & $python -B (Join-Path $PSScriptRoot 'mcp_host.py') $process.Id $generation
    if ($LASTEXITCODE -ne 0) {
        Set-Content (Join-Path $win64 'host.quit') 'quit'
        $null = $process.WaitForExit(20000)
        throw "MCP host test failed in generation $generation"
    }
}

$ready = 'Ready:'
Wait-Log 'the core to become ready' { param($text) $text.Contains($ready) }

# Publish the way the packager does: complete temporary files renamed into place one by one.
$hot = Join-Path $paks 'MOD\hot'
function Publish([string]$name) {
    foreach ($extension in 'pak', 'utoc', 'ucas') {
        $temporary = Join-Path $hot "$name.$extension.tmp"
        if ($extension -eq 'utoc') {
            # A real table of contents naming the one package the stand-in host has loaded.
            & (Join-Path $win64 'HTGame.exe') --write-utoc $temporary
            if ($LASTEXITCODE -ne 0) { throw 'Could not write the test container index.' }
        } else {
            Set-Content $temporary "container $extension"
        }
        Rename-Item $temporary "$name.$extension"
        Start-Sleep -Milliseconds 200
    }
}

# True when the file can be opened for deletion, i.e. nobody holds it the way the engine holds a mounted container.
function Test-Deletable([string]$path) {
    try {
        $stream = New-Object IO.FileStream($path, [IO.FileMode]::Open, [Security.AccessControl.FileSystemRights]::Delete, ([IO.FileShare]'ReadWrite, Delete'), 4096, [IO.FileOptions]::None)
        $stream.Dispose()
        return $true
    } catch { return $false }
}

Publish 'hot_1_P'
Wait-Log 'the container to be mounted' { param($text) $text.Contains('IPakFile') }

Send-Command 'probe manual hot'
$probe = if (Test-Path $report) { Get-Content $report -Raw -Encoding UTF8 } else { '' }

# A second version of the same content makes the first one redundant; the first can then be unmounted.
Send-Command 'unmount'
$tooEarly = Read-Shared $answers
Test-McpHost 0
Publish 'hot_2_P'
Wait-Log 'the second version to be mounted' { param($text) (Count $text 'IPakFile') -ge 2 }
$heldBefore = -not (Test-Deletable (Join-Path $hot 'hot_1_P.ucas'))
Send-Command 'unmount'
$unmount = Read-Shared $answers
$oldLeft = @(Get-ChildItem $hot -Filter 'hot_1_P.*').Count
$newHeld = -not (Test-Deletable (Join-Path $hot 'hot_2_P.ucas'))

# A container published afterwards with a lower number does not take over, and is not an old version either.
Publish 'hot_0_P'
Wait-Log 'the low-numbered container to be mounted' { param($text) (Count $text 'IPakFile') -ge 3 }
Send-Command 'unmount'
$lowNumber = Read-Shared $answers
$lowLeft = @(Get-ChildItem $hot -Filter 'hot_0_P.*').Count
$currentLeft = @(Get-ChildItem $hot -Filter 'hot_2_P.*').Count

# Replace the core while the host keeps running.
Start-Sleep -Seconds 2
Copy-Item (Join-Path $root 'build\HTReload.core.dll') (Join-Path $win64 'HTReload.core.dll') -Force
(Get-Item (Join-Path $win64 'HTReload.core.dll')).LastWriteTime = Get-Date
Wait-Log 'the replaced core to become ready' { param($text) (Count $text $ready) -ge 2 }
Send-Command 'objects T_Body'
$objects = Read-Shared $answers
Test-McpHost 1

Set-Content (Join-Path $win64 'host.quit') 'quit'
if (-not $process.WaitForExit(20000)) { $process.Kill() }
$process.WaitForExit()
Write-Host '--- host output ---'
Get-Content $stdout
Write-Host '--- HTReload.log ---'
Write-Host (Read-Shared $log)
Write-Host '--- HTReload.probe.txt ---'
Write-Host $probe
Write-Host '--- HTReload.out.txt ---'
Write-Host $tooEarly
Write-Host $unmount
Write-Host $lowNumber
Write-Host $objects
Write-Host "--- host exit code: $($process.ExitCode) ---"
if ($process.ExitCode -ne 0) { throw 'Test failed' }

# With one version mounted nothing is redundant. With two, exactly the older one is unmounted, on
# the host's main thread, and its three files are deleted. A container that arrives later with a
# lower number is left alone, and so is the current version.
$hostOutput = Get-Content $stdout -Raw
if ($tooEarly.Contains('hot_')) { throw 'An unmount was attempted while only one version was mounted.' }
if (-not $heldBefore) { throw 'The host did not hold the mounted container open.' }
if ((Count $hostOutput 'host: unmount call') -ne 1 -or -not $hostOutput.Contains('found=1 -> OK')) { throw 'The host did not see exactly one correct unmount call.' }
if (-not $unmount.Contains('hot_1_P')) { throw 'The unmount answer does not name the old version.' }
if ($unmount.Contains('hot_2_P')) { throw 'The unmount answer names the current version.' }
if ($oldLeft -ne 0) { throw "Files of the old version are left after the unmount: $oldLeft" }
if (-not $newHeld) { throw 'The current version is no longer held open.' }
if ($lowNumber.Contains('hot_')) { throw 'The container with the lower number was taken for an old version.' }
if ($lowLeft -ne 3) { throw "Files of the container with the lower number are missing: $lowLeft of 3 left" }
if ($currentLeft -ne 3) { throw "Files of the current version are missing: $currentLeft of 3 left" }

# The probe must find the loaded texture, its root flag, the object that points at it directly and
# the object that holds it through a heap block, and must not blame unrelated objects.
foreach ($expected in 'Texture2D /Game/Characters/Test/T_Body.T_Body', '[RootSet]',
                      'Keeper /Game/Other.DirectKeeper +0x30 -> T', 'Keeper /Game/Other.ArrayKeeper +0x38 -> ') {
    if (-not $probe.Contains($expected)) { throw "Probe report lacks: $expected" }
}
if ($probe.Contains('Filler')) { throw 'Probe report blames an unrelated object.' }
if (-not $objects.Contains('Texture2D  /Game/Characters/Test/T_Body.T_Body')) { throw 'The replaced core did not answer the objects query.' }
Write-Host 'Test passed'
