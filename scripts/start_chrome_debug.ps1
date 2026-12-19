<#
.SYNOPSIS
    Launches a Chrome instance with remote debugging enabled, using a
    *copy* of your real profile (cookies included), so tipsxgs can attach
    to it (via TIPSXGS_CDP_ENDPOINT) and inherit the trust Cloudflare
    already has in your real browsing history/cookies.

.DESCRIPTION
    Real incident (2026-12-18/19): xgscore.io's Cloudflare protection
    reappears on every retry for a fresh/automated Chrome -- headless or
    not, with or without stealth patches. The one thing that has worked
    is the user's own real Chrome profile, with years of ordinary
    (non-automated) browsing history/cookies behind it.

    A first version of this script tried to attach --remote-debugging-port
    directly to the real, default profile -- Chrome silently refuses this
    (a security hardening change: remote debugging only works against a
    *non-default* --user-data-dir, no error, the port just never opens).
    This version instead COPIES your real profile's cookie/session data
    into a separate folder (.chrome-debug-profile/, gitignored, never
    committed -- it contains real session cookies) and launches Chrome
    against that copy with the debug port -- satisfying Chrome's
    non-default-profile requirement while still carrying your real,
    already-trusted cookies (including any Cloudflare clearance cookie).

.PARAMETER Refresh
    Re-copy your real profile's cookies into the debug profile even if
    one already exists (use this if xgscore.io starts getting
    re-challenged again and you've since solved it in your normal,
    everyday Chrome -- that resets the clearance cookie there, not here,
    until you refresh this copy).

.NOTES
    Close all Chrome windows before running this (needed either way: to
    safely read the real profile's cookie files, and because Chrome
    refuses a second instance of a profile that's still open elsewhere).

    Leave the Chrome window this opens running in the background. In a
    SEPARATE terminal, set TIPSXGS_CDP_ENDPOINT and run tipsxgs as usual:

        $env:TIPSXGS_CDP_ENDPOINT = "http://localhost:9222"
        python -m tipsxgs run -v
#>

param(
    [switch]$Refresh
)

$DebugPort = 9222
$RepoRoot = Split-Path -Parent $PSScriptRoot
$DebugProfileDir = Join-Path $RepoRoot ".chrome-debug-profile"
$RealProfileRoot = "$env:LocalAppData\Google\Chrome\User Data"

$ChromeCandidates = @(
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
    "$env:LocalAppData\Google\Chrome\Application\chrome.exe"
)
$ChromePath = $ChromeCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1

if (-not $ChromePath) {
    Write-Error "Não encontrei o chrome.exe nos caminhos habituais. Edita este script e define `$ChromePath manualmente."
    exit 1
}

$AlreadyRunning = Get-Process -Name "chrome" -ErrorAction SilentlyContinue
if ($AlreadyRunning) {
    Write-Warning "O Chrome já está aberto. Fecha TODAS as janelas do Chrome (verifica também a bandeja de ícones, junto ao relógio) e corre este script outra vez."
    exit 1
}

$CookiesExist = (Test-Path (Join-Path $DebugProfileDir "Default\Cookies")) -or (Test-Path (Join-Path $DebugProfileDir "Default\Network\Cookies"))
$NeedsCopy = $Refresh -or -not $CookiesExist
if ($NeedsCopy) {
    if (-not (Test-Path (Join-Path $RealProfileRoot "Default"))) {
        Write-Error "Não encontrei o teu perfil real do Chrome em '$RealProfileRoot\Default'. Edita este script e define `$RealProfileRoot manualmente."
        exit 1
    }
    Write-Host "A copiar o teu perfil real (cookies incluídos) para $DebugProfileDir ..."
    New-Item -ItemType Directory -Force -Path $DebugProfileDir | Out-Null
    Copy-Item -Path (Join-Path $RealProfileRoot "Default") -Destination $DebugProfileDir -Recurse -Force
    Copy-Item -Path (Join-Path $RealProfileRoot "Local State") -Destination $DebugProfileDir -Force -ErrorAction SilentlyContinue
    Write-Host "Cópia feita."
} else {
    Write-Host "Já existe uma cópia do perfil em $DebugProfileDir (usa -Refresh para a atualizar)."
}

Write-Host "A abrir o Chrome (perfil copiado) com depuração remota na porta $DebugPort..."
Start-Process -FilePath $ChromePath -ArgumentList @(
    "--remote-debugging-port=$DebugPort",
    "--user-data-dir=$DebugProfileDir",
    "https://xgscore.io/predictions/today"
)

Write-Host ""
Write-Host "Pronto. Se aparecer o desafio Cloudflare nesta janela, resolve-o agora."
Write-Host "Depois, deixa esta janela do Chrome aberta e, noutro terminal, corre:"
Write-Host ""
Write-Host '  $env:TIPSXGS_CDP_ENDPOINT = "http://localhost:9222"'
Write-Host "  python -m tipsxgs run -v"
Write-Host ""
