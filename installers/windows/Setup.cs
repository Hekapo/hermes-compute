using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Security.Principal;
using System.ServiceProcess;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using Microsoft.Win32;

[assembly: AssemblyTitle("Hermes Compute Worker")]
[assembly: AssemblyProduct("Hermes Compute Worker")]
[assembly: AssemblyVersion("1.0.0.0")]

namespace HermesCompute {
    sealed class Refusal : Exception {
        internal Refusal(string message) : base(message) { }
    }

    static class Setup {
        internal static readonly string Exe = Assembly.GetExecutingAssembly().Location;
        internal static readonly string ExeDir = Path.GetDirectoryName(Exe);
        internal static readonly string Windows = Environment.GetFolderPath(Environment.SpecialFolder.Windows);
        internal const string BaseName = "Hermes Compute Worker";
        internal const int DefaultLimit = 2048;
        internal const string Manifest = "portable.sha256";
        internal const string GenericError = "Операция не завершена. Проверьте путь, права доступа и состояние установки.";
        internal static readonly string BundledPin = EmbeddedText("worker.sha256");
        static readonly string ScriptPin = EmbeddedText("installer.sha256");
        static readonly Regex PinPattern = new Regex(@"\A[0-9a-f]{64}\z", RegexOptions.CultureInvariant);
        static readonly Regex RegistryName = new Regex(@"\Aregistration-[0-9a-f]{32}\.json\z", RegexOptions.CultureInvariant);
        static readonly Regex PythonName = new Regex(@"\Apython(?:3(?:\.\d+)?)?\.exe\z", RegexOptions.CultureInvariant | RegexOptions.IgnoreCase);
        static readonly string CurrentSid = WindowsIdentity.GetCurrent().User.Value;
        static readonly string[] TrustedSids = { CurrentSid, "S-1-5-18", "S-1-5-32-544", "S-1-3-4", "S-1-3-0" };
        static readonly UTF8Encoding Utf8 = new UTF8Encoding(false, true);

        internal static void Require(bool condition, string message) {
            if (!condition) throw new Refusal(message);
        }
        internal static bool Same(string one, string two) {
            return string.Equals(one, two, StringComparison.OrdinalIgnoreCase);
        }
        static Stream Resource(string name) {
            var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream(name);
            if (stream == null) throw new InvalidDataException();
            return stream;
        }
        static string EmbeddedText(string name) {
            using (var stream = Resource(name))
            using (var reader = new StreamReader(stream, Encoding.ASCII)) return reader.ReadToEnd().Trim();
        }
        internal static string Hash(Stream stream) {
            using (var sha = SHA256.Create()) return BitConverter.ToString(sha.ComputeHash(stream)).Replace("-", "").ToLowerInvariant();
        }
        static string NewName() { return Guid.NewGuid().ToString("N"); }
        static void Unpack(string dir, string name, string pin) {
            using (var source = Resource(name)) {
                Require(Hash(source) == pin, "Встроенные файлы повреждены. Возьмите проверенный EXE.");
                source.Position = 0;
                using (var target = new FileStream(Path.Combine(dir, name), FileMode.CreateNew, FileAccess.Write, FileShare.None)) {
                    source.CopyTo(target);
                    target.Flush(true);
                }
            }
        }

