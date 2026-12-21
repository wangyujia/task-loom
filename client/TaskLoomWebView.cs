using System;
using System.Drawing;
using System.Windows.Forms;

internal static class Program
{
    [STAThread]
    private static void Main(string[] args)
    {
        string url = args.Length > 0 ? args[0] : "http://127.0.0.1:7420/";
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        Application.Run(new HostForm(url));
    }
}

internal sealed class HostForm : Form
{
    public HostForm(string url)
    {
        Text = "task-loom";
        Width = 1280;
        Height = 840;
        StartPosition = FormStartPosition.CenterScreen;
        var browser = new WebBrowser
        {
            Dock = DockStyle.Fill,
            ScriptErrorsSuppressed = true,
            Url = new Uri(url)
        };
        Controls.Add(browser);
        BackColor = Color.FromArgb(20, 20, 20);
    }
}
