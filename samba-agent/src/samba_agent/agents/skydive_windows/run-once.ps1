$ErrorActionPreference='Stop'
Set-Location -LiteralPath $PSScriptRoot
$trial=Join-Path $PSScriptRoot 'SambaTrial.exe'
$id='__ID__'
if($id -cnotmatch '^[a-f0-9]{32}$'){throw 'unprepared'}
if((Get-FileHash -LiteralPath $trial).Hash -ne '__TRIAL_SHA__'){throw 'build mismatch'}
$pkg=Get-AppxPackage|Where-Object PackageFamilyName -eq 'OpenAI.Codex_2p2nqsd0c76g0'
# 검증된 Codex 판만 허용 — 판 번호와 Skydive.exe 지문이 짝으로 맞아야 한다(2026-12-22 auto-pc 8310 판 추가)
$known=@{'26.1215.5372.0'='AB09D43FF8FAD9BBF51A88C15612A996553191FD45F7C7CDB2A9DD2D5501CB6B';'26.1215.8310.0'='B9C5B521DAFA63BE31900B780543AE799D2C68947F91F89E4E73FF38F172FCD4'}
if (!$known.ContainsKey([string]$pkg.Version) -or $pkg.Status -ne 'Ok' -or $pkg.SignatureKind -ne 'Store' -or $pkg.IsDevelopmentMode) {throw 'package mismatch'}
if((Get-FileHash -LiteralPath (Join-Path $pkg.InstallLocation 'app/resources/skydive/Skydive.exe')).Hash -ne $known[[string]$pkg.Version]){throw 'image mismatch'}
if((Get-Process -Id $PID).SessionId -ne 1 -or !(Get-StartApps|Where-Object AppID -eq 'OpenAI.Codex_2p2nqsd0c76g0!Skydive')){throw 'no registration'}
if(@(Get-Process | Where-Object ProcessName -in 'SambaCheck01A28D24','Skydive','SambaTrial','SkydiveBridge').Count){throw 'existing process'}
$log=[ordered]@{id=$id;when_kst=Get-Date -Format 'yyyy-MM-dd HH:mm:ss';initial=0;uac=$false;activated=$false;receipt=$false}
$helper=$null;$pipe=$null;$reader=$null
Add-Type -TypeDefinition @'
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
public static class SkyClientCheck {
  [DllImport("kernel32.dll",SetLastError=true)]
  public static extern bool GetNamedPipeClientProcessId(SafePipeHandle pipe, out uint pid);
}
'@
$log|ConvertTo-Json|Out-File -Encoding utf8 -NoClobber -LiteralPath 'reserved.json'
try {
    $pipe=[IO.Pipes.NamedPipeServerStream]::new("SambaTrial$id",[IO.Pipes.PipeDirection]::In,1,[IO.Pipes.PipeTransmissionMode]::Byte,[IO.Pipes.PipeOptions]::Asynchronous)
    $conn=$pipe.BeginWaitForConnection($null,$null)
    if ((Get-Content -LiteralPath 'receiver.ready' -Raw -Encoding ascii) -cne $id){throw 'no tab'}
    $log.receiver_pid=__RECEIVER_PID__
    $log.receiver_mode='browser_tab'
    $helper=Start-Process -FilePath $trial -Verb RunAs -WindowStyle Hidden -WorkingDirectory $PSScriptRoot -PassThru
    $log.uac=$true
    if(!$conn.AsyncWaitHandle.WaitOne(6500)){throw 'no bridge'}
    $pipe.EndWaitForConnection($conn)
    [uint32]$peer=0
    if(![SkyClientCheck]::GetNamedPipeClientProcessId($pipe.SafePipeHandle,[ref]$peer) -or $peer -ne $helper.Id){throw 'wrong client'}
    $log.client_pid=$peer


    $reader=[IO.StreamReader]::new($pipe)
    while($true) {
        $read=$reader.ReadLineAsync()
        if(!$read.Wait(__WAIT_MS__)){throw 'timed out'}
        $line=$read.Result
        if($null -eq $line){break}
        $ev=$line|ConvertFrom-Json
        if($ev.id -cne $id){throw 'mismatched id'}
        $line|Out-File -LiteralPath 'bridge.jsonl' -Encoding utf8 -Append
        if ($ev.id -cne $id) {throw "mismatched id"}
        if($ev.stage -eq 'armed' -and $ev.data -eq $true -and !$log.activated -and !$helper.HasExited){
            if(@(Get-Process|Where-Object ProcessName -eq 'Skydive').Count){throw 'concurrent launch'}
            $log.activated=$true
            Start-Process -FilePath (Join-Path $env:WINDIR 'explorer.exe') -ArgumentList 'shell:AppsFolder\OpenAI.Codex_2p2nqsd0c76g0!Skydive' -WindowStyle Hidden
        }
    }
} catch {
    $log.error=$_.Exception.GetBaseException().GetType().Name
    $log.line=$_.InvocationInfo.ScriptLineNumber
    if($_.Exception.GetBaseException() -is [ComponentModel.Win32Exception]){$log.win32=$_.Exception.GetBaseException().NativeErrorCode}
} finally {
    if($helper -and $helper.WaitForExit(100000)){$log.bridge_exit=$helper.ExitCode}
    $log.receipt=Test-Path -LiteralPath 'receipt.txt' -PathType Leaf
    if($reader){$reader.Dispose()}
    if($pipe){$pipe.Dispose()}
    Start-Sleep -Milliseconds 1200
    $log.remaining=@(Get-Process|Where-Object ProcessName -in 'SambaCheck01A28D24','Skydive','SambaTrial','SkydiveBridge').Count
    $log.ended_kst=Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
    $log|ConvertTo-Json|Out-File -LiteralPath 'outcome.json' -NoClobber -Encoding utf8
}
if($log.error -or !$log.receipt -or $log.bridge_exit -ne 0 -or $log.remaining -ne 0){exit 2}
