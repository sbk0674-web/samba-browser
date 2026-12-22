using System;
using System.IO;
using System.Text;
using System.Text.RegularExpressions;

namespace SkydiveBridge {
    // The unprivileged harness receives the single answer in the comparison browser.
    // This helper never creates a window or accepts an action from the result.
    internal static class Receipt {
        static string FileName(string name) {
            return Path.Combine(AppDomain.CurrentDomain.BaseDirectory,name);
        }
        internal static void Check(string id) {
            if (File.ReadAllText(FileName("receiver.ready"), Encoding.UTF8)!=id ||
                File.Exists(FileName("receipt.txt"))) throw new BridgeError("receiver_mismatch");
        }
        internal static bool Matches(string id) {
            var path=FileName("receipt.txt");
            var info=new FileInfo(path);
            if(!info.Exists) return false;
            if(info.Length>512 || (info.Attributes & FileAttributes.ReparsePoint)!=0)
                throw new BridgeError("receipt_invalid");
            return Regex.IsMatch(File.ReadAllText(path,Encoding.UTF8),
                @"\A"+Regex.Escape(id)+@" (?:S (?:READY [1-9][0-9]{0,9}|STOP [A-Z]{3,12})|E (?:LOGIN (?:SSG|LOTTE)|NONE|HOLD|(?:DEPT|BRAND) [1-9][0-9]{0,9} [A-Za-z0-9가-힣.-]{1,24}))\z");
        }
    }
}
