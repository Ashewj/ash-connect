// WfdHost.cs - processo dedicado do AP legado Wi-Fi Direct (publisher + listener).
//
// Por que um EXE separado e nao uma DLL carregada no PowerShell:
//   O FromIdAsync so conclui de forma confiavel quando publisher e listener
//   nascem e vivem na thread STA PRINCIPAL do processo, com bomba de mensagens
//   WinForms (padrao do sample oficial WiFiDirectLegacyAP). Testes de 16/12/2026:
//     - WfdProbe.exe (este mesmo desenho): FromIdAsync completo em 35 ms,
//       WiFiDirectDevice criado, cliente sem o 11004 por 159 s (ate parar o probe).
//     - WfdKeeper.dll no PowerShell com thread STA secundaria: FromIdAsync
//       estoura 30 s (0x800705B4) e depois E_FAIL em todas as tentativas.
//   Alem disso, o Windows derruba o cliente legado ~120 s depois da associacao
//   se o objeto WiFiDirectDevice nao ficar vivo; por isso os devices conectados
//   ficam numa lista estatica ate a desconexao.
//
// Compilado como EXE .NET Framework 4.x (anycpu) pelo ap_host.ps1.
//
// Uso: WfdHost.exe <logPath> <stopFile> <statusFile> <ssid> <passphrase> <bandMode>
using System;
using System.Collections.Generic;
using System.IO;
using System.Reflection;
using System.Threading;
using Windows.Foundation;
using Windows.Devices.WiFiDirect;
using Windows.Security.Credentials;

public static class WfdHost
{
    static readonly object logGate = new object();
    static readonly object deviceGate = new object();
    static readonly List<WiFiDirectDevice> devices = new List<WiFiDirectDevice>();
    // Referencias fortes: sem isso os delegates de evento podem ser coletados.
    static readonly List<object> handlers = new List<object>();
    static string logPath = "";
    static string stopFile = "";
    static string statusFile = "";
    static string ssid = "";
    static string passphrase = "";
    static string bandMode = "";
    static SynchronizationContext uiContext;
    static WiFiDirectAdvertisementPublisher publisher;
    static WiFiDirectConnectionListener listener;
    static TypedEventHandler<WiFiDirectAdvertisementPublisher,
        WiFiDirectAdvertisementPublisherStatusChangedEventArgs> statusHandler;
    static TypedEventHandler<WiFiDirectConnectionListener,
        WiFiDirectConnectionRequestedEventArgs> connectionHandler;
    static System.Windows.Forms.Timer stopTimer;
    static int exitCode = 0;

    static void Log(string message)
    {
        try
        {
            lock (logGate)
            {
                File.AppendAllText(logPath,
                    "[" + DateTime.Now.ToString("HH:mm:ss.fff") + "] wfd: " + message + "\r\n");
            }
        }
        catch
        {
            // log e' diagnostico; nunca derrubar o AP por falha de escrita
        }
    }

    static void WriteStatus(string value)
    {
        try
        {
            if (!string.IsNullOrEmpty(statusFile))
            {
                File.WriteAllText(statusFile, value);
            }
        }
        catch { }
    }

    // No .NET Framework desktop os eventos WinRT sao expostos por add_*/remove_*
    // e o compilador C# nao permite += / -= diretamente; usamos reflexao.
    static void AddEvent(object target, string addMethod, Delegate handler)
    {
        MethodInfo mi = target.GetType().GetMethod(addMethod);
        if (mi == null)
        {
            throw new MissingMethodException(target.GetType().FullName, addMethod);
        }
        mi.Invoke(target, new object[] { handler });
    }

    static Exception Unwrap(Exception ex)
    {
        while ((ex is TargetInvocationException || ex is AggregateException) && ex.InnerException != null)
        {
            ex = ex.InnerException;
        }
        return ex;
    }

    [STAThread]
    static int Main(string[] args)
    {
        if (args.Length < 6)
        {
            Console.Error.WriteLine("uso: WfdHost.exe <logPath> <stopFile> <statusFile> <ssid> <passphrase> <bandMode>");
            return 64;
        }
        logPath = args[0];
        stopFile = args[1];
        statusFile = args[2];
        ssid = args[3];
        passphrase = args[4];
        bandMode = args[5];
        try { File.Delete(statusFile); } catch { }
        Log("inicio pid=" + System.Diagnostics.Process.GetCurrentProcess().Id +
            " apartment=" + Thread.CurrentThread.GetApartmentState() + " band=" + bandMode);
        try
        {
            uiContext = new System.Windows.Forms.WindowsFormsSynchronizationContext();
            SynchronizationContext.SetSynchronizationContext(uiContext);
            uiContext.Post(delegate(object s) { StartAll(); }, null);

            stopTimer = new System.Windows.Forms.Timer();
            stopTimer.Interval = 300;
            stopTimer.Tick += delegate(object s, EventArgs e)
            {
                try
                {
                    if (!string.IsNullOrEmpty(stopFile) && File.Exists(stopFile))
                    {
                        Log("stop file detectado");
                        stopTimer.Stop();
                        ShutdownAll();
                        System.Windows.Forms.Application.ExitThread();
                    }
                }
                catch (Exception ex)
                {
                    Log("ERRO stop timer: " + Unwrap(ex).Message);
                }
            };
            stopTimer.Start();
            System.Windows.Forms.Application.Run(new System.Windows.Forms.ApplicationContext());
            Log("encerrado");
        }
        catch (Exception ex)
        {
            Exception inner = Unwrap(ex);
            Log("ERRO main " + inner.GetType().Name + " 0x" + inner.HResult.ToString("X8") + ": " + inner.Message);
            return 1;
        }
        return exitCode;
    }