        internal static string LocalPath(string path) {
            Require(!String.IsNullOrEmpty(path) && Regex.IsMatch(path, @"\A[A-Za-z]:[\\/]"), "Выберите абсолютный путь на локальном диске NTFS.");
            var full = Path.GetFullPath(path);
            var root = Path.GetPathRoot(full);
            Require(full.IndexOf(':', 2) < 0 && !path.Split('\\', '/').Any(part => part == ".." || part.EndsWith(".") || part.EndsWith(" ")),
                    "Путь должен быть без переходов .., конечных пробелов и точек.");
            var volume = new DriveInfo(root);
            Require(volume.DriveType == DriveType.Fixed && Same(volume.DriveFormat, "NTFS"), "Нужен локальный фиксированный диск NTFS.");
            return full.Length == root.Length ? full : full.TrimEnd('\\', '/');
        }
        static void Plain(string path, bool directory) {
            FileAttributes attributes = File.GetAttributes(path);
            Require((attributes & FileAttributes.ReparsePoint) == 0 && ((attributes & FileAttributes.Directory) != 0) == directory,
                    "Ссылки, точки монтирования и объекты неподходящего типа запрещены.");
        }
        internal static string PlainDirectory(string path) {
            var full = LocalPath(path);
            for (var dir = new DirectoryInfo(full); dir != null; dir = dir.Parent) Plain(dir.FullName, true);
            return full;
        }
        internal static bool Exists(string path) {
            try { File.GetAttributes(path); return true; }
            catch (FileNotFoundException) { return false; }
            catch (DirectoryNotFoundException) { return false; }
        }
        internal static void RequirePrivate(string path, bool directory, bool onlyUser) {
            Plain(path, directory);
            FileSystemSecurity acl = directory ? (FileSystemSecurity)Directory.GetAccessControl(path) : File.GetAccessControl(path);
            var owner = (SecurityIdentifier)acl.GetOwner(typeof(SecurityIdentifier));
            var raw = new RawSecurityDescriptor(acl.GetSecurityDescriptorBinaryForm(), 0);
            Require(owner != null && (onlyUser ? owner.Value == CurrentSid : TrustedSids.Contains(owner.Value)) &&
                    raw.DiscretionaryAcl != null && raw.DiscretionaryAcl.Count != 0 &&
                    (!onlyUser || acl.AreAccessRulesProtected || !directory),
                    "Каталог или файл не защищён приватным DACL текущего пользователя.");
            foreach (GenericAce ace in raw.DiscretionaryAcl) {
                var allow = ace as CommonAce;
                Require(allow != null && allow.AceQualifier == AceQualifier.AccessAllowed && !allow.IsCallback &&
                        (onlyUser ? allow.SecurityIdentifier.Value == CurrentSid : TrustedSids.Contains(allow.SecurityIdentifier.Value)),
                        "Каталог или файл не защищён приватным DACL текущего пользователя.");
            }
        }
        [StructLayout(LayoutKind.Sequential)]
        struct SecurityAttributes { public int Length; public IntPtr Descriptor; public int Inherit; }
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true, ExactSpelling = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        static extern bool CreateDirectoryW(string path, ref SecurityAttributes attributes);

        static void MakePrivate(string path) {
            var descriptor = new RawSecurityDescriptor("O:" + CurrentSid + "D:P(A;OICI;FA;;;" + CurrentSid + ")");
            byte[] binary = new byte[descriptor.BinaryLength];
            descriptor.GetBinaryForm(binary, 0);
            var pin = GCHandle.Alloc(binary, GCHandleType.Pinned);
            try {
                var attr = new SecurityAttributes { Length = Marshal.SizeOf(typeof(SecurityAttributes)), Descriptor = pin.AddrOfPinnedObject() };
                if (!CreateDirectoryW(path, ref attr)) throw new Win32Exception(Marshal.GetLastWin32Error());
            } finally { pin.Free(); }
            RequirePrivate(path, true, true);
        }

        internal static string ManagedBase(string parent) { return Path.Combine(PlainDirectory(parent), BaseName); }
        internal static string WorkerRoot(string parent) { return Path.Combine(ManagedBase(parent), "worker"); }
        static string StateFile(string baseDir) { return Path.Combine(baseDir, "setup-state.txt"); }
        sealed class State {
            internal readonly string Pin, Registration;
            internal State(string pin, string registration) { Pin = pin; Registration = registration; }
        }
        static State ReadState(string baseDir) {
            string path = StateFile(baseDir);
            if (!Exists(path)) return null;
            RequirePrivate(path, false, true);
            Require(new FileInfo(path).Length <= 256, "Сведения установщика повреждены.");
            string[] lines = File.ReadAllLines(path, Utf8);
            Require(lines.Length == 2 && PinPattern.IsMatch(lines[0]) && RegistryName.IsMatch(lines[1]), "Сведения установщика повреждены.");
            return new State(lines[0], lines[1]);
        }
        internal static string CurrentRegistration(string parent) {
            var folder = ManagedBase(parent);
            Require(Exists(folder), "Сначала выберите папку установленного Worker.");
            RequirePrivate(folder, true, true);
            var state = ReadState(folder);
            Require(state != null, "Нет сведений об установке. Выберите её родительскую папку.");
            var worker = PlainDirectory(Path.Combine(folder, "worker"));
            string archive = Path.Combine(worker, "worker.pyz");
            Plain(archive, false);
            using (var stream = File.OpenRead(archive))
                Require(Hash(stream) == state.Pin, "Проверьте установленный Worker перед выбором регистрации.");
            string path = Path.Combine(folder, state.Registration);
            Require(Exists(path), "Файл текущей регистрации отсутствует.");
            RequirePrivate(path, false, true);
            using (var stream = File.OpenRead(path)) {
                FileDetails info;
                Require(GetFileInformationByHandle(stream.SafeFileHandle, out info) && info.Links == 1 &&
                        stream.Length > 0 && stream.Length <= 32768, "Недопустимый файл регистрации.");
            }
            return path;
        }

