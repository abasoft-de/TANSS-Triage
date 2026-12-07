<#
    Usage: .\deploy.ps1 -Server tanss-host [-DryRun]

    Autor: SO, (c) abasoft GmbH 2026-09-10
    Datei: deploy.ps1
    Beschreibung: Rollt TANSS-Triage nach /home/tanss/listings/TANSS-Triage
                  aus (gleiches Muster wie MCP-Server-TANSS-Remote), legt bei
                  Bedarf das venv an, installiert die Abhängigkeiten und
                  zeigt zum Schluss --version als Selbsttest. .env,
                  config.toml und state.db auf dem Server bleiben unberührt.
                  Mit -DryRun wird nur gezeigt, was passieren würde.
                  Anmeldung: Klappt sie per Schlüssel (-Key oder ssh-agent),
                  fragt das Skript nichts. Sonst fragt es das Passwort
                  einmal ab und reicht es über SSH_ASKPASS an alle ssh- und
                  scp-Aufrufe weiter (wie sshpass, das es für Windows nicht
                  gibt). Ohne Rückfrage geht es mit der Umgebungsvariable
                  TANSS_DEPLOY_PASSWORD.
    Letzte Änderung: 2026-12-04
#>

param(
    [string]$Server = "192.168.38.13",
    [string]$User = "tanss",
    [int]$Port = 22,
    [string]$Key = "",
    [string]$TargetDir = "/home/tanss/listings/TANSS-Triage",
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

# Hilfsprogramm für SSH_ASKPASS: ssh startet es, statt selbst nach dem
# Passwort zu fragen, und liest das Passwort von dessen Ausgabe. Es gibt
# nur die Umgebungsvariable aus - das Passwort steht in keiner Datei und
# auf keiner Befehlszeile. UTF-8 ohne BOM, damit Umlaute ankommen.
$AskPassScript = @(
    '@echo off',
    'powershell.exe -NoProfile -NonInteractive -Command "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false; [Console]::Out.Write($env:TANSS_DEPLOY_SSH_SECRET)"'
)

function Test-KeyLogin($Options, $Address) {
    <# Klappt die Anmeldung ohne Passwort? Liefert "ok", "password"
       (Server will ein Passwort) oder die Fehlermeldung von ssh.
       BatchMode verbietet jede Rückfrage; accept-new nimmt den
       Hostschlüssel eines noch unbekannten Servers auf (wie ein "yes"
       beim ersten Verbinden), ein geänderter bleibt ein Fehler. #>
    $ErrorActionPreference = "Continue"
    $Output = & ssh @Options -o BatchMode=yes `
        -o StrictHostKeyChecking=accept-new $Address "true" 2>&1
    if ($LASTEXITCODE -eq 0) { return "ok" }
    $Text = ($Output | ForEach-Object { "$_" }) -join "`n"
    if ($Text -match "Permission denied") { return "password" }
    return $Text
}

$SourceDir = $PSScriptRoot

# Was ausgerollt wird. .env, config.toml und state.db fehlen mit Absicht:
# das ist Laufzeitzustand des Servers.
$Files = @("pyproject.toml", "VERSION", "CHANGELOG.md", "README.md",
           ".env.example", "config.example.toml")
$Directories = @("src", "deploy")

$SshOptions = @("-p", "$Port")
$ScpOptions = @("-P", "$Port")
if ($Key) {
    if (-not (Test-Path $Key)) {
        Write-Host "FEHLER  Schlüssel $Key gibt es nicht." -ForegroundColor Red
        exit 2
    }
    $SshOptions += @("-i", $Key)
    $ScpOptions += @("-i", $Key)
}
$Address = "$User@$Server"

$Version = (Get-Content (Join-Path $SourceDir "VERSION") -TotalCount 1).Trim()
Write-Host "Ausrollen von TANSS-Triage $Version nach ${Address}:$TargetDir"
Write-Host ""

if ($DryRun) {
    Write-Host "-DryRun gesetzt: es wird nichts kopiert." -ForegroundColor Cyan
    Write-Host "Es würde laufen:"
    Write-Host "  Anmeldung per Schlüssel, sonst Passwort einmal abfragen"
    Write-Host "  ssh $Address mkdir -p $TargetDir"
    Write-Host "  scp $($Files -join ', ') ${Address}:$TargetDir/"
    Write-Host "  scp -r $($Directories -join ', ') ${Address}:$TargetDir/"
    Write-Host "  ssh $Address 'python3 -m venv .venv && pip install .'"
    Write-Host "  ssh $Address 'cd $TargetDir && .venv/bin/python -m tanss_triage --version'"
    exit 0
}

$AskPassDir = ""
try {
    Write-Host "Anmeldung prüfen"
    $Login = Test-KeyLogin $SshOptions $Address
    if ($Login -eq "ok") {
        Write-Host "  per Schlüssel - kein Passwort nötig"
    } elseif ($Login -eq "password") {
        if ($env:TANSS_DEPLOY_PASSWORD) {
            Write-Host "  Passwort aus TANSS_DEPLOY_PASSWORD"
            $env:TANSS_DEPLOY_SSH_SECRET = $env:TANSS_DEPLOY_PASSWORD
        } else {
            $Secure = Read-Host "  Passwort für $Address" -AsSecureString
            $Pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Secure)
            try {
                $env:TANSS_DEPLOY_SSH_SECRET =
                    [Runtime.InteropServices.Marshal]::PtrToStringBSTR($Pointer)
            } finally {
                [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($Pointer)
            }
        }
        # Das Hilfsprogramm liegt in einem eigenen Temp-Ordner und wird im
        # finally wieder gelöscht, ebenso die Umgebungsvariablen - sonst
        # blieben sie in der aufrufenden PowerShell-Sitzung stehen.
        $AskPassDir = Join-Path $env:TEMP ("tanss-deploy-" + [guid]::NewGuid())
        New-Item -ItemType Directory $AskPassDir | Out-Null
        $AskPass = Join-Path $AskPassDir "askpass.cmd"
        Set-Content -Path $AskPass -Encoding ascii -Value $AskPassScript
        $env:SSH_ASKPASS = $AskPass
        $env:SSH_ASKPASS_REQUIRE = "force"
        # Ein falsches Passwort nicht dreimal hintereinander versuchen.
        $SshOptions += @("-o", "NumberOfPasswordPrompts=1")
        $ScpOptions += @("-o", "NumberOfPasswordPrompts=1")
    } else {
        Write-Host "FEHLER  Keine Verbindung zu ${Address}:" -ForegroundColor Red
        Write-Host $Login
        exit 1
    }

    Write-Host "1/4  Verzeichnis anlegen"
    & ssh @SshOptions $Address "mkdir -p $TargetDir"
    if ($LASTEXITCODE -ne 0) {
        Write-Host "FEHLER  ssh scheiterte (Code $LASTEXITCODE)$(if ($AskPassDir) { ' - Passwort falsch?' })." -ForegroundColor Red
        exit 1
    }

    Write-Host "2/4  Dateien kopieren"
    $FullPaths = $Files | ForEach-Object { Join-Path $SourceDir $_ }
    & scp @ScpOptions @FullPaths "${Address}:$TargetDir/"
    if ($LASTEXITCODE -ne 0) { Write-Host "FEHLER  scp scheiterte." -ForegroundColor Red; exit 1 }
    foreach ($directory in $Directories) {
        & scp -r @ScpOptions (Join-Path $SourceDir $directory) "${Address}:$TargetDir/"
        if ($LASTEXITCODE -ne 0) { Write-Host "FEHLER  scp $directory scheiterte." -ForegroundColor Red; exit 1 }
    }

    Write-Host "3/4  venv und Abhängigkeiten"
    $Setup = "cd $TargetDir; " +
             "if [ ! -x .venv/bin/python ]; then python3 -m venv .venv; fi; " +
             ".venv/bin/pip install --quiet --upgrade pip; " +
             ".venv/bin/pip install --quiet ."
    & ssh @SshOptions $Address $Setup
    if ($LASTEXITCODE -ne 0) { Write-Host "FEHLER  Installation scheiterte." -ForegroundColor Red; exit 1 }

    Write-Host "4/4  Selbsttest"
    # cd ist Pflicht: das Programm sucht .env/config.toml/VERSION im
    # Arbeitsverzeichnis (bzw. unter TANSS_TRIAGE_HOME).
    & ssh @SshOptions $Address "cd $TargetDir && .venv/bin/python -m tanss_triage --version"
    $Code = $LASTEXITCODE
    Write-Host ""
    if ($Code -eq 0) {
        Write-Host "Ausgerollt. Nächste Schritte auf dem Server:" -ForegroundColor Green
        Write-Host "  - .env und config.toml anlegen (Vorlagen liegen daneben)"
        Write-Host "  - systemd-Unit installieren: deploy/tanss-triage.service"
        Write-Host "  - Dienst neu starten: systemctl restart tanss-triage"
    } else {
        Write-Host "Ausgerollt, aber der Selbsttest meldet Fehler (Code $Code)." -ForegroundColor Yellow
    }
    exit $Code
} finally {
    Remove-Item Env:\TANSS_DEPLOY_SSH_SECRET -ErrorAction SilentlyContinue
    if ($AskPassDir) {
        Remove-Item Env:\SSH_ASKPASS, Env:\SSH_ASKPASS_REQUIRE `
            -ErrorAction SilentlyContinue
        Remove-Item -Recurse -Force $AskPassDir -ErrorAction SilentlyContinue
    }
}
