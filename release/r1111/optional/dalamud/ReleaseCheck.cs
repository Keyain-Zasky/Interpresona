using System;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace Interpresona.Update;

internal static class ReleaseCheck
{
    private const string VersionPattern = @"[0-9]+\.[0-9]+(?:\.[0-9]+)?";

    private static Version? Parse(string text) =>
        Regex.IsMatch(text, "^" + VersionPattern + "$") && Version.TryParse(text, out var version)
            ? new Version(version.Major, version.Minor, Math.Max(version.Build, 0))
            : null;

    internal static Version? GuideVersion(string title, string text)
    {
        if (title != "Guida alla Traduzione"
            || !text.Contains("FINAL FANTASY XIV IN ITALIANO", StringComparison.Ordinal))
            return null;

        var match = Regex.Match(text, @"\bv(" + VersionPattern + @")\s*·");
        return match.Success ? Parse(match.Groups[1].Value) : null;
    }

    internal static Version? NewestVersion(string payload)
    {
        using var response = JsonDocument.Parse(payload);
        var root = response.RootElement;
        if (root.ValueKind != JsonValueKind.Object
            || !root.TryGetProperty("installer_packages", out var packages)
            || packages.ValueKind != JsonValueKind.Object)
            return null;

        Version? newest = null;
        foreach (var entry in packages.EnumerateObject())
        {
            if (entry.Value.ValueKind != JsonValueKind.Object
                || !entry.Value.TryGetProperty("version", out var version)
                || version.ValueKind != JsonValueKind.String
                || version.GetString() is not string label
                || !label.StartsWith('v') || entry.Name != $"windows-{label}"
                || Parse(label[1..]) is not Version candidate)
                continue;
            if (newest is null || candidate > newest)
                newest = candidate;
        }
        return newest;
    }

    internal static bool ShouldNotify(Version? installed, Version? newest, Version? notified) =>
        installed is not null && newest is not null && newest > installed
        && (notified is null || newest > notified);

    internal static string Label(Version version) =>
        $"v{version.ToString(version.Build == 0 ? 2 : 3)}";
}