        internal static string[] ExportInvitation(string parent, string pythonPath, string address) {
            CurrentRegistration(parent);
            string folder = ManagedBase(parent), root = WorkerRoot(parent);
            var state = ReadState(folder);
            Require(state != null && state.Pin == BundledPin, "Откройте установщик текущей версии Worker.");
            Require(LanOffer.Addresses().Contains(address), "Выбранный сетевой адрес недоступен.");
            using (var service = new ServiceController("sshd")) {
                Require(service.Status == ServiceControllerStatus.Running, "Владелец должен сначала запустить сервер OpenSSH.");
            }
            using (var python = FindPython(pythonPath)) {
                string stage = Path.Combine(folder, "stage-" + NewName());
                string output = Path.Combine(folder, "Worker-" + NewName() + ".hc-connect");
                MakePrivate(stage);
                try {
                    Unpack(stage, "install_worker.py", ScriptPin);
                    var result = Run(python.Path, stage, 15000, "-ISB", Path.Combine(stage, "install_worker.py"),
                        "invite", "--root", root, "--sha256", state.Pin, "--address", address,
                        "--out", output, "--confirm");
                    string code = result.Out.Trim();
                    Require(result.Code == 0 && Regex.IsMatch(code, @"\A[0-9a-f]{20}\z"),
                        "Проверьте Worker, исходный Python и открытый ключ сервера OpenSSH Ed25519.");
                    RequirePrivate(output, false, true);
                    using (var file = File.OpenRead(output))
                        Require(Hash(file).Substring(0, 20) == code, "Приглашение изменилось.");
                    return new[] { output, code };
                } finally {
                    File.Delete(Path.Combine(stage, "install_worker.py"));
                    Directory.Delete(stage, false);
                }
            }
        }
        static void WriteState(string baseDir, string stage, State state) {
            var tmp = Path.Combine(stage, "setup-state.txt");
            // Windows SSH may default the owner to Administrators. Set the user at creation,
            // not by taking ownership of an existing file or relaxing the read-side check.
            var sid = new SecurityIdentifier(CurrentSid);
            var access = new FileSecurity();
            access.SetOwner(sid);
            access.SetAccessRuleProtection(true, false);
            access.AddAccessRule(new FileSystemAccessRule(sid, FileSystemRights.FullControl, AccessControlType.Allow));
            using (var stream = new FileStream(tmp, FileMode.CreateNew, FileSystemRights.Write,
                    FileShare.None, 4096, FileOptions.None, access)) {
                var bytes = Utf8.GetBytes(state.Pin + "\n" + state.Registration + "\n");
                stream.Write(bytes, 0, bytes.Length);
                stream.Flush(true);
            }
            RequirePrivate(tmp, false, true);
            var target = StateFile(baseDir);
            if (Exists(target)) {
                RequirePrivate(target, false, true);
                File.Replace(tmp, target, null);
            } else File.Move(tmp, target);
            State saved = ReadState(baseDir);
            Require(saved != null && saved.Pin == state.Pin && saved.Registration == state.Registration,
                "Не удалось подтвердить запись сведений установщика.");
        }

