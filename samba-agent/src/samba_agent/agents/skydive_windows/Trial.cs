// Single pre-compiled challenge. No CLI jobs, no persistence, no general RPC.
using System;
using System.IO;
using System.IO.Pipes;
using System.Diagnostics;
using System.Threading;
using System.Security.Principal;
using System.Web.Script.Serialization;
using System.Text;
using System.Linq;

namespace SkydiveBridge {
    static class Trial {
        static StreamWriter writer;
        static readonly object Sync = new object();
        static Process owned;
        static int session;
        static int closed;
        const string Id = "__ID__";
        const string Instruction = "__INSTRUCTION__";
        const long Expires = __EXPIRES__L;
        internal static void CheckExpiry() {
            if (DateTimeOffset.UtcNow.ToUnixTimeSeconds() >= Expires)
                throw new BridgeError("request_expired");
        }
        // 검증된 Codex 판의 Skydive 경로만 — run-once.ps1 의 판·지문 목록과 같이 바꾼다
        static readonly string[] Images = {
            @"C:\Program Files\WindowsApps\OpenAI.Codex_26.1215.5372.0_x64__2p2nqsd0c76g0\app\resources\skydive\Skydive.exe",
            @"C:\Program Files\WindowsApps\OpenAI.Codex_26.1215.8310.0_x64__2p2nqsd0c76g0\app\resources\skydive\Skydive.exe" };
        static Process[] Apps() {
            return Process.GetProcessesByName("Skydive").Where(p => p.SessionId == session).ToArray();
        }
        static void Note(string stage,object data) {
            lock(Sync) {
                writer.WriteLine(new JavaScriptSerializer().Serialize(new {
                    id=Id,stage=stage,kst=DateTime.UtcNow.AddHours(9).ToString("yyyy-MM-dd HH:mm:ss.fff"),data=data
                }));
            }
        }
        static void Finish() {
            if(Interlocked.Exchange(ref closed,1)!=0) return;
            var p=owned;
            if(p==null) return;
            bool force=false;
            try {
                if(!p.HasExited) {
                    p.CloseMainWindow();
                    if(!p.WaitForExit(1800) && !p.HasExited) {
                        force=true;
                        p.Kill();
                        p.WaitForExit(5000);
                    }
                }
                for (int n=0; p.HasExited && n<25 && Apps().Length!=0; n++) Thread.Sleep(100);
                int remaining=Apps().Length;
                bool exited=remaining==0 && p.WaitForExit(0);
                Note("cleanup",new {pid=p.Id, forced=force, exited=exited, remaining=remaining});
            } catch { try { Note("cleanup_error",p.Id); } catch {} }
        }
        internal static void Working() { Note("working",true); }
        static int Once() {
            CheckExpiry();
            if(Apps().Length!=0) return 16;
            Receipt.Check(Id);
            Desktop.BindComparison(Id);
            var start=DateTime.UtcNow;
            Note("armed",true);
            var clock=Stopwatch.StartNew();
            while(clock.ElapsedMilliseconds<20000) {
                // Ignore a transient bootstrap process. Never control an older instance.
                var list=Apps();
                if(list.Length>1) throw new BridgeError("multiple_instances");
                if(list.Length==1) {
                    var p=list[0];
                    if(p.HasExited) { Thread.Sleep(150); continue; }
                    Thread.Sleep(2500);
                    if(p.HasExited) continue;
                    var stableApps=Apps();
                    if(stableApps.Length!=1 || stableApps[0].Id!=p.Id) throw new BridgeError("instance_changed");
                    if(p.StartTime.ToUniversalTime()<start || p.HasExited) throw new BridgeError("not_fresh");
                    Desktop.Verify(p.Id);
                    if(!Images.Any(i => String.Equals(p.MainModule.FileName,i,StringComparison.OrdinalIgnoreCase))) throw new BridgeError("image_changed");
                    owned=p;
                    Note("started",new {pid=p.Id,verified=true});
                    break;
                }
                Thread.Sleep(100);
            }
            if(owned==null) throw new BridgeError("launch_timeout");
            Thread.Sleep(3200);
            string last="";
            int stable=0;
            clock.Restart();
            while(clock.ElapsedMilliseconds<18000) {
                if(owned.HasExited) throw new BridgeError("app_exited");
                if(!Desktop.InScope(owned.Id)) throw new BridgeError("desktop_changed");
                Result probe=Bridge.Execute(null,null);
                if(last!=probe.state) {Note("status",probe.state);last=probe.state;}
                if(probe.ready) { if(++stable>=8) break; }
                else {
                    stable=0;
                    if(probe.state!="skydive_not_open" && probe.state!="composer_not_open"
                        && probe.state!="controls_unavailable" && probe.state!="window_unavailable" && probe.state!="draft_present")
                        return 17;
                }
                Thread.Sleep(200);
            }
            if(stable<8) return 18;
            Receipt.Check(Id);
            if(owned.HasExited || Apps().Length!=1) return 19;
            var job=new Job { Timeout=__SECONDS__,
                Task=Instruction,
                Expected="OK-"+Id };
            CheckExpiry();
            Note("order_review_v1",true);
            using(var cancel=new ManualResetEvent(false)) {
                var result=Bridge.Execute(job,cancel);
                Note("result",result);
                if(!owned.HasExited) {
                    Thread.Sleep(450);
                    var after=Bridge.Execute(null,null);
                    Note("post",after.state);
                }
                return result.verified?0:20;
            }
        }
        [MTAThread]
        static int Main(string[] args) {
            session=Process.GetCurrentProcess().SessionId;
            if(args.Length!=0 || session!=1 || !Environment.UserInteractive ||
                !new WindowsPrincipal(WindowsIdentity.GetCurrent()).IsInRole(WindowsBuiltInRole.Administrator)) return 11;
            using(var pipe=new NamedPipeClientStream(".","SambaTrial"+Id,PipeDirection.Out,PipeOptions.None,TokenImpersonationLevel.Anonymous)) {
                try {pipe.Connect(5000);}catch{return 12;}
                using(writer=new StreamWriter(pipe,new UTF8Encoding(false)) {AutoFlush=true}) {
                    using(var watchdog=new Timer(_=>{Finish();Environment.Exit(30);},null,__WATCHDOG_MS__,Timeout.Infinite)) {
                        try {return Once();}
                        catch(BridgeError e){Note("blocked",e.Message);return 21;}
                        catch(Exception e){try{Note("exception",e.GetType().Name);}catch{}return 22;}
                        finally {Finish();}
                    }
                }
            }
        }
    }
}
