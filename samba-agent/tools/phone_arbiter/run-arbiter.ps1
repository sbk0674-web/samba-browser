# 폰 관제탑 실행기 — 꺼지면 10초 뒤 다시 띄운다. 작업 스케줄러 'SambaPhoneArbiter'(로그온)가 run-hidden.vbs 로 부른다.
$ErrorActionPreference = 'Continue'
$created = $false
$mutex = New-Object System.Threading.Mutex($true, 'Local\SambaPhoneArbiter', [ref]$created)
if (-not $created) { exit 0 }
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$agent = Split-Path -Parent (Split-Path -Parent $here)
$py = Join-Path $agent '.venv\Scripts\python.exe'
$log = 'C:\Users\canno\workspace\phone-locks\arbiter.out'
while ($true) {
  $p = Start-Process -FilePath $py -ArgumentList '-X', 'utf8', (Join-Path $here 'arbiter.py') `
    -WindowStyle Hidden -PassThru -RedirectStandardError $log
  $p.WaitForExit()
  Add-Content -Path 'C:\Users\canno\workspace\phone-locks\arbiter.log' -Value ((Get-Date -Format 'MM-dd HH:mm:ss') + " 관제탑 종료(code $($p.ExitCode)) — 10초 뒤 다시") -Encoding utf8
  Start-Sleep -Seconds 10
}
