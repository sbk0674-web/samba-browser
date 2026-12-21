// Generate the Windows UI Automation COM types from the local system library.
// The compiler embeds the used interfaces, so no interop DLL is distributed.
using System;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;

class Interop : ITypeLibImporterNotifySink
{
    [DllImport("oleaut32.dll", CharSet = CharSet.Unicode, PreserveSig = false)]
    static extern void LoadTypeLibEx(string path, int kind, out ITypeLib lib);

    public void ReportEvent(ImporterEventKind kind, int code, string message) { }
    public Assembly ResolveRef(object obj) { throw new NotSupportedException(); }

    static void Main()
    {
        ITypeLib library;
        const int RegKindNone = 2;
        LoadTypeLibEx(Environment.SystemDirectory + @"\UIAutomationCore.dll", RegKindNone, out library);
        new TypeLibConverter().ConvertTypeLibToAssembly(library, "UIA.dll", TypeLibImporterFlags.None,
            new Interop(), null, null, "UIA", null).Save("UIA.dll");
    }
}
