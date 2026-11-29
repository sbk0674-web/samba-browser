# 막힌 주문을 andrew 에게 알린다(예약 작업 SambaHarnessStuckNotify 가 1분마다 실행).
$dir = $PSScriptRoot
& "$dir\.venv\Scripts\python.exe" -X utf8 "$dir\supervisor\notify_andrew.py" *> $null
