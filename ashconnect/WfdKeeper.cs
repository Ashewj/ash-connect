// WfdKeeper.cs - mantem os objetos WiFiDirectDevice vivos para o AP legado.
//
// O Windows (WLAN-AutoConfig / driver Wi-Fi Direct) derruba o cliente exatamente
// 2 minutos depois da associacao quando o advertiser legado nao cria o objeto
// WiFiDirectDevice para o pedido de conexao (ConnectionRequested -> FromIdAsync).
// Este helper registra o WiFiDirectConnectionListener no MESMO processo do
// WiFiDirectAdvertisementPublisher (ap_host.ps1) e guarda os dispositivos
// conectados em uma lista estatica ate a desconexao.
//
// O listener roda numa thread STA propria com bomba de mensagens (WinForms
// Application.Run) e SynchronizationContext instalado: os eventos WinRT sao
// entregues de forma deterministica e FromIdAsync/continuations executam na
// "UI thread" (exigencia documentada da API; no PowerShell a thread principal
// fica bloqueada em Start-Sleep, sem bombear mensagens).
//
// Compilado como DLL .NET Framework 4.x (anycpu) e carregado via Add-Type.
using System;
using System.Collections.Generic;
using System.IO;
using System.Reflection;
using System.Threading;
using System.Threading.Tasks;
using Windows.Foundation;
using Windows.Devices.WiFiDirect;

public static class WfdKeeper
{
    static readonly object gate = new object();
    static readonly object logGate = new object();
    static WiFiDirectConnectionListener listener;
    static Thread uiThread;
    static int started;
    static SynchronizationContext uiContext;
    static readonly List<WiFiDirectDevice> devices = new List<WiFiDirectDevice>();
    // Referencias fortes: sem isso os delegates de evento podem ser coletados.
    static TypedEventHandler<WiFiDirectConnectionListener,
        WiFiDirectConnectionRequestedEventArgs> connectionHandler;
    static readonly List<object> handlers = new List<object>();
    static string logPath = "";

    public static void Log(string message)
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

    /// <summary>Inicia o listener de conexoes Wi-Fi Direct no processo atual.</summary>
    public static void Start(string path)
    {
        if (Interlocked.Exchange(ref started, 1) == 1)
        {
            Log("listener ja iniciado");
            return;
        }
        logPath = path;
        uiThread = new Thread(RunUiThread);
        uiThread.IsBackground = true;
        uiThread.Name = "WfdKeeper-STA";
        uiThread.SetApartmentState(ApartmentState.STA);
        uiThread.Start();
    }

    /// <summary>Fecha dispositivos/listener e encerra a thread STA (parada limpa do AP).</summary>
    public static void Shutdown()
    {
        SynchronizationContext ctx = uiContext;
        if (ctx == null)
        {
            return;
        }
        ManualResetEvent done = new ManualResetEvent(false);
        ctx.Post(delegate(object state)
        {
            try
            {
                List<WiFiDirectDevice> copy;
                lock (gate)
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
            }
            catch (Exception ex)
            {
                Log("aviso shutdown: " + Unwrap(ex).Message);
            }
            finally
            {
                try { done.Set(); } catch { }
                try { System.Windows.Forms.Application.ExitThread(); } catch { }
            }
        }, null);
        if (done.WaitOne(3000))
        {
            Log("keeper encerrado");
        }
        else
        {
            Log("shutdown: UI thread nao respondeu em 3s");
        }
    }

    static void RunUiThread()
    {
        try
        {
            uiContext = new System.Windows.Forms.WindowsFormsSynchronizationContext();
            SynchronizationContext.SetSynchronizationContext(uiContext);
            listener = new WiFiDirectConnectionListener();
            connectionHandler = new TypedEventHandler<WiFiDirectConnectionListener,
                WiFiDirectConnectionRequestedEventArgs>(OnConnectionRequested);
            AddEvent(listener, "add_ConnectionRequested", connectionHandler);
            Log("listener ativo");
            // bomba de mensagens: entrega os callbacks WinRT e as continuacoes
            System.Windows.Forms.Application.Run(new System.Windows.Forms.ApplicationContext());
            Log("listener encerrado");
        }
        catch (Exception ex)
        {
            Exception inner = Unwrap(ex);
            Log("ERRO ao iniciar listener: " + inner.GetType().Name + ": " + inner.Message);
        }
    }

