// aw_hidden_run.exe: runs aw_watchdog.ps1 (next to this exe) with no window.
// A WinExe has no console, so nothing flashes when the scheduled task fires.
// Build (PowerShell 5.1):
//   Add-Type -OutputAssembly aw_hidden_run.exe -OutputType WindowsApplication -TypeDefinition (Get-Content -Raw aw_hidden_run.cs)
using System.Diagnostics; using System.IO;
public static class P { public static void Main() {
  string dir = Path.GetDirectoryName(Process.GetCurrentProcess().MainModule.FileName);
  var si = new ProcessStartInfo("powershell.exe",
    "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File \"" + Path.Combine(dir, "aw_watchdog.ps1") + "\"");
  si.CreateNoWindow = true; si.UseShellExecute = false;
  Process.Start(si).WaitForExit();
} }
