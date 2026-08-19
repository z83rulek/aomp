<#
.SYNOPSIS
aomp batch launcher - same behavior as bin/batch.sh.

.DESCRIPTION
Encodes every video file in the given directories (top level only) and/or
explicit files. For each input directory the outputs go to a sibling
"<dirname>_out" folder (so same-named files in different dirs never collide);
explicit files are written next to the source file. Existing outputs are
skipped; failures are logged and the batch continues, with a failed-list file
recording them so a re-run only encodes the missing ones.

.PARAMETER Inputs
Directories (scanned at the top level only) and/or explicit video files.

.PARAMETER Out
Single output directory for all files (default: per input directory, sibling
"<dirname>_out").

.PARAMETER Workers
aomp workers per file (default: number of CPU cores).

.PARAMETER Ext
Extra video extensions to include (default: mp4 mkv mov avi m4v ts m2ts webm
wmv flv mpg mpeg vob).

.PARAMETER AomencArgs
Replace the default aomenc args (default:
"--cpu-used=6 --end-usage=q --cq-level=30").

.PARAMETER AompFlag
Extra flag passed through to every aomp call (repeatable).

.PARAMETER DryRun
Print the commands without running them.

.PARAMETER Log
Log file (default: batch.log).

.PARAMETER Failed
Failed-inputs list (default: batch.failed.txt).

.EXAMPLE
pwsh bin/batch.ps1 C:\videos -Workers 8

.EXAMPLE
pwsh bin/batch.ps1 C:\videos -DryRun -AompFlag --keep-temp
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0, ValueFromRemainingArguments = $true)]
    [string[]]$Inputs,

    [string]$Out,
    [int]$Workers = [Environment]::ProcessorCount,
    [string[]]$Ext = @('mp4','mkv','mov','avi','m4v','ts','m2ts','webm','wmv','flv','mpg','mpeg','vob'),
    [string]$AomencArgs = '--cpu-used=6 --end-usage=q --cq-level=30',
    [string[]]$AompFlag = @(),
    [switch]$DryRun,
    [string]$Log = 'batch.log',
    [string]$Failed = 'batch.failed.txt'
)

$dir = Split-Path -Parent $PSScriptRoot
$sep = [IO.Path]::PathSeparator
$env:PYTHONPATH = if ($env:PYTHONPATH) { "$dir$sep$env:PYTHONPATH" } else { $dir }
$py = if ($IsWindows) { 'python' } else { 'python3' }

function Log([string]$msg) {
    $msg | Tee-Object -FilePath $Log -Append
}

if ($Inputs.Count -eq 0) {
    Write-Error 'no input given; run Get-Help bin/batch.ps1 for usage'
    exit 2
}

$ok = 0
$fail = 0
$skip = 0

function Run-One([string]$src, [string]$dst) {
    if (Test-Path -LiteralPath $dst) {
        Log "SKIP $src (output exists: $dst)"
        $script:skip++
        return
    }
    $parent = Split-Path -Parent $dst
    if ($parent -and -not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Path $parent | Out-Null
    }

    $cmdArgs = @('-m', 'aomp', $src, '-o', $dst, '-w', "$Workers",
        '--quiet', '--aomenc-args', $AomencArgs) + $AompFlag
    $display = (@($py) + $cmdArgs | ForEach-Object {
        if ($_ -match '\s') { "'$_'" } else { $_ }
    }) -join ' '

    if ($DryRun) {
        Write-Output "$ $display"
        return
    }

    & $py @cmdArgs
    $rc = $LASTEXITCODE
    if ($rc -eq 0) {
        Log "OK   $src -> $dst"
        $script:ok++
    }
    elseif ($rc -eq 130) {
        Log "INTERRUPTED at $src"
        exit 130
    }
    else {
        Log "FAIL $src -> $dst (rc=$rc)"
        Add-Content -LiteralPath $Failed -Value $src
        $script:fail++
    }
}

$exts = $Ext | ForEach-Object { $_.TrimStart('.').ToLowerInvariant() }

foreach ($input in $Inputs) {
    if (Test-Path -LiteralPath $input -PathType Container) {
        $outdir = Join-Path (Split-Path -Parent $input) ((Split-Path -Leaf $input) + '_out')
        if ($Out) { $outdir = $Out }
        $files = Get-ChildItem -LiteralPath $input -File |
            Where-Object { $exts -contains $_.Extension.TrimStart('.').ToLowerInvariant() } |
            Sort-Object FullName
        if (-not $files) {
            Log "WARN no matching videos in $input"
            continue
        }
        foreach ($f in $files) {
            $base = [IO.Path]::GetFileNameWithoutExtension($f.Name)
            Run-One $f.FullName (Join-Path $outdir "$base.av1.mkv")
        }
    }
    elseif (Test-Path -LiteralPath $input -PathType Leaf) {
        $outdir = if ($Out) { $Out } else { Split-Path -Parent $input }
        $base = [IO.Path]::GetFileNameWithoutExtension((Split-Path -Leaf $input))
        Run-One $input (Join-Path $outdir "$base.av1.mkv")
    }
    else {
        Log "WARN no such file or directory: $input"
    }
}

Log "done: ok=$ok failed=$fail skipped=$skip"
if ($fail -gt 0) {
    Write-Error "failed inputs listed in $Failed"
    exit 1
}
