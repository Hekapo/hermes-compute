using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Threading.Tasks;
using System.Windows.Forms;

namespace HermesCompute {
    static class Program {
        [STAThread]
        static int Main(string[] args) {
            if (args.Length == 2 && args[0] == "--lan-offer") {
                try { return LanOffer.Publish(args[1]); }
                catch (Exception) { return 2; }
            }
            if (args.Length != 0 && args[0] != "--qa") return 2;
            if (args.Length != 0 && (args.Length != 3 || args[2] != "--confirm")) return 2;
            try {
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                if (args.Length != 0) return Qa.Run(args[1]);
                Application.Run(new MainForm(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData)));
                return 0;
            } catch (Exception) {
                if (args.Length == 0) MessageBox.Show(Setup.GenericError, "Hermes Compute Worker", MessageBoxButtons.OK, MessageBoxIcon.Error);
                return 2;
            }
        }
    }

    sealed class MainForm : Form {
        const string Automatic = "Авто: проверенная папка runtime рядом с EXE или установленный Python 3.13+.";
        readonly TextBox parentBox = new TextBox(), pythonBox = new TextBox(), pinBox = new TextBox();
        readonly TextBox log = new TextBox(), derived = new TextBox();
        readonly NumericUpDown size = new NumericUpDown();
        readonly FlowLayoutPanel actions = new FlowLayoutPanel();
        readonly Button openRegistration, parentSelect, pythonSelect;
        readonly TableLayoutPanel panel = new TableLayoutPanel();
        readonly string startParent;
        bool busy;

        internal MainForm(string defaultParent) {
            startParent = defaultParent;
            Text = "Hermes Compute Worker — установка и обслуживание";
            Font = new Font("Segoe UI", 10F);
            AutoScaleMode = AutoScaleMode.Dpi;
            ClientSize = new Size(800, 700);
            MinimumSize = new Size(670, 660);
            StartPosition = FormStartPosition.CenterScreen;
            panel.Dock = DockStyle.Fill;
            panel.AutoScroll = true;
            panel.Padding = new Padding(12);
            panel.ColumnCount = 3;
            panel.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 164));
            panel.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            panel.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 112));
            Controls.Add(panel);
            var title = new Label { Text = "Hermes Compute Worker", AutoSize = true, Font = new Font("Segoe UI", 17F, FontStyle.Bold) };
            AddWide(title, 40);
            AddWide(new Label {
                Text = "Локальная установка без прав администратора. Архив уже в EXE; разрешается только pycheck. Настройка сети и служб не выполняется.",
                Dock = DockStyle.Fill
            }, 45);
            parentSelect = MakeButton("Выбрать…", (s,e) => ChooseFolder());
            parentBox.Text = defaultParent;
            parentBox.AccessibleName = "Родительская папка";
            parentBox.TextChanged += (s,e) => DescribeTarget();
            AddRow("Родительская папка", parentBox, parentSelect);
            derived.ReadOnly = true;
            derived.AccessibleName = "Итоговый путь установки";
            AddRow("Папка исполнителя", derived, null);
            pythonSelect = MakeButton("Выбрать…", (s,e) => ChoosePython());
            pythonBox.AccessibleName = "Явный путь к Python";
            AddRow("Python (необязательно)", pythonBox, pythonSelect);
            AddWide(new Label { Text = Automatic, Dock = DockStyle.Fill }, 28);
            size.Minimum = 8; size.Maximum = 1048576; size.Value = Setup.DefaultLimit; size.Increment = 128; size.ThousandsSeparator = true;
            size.AccessibleName = "Лимит диска в МиБ";
            AddRow("Лимит диска, МиБ", size, null);
            pinBox.AccessibleName = "Доверенный SHA-256 текущей установки";
            pinBox.MaxLength = 64;
            AddRow("Текущий SHA-256", pinBox, null);
            AddWide(new Label { Text = "Оставьте SHA-256 пустым для авто. Если проверка не проходит, укажите доверенный SHA-256 установленной версии.", Dock = DockStyle.Fill }, 42);
            actions.Dock = DockStyle.Fill;
            actions.WrapContents = true;
            actions.Controls.Add(MakeButton("Установить", (s,e) => StartAction("install", "Установка", "Создать новую локальную установку и приватную регистрацию?")));
            actions.Controls.Add(MakeButton("Проверить", (s,e) => StartAction("verify", "Проверка", "Проверить целостность локальной установки? Сначала завершите задания и сеансы исполнителя.")));
            actions.Controls.Add(MakeButton("Обновить", (s,e) => StartAction("update", "Обновление", "Заменить архив версией из этого EXE? Продолжайте, только если задачи и сеансы завершены, а совместимость подтверждена.")));
            actions.Controls.Add(MakeButton("Удалить", (s,e) => StartAction("uninstall", "Удаление", "Удалить проверенную установку? Сначала завершите задания и сеансы. Внешняя регистрация сохранится.")));
            actions.Controls.Add(MakeButton("Диагностика SSH/Python", (s,e) => Diagnose()));
            openRegistration = MakeButton("Папка регистрации", (s,e) => ShowFolder());
            actions.Controls.Add(openRegistration);
            actions.Controls.Add(MakeButton("Показать в сети", (s,e) => Announce()));
            actions.Controls.Add(MakeButton("Запрос подключения", (s,e) => ReviewRequest(false)));
            actions.Controls.Add(MakeButton("Создать приглашение", (s,e) => Invite()));
            var timer = new Timer { Interval = 2000 };
            timer.Tick += (s,e) => {
                if (Visible && Enabled && !busy && Setup.Same(parentBox.Text.Trim(), startParent))
                    ReviewRequest(true);
            };
            Shown += (s,e) => timer.Start();
            FormClosed += (s,e) => timer.Dispose();
            AddWide(actions, 154);
            log.Multiline = true;
            log.AcceptsReturn = false;
            log.ScrollBars = ScrollBars.Vertical;
            log.ReadOnly = true;
            log.BackColor = SystemColors.Window;
            log.AccessibleName = "Результат и инструкции";
            log.Dock = DockStyle.Fill;
            AddWide(log, 0);
            log.Text = "Выберите папку и действие. Установщик не запускает сеанс SSH и не отправляет регистрацию.\r\n\r\nВ Windows без согласованного снимка pycheck доступен только для проверки устройства. Для обновления запустите EXE нового доверенного выпуска и выберите ту же папку.";
            FormClosing += (s,e) => { if (busy) e.Cancel = true; };
            DescribeTarget();
        }
        void AddWide(Control c, int height) {
            int row = panel.RowCount++;
            panel.RowStyles.Add(new RowStyle(height == 0 ? SizeType.Percent : SizeType.Absolute, height == 0 ? 100 : height));
            panel.Controls.Add(c, 0, row);
            panel.SetColumnSpan(c, 3);
        }
        void AddRow(string title, Control field, Button browse) {
            int row = panel.RowCount++;
            panel.RowStyles.Add(new RowStyle(SizeType.Absolute, 36));
            panel.Controls.Add(new Label { Text = title, Dock = DockStyle.Fill, TextAlign = ContentAlignment.MiddleLeft }, 0, row);
            field.Dock = DockStyle.Fill;
            panel.Controls.Add(field, 1, row);
            if (browse == null) panel.SetColumnSpan(field, 2);
            else { browse.Dock = DockStyle.Fill; panel.Controls.Add(browse, 2, row); }
        }
        static Button MakeButton(string text, EventHandler handler) {
            var button = new Button { Text = text, AutoSize = true, MinimumSize = new Size(88, 30) };
            button.Click += handler;
            return button;
        }
        void DescribeTarget() {
            try { derived.Text = Path.Combine(parentBox.Text.Trim(), Setup.BaseName, "worker"); }
            catch (Exception) { derived.Text = ""; }
        }
        void ChooseFolder() {
            using (var dialog = new FolderBrowserDialog {
                Description = "Выберите существующую родительскую папку на локальном NTFS. Закрытая папка исполнителя будет создана внутри неё.",
                SelectedPath = Directory.Exists(parentBox.Text) ? parentBox.Text : startParent,
                ShowNewFolderButton = false
            }) if (dialog.ShowDialog(this) == DialogResult.OK) parentBox.Text = dialog.SelectedPath;
        }
        void ChoosePython() {
            using (var dialog = new OpenFileDialog { Filter = "Python (python*.exe)|python*.exe", CheckFileExists = true, RestoreDirectory = true })
                if (dialog.ShowDialog(this) == DialogResult.OK) pythonBox.Text = dialog.FileName;
        }
        void SetBusy(bool active) {
            busy = active;
            UseWaitCursor = active;
            foreach (Control control in new Control[] { actions, parentBox, parentSelect, pythonBox, pythonSelect, pinBox, size }) control.Enabled = !active;
        }
        async void Diagnose() {
            string python = pythonBox.Text;
            SetBusy(true);
            log.Text = "Проверяю локальный Python и OpenSSH…";
            try { log.Text = await Task.Run(() => Setup.Diagnose(python)); }
            catch (Exception) { log.Text = Setup.GenericError; }
            finally { SetBusy(false); }
        }
        async void StartAction(string action, string title, string question) {
            string parent = parentBox.Text.Trim(), python = pythonBox.Text, pin = pinBox.Text;
            int limit = (int)size.Value;
            string target;
            try { target = Setup.WorkerRoot(parent); }
            catch (Refusal e) { log.Text = e.Message; return; }
            catch (Exception) { log.Text = Setup.GenericError; return; }
            if (MessageBox.Show(this, question + "\r\n\r\n" + target, title,
                    MessageBoxButtons.YesNo, MessageBoxIcon.Question, MessageBoxDefaultButton.Button2) != DialogResult.Yes) return;
            SetBusy(true);
            log.Text = title + "… Не закрывайте программу до завершения.";
            try {
                var result = await Task.Run(() => Setup.Execute(action, parent, python, limit, pin, true));
                string registration = result.Registration;
                string portable = action == "install" && result.Portable ? "\r\nНе перемещайте выбранную папку runtime: зарегистрирован её абсолютный путь." : "";
                log.Text = result.Message + portable + (registration == null ? "" :
                    "\r\n\r\nПриватная регистрация: " + registration +
                    "\r\nДля подключения нажмите «Создать приглашение». Не отправляйте приватную регистрацию в чат или общую папку.");
            } catch (Refusal e) { log.Text = e.Message; }
            catch (Exception) { log.Text = Setup.GenericError; }
            finally { SetBusy(false); }
        }
        string lastRequest;
        void ReviewRequest(bool automatic) {
            if (busy) return;
            var parent = parentBox.Text.Trim();
            bool shown = false;
            try {
                if (automatic && !File.Exists(Path.Combine(parent, Setup.BaseName, "pairing.txt"))) return;
                var request = Setup.PendingRequest(parent);
                if (automatic && lastRequest == request[2]) return;
                lastRequest = request[2];
                shown = true;
                string question = "Сверьте номер с панелью Hermes Compute на сервере.\r\n\r\n" +
                    "Номер: " + request[2].Substring(0, 8) + "\r\nСервер: " + request[4] +
                    "\r\nКомпьютер: " + Environment.MachineName + "\r\nМаршрут: " + request[5] +
                    "\r\n\r\nРазрешить наблюдение за состоянием компьютера? Это не разрешает сборки или анализ.";
                busy = true;
                try {
                    var reply = MessageBox.Show(this, question, "Только наблюдение", MessageBoxButtons.YesNoCancel,
                        MessageBoxIcon.Question, MessageBoxDefaultButton.Button2);
                    if (reply == DialogResult.Cancel) return;
                    Setup.AnswerRequest(parent, request, reply == DialogResult.Yes);
                    log.Text = reply == DialogResult.Yes ? "Вы разрешили наблюдение. Завершите подключение в панели сервера." : "Вы отклонили запрос.";
                } finally { busy = false; }
            } catch (Refusal e) { if (!automatic || shown) log.Text = e.Message; }
            catch (Exception) { if (!automatic || shown) log.Text = Setup.GenericError; }
        }
        async void Invite() {
            if (busy) return;
            try {
                string parent = parentBox.Text.Trim(), python = pythonBox.Text;
                var addresses = LanOffer.Addresses();
                if (addresses.Length == 0) { log.Text = "Нет активного адреса локальной сети."; return; }
                using (var dialog = new Form { Text = "Приглашение для сервера Compute", ClientSize = new Size(480, 208),
                        StartPosition = FormStartPosition.CenterParent, FormBorderStyle = FormBorderStyle.FixedDialog,
                        MaximizeBox = false, MinimizeBox = false }) {
                    var pick = new ComboBox { Left = 18, Top = 116, Width = 440, DropDownStyle = ComboBoxStyle.DropDownList };
                    pick.Items.AddRange(addresses);
                    var create = new Button { Left = 231, Top = 158, Width = 110, Text = "Создать", Enabled = false, DialogResult = DialogResult.OK };
                    var cancel = new Button { Left = 349, Top = 158, Width = 110, Text = "Отмена", DialogResult = DialogResult.Cancel };
                    pick.SelectedIndexChanged += (s,e) => { create.Enabled = pick.SelectedIndex >= 0; };
                    dialog.Controls.Add(new Label { Left = 18, Top = 14, Width = 440, Height = 97, Text =
                        "Выберите адрес этого ПК для доверенной сети. Файл содержит имя ПК, пользователя, адрес, пути и открытый ключ SSH. " +
                        "Передайте файл владельцу сервера лично. Приглашение не выдаёт прав входа." });
                    dialog.Controls.AddRange(new Control[] { pick, create, cancel });
                    dialog.CancelButton = cancel;
                    if (dialog.ShowDialog(this) != DialogResult.OK || pick.SelectedIndex < 0) return;
                    string address = addresses[pick.SelectedIndex];
                    SetBusy(true);
                    var result = await Task.Run(() => Setup.ExportInvitation(parent, python, address));
                    log.Text = "Передайте только файл .hc-connect. Отдельно сверьте код: " + result[1] + "\r\n" + result[0];
                    Process.Start(new ProcessStartInfo(Path.Combine(Setup.Windows, "explorer.exe"), "/select,\"" + result[0] + "\""));
                }
            } catch (Refusal e) { log.Text = e.Message; }
            catch (Exception) { log.Text = "Проверьте установку Worker и службу OpenSSH. Новых прав программа не выдаёт."; }
            finally { SetBusy(false); }
        }
        async void Announce() {
            try {
                var networks = LanOffer.Interfaces();
                if (networks.Length == 0) { log.Text = "Нет активного локального подключения."; return; }
                using (var dialog = new Form { Text = "Показать компьютер на минуту", Width = 480, Height = 225,
                        StartPosition = FormStartPosition.CenterParent, FormBorderStyle = FormBorderStyle.FixedDialog,
                        MinimizeBox = false, MaximizeBox = false }) {
                    var pick = new ComboBox { Left = 16, Top = 91, Width = 435, DropDownStyle = ComboBoxStyle.DropDownList };
                    foreach (var n in networks) pick.Items.Add(n.Name + " · " + n.NetworkInterfaceType);
                    var send = new Button { Left = 216, Top = 132, Width = 110, Text = "Показать", Enabled = false, DialogResult = DialogResult.OK };
                    var cancel = new Button { Left = 341, Top = 132, Width = 110, Text = "Отмена", DialogResult = DialogResult.Cancel };
                    pick.SelectedIndexChanged += (s,e) => { send.Enabled = pick.SelectedIndex >= 0; };
                    dialog.Controls.Add(new Label { Left = 16, Top = 12, Width = 435, Height = 75,
                        Text = "Выберите доверенную сеть. Другие устройства увидят имя «" + Environment.MachineName +
                               "» и тип системы. Это не даёт доступ к компьютеру или проектам." });
                    dialog.Controls.AddRange(new Control[] { pick, send, cancel });
                    dialog.CancelButton = cancel;
                    if (dialog.ShowDialog(this) != DialogResult.OK || pick.SelectedIndex < 0) return;
                    var network = networks[pick.SelectedIndex];
                    string id = new Guid(network.Id).ToString("D");
                    SetBusy(true);
                    log.Text = "Отправляю объявление через «" + network.Name + "». На сервере откройте Compute → Подключить компьютер и обновите список.";
                    int exit = await Task.Run(() => {
                        using (var p = Process.Start(new ProcessStartInfo(Setup.Exe, "--lan-offer " + id) { UseShellExecute = false })) {
                            p.WaitForExit();
                            return p.ExitCode;
                        }
                    });
                    log.Text = exit == 0 ? "Показ завершён. Подключение подтверждает владелец сервера." : "Windows не подтвердила объявление. Проверьте выбранную сеть.";
                }
            } catch (Exception) { log.Text = "Не удалось показать компьютер в локальной сети."; }
            finally { SetBusy(false); }
        }
        void ShowFolder() {
            if (busy) return;
            try {
                var path = Setup.CurrentRegistration(parentBox.Text.Trim());
                Process.Start(new ProcessStartInfo(Path.Combine(Setup.Windows, "explorer.exe"), "/select," + "\"" + path + "\""));
            } catch (Refusal e) { log.Text = e.Message; }
            catch (Exception) { log.Text = "Папка регистрации недоступна или её защита изменилась."; }
        }
        internal void AssertSmoke() {
            Setup.Require(IsHandleCreated && Visible && actions.Controls.Count == 9 && actions.Controls[8].Visible && actions.Controls[7].Visible && actions.Controls[7].Enabled && actions.Controls.Cast<Control>().Take(5).All(c => c.Visible && c.Enabled) &&
                openRegistration.Enabled && log.ReadOnly && !String.IsNullOrEmpty(derived.Text), "Не удалось подтвердить состав окна.");
        }
    }
}
