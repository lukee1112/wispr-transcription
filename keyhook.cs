// Wispr Transcription - Windows side
// Built by build.sh and launched by hook.py. Watches the hotkey, shows the REC sign and
// messages, and pastes text. The daemon in WSL controls it over TCP (protocol: hook.py).
//
// Windows drops a low-level keyboard hook whose thread is slow to respond (1s at most on
// Windows 10+), so the hook thread only queues events and never waits on anything else:
//
//   hook thread --_hotkeyEvents--> hotkey thread --KEY_DOWN/KEY_UP--> daemon
//   UI thread (sign, clipboard, paste) <-- reader thread <--commands, PING-- daemon
//
// If something breaks, this process exits or stops answering PING, and the daemon
// launches a new one.
using System;
using System.Collections.Concurrent;
using System.ComponentModel;
using System.Drawing;
using System.IO;
using System.Media;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Forms;
using Microsoft.Win32;
// Not "using System.Threading", whose Timer clashes with the Windows Forms one
using ManualResetEvent = System.Threading.ManualResetEvent;
using Thread = System.Threading.Thread;
using ThreadPriority = System.Threading.ThreadPriority;

// A small sign in the top-right corner that never takes focus or blocks clicks.
class Sign : Form {
    const int WS_EX_TOPMOST = 0x00000008;
    const int WS_EX_TRANSPARENT = 0x00000020;
    const int WS_EX_TOOLWINDOW = 0x00000080;
    const int WS_EX_NOACTIVATE = 0x08000000;

    readonly Label _label = new Label {
        Dock = DockStyle.Fill,
        ForeColor = Color.White,
        Font = new Font("Segoe UI", 10, FontStyle.Bold),
        TextAlign = ContentAlignment.MiddleCenter,
    };
    readonly Timer _messageTimer = new Timer { Interval = 3000 };
    bool _recording;

    public Sign() {
        FormBorderStyle = FormBorderStyle.None;
        ShowInTaskbar = false;
        StartPosition = FormStartPosition.Manual;
        Opacity = 0.92;
        Controls.Add(_label);
        _messageTimer.Tick += delegate {
            _messageTimer.Stop();
            Hide();
        };
        CreateHandle();  // lets other threads call BeginInvoke before it's first shown
    }

    protected override bool ShowWithoutActivation { get { return true; } }

    // WS_EX_TOPMOST replaces the TopMost property, which can take focus when shown
    protected override CreateParams CreateParams {
        get {
            CreateParams p = base.CreateParams;
            p.ExStyle |= WS_EX_TOPMOST | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE;
            return p;
        }
    }

    public void ShowRecording() {
        _recording = true;
        _messageTimer.Stop();
        Display("\u25cf REC", Color.FromArgb(220, 38, 38));
    }

    public void HideRecording() {
        if (!_recording) return;  // don't cut a message short
        _recording = false;
        Hide();
    }

    public void ShowMessage(string text) {
        if (_recording) return;  // the REC sign matters more
        Display(text, Color.FromArgb(55, 65, 81));
        _messageTimer.Stop();
        _messageTimer.Start();
    }

    void Display(string text, Color color) {
        _label.Text = text;
        BackColor = color;
        Size = new Size(TextRenderer.MeasureText(text, _label.Font).Width + 24, 32);
        Rectangle area = Screen.PrimaryScreen.WorkingArea;  // monitors can change
        Location = new Point(area.Right - Width - 20, area.Top + 20);
        Show();
    }
}

class WisprKeyHook {
    const int WH_KEYBOARD_LL = 13;
    const int WM_KEYDOWN = 0x0100;
    const int WM_SYSKEYDOWN = 0x0104;
    const int INPUT_KEYBOARD = 1;
    const uint KEYEVENTF_KEYUP = 0x0002;
    const ushort VK_CONTROL = 0x11;
    const ushort VK_V = 0x56;

    const int REFRESH_MS = 2000;
    const int LINK_TIMEOUT_MS = 20000;    // the daemon sends PING every 5s
    const int CONNECT_TIMEOUT_MS = 3000;
    // A held key repeats about every 30ms. This must be more than 2 * REFRESH_MS, the
    // longest a dropped hook takes to come back, or an outage would look like a release.
    const int REPEATS_STOPPED_MS = 5000;
    const int OUR_INPUT = 0x57495350;     // marks the keys we inject, so the hook skips them

