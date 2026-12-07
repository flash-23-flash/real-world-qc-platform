param(
  [string]$Root = 'D:\vln-recordings',
  [int]$Port = 8094,
  [string]$QcRoot = '',
  [string]$AnnotationsRoot = ''
)
$ErrorActionPreference = 'Stop'
$scriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = Join-Path (Split-Path (Split-Path $scriptRoot -Parent) -Parent) '.tmp\vln-replay-tools\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) { $python = 'python' }
if (-not $QcRoot) { $QcRoot = Join-Path (Split-Path $Root -Parent) ((Split-Path $Root -Leaf) + '.qc-sidecar') }
$args = @('-u', (Join-Path $scriptRoot 'timeline_server.py'), '--root', $Root, '--cache', (Join-Path $Root '.timeline-cache'), '--static', (Join-Path $scriptRoot 'replay_static'), '--port', $Port, '--entry', 'qc.html', '--qc-root', $QcRoot)
if ($AnnotationsRoot) { $args += @('--annotations-root', $AnnotationsRoot) }
Write-Host "Independent QC platform: http://127.0.0.1:$Port/qc.html"
Write-Host "Raw recordings are read-only; QC sidecar: $QcRoot"
& $python @args
