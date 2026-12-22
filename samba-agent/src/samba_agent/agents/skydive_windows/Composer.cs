using System;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Threading;
using UIA;

namespace SkydiveBridge
{
    // Only the native Skydive composer. Text goes through UI Automation.
    internal sealed class Composer
    {
        readonly IUIAutomation ui;
        readonly int pid;
        readonly IntPtr window;
        internal Composer(IUIAutomation automation)
        {
            ui = automation;
            window = Desktop.Window("Skydive", out pid);
            Desktop.Verify(pid);
        }

        internal bool Visible() { return Desktop.StillVisible(window,pid); }
        internal bool InScope() { return Desktop.InScope(pid); }

        internal sealed class View
        {
            internal IUIAutomationElement Rest, Editor, Send, Stop;
            internal bool Voice, SavedDraft;

            internal IUIAutomationValuePattern Value()
            {
                var value = Editor.GetCurrentPattern(10002) as IUIAutomationValuePattern;
                if (value == null || value.CurrentIsReadOnly != 0)
                    throw new BridgeError("editor_not_writable");
                return value;
            }

            internal string State()
            {
                if (Voice) return "voice_active";
                if (Stop != null) return "busy";
                if (SavedDraft || (Send != null && (Editor == null || Send.CurrentIsEnabled != 0)))
                    return "draft_present";
                if (Editor != null) return String.IsNullOrEmpty(Value().CurrentValue) ? "ready" : "draft_present";
                return Rest != null ? "collapsed" : "controls_unavailable";
            }
        }

        internal View Read()
        {
            Desktop.CheckWindow(window, pid);
            var root = ui.ElementFromHandle(window);
            if (root.CurrentProcessId != pid || !Desktop.IsComposer(window)) throw new BridgeError("unexpected_window");
            var all = root.FindAll(TreeScope.TreeScope_Descendants, ui.CreateTrueCondition());
            var v = new View();
            for (int i = 0; i < all.Length; i++)
            {
                var e = all.GetElement(i);
                if (e.CurrentProcessId != pid || e.CurrentIsPassword != 0 || e.CurrentIsOffscreen != 0) continue;
                string id = e.CurrentAutomationId;
                int type = e.CurrentControlType;
                if (id == "SavedDraft") v.SavedDraft = true;
                if (type == 50004 && (id == "TaskText" || e.CurrentName == "Control computer"))
                {
                    if (v.Editor != null) throw new BridgeError("ambiguous_editor");
                    v.Editor = e;
                }
                if (type != 50000) continue;
                string name = e.CurrentName ?? "";
                if (id == "Rest" || name == "Control computer") v.Rest = e;
                if (id == "Stop" || name == "Stop Skydive") v.Stop = e;
                if (name == "Send" || name == "Send message" || name == "Send task" || name == "Send to Skydive"
                    || name.StartsWith("Send, ") || name == "发送") v.Send = e;
                if (name.StartsWith("Mute") || name == "Stop listening" || name == "Disconnect voice"
                    || name == "Listening" || id == "Orb") v.Voice = true;
            }
            return v;
        }

        void Invoke(IUIAutomationElement button, bool stopping=false)
        {
            Desktop.CheckWindow(window, pid);
            if (button.CurrentProcessId != pid || button.CurrentIsEnabled == 0 || button.CurrentIsOffscreen != 0)
                throw new BridgeError("button_unavailable");
            var action = button.GetCurrentPattern(10000) as IUIAutomationInvokePattern;
            if (action == null) throw new BridgeError("button_not_invokable");
            if (!stopping) Desktop.BeforeInput(pid);
            action.Invoke();
        }

        [StructLayout(LayoutKind.Sequential)]
        struct GuiThreadInfo
        {
            internal int Size, Flags;
            internal IntPtr Active, Focus, Capture, MenuOwner, MoveSize, Caret;
            internal System.Drawing.Rectangle CaretRect;
        }

        [DllImport("user32.dll")] static extern bool GetGUIThreadInfo(int thread, ref GuiThreadInfo info);
        [DllImport("user32.dll")] static extern short GetAsyncKeyState(int key);

        static bool SupportsEnter(IUIAutomationElement editor)
        {
            return editor.CurrentAutomationId == "TaskText"
                && (editor.CurrentHelpText ?? "").StartsWith("Enter to share your screen and send.", StringComparison.Ordinal);
        }

        // SendInput uses foreground focus. Check both UIA and the native input site
        // immediately before the single key pair. Do not retry an uncertain send.
        void Enter(View view, string message, WaitHandle cancel, Result report)
        {
            // Guard just the global Enter key injection, not the entire order.
            uint checkedAt = Desktop.InputTick();
            var info = new GuiThreadInfo { Size = Marshal.SizeOf(typeof(GuiThreadInfo)) };
            if (view.Editor.CurrentHasKeyboardFocus == 0 || view.Editor.CurrentIsOffscreen != 0
                || view.Editor.CurrentIsEnabled == 0 || view.SavedDraft)
                throw new BridgeError("focus_denied");
            if (ui.CompareElements(view.Editor, ui.GetFocusedElement()) == 0)
                throw new BridgeError("focus_denied");
            if (view.Value().CurrentValue != message) throw new BridgeError("draft_changed");
            foreach (int key in new[] { 13, 16, 17, 18, 91, 92 })
                if (GetAsyncKeyState(key) < 0) throw new BridgeError("key_held");
            if (!GetGUIThreadInfo(0, ref info) || info.Active != window || info.MenuOwner != IntPtr.Zero)
                throw new BridgeError("focus_denied");
            Desktop.CheckInputSite(window, info.Focus, pid);
            if (cancel.WaitOne(0)) throw new BridgeError("cancelled_before_send");
            if (Desktop.GetForegroundWindow() != window) throw new BridgeError("focus_denied");
            Trial.CheckExpiry();
            Desktop.BeforeInput(pid);
            report.attempted = true;
            Desktop.PressEnter(window, checkedAt);
        }