    static void CloseDevice(WiFiDirectDevice device)
    {
        if (device == null)
        {
            return;
        }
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

    static Exception Unwrap(Exception ex)
    {
        while ((ex is TargetInvocationException || ex is AggregateException) && ex.InnerException != null)
        {
            ex = ex.InnerException;
        }
        return ex;
    }

    static void OnConnectionRequested(
        WiFiDirectConnectionListener sender,
        WiFiDirectConnectionRequestedEventArgs args)
    {
        // O evento WinRT pode chegar em qualquer thread; o processamento
        // (FromIdAsync + awaits) PRECISA rodar na thread STA com bomba de
        // mensagens criada em RunUiThread.
        try
        {
            var request = args.GetConnectionRequest();
            if (request == null)
            {
                Log("ConnectionRequested sem request");
                return;
            }

            var info = request.DeviceInformation;
            string deviceId = info.Id;
            Log("ConnectionRequested id=" + deviceId + " name=" + info.Name);
            SynchronizationContext ctx = uiContext;
            if (ctx != null)
            {
                ctx.Post(delegate(object state) { HandleConnectionRequest(deviceId); }, null);
            }
            else
            {
                HandleConnectionRequest(deviceId);
            }
        }
        catch (Exception ex)
        {
            Exception inner = Unwrap(ex);
            Log("ERRO handler: " + inner.GetType().Name + " 0x" + inner.HResult.ToString("X8") + ": " + inner.Message);
        }
    }

    static async void HandleConnectionRequest(string deviceId)
    {
        try
        {
            // FromIdAsync pode falhar/timeout (0x800705B4) na primeira tentativa.
            // O objeto retornado PRECISA ficar vivo: e' o que impede o Windows de
            // desassociar o cliente legado depois de 120 s.
            WiFiDirectDevice device = null;
            Exception last = null;
            for (int attempt = 1; attempt <= 4 && device == null; attempt++)
            {
                try
                {
                    device = await WiFiDirectDevice.FromIdAsync(deviceId);
                    if (device == null)
                    {
                        Log("FromIdAsync tentativa " + attempt + " retornou null");
                    }
                    else if (device.ConnectionStatus != WiFiDirectConnectionStatus.Connected)
                    {
                        // Objeto inutil se ja nasceu desconectado: fecha para nao
                        // deixar estado preso no stack Wi-Fi Direct e tenta de novo.
                        Log("FromIdAsync tentativa " + attempt + " status=" +
                            device.ConnectionStatus + " (descartado)");
                        CloseDevice(device);
                        device = null;
                        last = new Exception("FromIdAsync retornou status " +
                            WiFiDirectConnectionStatus.Disconnected);
                    }
                }
                catch (Exception ex)
                {
                    last = Unwrap(ex);
                    Log("FromIdAsync tentativa " + attempt + " erro " +
                        last.GetType().Name + " 0x" + last.HResult.ToString("X8") + ": " + last.Message);
                }
                if (device == null)
                {
                    await Task.Delay(400);
                }
            }

            if (device == null)
            {
                Log("ERRO: WiFiDirectDevice nao criado" +
                    (last != null ? " (" + last.Message + ")" : ""));
                return;
            }

            lock (gate)
            {
                devices.Add(device);
            }
            Log("WiFiDirectDevice criado id=" + device.DeviceId + " status=" + device.ConnectionStatus);

            try
            {
                var pairs = device.GetConnectionEndpointPairs();
                if (pairs != null)
                {
                    foreach (var pair in pairs)
                    {
                        Log("endpoint local=" + pair.LocalHostName + " remoto=" + pair.RemoteHostName);
                    }
                }
            }
            catch (Exception ex)
            {
                Log("aviso endpoints: " + Unwrap(ex).Message);
            }

            try
            {
                var statusHandler = new TypedEventHandler<WiFiDirectDevice, object>(OnStatusChanged);
                lock (handlers)
                {
                    handlers.Add(statusHandler);
                }
                AddEvent(device, "add_ConnectionStatusChanged", statusHandler);
            }
            catch (Exception ex)
            {
                Log("aviso ConnectionStatusChanged: " + Unwrap(ex).Message);
            }
        }
        catch (Exception ex)
        {
            Exception inner = Unwrap(ex);
            Log("ERRO handler: " + inner.GetType().Name + " 0x" + inner.HResult.ToString("X8") + ": " + inner.Message);
        }
    }

    static void OnStatusChanged(WiFiDirectDevice sender, object args)
    {
        try
        {
            Log("ConnectionStatusChanged id=" + sender.DeviceId + " status=" + sender.ConnectionStatus);
            if (sender.ConnectionStatus != WiFiDirectConnectionStatus.Connected)
            {
                SynchronizationContext ctx = uiContext;
                if (ctx != null)
                {
                    ctx.Post(delegate(object state) { HandleDisconnected(sender); }, null);
                }
                else
                {
                    HandleDisconnected(sender);
                }
            }
        }
        catch (Exception ex)
        {
            Log("ERRO status: " + Unwrap(ex).Message);
        }
    }

    static void HandleDisconnected(WiFiDirectDevice device)
    {
        try
        {
            if (device.ConnectionStatus == WiFiDirectConnectionStatus.Connected)
            {
                return;
            }
            bool removed;
            lock (gate)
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
}