    delegate IntPtr LowLevelKeyboardProc(int nCode, IntPtr wParam, IntPtr lParam);

    [StructLayout(LayoutKind.Sequential)]
    struct KBDLLHOOKSTRUCT {
        public int vkCode;
        public int scanCode;
        public int flags;
        public int time;
        public IntPtr dwExtraInfo;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct INPUT {
        public int type;
        public INPUTUNION u;
    }

    // SendInput rejects an INPUT of the wrong size, so the union needs its largest
    // member (MOUSEINPUT) even though only the keyboard one is used.
    [StructLayout(LayoutKind.Explicit)]
    struct INPUTUNION {
        [FieldOffset(0)] public KEYBDINPUT ki;
        [FieldOffset(0)] public MOUSEINPUT mi;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct KEYBDINPUT {
        public ushort wVk;
        public ushort wScan;
        public uint dwFlags;
        public uint time;
        public IntPtr dwExtraInfo;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct MOUSEINPUT {
        public int dx;
        public int dy;
        public uint mouseData;
        public uint dwFlags;
        public uint time;
        public IntPtr dwExtraInfo;
    }

    [DllImport("user32.dll", SetLastError = true)]
    static extern IntPtr SetWindowsHookEx(int idHook, LowLevelKeyboardProc lpfn,
        IntPtr hMod, uint dwThreadId);

    [DllImport("user32.dll")]
    static extern bool UnhookWindowsHookEx(IntPtr hhk);

    [DllImport("user32.dll")]
    static extern IntPtr CallNextHookEx(IntPtr hhk, int nCode, IntPtr wParam, IntPtr lParam);

    [DllImport("user32.dll")]
    static extern short GetAsyncKeyState(int vKey);

    [DllImport("user32.dll", SetLastError = true)]
    static extern uint SendInput(uint nInputs, INPUT[] pInputs, int cbSize);

    [DllImport("kernel32.dll")]
    static extern IntPtr GetModuleHandle(string lpModuleName);

    static StreamWriter _log = StreamWriter.Null;
    static StreamWriter _writer;
    static Sign _sign;
    static int _hotkey;
    static readonly SoundPlayer _startSound = MakeChime(392.00, 523.25);  // rising, G4 to C5
    static readonly SoundPlayer _doneSound = MakeChime(523.25, 392.00);   // falling, C5 to G4

    // Hook thread
    static readonly LowLevelKeyboardProc _proc = HookCallback;  // kept so it isn't collected
    static readonly ManualResetEvent _hookStarted = new ManualResetEvent(false);
    static IntPtr _hookID = IntPtr.Zero;
    static int _lastKey;
    static bool _swallowing;

    // Written by the hook thread, read by others. It can't log, because that can wait.
    static readonly BlockingCollection<bool> _hotkeyEvents = new BlockingCollection<bool>();  // true = down
    static volatile bool _otherKeySinceHotkey;
    static volatile int _keysSeen;
    static volatile int _hooksLost;
    static volatile int _hookError;
    static volatile int _lastRefresh;

    // -- Logging and exit --------------------------------------------------

    static void OpenLog() {
        string path = Path.Combine(Path.GetTempPath(), "wispr_keyhook.log");
        try {
            // Keep the previous run's log, which is the useful one after a failure
            if (File.Exists(path)) {
                File.Copy(path, Path.Combine(Path.GetTempPath(), "wispr_keyhook.old.log"), true);
            }
            _log = new StreamWriter(new FileStream(
                path, FileMode.Create, FileAccess.Write, FileShare.ReadWrite)) { AutoFlush = true };
        } catch (Exception) {
            // An old copy may still have the file open. Run without a log.
        }
    }

    static void Log(string msg) {
        try {
            lock (_log) _log.WriteLine(DateTime.Now.ToString("HH:mm:ss.fff") + " " + msg);
        } catch (Exception) {}
    }

    // Exiting also removes the hook, so the hotkey goes back to normal.
    static void Quit(string reason) {
        Log("Exiting: " + reason);
        Environment.Exit(0);
    }

    static void Send(string line) {
        try {
            lock (_writer) _writer.WriteLine(line);
        } catch (Exception e) {
            Quit("could not send " + line.Split(' ')[0] + ": " + e.Message);
        }
    }

    // -- Hook thread -------------------------------------------------------

    static IntPtr HookCallback(int nCode, IntPtr wParam, IntPtr lParam) {
        if (nCode >= 0) {
            var key = Marshal.PtrToStructure<KBDLLHOOKSTRUCT>(lParam);
            if (key.dwExtraInfo.ToInt64() != OUR_INPUT) {
                _keysSeen++;
                _lastKey = Environment.TickCount;
                _otherKeySinceHotkey = key.vkCode != _hotkey;
                if (key.vkCode == _hotkey && HandleHotkey(wParam.ToInt32())) return (IntPtr)1;
            }
        }
        return CallNextHookEx(IntPtr.Zero, nCode, wParam, lParam);
    }

    // Returns true to swallow the event so the focused app never sees it. Otherwise a lone
    // Alt press and release opens the menu bar in Electron apps (Claude, VS Code).
    static bool HandleHotkey(int msg) {
        bool down = msg == WM_KEYDOWN || msg == WM_SYSKEYDOWN;
        // Windows only sees the key as down if a press or repeat got past us: either it
        // was pressed before the hook was installed, or the hook was out mid-hold. Then
        // Windows must see the release too, or it would think Alt is stuck down.
        // (Inside a hook, GetAsyncKeyState returns the state from before this event.)
        bool leaked = (GetAsyncKeyState(_hotkey) & 0x8000) != 0;
        if (down && !_swallowing) _swallowing = !leaked;
        if (!_swallowing) return false;
        if (!down) _swallowing = false;
        _hotkeyEvents.Add(down);
        return !leaked;
    }

    // Windows doesn't report when it drops a hook, so ours is replaced regularly. That
    // also puts it back ahead of any hooks other apps have installed since.
    static void RefreshHook() {
        // A key event could slip past during the swap, so wait until keys are quiet. If
        // events are still arriving, the hook is working anyway.
        bool active = unchecked(Environment.TickCount - _lastKey) < REFRESH_MS;
        if (_hookID == IntPtr.Zero || !active) {
            IntPtr replacement = SetWindowsHookEx(WH_KEYBOARD_LL, _proc, GetModuleHandle(null), 0);
            if (replacement == IntPtr.Zero) {
                _hookError = Marshal.GetLastWin32Error();
                return;
            }
            if (_hookID != IntPtr.Zero && !UnhookWindowsHookEx(_hookID)) _hooksLost++;
            _hookID = replacement;
        }
        _lastRefresh = Environment.TickCount;
    }

    static void RunHook() {
        RefreshHook();
        _hookStarted.Set();
        var timer = new Timer { Interval = REFRESH_MS };
        timer.Tick += delegate { RefreshHook(); };
        timer.Start();
        Application.Run();  // hook callbacks need a message loop on this thread
    }

    // -- Hotkey thread -----------------------------------------------------

    // Turns hotkey events into one KEY_DOWN and one KEY_UP per press. The release can be
    // missed, such as during a UAC prompt, and there are two ways to tell:
    //   - The key was repeating, then stopped without another key interrupting it.
    //     That's reported as a normal KEY_UP.
    //   - Another key did interrupt it, and much later there's a new press. That's a
    //     second KEY_DOWN, and the daemon discards the abandoned recording.
    static void WatchHotkey() {
        bool held = false;
        int repeats = 0;
        int lastEvent = 0;
        while (true) {
            bool down;
            if (_hotkeyEvents.TryTake(out down, held ? REPEATS_STOPPED_MS : -1)) {
                int gap = unchecked(Environment.TickCount - lastEvent);
                lastEvent = Environment.TickCount;
                if (down && held && gap <= REPEATS_STOPPED_MS) {
                    repeats++;
                    continue;
                }
                if (!down && !held) continue;
                if (down && held) Log("New press without a release");
            } else {
                if (repeats == 0 || _otherKeySinceHotkey) continue;
                Log("The hotkey stopped repeating, treating it as released");
                down = false;
            }
            Log(down ? "KEY_DOWN" : "KEY_UP after " + repeats + " repeats");
            held = down;
            repeats = 0;
            Send(down ? "KEY_DOWN" : "KEY_UP");
        }
    }

    // -- Sounds ------------------------------------------------------------

    // A soft chime of two overlapping notes (in Hz), as a WAV file in memory. Windows'
    // own "Windows Notify.wav" was too quiet to hear (it peaks at 4% of full volume).
    static SoundPlayer MakeChime(double first, double second) {
        const int RATE = 44100;
        const int SAMPLES = RATE * 4 / 10;
        const double VOLUME = 0.22;
        var wav = new MemoryStream();
        var writer = new BinaryWriter(wav);
        writer.Write(Encoding.ASCII.GetBytes("RIFF"));
        writer.Write(36 + SAMPLES * 2);  // bytes after this
        writer.Write(Encoding.ASCII.GetBytes("WAVEfmt "));
        writer.Write(16);                // bytes of format details
        writer.Write((short)1);          // uncompressed
        writer.Write((short)1);          // mono
        writer.Write(RATE);
        writer.Write(RATE * 2);          // bytes per second
        writer.Write((short)2);          // bytes per sample
        writer.Write((short)16);         // bits per sample
        writer.Write(Encoding.ASCII.GetBytes("data"));
        writer.Write(SAMPLES * 2);
        for (int i = 0; i < SAMPLES; i++) {
            double t = (double)i / RATE;
            double fade = 1 - (double)i / SAMPLES;  // ends in silence, so it can't click
            double level = VOLUME * fade * (Note(first, t) + Note(second, t - 0.09));
            writer.Write((short)(level * short.MaxValue));
        }
        wav.Position = 0;
        var sound = new SoundPlayer(wav);
        sound.Load();
        return sound;
    }

    // One note: a quick fade in, then it dies away like a bell.
    static double Note(double hz, double t) {
        if (t < 0) return 0;
        double angle = 2 * Math.PI * hz * t;
        return Math.Min(t / 0.008, 1) * Math.Exp(-14 * t)
            * (Math.Sin(angle) + 0.15 * Math.Sin(2 * angle));
    }

    // Uses its own thread, so slow audio can't hold up anything else. It needs PlaySync
    // because Play returns early, and then the sound's memory could move while in use.
    static void PlaySound(SoundPlayer sound) {
        new Thread(() => {
            try {
                sound.PlaySync();
            } catch (Exception e) {
                Log("Could not play a sound: " + e.Message);
            }
        }) { IsBackground = true }.Start();
    }

    // -- Commands from the daemon ------------------------------------------

    // Reader thread. ReceiveTimeout makes ReadLine fail if the daemon goes quiet, so a
    // hook whose daemon is gone can't linger and keep swallowing the hotkey.
    static void ReadCommands(StreamReader reader) {
        try {
            string line;
            while ((line = reader.ReadLine()) != null) {
                string command = line;  // the delegate needs its own copy
                _sign.BeginInvoke((Action)delegate { RunCommand(command); });
            }
            Quit("the daemon disconnected");
        } catch (Exception e) {
            Quit("lost the daemon: " + e.Message);
        }
    }

    // UI thread. Errors are logged, because an uncaught one would show a dialog box.
    static void RunCommand(string line) {
        string[] parts = line.Split(new[] { ' ' }, 2);
        try {
            string text = parts.Length < 2 ? ""
                : Encoding.UTF8.GetString(Convert.FromBase64String(parts[1]));
            switch (parts[0]) {
                case "PING":
                    // Answering means the reader, UI and hook threads all work. Staying
                    // silent gets this process replaced.
                    if (unchecked(Environment.TickCount - _lastRefresh) < 5 * REFRESH_MS) {
                        Send("PONG");
                    } else {
                        Log("Not answering PING: the hook thread is stuck, or can't install "
                            + "its hook (last error " + _hookError + ")");
                    }
                    break;
                case "RECORD_START":
                    _sign.ShowRecording();
                    PlaySound(_startSound);
                    break;
                case "RECORD_STOP":
                    _sign.HideRecording();
                    break;
                case "NOTIFY":
                    _sign.ShowMessage(text);
                    break;
                case "PASTE":
                    Paste(text);
                    break;
                default:
                    Log("Unknown command: " + parts[0]);
                    break;
            }
        } catch (Exception e) {
            Log(parts[0] + " failed: " + e);
            if (parts[0] == "PASTE") {
                _sign.ShowMessage("Could not paste. Try Ctrl+V.");
                Send("PASTE_FAILED");
            }
        }
    }

    static INPUT MakeKey(ushort vk, bool up) {
        var input = new INPUT { type = INPUT_KEYBOARD };
        input.u.ki.wVk = vk;
        input.u.ki.dwFlags = up ? KEYEVENTF_KEYUP : 0;
        input.u.ki.dwExtraInfo = new IntPtr(OUR_INPUT);
        return input;
    }

    static void Paste(string text) {
        // Retry for up to 2s in case another app is using the clipboard
        Clipboard.SetDataObject(new DataObject(DataFormats.UnicodeText, text), true, 20, 100);

        Thread.Sleep(200);  // leaves a moment to focus the right window

        var keys = new[] {
            MakeKey(VK_CONTROL, false), MakeKey(VK_V, false),
            MakeKey(VK_V, true), MakeKey(VK_CONTROL, true),
        };
        uint sent = SendInput((uint)keys.Length, keys, Marshal.SizeOf(typeof(INPUT)));
        if (sent != keys.Length) throw new Win32Exception(Marshal.GetLastWin32Error());
        PlaySound(_doneSound);
        Log("Pasted " + text.Length + " characters");
    }

    // -- Startup -----------------------------------------------------------

    // Which address reaches WSL depends on its networking mode, so try each one.
    static TcpClient Connect(string[] hosts, int port) {
        foreach (string host in hosts) {
            var client = new TcpClient();
            try {
                IAsyncResult attempt = client.BeginConnect(host, port, null, null);
                if (attempt.AsyncWaitHandle.WaitOne(CONNECT_TIMEOUT_MS)) {
                    client.EndConnect(attempt);  // throws if the connection was refused
                    Log("Connected to " + host + ":" + port);
                    return client;
                }
                Log("Timed out connecting to " + host);
            } catch (SocketException e) {
                Log("Could not connect to " + host + ": " + e.Message);
            }
            client.Close();
        }
        return null;
    }

    [STAThread]  // the clipboard requires it
    static void Main(string[] args) {
        OpenLog();
        // Exit on a crash instead of showing a dialog box, so the daemon can relaunch us
        Application.SetUnhandledExceptionMode(UnhandledExceptionMode.ThrowException);
        AppDomain.CurrentDomain.UnhandledException +=
            (sender, e) => Quit("crashed: " + e.ExceptionObject);

        if (args.Length != 4) {
            Quit("usage: keyhook.exe <host,host,...> <port> <vkcode> <token>");
        }
        _hotkey = int.Parse(args[2]);
        string token = args[3];
        Log("Starting, hotkey 0x" + _hotkey.ToString("X2"));

        TcpClient client = Connect(args[0].Split(','), int.Parse(args[1]));
        if (client == null) Quit("could not reach the daemon");
        client.NoDelay = true;
        client.ReceiveTimeout = LINK_TIMEOUT_MS;
        client.SendTimeout = LINK_TIMEOUT_MS;
        _writer = new StreamWriter(client.GetStream()) { AutoFlush = true };
        var reader = new StreamReader(client.GetStream());

        _sign = new Sign();
        new Thread(RunHook) { IsBackground = true, Priority = ThreadPriority.Highest }.Start();
        _hookStarted.WaitOne();
        if (_hookID == IntPtr.Zero) {
            Send("HOOK_FAILED " + token);
            Quit("could not install the hook: error " + _hookError);
        }
        Send("HOOK_READY " + token);  // must be the first line the daemon gets
        Log("Ready");
        new Thread(WatchHotkey) { IsBackground = true }.Start();
        new Thread(() => ReadCommands(reader)) { IsBackground = true }.Start();

        // Locking the PC hides the release of a held key, so count it as a release
        SystemEvents.SessionSwitch += delegate { _hotkeyEvents.Add(false); };

        // Key counts only, never which keys. A count that stops rising means a dead hook.
        var statusTimer = new Timer { Interval = 60000 };
        statusTimer.Tick += delegate {
            Log("Running, keys seen: " + _keysSeen + ", dropped hooks replaced: " + _hooksLost);
        };
        statusTimer.Start();

        Application.Run();
    }
}