        internal void Submit(string message, WaitHandle cancel, Result report)
        {
            if (cancel.WaitOne(0)) throw new BridgeError("cancelled");
            if (!InScope()) throw new BridgeError("desktop_changed");
            var view = Read();
            string state = view.State();
            // UIA targets only the verified native composer. Never activate a window.
            if (state == "collapsed")
            {
                Invoke(view.Rest);
                var clock = Stopwatch.StartNew();
                do
                {
                    if (cancel.WaitOne(80)) throw new BridgeError("cancelled");
                    view = Read();
                    state = view.State();
                } while ((state == "collapsed" || state == "controls_unavailable") && clock.ElapsedMilliseconds < 2500);
            }
            var settle=Stopwatch.StartNew();
            int empty=0, collapsed=0;
            const int StableSamples=4;
            bool reopened=false;
            bool focused=false, sawDraft=false;
            IUIAutomationElement editor=null;
            while(settle.ElapsedMilliseconds<14000) {
                if(cancel.WaitOne(100)) throw new BridgeError("cancelled_before_send");
                if(!InScope()) throw new BridgeError("desktop_changed");
                view=Read();
                if(view.Voice || view.Stop!=null) throw new BridgeError("session_changed");
                string current=view.State();
                // Windows may collapse the composer as the app finishes launching.
                // Only re-open a stable empty Rest view, before touching any text.
                if(current=="collapsed" && view.Editor==null && view.Send==null &&
                   !sawDraft && !reopened && !report.attempted && !report.submitted) {
                    if(++collapsed>=6) {
                        Trial.CheckExpiry();
                        reopened=true;
                        var rest=Read();
                        if(rest.State()=="collapsed" && rest.Editor==null && rest.Send==null)
                            Invoke(rest.Rest);
                    }
                } else collapsed=0;
                if(current!="ready") {
                    if(current=="draft_present") sawDraft=true;
                    empty=0; editor=null; focused=false;
                    continue;
                }
                if(editor==null || ui.CompareElements(view.Editor,editor)==0) {
                    editor=view.Editor;
                    empty=0; focused=false;
                    continue;
                }
                if(++empty<StableSamples)continue;
                if(!focused) {
                    Desktop.BeforeInput(pid);
                    if(Desktop.GetForegroundWindow()==window && editor.CurrentIsKeyboardFocusable!=0) editor.SetFocus();
                    empty=0; focused=true;
                    continue;
                }
                break;
            }
            if(!focused || empty<StableSamples || editor==null) {
                if (view.SavedDraft) throw new BridgeError("saved_draft_visible");
                if (view.Editor!=null && !String.IsNullOrEmpty(view.Value().CurrentValue))
                    throw new BridgeError("editor_not_empty");
                if (view.Send!=null && view.Send.CurrentIsEnabled!=0)
                    throw new BridgeError("send_already_enabled");
                throw new BridgeError(sawDraft ? "unstable_editor" : "not_ready");
            }
            view=Read();
            if(view.State()!="ready" || view.Editor==null || ui.CompareElements(editor,view.Editor)==0
                || view.Editor.CurrentProcessId!=pid || view.Editor.CurrentIsEnabled==0 || view.Editor.CurrentIsOffscreen!=0)
                throw new BridgeError("focus_denied");
            var value=view.Value();
            if(!String.IsNullOrEmpty(value.CurrentValue)) throw new BridgeError("draft_present");
            Trial.CheckExpiry();
            Desktop.BeforeInput(pid);
            value.SetValue(message);
            var timer = Stopwatch.StartNew();
            do
            {
                if (cancel.WaitOne(80)) throw new BridgeError("cancelled_before_send");
                if (!InScope()) throw new BridgeError("desktop_changed");
                view = Read();
                if (view.Voice || view.Stop != null) throw new BridgeError("session_changed");
                if (view.Editor==null) throw new BridgeError("editor_gone");
                if (ui.CompareElements(view.Editor,editor)==0) throw new BridgeError("editor_changed");
                string actual=view.Value().CurrentValue;
                if (actual!=message) {
                    if(String.IsNullOrEmpty(actual)) throw new BridgeError("value_empty");
                    if(message.StartsWith(actual,StringComparison.Ordinal)) throw new BridgeError("value_truncated");
                    if(actual.Replace("\r","").Replace("\n","")==message) throw new BridgeError("value_linebreak");
                    throw new BridgeError("value_conflict");
                }
                if (view.Send == null)
                {
                    if (timer.ElapsedMilliseconds < 400 || !SupportsEnter(editor)) continue;
                    Desktop.Verify(pid);
                    if(Desktop.GetForegroundWindow()!=window) throw new BridgeError("native_send_unavailable");
                    Enter(view, message, cancel, report);
                    report.submitted = true;
                    return;
                }
                if (view.Send.CurrentIsEnabled == 0) continue;
                Desktop.Verify(pid);
                if (cancel.WaitOne(0)) throw new BridgeError("cancelled_before_send");
                if (view.Value().CurrentValue != message) throw new BridgeError("draft_changed");
                // After this point an invocation error has an uncertain outcome. Never retry.
                Trial.CheckExpiry();
                report.attempted = true;
                Invoke(view.Send);
                report.submitted = true;
                return;
            } while (timer.ElapsedMilliseconds < 2000);
            throw new BridgeError("send_not_available");
        }

        internal bool Stop()
        {
            Desktop.Verify(pid);
            var v = Read();
            if (v.Stop == null || v.Voice) return false;
            Invoke(v.Stop, stopping:true);
            return true;
        }
    }
}
