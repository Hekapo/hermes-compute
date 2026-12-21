using System;
using System.Diagnostics;
using System.Linq;
using System.Net.NetworkInformation;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Text.RegularExpressions;
using System.Threading;

namespace HermesCompute {
    // A one-shot child owns the native registration. No listener, firewall change or credentials.
    static class LanOffer {
        [UnmanagedFunctionPointer(CallingConvention.Winapi)]
        delegate void Callback(uint status, IntPtr context, IntPtr instance);
        [StructLayout(LayoutKind.Sequential)]
        struct Request {
            public uint Version, InterfaceIndex;
            public IntPtr Instance, Completion, Context, Credentials;
            public int Unicast;
        }
        [DllImport("dnsapi.dll", ExactSpelling=true, CharSet=CharSet.Unicode)]
        static extern IntPtr DnsServiceConstructInstance(string name, string host, IntPtr ip4, IntPtr ip6,
            ushort port, ushort priority, ushort weight, uint count, IntPtr keys, IntPtr values);
        [DllImport("dnsapi.dll", ExactSpelling=true)] static extern void DnsServiceFreeInstance(IntPtr item);
        [DllImport("dnsapi.dll", ExactSpelling=true)] static extern uint DnsServiceRegister(ref Request request, IntPtr cancel);
        [DllImport("dnsapi.dll", ExactSpelling=true)] static extern uint DnsServiceDeRegister(ref Request request, IntPtr cancel);
        static readonly AutoResetEvent Done = new AutoResetEvent(false);
        static readonly Callback Complete = OnComplete;
        static uint result;
        static void OnComplete(uint status, IntPtr context, IntPtr item) {
            if (item != IntPtr.Zero) DnsServiceFreeInstance(item);
            result = status;
            Done.Set();
        }
        static bool Local(byte[] ip) {
            return ip.Length == 4 && (ip[0] == 10 || (ip[0] == 172 && ip[1] >= 16 && ip[1] <= 31) ||
                (ip[0] == 192 && ip[1] == 168) || (ip[0] == 169 && ip[1] == 254));
        }
        internal static string[] Addresses() {
            return Interfaces().SelectMany(n => n.GetIPProperties().UnicastAddresses)
                .Where(a => Local(a.Address.GetAddressBytes())).Select(a => a.Address.ToString()).Distinct().ToArray();
        }
        internal static NetworkInterface[] Interfaces() {
            return NetworkInterface.GetAllNetworkInterfaces().Where(n => n.OperationalStatus == OperationalStatus.Up &&
                (n.NetworkInterfaceType == NetworkInterfaceType.Ethernet || n.NetworkInterfaceType == NetworkInterfaceType.Wireless80211) &&
                n.SupportsMulticast && n.Supports(NetworkInterfaceComponent.IPv4) &&
                n.GetIPProperties().UnicastAddresses.Any(a => a.Address.AddressFamily == AddressFamily.InterNetwork && Local(a.Address.GetAddressBytes())))
                .ToArray();
        }
        // The installer launches this entry only after a network-specific confirmation.
        internal static int Publish(string network) {
            Guid id;
            if (!Guid.TryParse(network, out id)) return 2;
            var nic = Interfaces().Single(n => new Guid(n.Id) == id);
            int index = nic.GetIPProperties().GetIPv4Properties().Index;
            string host = Environment.MachineName;
            if (index <= 0 || !Regex.IsMatch(host, @"\A[A-Za-z0-9][A-Za-z0-9_-]{0,49}\z")) return 2;
            var instance = DnsServiceConstructInstance("HC1-windows-" + host + "._hermes-cmp._tcp.local",
                host + ".local", IntPtr.Zero, IntPtr.Zero, 22, 0, 0, 0, IntPtr.Zero, IntPtr.Zero);
            if (instance == IntPtr.Zero) return 3;
            var request = new Request { Version = 1, InterfaceIndex = (uint)index, Instance = instance,
                Completion = Marshal.GetFunctionPointerForDelegate(Complete) };
            const uint Pending = 9506;
            if (DnsServiceRegister(ref request, IntPtr.Zero) != Pending) { DnsServiceFreeInstance(instance); return 4; }
            // Exit on callback timeout; the OS releases pending work with this dedicated process.
            if (!Done.WaitOne(8000) || result != 0) return 5;
            var timer = Stopwatch.StartNew();
            while (timer.Elapsed.TotalSeconds < 60) {
                Thread.Sleep(500);
                if (!Interfaces().Any(n => n.Id == nic.Id && n.GetIPProperties().GetIPv4Properties().Index == index)) break;
            }
            if (DnsServiceDeRegister(ref request, IntPtr.Zero) != Pending || !Done.WaitOne(8000)) return 6;
            DnsServiceFreeInstance(instance);
            return result == 0 ? 0 : 7;
        }
    }
}
