<#
.SYNOPSIS
    Launches your real, everyday Chrome with remote debugging enabled, so
    tipsxgs can attach to it (via TIPSXGS_CDP_ENDPOINT) instead of opening
    a fresh, automation-flagged browser.

.DESCRIPTION
    Real incident (2026-12-18): xgscore.io's Cloudflare protection
    reappears on every retry for a fresh/automated Chrome -- headless or
    not, with or without stealth patches, even after solving the
    interactive challenge by hand. The one thing that *has* worked is the
    user's own real Chrome profile, with years of ordinary (non-automated)
    browsing history/cookies behind it.

    This script closes nothing on its own: Chrome refuses to honour
    --remote-debugging-port on a profile that's already running without
    it, so you must close every other Chrome window FIRST (this script
    checks and warns if any are still open), then it relaunches Chrome
    using your normal default profile (NOT a separate/fresh one -- that
    would lose the whole point: a fresh profile has no trust built up at
    all) with the debug port open, and navigates straight to
    xgscore.io/predictions/today so you can solve any Cloudflare
    challenge once, right away.

.NOTES
    Leave the Chrome window this opens running in the background. In a
    SEPARATE terminal, set TIPSXGS_CDP_ENDPOINT and run tipsxgs as usual:

        $env:TIPSXGS_CDP_ENDPOINT = "http://localhost:9222"
        python -m tipsxgs run -v

    Using your everyday browser this way means tipsxgs can open/close
    tabs in it while it runs -- expected, not a bug.
#>

$DebugPort = 9222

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
    Write-Warning "O Chrome já está aberto. Tens de FECHAR todas as janelas do Chrome antes de continuar -- "
    Write-Warning "caso contrário esta nova instância ignora a porta de debug e liga-se à que já está aberta sem ela."
    Write-Host "Fecha o Chrome por completo (verifica também a bandeja de ícones, junto ao relógio) e corre este script outra vez."
    exit 1
}

Write-Host "A abrir o Chrome (perfil normal) com depuração remota na porta $DebugPort..."
Start-Process -FilePath $ChromePath -ArgumentList @(
    "--remote-debugging-port=$DebugPort",
    "https://xgscore.io/predictions/today"
)

Write-Host ""
Write-Host "Pronto. Se aparecer o desafio Cloudflare nesta janela, resolve-o agora."
Write-Host "Depois, deixa esta janela do Chrome aberta e, noutro terminal, corre:"
Write-Host ""
Write-Host '  $env:TIPSXGS_CDP_ENDPOINT = "http://localhost:9222"'
Write-Host "  python -m tipsxgs run -v"
Write-Host ""
