using System;
using System.Diagnostics;
using System.Text.RegularExpressions;
using System.Threading;
using UIA;

namespace SkydiveBridge
{
    internal sealed class Result
    {
        public string state { get; set; }
        public bool ready { get; set; }
        public bool attempted { get; set; }
        public bool submitted { get; set; }
        public bool working_observed { get; set; }
        public bool verified { get; set; }
        public bool stop_sent { get; set; }
        public int hidden_samples { get; set; }
        public long elapsed_ms { get; set; }
    }

    internal sealed class Job
    {
        internal string Task, Expected;
        internal int Timeout;

        internal bool Valid()
        {
            return Timeout >= 5 && Timeout <= 120
                && !String.IsNullOrWhiteSpace(Task) && Task.Length <= 850
                && !Regex.IsMatch(Task, @"\p{Cc}")
                && Expected != null && Regex.IsMatch(Expected, @"\AOK-[a-f0-9]{32}\z");
        }
    }

    internal static class Bridge
    {
        internal static Result Execute(Job job, WaitHandle cancel)
        {
            var report = new Result();
            var clock = Stopwatch.StartNew();
            try
            {
                if (job != null && !job.Valid()) throw new BridgeError("invalid_request");
                using (var gate = new Mutex(false, @"Local\SkydiveBridgeWindows.SingleTask"))
                {
                    try { if (!gate.WaitOne(0)) throw new BridgeError("bridge_busy"); }
                    catch (AbandonedMutexException) { } // The new owner still checks the live UI.
                    try
                    {
                        IUIAutomation ui = new CUIAutomation();
                        var composer = new Composer(ui);
                        report.state = composer.Read().State();
                        bool available = report.state == "ready" || report.state == "collapsed";
                        if (job == null) report.ready = available;
                        else if (available) Run(ui, composer, job, cancel, report);
                    }
                    finally { gate.ReleaseMutex(); }
                }
            }
            catch (BridgeError ex) { report.state = ex.Message; }
            catch (Exception ex) { report.state = "ui_error_" + ex.HResult.ToString("X8"); }
            report.elapsed_ms = clock.ElapsedMilliseconds;
            return report;
        }

        static void Run(IUIAutomation ui, Composer composer, Job job, WaitHandle cancel, Result report)
        {
            int pid;
            IntPtr target = Desktop.Window("SambaCheck01A28D24", out pid);
            string prompt = job.Task;
            Desktop.CheckWindow(target, pid);
            Func<bool> matches = () => Desktop.HasText(ui, target, pid, job.Expected);
            if (matches()) throw new BridgeError("expected_already_present");
            composer.Submit(prompt, cancel, report);
            var timer = Stopwatch.StartNew();
            int idle = 0;
            bool acknowledged = false;
            while (timer.Elapsed.TotalSeconds < job.Timeout && !cancel.WaitOne(180))
            {
                try
                {
                    bool receiverVisible=Desktop.StillVisible(target,pid);
                    bool composerVisible=composer.Visible();
                    if((!receiverVisible && !acknowledged) || !composerVisible) {
                        idle=0;
                        report.hidden_samples++;
                        continue;
                    }
                    if(!acknowledged && matches()) {
                        if(!report.working_observed) throw new BridgeError("early_receipt");
                        using(var ack=EventWaitHandle.OpenExisting(@"Local\SambaReceived-"+job.Expected.Substring(3))) {
                            ack.Set();
                            acknowledged=true;
                        }
                    }
                    var view=composer.Read();
                    if(view.Voice) throw new BridgeError("voice_active");
                    if(view.Stop!=null) { report.working_observed=true; idle=0; continue; }
                    if(!report.working_observed) continue;
                    var state=view.State();
                    if(state!="ready" && state!="collapsed") { idle=0; continue; }
                    if(++idle<5) continue;
                    if(!acknowledged && idle<16) continue;
                    report.verified=acknowledged;
                    report.state=report.verified ? "verified" : "finished_unverified";
                    return;
                }
                catch(BridgeError ex) {
                    // Only wait on a visibility race after send. Never replace either handle.
                    if(ex.Message!="window_unavailable") throw;
                    Desktop.StillVisible(target,pid);
                    composer.Visible();
                    report.hidden_samples++;
                    idle=0;
                }
            }
            report.state = cancel.WaitOne(0) ? "cancelled" : "timeout";
            if (report.state == "timeout" && !report.working_observed)
            {
                var last = composer.Read();
                if (last.Editor != null && last.Stop == null && !last.Voice && last.Value().CurrentValue == prompt)
                    report.state = "draft_retained";
            }
            if (report.working_observed && idle == 0) report.stop_sent = composer.Stop();
        }
    }
}