        static string Quote(string arg) {
            var result = new StringBuilder("\"");
            int slash = 0;
            foreach (char ch in arg) {
                if (ch == '\\') { slash++; continue; }
                if (ch == '"') result.Append('\\', slash + 1);
                result.Append('\\', slash).Append(ch);
                slash = 0;
            }
            return result.Append('\\', slash * 2).Append('"').ToString();
        }
        sealed class ChildResult { internal int Code; internal string Out, Err; }
        static ChildResult Run(string application, string cwd, int timeout, params string[] args) {
            var info = new ProcessStartInfo(application, String.Join(" ", args.Select(Quote))) {
                UseShellExecute = false, CreateNoWindow = true, WindowStyle = ProcessWindowStyle.Hidden,
                WorkingDirectory = cwd, RedirectStandardOutput = true, RedirectStandardError = true,
                RedirectStandardInput = true, StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
            };
            using (Process p = Process.Start(info)) {
                p.StandardInput.Close();
                // Always drain both streams; raw CLI output is never forwarded.
                Task<string> stdout = p.StandardOutput.ReadToEndAsync();
                Task<string> stderr = p.StandardError.ReadToEndAsync();
                if (!p.WaitForExit(timeout)) {
                    try { p.Kill(); } catch (InvalidOperationException) { }
                    p.WaitForExit(2000);
                    return new ChildResult { Code = -1, Out = "", Err = "" };
                }
                if (!Task.WaitAll(new Task[] { stdout, stderr }, 3000)) throw new IOException();
                return new ChildResult { Code = p.ExitCode, Out = stdout.Result, Err = stderr.Result };
            }
        }

        internal sealed class Python : IDisposable {
            internal string Path;
            internal bool Portable;
            internal readonly List<FileStream> Locks = new List<FileStream>();
            public void Dispose() { foreach (var file in Locks) file.Dispose(); }
        }
        static string CheckPythonExe(string path) {
            var full = LocalPath(path);
            Require(PythonName.IsMatch(Path.GetFileName(full)), "Выберите python.exe версии 3.13 или новее.");
            PlainDirectory(Path.GetDirectoryName(full));
            Plain(full, false);
            return full;
        }
        static void ProbePython(Python python) {
            var result = Run(python.Path, Windows, 5000, "-ISB", "-c",
                "import sys, ctypes, zipfile, struct; print('HCPY',sys.version_info.major,sys.version_info.minor,struct.calcsize('P'))");
            var version = result.Out.Trim().Split(' ');
            int minor;
            Require(result.Code == 0 && version.Length == 4 && version[0] == "HCPY" && version[1] == "3" &&
                    Int32.TryParse(version[2], out minor) && minor >= 13 && (!python.Portable || (minor == 14 && version[3] == "8")),
                    "Нужен работающий Python 3.13 или новее. Для папки runtime нужен проверенный Python 3.14 x64.");
        }
        static Python PortablePython(string dir) {
            var python = new Python { Portable = true };
            try {
                dir = PlainDirectory(dir);
                // The verified files are held against write/replacement through child exit.
                RequirePrivate(dir, true, false);
                RequirePrivate(Path.GetDirectoryName(dir), true, false);
                var expected = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                foreach (string line in EmbeddedText(Manifest).Split('\n')) {
                    var token = line.Split(' ');
                    if (token.Length != 2 || !PinPattern.IsMatch(token[0]) || !Regex.IsMatch(token[1], @"\A[A-Za-z0-9_.-]+\z") || !expected.Add(token[1]))
                        throw new InvalidDataException();
                    var path = Path.Combine(dir, token[1]);
                    RequirePrivate(path, false, false);
                    var file = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read);
                    python.Locks.Add(file);
                    Require(Hash(file) == token[0], "Папка runtime не совпадает с проверенной ведомостью Python.");
                }
                Require(expected.SetEquals(Directory.GetFileSystemEntries(dir).Select(Path.GetFileName)), "В папке runtime есть лишние или отсутствуют обязательные файлы.");
                python.Path = CheckPythonExe(Path.Combine(dir, "python.exe"));
                ProbePython(python);
                return python;
            } catch (Exception e) {
                python.Dispose();
                if (e is Refusal) throw;
                if (!(e is IOException || e is UnauthorizedAccessException || e is Win32Exception)) throw;
                throw new Refusal("Не удалось подтвердить содержимое runtime. Выберите установленный Python либо восстановите проверенную папку.");
            }
        }
        static IEnumerable<string> RegistryPythons() {
            var paths = new List<string>();
            foreach (RegistryHive hive in new[] { RegistryHive.CurrentUser, RegistryHive.LocalMachine }) {
                foreach (RegistryView view in new[] { RegistryView.Registry64, RegistryView.Registry32 }) {
                    try {
                        using (var root = RegistryKey.OpenBaseKey(hive, view))
                        using (var core = root.OpenSubKey(@"SOFTWARE\Python\PythonCore", false)) {
                            if (core == null) continue;
                            foreach (string tag in core.GetSubKeyNames().OrderByDescending(x => x)) {
                                using (var key = core.OpenSubKey(tag + @"\InstallPath", false)) {
                                    if (key == null) continue;
                                    var path = key.GetValue("ExecutablePath") as string;
                                    var folder = key.GetValue("") as string;
                                    if (!String.IsNullOrEmpty(path)) paths.Add(path);
                                    else if (!String.IsNullOrEmpty(folder)) paths.Add(Path.Combine(folder, "python.exe"));
                                }
                            }
                        }
                    } catch (System.Security.SecurityException) { }
                    catch (UnauthorizedAccessException) { }
                    catch (IOException) { }
                    catch (ArgumentException) { }
                }
            }
            return paths;
        }
        internal static Python FindPython(string explicitPath) {
            string portable = Path.Combine(ExeDir, "runtime");
            if (!String.IsNullOrWhiteSpace(explicitPath)) {
                var full = LocalPath(explicitPath.Trim());
                if (Same(Path.GetDirectoryName(full), portable)) {
                    Require(Same(Path.GetFileName(full), "python.exe"), "В папке runtime поддерживается только проверенный python.exe.");
                    return PortablePython(portable);
                }
                var chosen = new Python { Path = CheckPythonExe(full) };
                ProbePython(chosen);
                return chosen;
            }
            if (Exists(portable)) return PortablePython(portable);
            var candidates = RegistryPythons().ToList();
            var pathValue = Environment.GetEnvironmentVariable("PATH") ?? "";
            foreach (string entry in pathValue.Split(';')) {
                var path = entry.Trim().Trim('"');
                if (path.Length == 0 || path.IndexOf("WindowsApps", StringComparison.OrdinalIgnoreCase) >= 0) continue;
                foreach (var name in new[] { "python.exe", "python3.exe" }) {
                    try { candidates.Add(Path.Combine(path, name)); } catch (ArgumentException) { }
                }
            }
            foreach (string candidate in candidates.Distinct(StringComparer.OrdinalIgnoreCase)) {
                try {
                    if (!Regex.IsMatch(candidate, @"\A[A-Za-z]:[\\/]") || !File.Exists(candidate)) continue;
                    var found = new Python { Path = CheckPythonExe(candidate) };
                    ProbePython(found);
                    return found;
                } catch (Refusal) { }
                catch (IOException) { }
                catch (Win32Exception) { }
                catch (UnauthorizedAccessException) { }
                catch (ArgumentException) { }
            }
            throw new Refusal("Python 3.13+ не найден. Укажите установленный python.exe или поставьте проверенную папку runtime рядом с EXE.");
        }

