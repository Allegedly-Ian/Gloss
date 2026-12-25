# Windows desktop check: run only against the newly built portable ZIP.
$ErrorActionPreference = 'Stop'
$root = Join-Path ([IO.Path]::GetTempPath()) ('Gloss smoke ' + [guid]::NewGuid())
$oldData = $env:GLOSS_DATA_DIR
$oldDb = $env:GLOSS_DB_PATH
$oldProfile = $env:WEBVIEW2_USER_DATA_FOLDER
try {
    Expand-Archive -LiteralPath $args[0] -DestinationPath $root
    $env:GLOSS_DATA_DIR = Join-Path $root 'papers'
    $env:GLOSS_DB_PATH = $null
    $env:WEBVIEW2_USER_DATA_FOLDER = Join-Path $root 'webview'
    $app = Start-Process -FilePath (Join-Path $root 'Gloss/Gloss.exe') -PassThru
    try {
        $deadline = [DateTime]::UtcNow.AddSeconds(50)
        do {
            Start-Sleep -Milliseconds 300
            $app.Refresh()
            if ($app.HasExited) { throw "Startup exited: $($app.ExitCode)" }
        } while ($app.MainWindowTitle -ne 'Gloss' -and [DateTime]::UtcNow -lt $deadline)
        if ($app.MainWindowTitle -ne 'Gloss' -or !(Test-Path "$root/papers/gloss.db")) {
            throw 'The local WebView2 page did not load'
        }
        Start-Sleep -Seconds 2
        if (!$app.CloseMainWindow() -or !$app.WaitForExit(20000) -or $app.ExitCode -ne 0) {
            throw 'The editor did not acknowledge window close and exit cleanly'
        }
        Write-Output 'Gloss.exe: opened local editor in WebView2, acknowledged close and exited.'
    } finally {
        if (!$app.HasExited) { $app.Kill() }
    }
} finally {
    $env:GLOSS_DATA_DIR = $oldData
    $env:GLOSS_DB_PATH = $oldDb
    $env:WEBVIEW2_USER_DATA_FOLDER = $oldProfile
    # Browser subprocesses can hold the disposable profile briefly after exit.
    Start-Sleep -Seconds 2
    Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
}
