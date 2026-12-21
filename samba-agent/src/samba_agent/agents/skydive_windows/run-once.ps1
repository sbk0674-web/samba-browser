$ErrorActionPreference='Stop'
Set-Location -LiteralPath $PSScriptRoot
$trial=Join-Path $PSScriptRoot 'SambaTrial.exe'
$form=Join-Path $PSScriptRoot 'SambaCheck01A28D24.exe'
$id='__ID__'
if($id -cnotmatch '^[a-f0-9]{32}$'){throw 'unprepared'}
if((Get-FileHash -LiteralPath $trial).Hash -ne '__TRIAL_SHA__' -or (Get-FileHash -LiteralPath $form).Hash -ne '__FORM_SHA__'){throw 'build mismatch'}
$pkg=Get-AppxPackage|Where-Object PackageFamilyName -eq 'OpenAI.Codex_2p2nqsd0c76g0'
if ($pkg.Version -ne '26.1215.5372.0' -or $pkg.Status -ne 'Ok' -or $pkg.SignatureKind -ne 'Store' -or $pkg.IsDevelopmentMode) {throw 'package mismatch'}
if((Get-FileHash -LiteralPath (Join-Path $pkg.InstallLocation 'app/resources/skydive/Skydive.exe')).Hash -ne 'AB09D43FF8FAD9BBF51A88C15612A996553191FD45F7C7CDB2A9DD2D5501CB6B'){throw 'image mismatch'}
if((Get-Process -Id $PID).SessionId -ne 1 -or !(Get-StartApps|Where-Object AppID -eq 'OpenAI.Codex_2p2nqsd0c76g0!Skydive')){throw 'no registration'}
if(@(Get-Process | Where-Object ProcessName -in 'SambaCheck01A28D24','Skydive','SambaTrial','SkydiveBridge').Count){throw 'existing process'}
$log=[ordered]@{id=$id;when_kst=Get-Date -Format 'yyyy-MM-dd HH:mm:ss';initial=0;uac=$false;activated=$false;receipt=$false}
$fp=$null;$helper=$null;$pipe=$null;$reader=$null;$receipt=$null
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
    $psi=[Diagnostics.ProcessStartInfo]::new()
    $psi.FileName=$form
    $psi.WorkingDirectory=$PSScriptRoot
    $psi.UseShellExecute=$false
    $psi.RedirectStandardInput=$true
    $psi.RedirectStandardOutput=$true
    $psi.StandardOutputEncoding=[Text.UTF8Encoding]::new($false)
    $psi.CreateNoWindow=$true
    $fp=[Diagnostics.Process]::Start($psi)
    $fp.StandardInput.WriteLine($id)
    $fp.StandardInput.Close()
    $ready=$fp.StandardOutput.ReadLineAsync()
    if(!$ready.Wait(6000) -or $ready.Result -cne "$id ready"){throw 'no form'}
    $receipt=$fp.StandardOutput.ReadLineAsync()
    $fp.Refresh()
    if ($fp.MainWindowTitle -cne 'Samba Receipt Check') {throw 'invalid window'}
    $log.receiver_pid=$fp.Id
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
        if(!$read.Wait(116000)){throw 'timed out'}
        $line=$read.Result
        if($null -eq $line){break}
        $ev=$line|ConvertFrom-Json
        if($ev.id -cne $id){throw 'mismatched id'}
        $line|Out-File -LiteralPath 'bridge.jsonl' -Encoding utf8 -Append
        if ($ev.id -cne $id) {throw "mismatched id"}
        if($ev.stage -eq 'armed' -and $ev.data -eq $true -and !$log.activated -and !$helper.HasExited -and !$fp.HasExited){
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
    if($receipt -and $receipt.Wait(600) -and $receipt.Result -cmatch ('\A' + $id + ' E (?:NONE|HOLD|(?:DEPT|BRAND) [1-9][0-9]{0,9} [A-Za-z0-9가-힣.-]{1,24})\z')){
        $log.receipt=$true
        $receipt.Result | Out-File -NoClobber -LiteralPath 'receipt.txt' -Encoding utf8
    }
    if($fp -and !$fp.HasExited){
        [void]$fp.CloseMainWindow()
        if(!$fp.WaitForExit(1800)){$fp.Kill(); [void]$fp.WaitForExit(2500)}
    }
    if($reader){$reader.Dispose()}
    if($pipe){$pipe.Dispose()}
    Start-Sleep -Milliseconds 1200
    $log.remaining=@(Get-Process|Where-Object ProcessName -in 'SambaCheck01A28D24','Skydive','SambaTrial','SkydiveBridge').Count
    $log.ended_kst=Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
    $log|ConvertTo-Json|Out-File -LiteralPath 'outcome.json' -NoClobber -Encoding utf8
}
if($log.error -or !$log.receipt -or $log.bridge_exit -ne 0 -or $log.remaining -ne 0){exit 2}
