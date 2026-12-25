// Windows x64 host. The existing HTTP API stays inside the machine; the only
// native message exchange is the handshake to flush edits before closing.
using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

internal sealed class Gloss : Form
{
    private static readonly string Root = AppDomain.CurrentDomain.BaseDirectory;
    private readonly WebView2 view = new WebView2();
    private readonly Process backend;
    private readonly string home;
    private bool loaded, closing, confirmed;
    private int attempt;
    private TaskCompletionSource<bool> reply;

    private Gloss(Process child, int port)
    {
        backend = child;
        home = "http://127.0.0.1:" + port + "/";
        Text = "Opening Gloss…";
        Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
        StartPosition = FormStartPosition.CenterScreen;
        MinimumSize = new Size(580, 440);
        var area = Screen.PrimaryScreen.WorkingArea;
        Size = new Size(Math.Min(1360, area.Width), Math.Min(930, area.Height));
        BackColor = Color.FromArgb(30, 30, 32);
        view.Dock = DockStyle.Fill;
        view.DefaultBackgroundColor = BackColor;
        Controls.Add(view);
        Shown += Open;
        FormClosing += FlushAndClose;
    }

    private async void Open(object sender, EventArgs args)
    {
        try
        {
            var profile = Path.Combine(Environment.GetFolderPath(
                Environment.SpecialFolder.LocalApplicationData), "Gloss", "WebView2");
            var env = await CoreWebView2Environment.CreateAsync(null, profile);
            if (IsDisposed) return;
            await view.EnsureCoreWebView2Async(env);
            if (IsDisposed) return;
            var web = view.CoreWebView2;
            web.Settings.IsGeneralAutofillEnabled = false;
            web.Settings.IsPasswordAutosaveEnabled = false;
            web.Settings.AreHostObjectsAllowed = false;
            web.NewWindowRequested += (_, e) => e.Handled = true;
            web.NavigationStarting += (_, e) => {
                // Same-origin download links are used for manuscript exports.
                e.Cancel = backend.HasExited || !e.Uri.StartsWith(home, StringComparison.Ordinal);
            };
            web.WebMessageReceived += (_, e) => {
                if (e.Source != home || reply == null) return;
                // Never let a late response to a timed-out close authorize another one.
                if (e.WebMessageAsJson == $"\"gloss:{attempt}:saved\"") reply.TrySetResult(true);
                if (e.WebMessageAsJson == $"\"gloss:{attempt}:unsaved\"") reply.TrySetResult(false);
            };
            web.NavigationCompleted += (_, e) => {
                if (loaded || IsDisposed) return;
                if (e.IsSuccess && web.Source == home) {
                    loaded = true;
                    Text = "Gloss";
                } else {
                    BeginInvoke(new Action(() => Fail("The editor could not load. Please reopen Gloss.")));
                }
            };
            backend.SynchronizingObject = this;
            backend.Exited += (_, e) => {
                if (!IsDisposed && !confirmed) {
                    Text = "Gloss — offline";
                    MessageBox.Show(this, "The local editor service stopped. Copy any unsaved text before reopening Gloss.",
                        "Gloss", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                }
            };
            backend.EnableRaisingEvents = true;
            if (backend.HasExited) throw new IOException();
            web.Navigate(home);
        }
        catch (WebView2RuntimeNotFoundException) {
            Fail("Install Microsoft's Edge WebView2 Evergreen Runtime (x64), then reopen Gloss.");
        }
        catch (Exception) {
            Fail("Could not start the editor. Check that the ZIP is fully extracted and Microsoft Edge WebView2 is installed.");
        }
    }

    private void Fail(string message)
    {
        if (IsDisposed) return;
        MessageBox.Show(this, message, "Gloss", MessageBoxButtons.OK, MessageBoxIcon.Error);
        Close();
    }

    private async void FlushAndClose(object sender, FormClosingEventArgs e)
    {
        if (confirmed || !loaded) return;
        e.Cancel = true;
        if (closing) return;
        closing = true;
        view.Enabled = false;
        // Avoid re-entering FormClosing or running modal UI in a WebView callback.
        await Task.Yield();
        bool saved = false;
        try {
            reply = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
            view.CoreWebView2.PostWebMessageAsString($"gloss:close:{++attempt}");
            var result = await Task.WhenAny(reply.Task, Task.Delay(10000));
            saved = result == reply.Task && reply.Task.Result && !backend.HasExited;
        } catch (Exception) {
            // A failed renderer must never be interpreted as a successful save.
        } finally { reply = null; }
        if (IsDisposed) return;
        if (saved || MessageBox.Show(this,
            "Gloss could not confirm that all edits were saved. Close anyway and lose unsaved changes?",
            "Gloss", MessageBoxButtons.YesNo, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) == DialogResult.Yes) {
            confirmed = true;
            Close();
        } else {
            closing = false;
            view.Enabled = true;
            view.Focus();
        }
    }

    [STAThread]
    private static int Main()
    {
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        using (var single = new Mutex(true, @"Local\Gloss.Desktop", out bool first)) {
            if (!first) {
                MessageBox.Show("Gloss is already open. Switch to its window to continue.", "Gloss");
                return 0;
            }
            try {
                CoreWebView2Environment.SetLoaderDllFolderPath(Root);
                var start = new ProcessStartInfo(Path.Combine(Root, "runtime", "python.exe"), "-I -B -m gloss.desktop") {
                    WorkingDirectory = Root, UseShellExecute = false, CreateNoWindow = true,
                    RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true
                };
                using (var child = Process.Start(start)) {
                    try {
                        child.BeginErrorReadLine();
                        var portLine = child.StandardOutput.ReadLineAsync();
                        if (!portLine.Wait(30000) || !int.TryParse(portLine.Result, out int port) || port < 1 || port > 65535)
                            throw new IOException();
                        using (var window = new Gloss(child, port)) Application.Run(window);
                    } finally {
                        child.EnableRaisingEvents = false;
                        child.StandardInput.Close();
                        if (!child.WaitForExit(8000)) child.Kill();
                    }
                }
                return 0;
            } catch (Exception) {
                MessageBox.Show("Gloss could not start or stop its local service. Extract the full ZIP and check that your data folder is writable.",
                    "Gloss", MessageBoxButtons.OK, MessageBoxIcon.Error);
                return 1;
            }
        }
    }
}
