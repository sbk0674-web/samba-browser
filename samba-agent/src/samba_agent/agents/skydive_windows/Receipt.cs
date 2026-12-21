// Independent local Windows Forms target. No input injection, no network, no app control.
using System;
using System.Drawing;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;

sealed class CheckForm : Form
{
    readonly TextBox input = new TextBox();
    readonly Button verify = new Button();
    readonly Label outcome = new Label();
    readonly string id;
    bool consumed;

    void Report(string state) {
        Console.WriteLine(id + " " + state);
        Console.Out.Flush();
    }

    internal CheckForm(string requestId) {
        id = requestId;
        Text = "Samba Receipt Check";
        ClientSize = new Size(590, 112);
        TopMost = true;
        ControlBox = false;
        ShowInTaskbar = true;
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false;
        MinimizeBox = false;
        Font = new Font("Segoe UI", 12);
        StartPosition = FormStartPosition.Manual;
        var area = Screen.PrimaryScreen.WorkingArea;
        Location = new Point(area.Left+4,area.Bottom-Height-8);
        input.AccessibleName = "Test result";
        input.MaxLength = 160;
        input.SetBounds(10, 52, 455, 36);
        verify.Text = "Verify";
        verify.SetBounds(472, 47, 106, 40);
        outcome.SetBounds(10, 6, 560, 34);
        outcome.Text = outcome.AccessibleName = "Test result";
        Controls.AddRange(new Control[]{input, verify, outcome});
        verify.Enabled = false;
        input.TextChanged += delegate { verify.Enabled = !consumed && Valid(input.Text); };
        verify.Click += Confirm;
        Shown += delegate {
            Report("ready");
        };
    }

    bool Valid(string value) {
        return Regex.IsMatch(value, @"\A" + Regex.Escape(id) + @" E (?:NONE|HOLD|(?:DEPT|BRAND) [1-9][0-9]{0,9} [A-Za-z0-9가-힣.-]{1,24})\z");
    }

    void Confirm(object sender, EventArgs args) {
        if (consumed || !Valid(input.Text)) return;
        consumed = true;
        string value = input.Text;
        input.Clear();
        input.Enabled = verify.Enabled = false;
        input.Visible = verify.Visible = false;
        outcome.Text = "Received";
        outcome.AccessibleName = "OK-" + id;
        Report(value.Substring(id.Length + 1));
    }

    protected override bool ShowWithoutActivation { get { return true; } }

    [STAThread]
    static int Main(string[] args) {
        if (args.Length != 0) return 2;
        Console.OutputEncoding = new System.Text.UTF8Encoding(false);
        var init = Console.ReadLine() ?? "";
        if (!Regex.IsMatch(init, @"\A[a-f0-9]{32}\z")) return 2;
        bool created;
        using (var ack = new EventWaitHandle(false,EventResetMode.ManualReset,@"Local\SambaReceived-"+init,out created))
        using (var form = new CheckForm(init)) {
            if (!created) return 3;
            var hide = new System.Windows.Forms.Timer { Interval = 50 };
            hide.Tick += delegate {
                if(form.consumed && ack.WaitOne(0)) {
                    hide.Stop();
                    form.Hide();
                }
            };
            hide.Start();
            // This window alone expires. Never close an unrelated application.
            var expiry = new System.Windows.Forms.Timer { Interval = 150000 };
            expiry.Tick += delegate { form.Close(); };
            expiry.Start();
            Application.Run(form);
            hide.Dispose();
            expiry.Dispose();
        }
        return 0;
    }
}
