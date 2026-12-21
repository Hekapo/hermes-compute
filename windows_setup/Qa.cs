using System;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;
using System.Windows.Forms;

namespace HermesCompute {
    // Never reads a path or a Python executable from the QA command line.
    static class Qa {
        static readonly string[] Cases = { "ui", "system-install", "system-verify", "system-wrongpin", "system-cancel",
            "system-update", "system-uninstall", "portable-extra", "portable-tamper", "portable-install", "portable-verify", "portable-uninstall" };
        internal static int Run(string name) {
            var current = Process.GetCurrentProcess();
            // Exactly one immediate, explicitly prepared user-owned directory under LocalAppData.
            string root = Setup.PlainDirectory(Setup.ExeDir);
            string local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            if (!Setup.Same(Path.GetDirectoryName(root), local) || !Regex.IsMatch(Path.GetFileName(root), @"\AHCSetup-[a-f0-9]{32}\z") ||
                    Array.IndexOf(Cases, name) < 0 || current.SessionId == 0) return 2;
            using (var identity = WindowsIdentity.GetCurrent())
                if (new WindowsPrincipal(identity).IsInRole(WindowsBuiltInRole.Administrator)) return 2;
            Setup.RequirePrivate(root, true, true);
            string receipt = Path.Combine(root, "qa-" + name + ".txt");
            if (Setup.Exists(receipt)) return 2;
            string note;
            int code = 0;
            try {
                if (name == "ui") {
                    string image = Path.Combine(root, "qa-form.png");
                    Setup.Require(!Setup.Exists(image), "QA image already exists");
                    using (var form = new MainForm(root)) {
                        Exception error = null;
                        form.Shown += (s,e) => form.BeginInvoke(new MethodInvoker(() => {
                            try {
                                form.AssertSmoke();
                                using (var picture = new Bitmap(form.ClientSize.Width, form.ClientSize.Height))
                                using (var stream = new FileStream(image, FileMode.CreateNew, FileAccess.Write, FileShare.None)) {
                                    form.DrawToBitmap(picture, new Rectangle(Point.Empty, picture.Size));
                                    picture.Save(stream, ImageFormat.Png);
                                }
                            } catch (Exception ex) { error = ex; }
                            finally { form.Close(); }
                        }));
                        Application.Run(form);
                        if (error != null) throw error;
                    }
                    note = "GUI controls visible";
                } else {
                    string[] parts = name.Split('-');
                    bool portable = parts[0] == "portable";
                    string parent = Path.Combine(root, portable ? "portable-state" : "system-state");
                    Setup.RequirePrivate(parent, true, false);
                    string action = parts[1];
                    if (action == "extra" || action == "tamper") {
                        bool refused = false;
                        try { using (var python = Setup.FindPython("")) { } }
                        catch (Refusal e) { refused = e.Message.Contains(action == "extra" ? "лишние" : "не совпадает"); }
                        Setup.Require(refused && !Setup.Exists(Setup.WorkerRoot(parent)), "Проверяемая подмена runtime не была отклонена.");
                        note = "rejected runtime before install";
                    } else if (action == "cancel" || action == "wrongpin") {
                        bool refused = false;
                        try {
                            Setup.Execute(action == "cancel" ? "uninstall" : "verify", parent, "", 64,
                                action == "wrongpin" ? new string('0', 64) : "", action != "cancel");
                        } catch (Refusal e) {
                            refused = e.Message.Contains(action == "cancel" ? "не подтверждена" : "не совпадает с заданным");
                        }
                        Setup.Require(refused && Setup.Exists(Setup.WorkerRoot(parent)), "Ошибка контроля отказа QA.");
                        note = "rejected without modifying worker";
                    } else {
                        var result = Setup.Execute(action, parent, "", 64, "", true);
                        Setup.Require(result.Portable == portable, "QA: выбран другой источник Python.");
                        note = result.Message;
                    }
                }
            } catch (Refusal e) { code = 2; note = e.Message; }
            catch (Exception e) { code = 2; note = Setup.GenericError + " [" + e.GetType().Name + "]"; }
            using (var file = new FileStream(receipt, FileMode.CreateNew, FileAccess.Write, FileShare.None))
            using (var text = new StreamWriter(file, new UTF8Encoding(false))) {
                text.WriteLine("case=" + name);
                text.WriteLine("code=" + code);
                text.WriteLine("pid=" + current.Id);
                text.WriteLine("start=" + current.StartTime.ToUniversalTime().ToString("o"));
                text.WriteLine("session=" + current.SessionId);
                text.WriteLine("note=" + note);
            }
            return code;
        }
    }
}
