# Desktop only. Run from pwsh; a fresh directory contains both phases' local data.
param(
    [switch]$KeepArtifacts,
    [switch]$ProbeMemory, [switch]$ProbeInSessionHandoff, [switch]$ProbeUnread, [switch]$ProbeQuiet
)
$ErrorActionPreference='Stop'
if (!$env:DSH_NODE_EXECUTABLE -or !$env:DSH_INSTALL_DIR) { throw 'Run from a DSH Desktop shell' }
$parent = if ($KeepArtifacts) { '.artifacts' } else { '.work' }
$base = Join-Path (Resolve-Path "$PSScriptRoot/..") $parent
New-Item -ItemType Directory -Force -Path $base | Out-Null
if ((Get-Item -LiteralPath $base -Force).LinkType) { throw 'Redirected test directory' }
$name = 'routing-' + [guid]::NewGuid()
$root = Join-Path $base $name
New-Item -ItemType Directory -Path $root | Out-Null
Write-Host "Isolated test workspace: $root"
try {
    foreach ($phase in 'create','resume') {
        $start = [System.Diagnostics.ProcessStartInfo]::new($env:DSH_NODE_EXECUTABLE)
        $start.WorkingDirectory = $root
        $start.ArgumentList.Add('-e')
        $start.ArgumentList.Add((Get-Content "$PSScriptRoot/dsh-host.cjs" -Raw))
        $start.Environment['ELECTRON_RUN_AS_NODE']='1'
        $start.Environment['LOCALAPPDATA']=Join-Path $root 'appdata'
        $start.Environment['DSH_HOME']=Join-Path $root 'home'
        $start.Environment['DSH_PROFILE']='routing-test'
        $start.Environment['DSH_PROFILE_DIR']=Join-Path $root 'home/profiles/routing-test'
        $start.Environment['ROUTING_PHASE']=$phase
        $start.Environment['ROUTING_BRIDGE']=(Resolve-Path "$PSScriptRoot/../../src/pa/harnesses/dsh/bundle/index.js").Path
        $start.Environment['ROUTING_MEMORY_FOREGROUND'] = if ($ProbeMemory -and $phase -eq 'create') { "$PSScriptRoot/dsh-memory-foreground.cjs" } else { '' }
        $start.Environment['ROUTING_MEMORY_GOAL'] = if ($ProbeMemory -and $phase -eq 'create') { "$PSScriptRoot/dsh-memory-goal.cjs" } else { '' }
        $start.Environment['ROUTING_IN_SESSION_HANDOFF'] = if ($ProbeInSessionHandoff -and $phase -eq 'create') { "$PSScriptRoot/dsh-in-session-handoff.cjs" } else { '' }
        $start.Environment['ROUTING_UNREAD'] = [string][int]$ProbeUnread.IsPresent
        $start.Environment['ROUTING_QUIET'] = [string][int]$ProbeQuiet.IsPresent
        $start.UseShellExecute=$false
        $start.RedirectStandardOutput=$true
        $start.RedirectStandardError=$true
        $p=[System.Diagnostics.Process]::Start($start)
        $stderr=$p.StandardError.ReadToEndAsync()
        $stdout=$p.StandardOutput.ReadToEnd()
        $p.WaitForExit()
        Write-Host $stdout
        if ($stderr.Result) { Write-Host $stderr.Result }
        if ($p.ExitCode) { throw "DSH integration phase failed: $phase" }
    }
} finally {
    if (!$KeepArtifacts) {
        $actual = (Resolve-Path -LiteralPath $root).Path
        if ($actual -ne (Join-Path $base $name) -or (Get-Item -LiteralPath $actual -Force).LinkType) {
            throw 'Refusing to clean unexpected test directory'
        }
        Remove-Item -LiteralPath $actual -Recurse -Force
    }
}
