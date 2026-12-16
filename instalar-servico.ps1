# Instala o Painel Solar como tarefa agendada do Windows: inicia sozinho quando voce faz login,
# sem janela, reinicia se cair. Coleta e painel web rodam no mesmo processo (painel.py).
#
# Uso (PowerShell, na pasta do projeto):
#   .\instalar-servico.ps1            instala e inicia
#   .\instalar-servico.ps1 -Remover   desinstala
# Rode como Administrador para o script tambem liberar a porta no firewall (rede privada).

param([switch]$Remover)
$ErrorActionPreference = 'Stop'
$nome  = 'PainelSolar'
$regra = 'Painel Solar (web)'
$pasta = Split-Path -Parent $MyInvocation.MyCommand.Path
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

if ($Remover) {
    Stop-ScheduledTask -TaskName $nome -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $nome -Confirm:$false -ErrorAction SilentlyContinue
    if ($admin) { Remove-NetFirewallRule -DisplayName $regra -ErrorAction SilentlyContinue }
    Write-Host 'Tarefa removida. (A regra de firewall so e removida se este script rodar como Administrador.)'
    return
}

$pyw = Join-Path $pasta '.venv\Scripts\pythonw.exe'
if (-not (Test-Path $pyw))  { throw "Nao achei $pyw. Confira se o venv esta em .venv dentro da pasta do projeto." }
if (-not (Test-Path (Join-Path $pasta 'painel.py')))  { throw 'painel.py nao esta nesta pasta.' }
if (-not (Test-Path (Join-Path $pasta 'config.ini'))) { throw 'Falta o config.ini (copie de config.example.ini e ajuste).' }

$porta = 8080
$m = Select-String -Path (Join-Path $pasta 'config.ini') -Pattern '^\s*porta_web\s*=\s*(\d+)' | Select-Object -First 1
if ($m) { $porta = [int]$m.Matches[0].Groups[1].Value }

# se ja existia, para antes de recriar
Stop-ScheduledTask -TaskName $nome -ErrorAction SilentlyContinue

$usuario  = "$env:USERDOMAIN\$env:USERNAME"
$acao     = New-ScheduledTaskAction -Execute $pyw -Argument 'painel.py --log painel.log' -WorkingDirectory $pasta
$gatilho  = New-ScheduledTaskTrigger -AtLogOn -User $usuario
$config   = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
            -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
            -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $usuario -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $nome -Action $acao -Trigger $gatilho -Settings $config -Principal $principal -Force | Out-Null

if ($admin) {
    if (-not (Get-NetFirewallRule -DisplayName $regra -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -DisplayName $regra -Direction Inbound -Protocol TCP -LocalPort $porta -Profile Private -Action Allow | Out-Null
    }
    Write-Host "Firewall: porta $porta liberada na rede privada."
} else {
    Write-Host "Aviso: sem Administrador, a porta $porta nao foi liberada no firewall. O painel abre neste PC; para abrir de outros aparelhos, rode de novo como Administrador."
}

Start-ScheduledTask -TaskName $nome
Start-Sleep -Seconds 4
try {
    $r = Invoke-WebRequest -Uri "http://localhost:$porta/api/resumo" -UseBasicParsing -TimeoutSec 8
    Write-Host "OK: painel respondendo em http://localhost:$porta (status $($r.StatusCode))."
} catch {
    Write-Host "A tarefa foi criada, mas o painel ainda nao respondeu. Veja o arquivo painel.log na pasta do projeto."
}
Write-Host "Log: $(Join-Path $pasta 'painel.log')"
