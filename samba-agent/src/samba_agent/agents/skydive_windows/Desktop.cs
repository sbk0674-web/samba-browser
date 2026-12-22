using System;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
using UIA;

namespace SkydiveBridge
{
    internal sealed class BridgeError : Exception
    {
        public BridgeError(string reason) : base(reason) { }
    }

    internal static class Desktop
    {
        const string Family = "OpenAI.Codex_2p2nqsd0c76g0";
        const int QueryLimitedInformation = 0x1000;
        const int TokenQuery = 8, TokenIntegrityLevel = 25;

        [DllImport("kernel32.dll")]
        static extern IntPtr OpenProcess(int access, bool inherit, int pid);
        [DllImport("kernel32.dll")]
        static extern bool CloseHandle(IntPtr handle);
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
        static extern int GetPackageFamilyName(IntPtr process, ref int size, StringBuilder name);
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode)]
        static extern bool QueryFullProcessImageName(IntPtr process, int flags, StringBuilder path, ref int size);
        [DllImport("advapi32.dll")]
        static extern bool OpenProcessToken(IntPtr process, int access, out IntPtr token);
        [DllImport("advapi32.dll")]
        static extern bool GetTokenInformation(IntPtr token, int kind, IntPtr buffer, int length, out int size);
        [DllImport("user32.dll")]
        internal static extern IntPtr GetForegroundWindow();
        static IntPtr comparison;
        static int comparisonPid;
        [StructLayout(LayoutKind.Sequential)]
        struct LastInput { internal uint Size, Tick; }
        [DllImport("user32.dll")]
        static extern bool GetLastInputInfo(ref LastInput info);
        internal static uint InputTick() {
            var info = new LastInput { Size = (uint)Marshal.SizeOf(typeof(LastInput)) };
            if (!GetLastInputInfo(ref info)) throw new BridgeError("input_unknown");
            return info.Tick;
        }
        // A mouse move during startup is not a reason to block an order.
        internal static void BeforeInput(int pid) {
            if (comparison == IntPtr.Zero || !InScope(pid))
                throw new BridgeError("desktop_changed");
        }
        internal static void BindComparison(string id) {
            var path=System.IO.Path.Combine(AppDomain.CurrentDomain.BaseDirectory,"foreground.txt");
            var fields=System.IO.File.ReadAllText(path,Encoding.ASCII).Split(' ');
            long handle;
            if(fields.Length!=3 || fields[0]!=id || !long.TryParse(fields[1],out handle) || handle<=0
                || !int.TryParse(fields[2],out comparisonPid) || comparisonPid<=0)
                throw new BridgeError("window_binding_missing");
            comparison=new IntPtr(handle);
            CheckWindow(comparison,comparisonPid);

        }
        internal static bool InScope(int skyPid) {
            // Scope follows the owned browser window, never the user's active application.
            return skyPid > 0 && comparison!=IntPtr.Zero && StillVisible(comparison,comparisonPid);
        }
        [DllImport("user32.dll")]
        internal static extern int GetWindowThreadProcessId(IntPtr window, out int pid);
        [DllImport("user32.dll")]
        static extern bool IsWindowVisible(IntPtr window);
        [DllImport("user32.dll")]
        static extern bool IsIconic(IntPtr window);
        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        static extern int GetClassName(IntPtr window, StringBuilder value, int size);
        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        static extern int GetWindowText(IntPtr window, StringBuilder value, int size);
        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        static extern IntPtr FindWindowEx(IntPtr parent, IntPtr after, string className, string title);
        [DllImport("user32.dll")]
        static extern IntPtr GetAncestor(IntPtr window, int flags);

        // x64 INPUT with the KEYBDINPUT fields used for a single Enter press.
        [StructLayout(LayoutKind.Explicit, Size = 40)]
        struct Input
        {
            [FieldOffset(0)] internal uint Type;
            [FieldOffset(8)] internal ushort Key;
            [FieldOffset(10)] internal ushort Scan;
            [FieldOffset(12)] internal uint Flags;
        }

        [DllImport("user32.dll")]
        static extern uint SendInput(uint count, Input[] inputs, int size);

        internal static void PressEnter(IntPtr window, uint checkedAt)
        {
            const uint Keyboard = 1, KeyUp = 2;
            var enter = new[] {
                new Input { Type = Keyboard, Key = 13, Scan = 28 },
                new Input { Type = Keyboard, Key = 13, Scan = 28, Flags = KeyUp }
            };
            if (InputTick()!=checkedAt || GetForegroundWindow() != window)
                throw new BridgeError("focus_denied");
            if (SendInput(2, enter, Marshal.SizeOf(typeof(Input))) != 2) throw new BridgeError("enter_failed");
        }

        static bool HasClass(IntPtr window, string expected)
        {
            var name = new StringBuilder(128);
            return GetClassName(window, name, name.Capacity) > 0 && name.ToString() == expected;
        }

        internal static bool IsComposer(IntPtr window)
        {
            var value = new StringBuilder(128);
            return HasClass(window, "WinUIDesktopWin32WindowClass")
                && GetWindowText(window, value, value.Capacity) > 0 && value.ToString() == "Skydive";
        }

        // WinUI's focused input site is nonvisual. Require the exact hierarchy
        // inside the visible composer, including the owner and UI thread.
        internal static void CheckInputSite(IntPtr window, IntPtr focus, int pid)
        {
            CheckWindow(window, pid);
            if (!IsComposer(window) || GetForegroundWindow() != window) throw new BridgeError("focus_denied");
            const int Parent = 1;
            IntPtr host = GetAncestor(focus, Parent);
            int owner;
            int thread = GetWindowThreadProcessId(window, out owner);
            if (thread == 0 || owner != pid || GetAncestor(host, Parent) != window
                || !HasClass(host, "Microsoft.UI.Content.DesktopChildSiteBridge")
                || !HasClass(focus, "InputSiteWindowClass")
                || GetWindowThreadProcessId(host, out owner) != thread || owner != pid
                || GetWindowThreadProcessId(focus, out owner) != thread || owner != pid)
                throw new BridgeError("unexpected_input_site");
            CheckWindow(host, pid);
        }

        static int Integrity(IntPtr handle)
        {
            IntPtr token;
            if (!OpenProcessToken(handle, TokenQuery, out token)) throw new BridgeError("access_check_failed");
            IntPtr data = Marshal.AllocHGlobal(128);
            try
            {
                int size;
                if (!GetTokenInformation(token, TokenIntegrityLevel, data, 128, out size))
                    throw new BridgeError("access_check_failed");
                // TOKEN_MANDATORY_LABEL holds a mandatory integrity SID (S-1-16-RID).
                IntPtr sid = Marshal.ReadIntPtr(data);
                return Marshal.ReadInt32(sid, 8);
            }
            finally { Marshal.FreeHGlobal(data); CloseHandle(token); }
        }

        internal static void Verify(int pid)
        {
            IntPtr handle = OpenProcess(QueryLimitedInformation, false, pid);
            if (handle == IntPtr.Zero) throw new BridgeError("process_inaccessible");
            try
            {
                int length = 256;
                var family = new StringBuilder(length);
                if (GetPackageFamilyName(handle, ref length, family) != 0 || family.ToString() != Family)
                    throw new BridgeError("wrong_package");
                length = 1024;
                var path = new StringBuilder(length);
                if (!QueryFullProcessImageName(handle, 0, path, ref length)
                    || !path.ToString().EndsWith(@"\app\resources\skydive\Skydive.exe", StringComparison.OrdinalIgnoreCase))
                    throw new BridgeError("wrong_executable");
                using (var self = Process.GetCurrentProcess())
                    if (Integrity(handle) > Integrity(self.Handle)) throw new BridgeError("integrity_mismatch");
            }
            finally { CloseHandle(handle); }
        }

        internal static IntPtr Window(string process, out int pid)
        {
            var found = IntPtr.Zero;
            pid = 0;
            int session;
            using (var self = Process.GetCurrentProcess()) session = self.SessionId;
            if (process.EndsWith(".exe", StringComparison.OrdinalIgnoreCase))
                process = process.Substring(0, process.Length - 4);
            foreach (var p in Process.GetProcessesByName(process))
            using (p)
            {
                if (p.SessionId != session || p.MainWindowHandle == IntPtr.Zero) continue;
                if (found != IntPtr.Zero) throw new BridgeError("multiple_instances");
                found = p.MainWindowHandle;
                pid = p.Id;
            }
            if (found == IntPtr.Zero) throw new BridgeError(process == "Skydive" ? "skydive_not_open" : "app_not_open");
            if (process != "Skydive") return found;
            // Skydive task can become MainWindowHandle while the composer is still visible.
            found = IntPtr.Zero;
            IntPtr current = IntPtr.Zero;
            while ((current = FindWindowEx(IntPtr.Zero, current, "WinUIDesktopWin32WindowClass", "Skydive")) != IntPtr.Zero)
            {
                int owner;
                if (GetWindowThreadProcessId(current, out owner) == 0 || owner != pid || !IsWindowVisible(current)) continue;
                if (found != IntPtr.Zero) throw new BridgeError("multiple_composers");
                found = current;
            }
            if (found == IntPtr.Zero) throw new BridgeError("composer_not_open");
            return found;
        }

        internal static bool StillVisible(IntPtr window, int pid)
        {
            int owner;
            if (GetWindowThreadProcessId(window,out owner)==0 || owner!=pid)
                throw new BridgeError("window_owner_changed");
            return IsWindowVisible(window) && !IsIconic(window);
        }

        internal static void CheckWindow(IntPtr window, int pid)
        {
            int owner;
            if (GetWindowThreadProcessId(window, out owner) == 0 || owner != pid ||
                !IsWindowVisible(window) || IsIconic(window)) throw new BridgeError("window_unavailable");
        }

        internal static bool HasText(IUIAutomation ui, IntPtr window, int pid, string text)
        {
            CheckWindow(window, pid);
            var root = ui.ElementFromHandle(window);
            var name = ui.CreatePropertyCondition(30005, text);   // UIA_NamePropertyId
            var value = ui.CreatePropertyCondition(30045, text);  // UIA_ValueValuePropertyId
            var matches = root.FindAll(TreeScope.TreeScope_Descendants, ui.CreateOrCondition(name, value));
            for (int i = 0; i < matches.Length; i++)
            {
                var item = matches.GetElement(i);
                if (item.CurrentIsPassword == 0 && item.CurrentIsOffscreen == 0) return true;
            }
            return false;
        }
    }
}