    static void StartAll()
    {
        try
        {
            Log("thread UI id=" + Thread.CurrentThread.ManagedThreadId +
                " apartment=" + Thread.CurrentThread.GetApartmentState());
            publisher = new WiFiDirectAdvertisementPublisher();
            statusHandler = new TypedEventHandler<WiFiDirectAdvertisementPublisher,
                WiFiDirectAdvertisementPublisherStatusChangedEventArgs>(OnStatusChanged);
            AddEvent(publisher, "add_StatusChanged", statusHandler);
            WiFiDirectAdvertisement adv = publisher.Advertisement;
            adv.IsAutonomousGroupOwnerEnabled = true;
            WiFiDirectLegacySettings legacy = adv.LegacySettings;
            legacy.IsEnabled = true;
            legacy.Ssid = ssid;
            PasswordCredential pc = new PasswordCredential();
            pc.Password = passphrase;
            legacy.Passphrase = pc;
            if (legacy.Passphrase.Password != passphrase)
            {
                throw new InvalidOperationException("passphrase nao foi aplicada corretamente");
            }
            Log("passphrase aplicada (len=" + passphrase.Length + ")");
            WriteStatus("Starting");
            publisher.Start();
            Log("publisher start chamado status=" + publisher.Status);
        }
        catch (Exception ex)
        {
            Exception inner = Unwrap(ex);
            Log("ERRO StartAll " + inner.GetType().Name + " 0x" + inner.HResult.ToString("X8") + ": " + inner.Message);
            WriteStatus("Aborted");
            exitCode = 2;
            try { System.Windows.Forms.Application.ExitThread(); } catch { }
        }
    }

    static void OnStatusChanged(
        WiFiDirectAdvertisementPublisher sender,
        WiFiDirectAdvertisementPublisherStatusChangedEventArgs args)
    {
        try
        {
            string st = args.Status.ToString();
            Log("publisher StatusChanged status=" + st + " erro=" + args.Error +
                " thread=" + Thread.CurrentThread.ManagedThreadId);
            WriteStatus(st);
            if (args.Status == WiFiDirectAdvertisementPublisherStatus.Started)
            {
                // Listener criado DEPOIS do Started, como no sample oficial.
                SynchronizationContext ctx = uiContext;
                if (ctx != null)
                {
                    ctx.Post(delegate(object s) { StartListener(); }, null);
                }
                else
                {
                    StartListener();
                }
            }
            else if (args.Status == WiFiDirectAdvertisementPublisherStatus.Aborted)
            {
                exitCode = 2;
                SynchronizationContext ctx = uiContext;
                if (ctx != null)
                {
                    ctx.Post(delegate(object s) { System.Windows.Forms.Application.ExitThread(); }, null);
                }
            }
        }
        catch (Exception ex)
        {
            Log("ERRO StatusChanged: " + Unwrap(ex).Message);
        }
    }

    static void StartListener()
    {
        try
        {
            if (listener != null)
            {
                return;
            }
            listener = new WiFiDirectConnectionListener();
            connectionHandler = new TypedEventHandler<WiFiDirectConnectionListener,
                WiFiDirectConnectionRequestedEventArgs>(OnConnectionRequested);
            AddEvent(listener, "add_ConnectionRequested", connectionHandler);
            Log("listener ativo (criado apos Started, thread UI)");
        }
        catch (Exception ex)
        {
            Exception inner = Unwrap(ex);
            Log("ERRO StartListener " + inner.GetType().Name + " 0x" + inner.HResult.ToString("X8") + ": " + inner.Message);
        }
    }

    static void OnConnectionRequested(
        WiFiDirectConnectionListener sender,
        WiFiDirectConnectionRequestedEventArgs args)
    {
        try
        {
            var req = args.GetConnectionRequest();
            if (req == null)
            {
                Log("ConnectionRequested sem request");
                return;
            }
            var di = req.DeviceInformation;
            string id = di.Id;
            Log("ConnectionRequested id=" + id + " name=" + di.Name +
                " thread=" + Thread.CurrentThread.ManagedThreadId +
                " apt=" + Thread.CurrentThread.GetApartmentState());
            SynchronizationContext ctx = uiContext;
            if (ctx != null)
            {
                ctx.Post(delegate(object s) { HandleAsync(id); }, null);
            }
            else
            {
                HandleAsync(id);
            }
        }
        catch (Exception ex)
        {
            Exception inner = Unwrap(ex);
            Log("ERRO OnConnectionRequested " + inner.GetType().Name + " 0x" + inner.HResult.ToString("X8") + ": " + inner.Message);
        }
    }

