# ContextKB skalkrok for PowerShell.
#
# Ser till att kloner, fel och test- eller byggkorningar i terminalen blir handelser utan att du
# gor nagot. Laggs in i profilen av `ctxkb install --shell`, eller for hand:
#
#     . "C:\sokvag\till\contextkb\hooks\contextkb.ps1"
#
# Kroken skickar kommandoraden, mappen och utfallet till den lokala tjansten (127.0.0.1) och vantar
# aldrig pa svar. Tjansten avgor vad som lagras; vanliga kommandon lagras aldrig. Kor ingen tjanst
# hander ingenting.
#
# Installningar (miljovariabler, valfria):
#   CTXKB_URL         standard http://127.0.0.1:8765
#   CTXKB_TOKEN_FILE  standard ~\.context_kb\api_token

$global:CtxkbUrl = if ($env:CTXKB_URL) { $env:CTXKB_URL } else { "http://127.0.0.1:8765" }
$global:CtxkbTokenFile = if ($env:CTXKB_TOKEN_FILE) { $env:CTXKB_TOKEN_FILE } else { Join-Path $HOME ".context_kb\api_token" }
$global:CtxkbLastHistoryId = -1
$global:CtxkbClient = $null

function global:Send-ContextKBCommand {
    param(
        [Parameter(Mandatory = $true)][string]$CommandLine,
        [int]$ExitCode = 0,
        [string]$Cwd = (Get-Location).Path,
        [switch]$Wait
    )
    try {
        if (-not (Test-Path -LiteralPath $global:CtxkbTokenFile)) { return }
        $token = (Get-Content -Raw -LiteralPath $global:CtxkbTokenFile).Trim()
        if (-not $token) { return }
        Add-Type -AssemblyName System.Net.Http -ErrorAction SilentlyContinue
        if (-not $global:CtxkbClient) {
            $global:CtxkbClient = New-Object System.Net.Http.HttpClient
            $global:CtxkbClient.Timeout = [TimeSpan]::FromSeconds(2)
        }
        $body = @{ command = $CommandLine; exit_code = $ExitCode; cwd = $Cwd; shell = "powershell" } | ConvertTo-Json -Compress
        $request = New-Object System.Net.Http.HttpRequestMessage ([System.Net.Http.HttpMethod]::Post), "$($global:CtxkbUrl)/shell"
        $request.Headers.Authorization = New-Object System.Net.Http.Headers.AuthenticationHeaderValue "Bearer", $token
        $request.Content = New-Object System.Net.Http.StringContent $body, ([System.Text.Encoding]::UTF8), "application/json"
        $task = $global:CtxkbClient.SendAsync($request)
        if ($Wait) { [void]$task.Wait(3000) }
    } catch {
        # Kroken far aldrig stora terminalen.
    }
}

if (-not $global:CtxkbOriginalPrompt) {
    $global:CtxkbOriginalPrompt = $function:prompt
}

function global:prompt {
    $succeeded = $?
    $nativeCode = $global:LASTEXITCODE
    try {
        $last = Get-History -Count 1
        if ($last -and $last.Id -ne $global:CtxkbLastHistoryId) {
            $global:CtxkbLastHistoryId = $last.Id
            $code = if ($succeeded) { 0 } elseif ($nativeCode) { $nativeCode } else { 1 }
            Send-ContextKBCommand -CommandLine $last.CommandLine -ExitCode $code -Cwd (Get-Location).Path
        }
    } catch {
    }
    $global:LASTEXITCODE = $nativeCode
    if ($global:CtxkbOriginalPrompt) { & $global:CtxkbOriginalPrompt } else { "PS $(Get-Location)> " }
}