        // A short-lived record outside worker/. No network listener, SSH configuration or project grant.
        static string RequestPath(string parent) {
            string folder = ManagedBase(parent);
            RequirePrivate(folder, true, true);
            string path = Path.Combine(folder, "pairing.txt");
            Require(Exists(path), "Нет запроса. В панели сервера нажмите «Проверить подключение».");
            RequirePrivate(path, false, false);
            string archive = Path.Combine(folder, "worker", "worker.pyz");
            PlainDirectory(Path.GetDirectoryName(archive));
            Plain(archive, false);
            using (var stream = File.OpenRead(archive))
                Require(Hash(stream) == BundledPin, "Версия Worker отличается от EXE. Проверьте установку.");
            return path;
        }
        [StructLayout(LayoutKind.Sequential)]
        struct FileDetails {
            public uint Attributes, CreatedLow, CreatedHigh, AccessLow, AccessHigh, WriteLow, WriteHigh;
            public uint Volume, LengthHigh, LengthLow, Links, IndexHigh, IndexLow;
        }
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool GetFileInformationByHandle(Microsoft.Win32.SafeHandles.SafeFileHandle handle, out FileDetails info);
        static string[] ReadRequest(FileStream stream) {
            FileDetails info;
            Require(GetFileInformationByHandle(stream.SafeFileHandle, out info) && info.Links == 1 &&
                    stream.Length > 0 && stream.Length <= 512, "Неверный файл запроса.");
            var bytes = new byte[(int)stream.Length];
            Require(stream.Read(bytes, 0, bytes.Length) == bytes.Length, "Запрос не прочитан.");
            var fields = Utf8.GetString(bytes).Split('\n');
            string label = @"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,62}\z";
            Require(fields.Length == 6 && fields[0] == "W" && Regex.IsMatch(fields[1], @"\A[0-9]{10}\z") &&
                    Regex.IsMatch(fields[2], @"\A[0-9a-f]{32}\z") && PinPattern.IsMatch(fields[3]) &&
                    Regex.IsMatch(fields[4], label) && Regex.IsMatch(fields[5], label), "Нет нового запроса подключения.");
            var age = (DateTime.UtcNow - new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc)).TotalSeconds
                - Int64.Parse(fields[1], CultureInfo.InvariantCulture);
            Require(age >= 0 && age < 300, "Срок запроса истёк. Повторите проверку на сервере.");
            return fields;
        }
        internal static string[] PendingRequest(string parent) {
            using (var stream = File.OpenRead(RequestPath(parent))) return ReadRequest(stream);
        }
        internal static void AnswerRequest(string parent, string[] expected, bool allow) {
            using (var stream = new FileStream(RequestPath(parent), FileMode.Open, FileAccess.ReadWrite, FileShare.None)) {
                Require(ReadRequest(stream).SequenceEqual(expected), "Запрос изменился. Снова сверьте номер.");
                stream.Position = 0;
                var decision = (byte)(allow ? 'A' : 'D');
                stream.WriteByte(decision);
                stream.Flush(true);
                stream.Position = 0;
                Require(stream.ReadByte() == decision, "Windows не сохранила ответ.");
            }
        }

        internal static string Diagnose(string explicitPython) {
            var lines = new List<string>();
            try { using (var python = FindPython(explicitPython)) lines.Add("Python: " + python.Path + (python.Portable ? " (проверен по ведомости)" : " (3.13+)")); }
            catch (Refusal e) { lines.Add("Python: " + e.Message); }
            catch (Exception) { lines.Add("Python: не удалось проверить выбранный путь."); }
            var ssh = Path.Combine(Windows, @"System32\OpenSSH\ssh.exe");
            try {
                var result = File.Exists(ssh) ? Run(ssh, Windows, 4000, "-V") : null;
                lines.Add(result != null && result.Code == 0 ? "Клиент Windows OpenSSH: найден." : "Системный клиент Windows OpenSSH не найден или не запускается.");
            } catch (Exception) { lines.Add("Не удалось проверить системный клиент Windows OpenSSH."); }
            try {
                using (var service = new ServiceController("sshd")) {
                    lines.Add(service.Status == ServiceControllerStatus.Running ? "Служба sshd: запущена." : "Служба sshd: не запущена или меняет состояние.");
                }
            } catch (Exception) { lines.Add("Служба sshd отсутствует или её состояние недоступно."); }
            lines.Add("Сетевое соединение не проверялось. Настройки не изменялись.");
            return String.Join(Environment.NewLine, lines);
        }

        static readonly string[] KnownRefusals = {
            "исполнитель или другой установщик занят", "есть незавершённые попытки, кэш или посторонние данные",
            "неизвестные или отсутствующие файлы установки", "файлы не совпадают с квитанцией",
            "SHA-256 установленного архива не совпадает с заданным", "SHA-256 архива не совпадает с заданным",
            "неканонический родительский путь", "Windows DACL не приватен", "неподтверждённый владелец Windows",
            "путь установки или Python не соответствует формату регистрации", "локальный init не завершён",
            "ответ init не соответствует пути, политике или исполнителю", "путь назначения уже занят",
            "точки повторной обработки запрещены", "ожидается обычный файл без ссылок", "блокировка подменена"
        };
        static void Cli(Python python, string stage, params string[] options) {
            var args = new[] { "-ISB", Path.Combine(stage, "install_worker.py") }.Concat(options).ToArray();
            var child = Run(python.Path, stage, -1, args);
            if (child.Code == 0) return;
            if (child.Code == 130) throw new Refusal("Операция прервана. Не используйте установку, пока не проверите её.");
            foreach (var refusal in KnownRefusals)
                if (child.Err.Trim() == "Отказ: " + refusal + ".") throw new Refusal("Установщик: " + refusal + ".");
            throw new Refusal(GenericError);
        }
        internal sealed class Result {
            internal string Message, Registration;
            internal bool Portable;
        }
        internal static Result Execute(string action, string parent, string pythonPath, int limit, string oldPin, bool confirmed) {
            Require(confirmed, "Операция не подтверждена.");
            Require(new[] { "install", "verify", "update", "uninstall" }.Contains(action), GenericError);
            string baseDir = ManagedBase(parent), root = Path.Combine(baseDir, "worker");
            if (action == "install") {
                Require(limit >= 8 && limit <= 1048576, "Допустимый лимит — от 8 до 1 048 576 МиБ.");
                Require(!Exists(root), "Папка исполнителя уже существует. Новая установка ничего не перезаписывает.");
            } else {
                Require(Exists(root), "В выбранной папке нет установки Hermes Compute Worker.");
                Plain(root, true);
            }
            // Single writer only for this base in the current Windows session; core CLI also serializes on-disk worker operations.
            string lockName;
            using (var key = new MemoryStream(Encoding.UTF8.GetBytes(baseDir.ToUpperInvariant()))) lockName = "Local\\HermesCompute-" + Hash(key);
            using (var mutex = new System.Threading.Mutex(false, lockName)) {
                bool held;
                try { held = mutex.WaitOne(0); } catch (System.Threading.AbandonedMutexException) { held = true; }
                Require(held, "Другая операция с этой папкой ещё выполняется.");
                try {
                    using (var python = FindPython(pythonPath)) {
                        if (action == "install" && !Exists(baseDir)) MakePrivate(baseDir);
                        RequirePrivate(baseDir, true, true);
                        var result = ExecutePrivate(action, baseDir, root, python, limit, oldPin);
                        result.Portable = python.Portable;
                        return result;
                    }
                } finally { mutex.ReleaseMutex(); }
            }
        }
        static Result ExecutePrivate(string action, string baseDir, string root, Python python, int limit, string oldPin) {
            var state = ReadState(baseDir);
            if (action == "install") Require(!Exists(root), "Папка исполнителя уже существует.");
            string current = !String.IsNullOrWhiteSpace(oldPin) ? oldPin.Trim() : (state == null ? BundledPin : state.Pin);
            Require(PinPattern.IsMatch(current), "SHA-256 должен содержать 64 строчных шестнадцатеричных символа.");
            string registration = state == null ? null : Path.Combine(baseDir, state.Registration);
            string stage = Path.Combine(baseDir, "stage-" + NewName());
            MakePrivate(stage);
            try {
                Unpack(stage, "install_worker.py", ScriptPin);
                string[] common = { "--root", root, "--sha256", action == "install" ? BundledPin : current };
                var args = new List<string> { action };
                args.AddRange(common);
                if (action == "install" || action == "update") {
                    Unpack(stage, "worker.pyz", BundledPin);
                    args.AddRange(new[] { "--archive", Path.Combine(stage, "worker.pyz") });
                }
                if (action == "install") {
                    registration = Path.Combine(baseDir, "registration-" + NewName() + ".json");
                    args.AddRange(new[] { "--registration-out", registration, "--operations", "pycheck", "--limit-mib",
                        limit.ToString(CultureInfo.InvariantCulture), "--cache-mib", "0" });
                }
                if (action == "update") args.AddRange(new[] { "--new-sha256", BundledPin });
                if (action == "uninstall") args.Add("--confirm");
                Cli(python, stage, args.ToArray());
                if (action == "install" || action == "update") {
                    Cli(python, stage, "verify", "--root", root, "--sha256", BundledPin);
                    if (registration != null) WriteState(baseDir, stage, new State(BundledPin, Path.GetFileName(registration)));
                }
                if (action == "uninstall") {
                    Require(!Exists(root), "Удаление не подтверждено повторной проверкой.");
                    return new Result { Message = "Исполнитель удалён. Внешняя регистрация сохранена; при необходимости согласуйте её отзыв отдельно." };
                }
                if (action == "install") RequirePrivate(registration, false, true);
                var verifiedReg = registration != null && Exists(registration) ? registration : null;
                if (verifiedReg != null) RequirePrivate(verifiedReg, false, true);
                return new Result {
                    Registration = verifiedReg,
                    Message = action == "install" ? "Исполнитель установлен и проверен. Разрешена только операция pycheck."
                        : action == "update" ? "Архив обновлён и проверен. Регистрация и настройки исполнителя сохранены."
                        : "Локальная установка проверена. Подключение и запуск заданий не проверялись."
                };
            } finally {
                foreach (var item in new[] { "install_worker.py", "worker.pyz", "setup-state.txt" }) File.Delete(Path.Combine(stage, item));
                Directory.Delete(stage, false);
            }
        }
    }
}