    static async void HandleAsync(string id)
    {
        var sw = System.Diagnostics.Stopwatch.StartNew();
        try
        {
            Log("FromIdAsync inicio id=" + id + " thread=" + Thread.CurrentThread.ManagedThreadId);
            var op = WiFiDirectDevice.FromIdAsync(id);
            Log("FromIdAsync operacao criada status=" + op.Status + " t=" + sw.ElapsedMilliseconds + "ms");
            WiFiDirectDevice dev = await op;
            Log("FromIdAsync fim status=" + op.Status + " t=" + sw.ElapsedMilliseconds + "ms devNull=" + (dev == null));
            if (dev == null)
            {
                Log("ERRO: FromIdAsync retornou null");
                return;
            }
            Log("WiFiDirectDevice criado id=" + dev.DeviceId + " status=" + dev.ConnectionStatus);
            lock (deviceGate)
            {
                devices.Add(dev);
            }
            try
            {
                foreach (var pair in dev.GetConnectionEndpointPairs())
                {
                    Log("endpoint local=" + pair.LocalHostName + " remoto=" + pair.RemoteHostName);
                }
            }
            catch (Exception ex)
            {
                Log("aviso endpoints: " + Unwrap(ex).Message);
            }
            try
            {
                var sh = new TypedEventHandler<WiFiDirectDevice, object>(OnDeviceStatusChanged);
                lock (handlers)
                {
                    handlers.Add(sh);
                }
                AddEvent(dev, "add_ConnectionStatusChanged", sh);
            }
            catch (Exception ex)
            {
                Log("aviso ConnectionStatusChanged: " + Unwrap(ex).Message);
            }
        }
        catch (Exception ex)
        {
            Exception inner = Unwrap(ex);
            Log("FromIdAsync ERRO t=" + sw.ElapsedMilliseconds + "ms " + inner.GetType().Name +
                " 0x" + inner.HResult.ToString("X8") + ": " + inner.Message);
        }
    }

    static void OnDeviceStatusChanged(WiFiDirectDevice sender, object args)
    {
        try
        {
            Log("ConnectionStatusChanged id=" + sender.DeviceId + " status=" + sender.ConnectionStatus);
            if (sender.ConnectionStatus != WiFiDirectConnectionStatus.Connected)
            {
                SynchronizationContext ctx = uiContext;
                if (ctx != null)
                {
                    ctx.Post(delegate(object s) { RemoveDevice(sender); }, null);
                }
                else
                {
                    RemoveDevice(sender);
                }
            }
        }
        catch (Exception ex)
        {
            Log("ERRO status: " + Unwrap(ex).Message);
        }
    }

    static void RemoveDevice(WiFiDirectDevice device)
    {
        try
        {
            if (device.ConnectionStatus == WiFiDirectConnectionStatus.Connected)
            {
                return;
            }
            bool removed;
            lock (deviceGate)
            {
                removed = devices.Remove(device);
            }
            if (removed)
            {
                CloseDevice(device);
            }
        }
        catch (Exception ex)
        {
            Log("ERRO status: " + Unwrap(ex).Message);
        }
    }

    static void ShutdownAll()
    {
        try
        {
            List<WiFiDirectDevice> copy;
            lock (deviceGate)
            {
                copy = new List<WiFiDirectDevice>(devices);
                devices.Clear();
            }
            foreach (WiFiDirectDevice d in copy)
            {
                CloseDevice(d);
            }
            lock (handlers)
            {
                handlers.Clear();
            }
            if (listener != null)
            {
                try
                {
                    MethodInfo close = listener.GetType().GetMethod("Close", Type.EmptyTypes);
                    if (close != null)
                    {
                        close.Invoke(listener, null);
                    }
                }
                catch (Exception ex)
                {
                    Log("aviso ao fechar listener: " + Unwrap(ex).Message);
                }
                listener = null;
            }
            Log("parando publisher");
            if (publisher != null)
            {
                try { publisher.Stop(); } catch (Exception ex) { Log("aviso publisher stop: " + Unwrap(ex).Message); }
            }
        }
        catch (Exception ex)
        {
            Log("aviso shutdown: " + Unwrap(ex).Message);
        }
    }

    static void CloseDevice(WiFiDirectDevice device)
    {
        if (device == null) return;
        try
        {
            MethodInfo close = device.GetType().GetMethod("Close", Type.EmptyTypes);
            if (close != null)
            {
                close.Invoke(device, null);
            }
        }
        catch (Exception ex)
        {
            Log("aviso ao fechar WiFiDirectDevice: " + Unwrap(ex).Message);
        }
    }
}
