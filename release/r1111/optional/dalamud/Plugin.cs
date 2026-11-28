using System;
using System.Net.Http;
using System.Threading;
using System.Threading.Tasks;
using Dalamud.Game;
using Dalamud.Game.Command;
using Lumina.Excel.Sheets;
using Dalamud.Interface.ImGuiNotification;
using Dalamud.IoC;
using Dalamud.Plugin;
using Dalamud.Plugin.Services;

namespace Interpresona.Update;

public sealed class Plugin : IDalamudPlugin
{
    [PluginService] private static IClientState Client { get; set; } = null!;
    [PluginService] private static IDataManager Data { get; set; } = null!;
    [PluginService] private static IFramework Framework { get; set; } = null!;
    [PluginService] private static INotificationManager Notifications { get; set; } = null!;
    [PluginService] private static IPluginLog Log { get; set; } = null!;

    [PluginService] private static ICommandManager Commands { get; set; } = null!;

    private const string TestCommand = "/interpresona-avviso";
    private readonly HttpClient http = new() { Timeout = TimeSpan.FromSeconds(10) };
    private readonly CancellationTokenSource shutdown = new();
    private Version? notifiedVersion;
    private int checking;

    public Plugin()
    {
        Commands.AddHandler(TestCommand, new CommandInfo(TestNotification)
        {
            HelpMessage = "Verifica la lettura della Guida e mostra un avviso di prova.",
        });
        Client.Login += OnLogin;
        if (Client.IsLoggedIn)
            OnLogin();
    }

    private void OnLogin() => _ = CheckAsync(shutdown.Token);

    private async Task CheckAsync(CancellationToken token)
    {
        if (Interlocked.Exchange(ref checking, 1) != 0)
            return;

        try
        {
            var installed = await Framework.RunOnFrameworkThread(ReadGuideVersion);
            if (installed is null)
                return;

            var payload = await http.GetStringAsync("https://ffxiv.paolozzi.me/api/v1/version", token);
            var newest = ReleaseCheck.NewestVersion(payload);

            await Framework.RunOnFrameworkThread(() =>
            {
                if (token.IsCancellationRequested || !Client.IsLoggedIn || newest is null
                    || !ReleaseCheck.ShouldNotify(installed, newest, notifiedVersion))
                    return;
                ShowNotice($"Sul sito ffxiv.paolozzi.me è disponibile {ReleaseCheck.Label(newest)}. Controlla la build richiesta prima di installarlo.");
                notifiedVersion = newest;
            });
        }
        catch (OperationCanceledException) when (token.IsCancellationRequested) { }
        catch (Exception error)
        {
            Log.Debug(error, "Controllo aggiornamento Interpresona non riuscito.");
        }
        finally
        {
            Volatile.Write(ref checking, 0);
        }
    }

    private static void TestNotification(string command, string arguments)
    {
        if (!Client.IsLoggedIn)
            return;

        var installed = ReadGuideVersion();
        ShowNotice(installed is not null
            ? $"Prova avviso. Guida alla Traduzione rilevata, versione {ReleaseCheck.Label(installed)}."
            : "Prova avviso. Guida alla Traduzione non rilevata.");
    }

    private static void ShowNotice(string text) =>
        Notifications.AddNotification(new Notification
        {
            Title = "Interpresona",
            Content = text,
            Type = NotificationType.Info,
        });

    private static Version? ReadGuideVersion()
    {
        // Addon 5504 is the guide title and 5500 is its versioned body.
        var sheet = Data.GetExcelSheet<Addon>(ClientLanguage.French);
        if (!sheet.TryGetRow(5504, out var title) || !sheet.TryGetRow(5500, out var body))
            return null;

        return ReleaseCheck.GuideVersion(title.Text.ExtractText(), body.Text.ExtractText());
    }

    public void Dispose()
    {
        Client.Login -= OnLogin;
        Commands.RemoveHandler(TestCommand);
        shutdown.Cancel();
        http.Dispose();
        shutdown.Dispose();
    }
}
