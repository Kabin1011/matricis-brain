# Test the setup program on a real Windows desktop: install, start, update, and return after a failure.
# All files go to a temporary folder. The PATH of the user gets one entry, and the end removes it.
param(
    [Parameter(Mandatory)] [string] $Setup,
    [Parameter(Mandatory)] [string] $Version,
    # Write a picture of the window to this file.
    [string] $Picture
)
$ErrorActionPreference = 'Stop'

$root = Join-Path ([IO.Path]::GetTempPath()) "matricis-smoke-$PID"
$data = Join-Path $root 'data'
$bin = Join-Path $root 'programs\bin'
$bot = Join-Path $root 'bot'
$start = Join-Path $root 'Start Menu\Programs\Startup'
New-Item -ItemType Directory -Force $data, $bot, $start | Out-Null

$listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
$listener.Start()
$port = $listener.LocalEndpoint.Port
$listener.Stop()
Set-Content (Join-Path $data 'config.toml') "port = $port`nintake_dir = '$bot'"
Set-Content (Join-Path $start 'matricisd.vbs') 'matricis-tray.exe'

$env:MATRICIS_HOME = $data
$env:MATRICIS_BIN_DIR = $bin
$env:MATRICIS_STARTUP_DIR = $start
$env:MATRICIS_CLAUDE_SETTINGS = Join-Path $root 'claude\settings.json'
$env:MATRICIS_CODEX_HOOKS = Join-Path $root 'codex\hooks.json'

function Assert($condition, $text) {
    if (-not $condition) { throw "FAILED: $text" }
    Write-Host "ok: $text"
}
function Get-Health { Invoke-RestMethod "http://127.0.0.1:$port/v0/health" -TimeoutSec 5 }
function Get-App { Get-Process matricis-tray -ErrorAction SilentlyContinue | Where-Object Path -eq (Join-Path $bin 'matricis-tray.exe') }
function Invoke-Program($file, $arguments) {
    $process = Start-Process $file $arguments -PassThru
    if (-not $process.WaitForExit(120000)) { throw "FAILED: $file does not end" }
    $process.ExitCode
}
function Wait-For($text, [scriptblock] $condition) {
    foreach ($try in 1..60) {
        if (& $condition) { Write-Host "ok: $text"; return }
        Start-Sleep -Milliseconds 500
    }
    throw "FAILED: $text"
}

Add-Type -AssemblyName System.Windows.Forms, System.Drawing
Add-Type @'
using System;
using System.Runtime.InteropServices;
using System.Text;
public static class Desktop {
    public struct Rect { public int Left, Top, Right, Bottom; }
    delegate bool Each(IntPtr window, IntPtr value);
    [DllImport("user32.dll")] static extern bool EnumWindows(Each each, IntPtr value);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr window, out uint process);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetClassName(IntPtr window, StringBuilder name, int size);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern IntPtr FindWindow(string name, string title);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr window, out Rect area);
    [DllImport("user32.dll")] public static extern bool PostMessage(IntPtr window, uint message, IntPtr w, IntPtr l);
    [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
    public static Rect Area(IntPtr window) { Rect area; GetWindowRect(window, out area); return area; }
    public static IntPtr FindMenu() { return FindWindow("#32768", null); }
    public static IntPtr FindIcon(int app) {
        IntPtr found = IntPtr.Zero;
        EnumWindows((window, value) => {
            uint process; GetWindowThreadProcessId(window, out process);
            var name = new StringBuilder(64); GetClassName(window, name, 64);
            if (process == app && name.ToString().StartsWith("MatricisTray")) found = window;
            return found == IntPtr.Zero;
        }, IntPtr.Zero);
        return found;
    }
}
'@
function Get-Screen {
    $screen = [Windows.Forms.Screen]::PrimaryScreen.Bounds
    $bitmap = [Drawing.Bitmap]::new($screen.Width, $screen.Height)
    [Drawing.Graphics]::FromImage($bitmap).CopyFromScreen($screen.Location, [Drawing.Point]::Empty, $screen.Size)
    $bitmap
}
function Test-Light($point) { (Get-Screen).GetPixel($point[0], $point[1]).GetBrightness() -gt 0.5 }

try {
    Write-Host '== first install'
    Assert ((Invoke-Program $Setup '--quiet') -eq 0) 'the setup program succeeds'
    # The app stops the daemon of the installer one time, and starts it again with the key for the orders (D-051).
    # The value e3b0c442 is the fingerprint of an empty key.
    Wait-For "the daemon has version $Version and the key of the app" { try { $health = Get-Health; $health.version -eq $Version -and $health.order_key -notin $null, 'e3b0c442' } catch { $false } }
    foreach ($file in $Setup, (Join-Path $bin 'matricis-tray.exe')) {
        $properties = (Get-Item $file).VersionInfo
        Assert ($properties.FileVersion -eq $Version -and $properties.FileVersionRaw -eq "$Version.0") "the properties of $(Split-Path $file -Leaf) show the version"
    }
    Wait-For 'the app runs' { Get-App }
    Assert (Test-Path (Join-Path $bin 'intake\intake.py')) 'the bot is installed'
    Assert (Select-String -Quiet 'matricis-hook.exe' $env:MATRICIS_CLAUDE_SETTINGS) 'Claude Code has the hooks'
    Assert (Select-String -Quiet 'matricis-hook.exe' $env:MATRICIS_CODEX_HOOKS) 'Codex has the hooks'
    Assert (-not (Test-Path (Join-Path $start 'matricisd.vbs'))) 'the old start script is gone'
    $shell = New-Object -ComObject WScript.Shell
    $link = $shell.CreateShortcut((Join-Path $start 'Matricis at logon.lnk'))
    Assert ($link.TargetPath -eq (Join-Path $bin 'matricis-tray.exe') -and $link.Arguments -eq '--background') 'the app starts at logon'
    Assert (Test-Path (Join-Path $root 'Start Menu\Programs\Matricis.lnk')) 'the Start Menu has the app'
    Wait-For 'the window is open' { (Get-App).MainWindowTitle -eq 'Matricis' }

    # The first choice comes at once, while WebView2 still starts.
    Write-Host '== light and dark mode'
    foreach ($mode in @{ name = 'dark'; id = 22; light = $false }, @{ name = 'light'; id = 21; light = $true }) {
        $window = (Get-App).MainWindowHandle
        $icon = [Desktop]::FindIcon((Get-App).Id)
        [void][Desktop]::PostMessage($icon, 0x0111, $mode.id, 0) # WM_COMMAND
        Wait-For "the choice '$($mode.name)' is stored" { (Get-Content (Join-Path $data 'theme.txt') -ErrorAction SilentlyContinue) -eq $mode.name }
        $area = [Desktop]::Area($window)
        $places = @{
            'title bar' = (($area.Left + $area.Right) / 2), ($area.Top + 14)
            'page' = ($area.Right - 30), ($area.Bottom - 30)
        }
        foreach ($place in $places.GetEnumerator()) {
            Wait-For "the $($place.Key) is $($mode.name)" { (Test-Light $place.Value) -eq $mode.light }
        }
        [void][Desktop]::SetCursorPos(($area.Left + $area.Right) / 2, ($area.Top + $area.Bottom) / 2)
        [void][Desktop]::PostMessage($icon, 0x8001, 0, 0x0205) # A right click on the icon
        Wait-For 'the menu is open' { [Desktop]::FindMenu() -ne [IntPtr]::Zero }
        Start-Sleep 1
        $menu = [Desktop]::Area([Desktop]::FindMenu())
        Assert ((Test-Light ($menu.Right - 12), ($menu.Top + 12)) -eq $mode.light) "the menu is $($mode.name)"
        if ($Picture) { (Get-Screen).Save(($Picture -replace '\.png$', "-$($mode.name).png"), [Drawing.Imaging.ImageFormat]::Png) }
        [void][Desktop]::PostMessage($icon, 0x001f, 0, 0) # WM_CANCELMODE closes the menu
        Wait-For 'the menu is closed' { [Desktop]::FindMenu() -eq [IntPtr]::Zero }
    }

    if ($Picture) { (Get-Screen).Save($Picture, [Drawing.Imaging.ImageFormat]::Png) }

    Write-Host '== the app starts the daemon again'
    Get-Process matricisd | Where-Object Path -eq (Join-Path $bin 'matricisd.exe') | Stop-Process -Force
    Wait-For 'the daemon runs again' { try { (Get-Health).status -eq 'ok' } catch { $false } }

    Write-Host '== update'
    $token = Get-Content (Join-Path $data 'token')
    Set-Content (Join-Path $bot 'intake.db') 'tasks'
    $before = (Get-App).Id
    $watch = [Diagnostics.Stopwatch]::StartNew()
    Assert ((Invoke-Program $Setup '--quiet') -eq 0) "the update succeeds in $([int]$watch.Elapsed.TotalSeconds) s"
    Wait-For 'a new app runs' { $app = Get-App; $app -and $app.Id -ne $before }
    Assert ((Get-Content (Join-Path $data 'token')) -eq $token) 'the data stays'
    $previous = Join-Path $root 'programs\previous'
    Assert (Test-Path (Join-Path $previous 'bin\matricis.exe')) 'the old version is kept'
    Assert ((Get-Content (Join-Path $previous 'data\intake.db')) -eq 'tasks') 'the old tasks are kept'

    Write-Host '== a version that does not start'
    $broken = Join-Path $root 'broken'
    Copy-Item (Join-Path $previous 'bin') $broken -Recurse
    # The hook program ends at once, so it is a daemon that does not start.
    Copy-Item (Join-Path $broken 'matricis-hook.exe') (Join-Path $broken 'matricisd.exe') -Force
    $good = (Get-FileHash (Join-Path $bin 'matricisd.exe')).Hash
    Assert ((Invoke-Program (Join-Path $broken 'matricis.exe') 'install') -eq 1) 'the install reports the failure'
    Assert ((Get-FileHash (Join-Path $bin 'matricisd.exe')).Hash -eq $good) 'the old daemon is back'
    Wait-For 'the old version runs' { try { (Get-Health).version -eq $Version } catch { $false } }
    Assert ((Get-Content (Join-Path $bot 'intake.db')) -eq 'tasks') 'the tasks are there'
    Wait-For 'the app is open again' { Get-App }

    Write-Host '== uninstall'
    Assert ((Invoke-Program (Join-Path $bin 'matricis.exe') 'uninstall') -eq 0) 'the uninstall succeeds'
    Assert (-not (Select-String -Quiet 'matricis-hook.exe' $env:MATRICIS_CLAUDE_SETTINGS)) 'the hooks are gone'
    Assert (-not (Test-Path (Join-Path $start 'Matricis at logon.lnk'))) 'the start at logon is gone'
    $crash = Join-Path $data 'app.log'
    Assert (-not (Test-Path $crash)) 'the app had no crash'
}
catch {
    foreach ($log in 'setup.log', 'matricisd.log', 'app.log') {
        $file = Join-Path $data $log
        if (Test-Path $file) { Write-Host "--- $log"; Get-Content $file | Write-Host }
    }
    throw
}
finally {
    Get-Process matricis-tray, matricisd -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -like "$root\*" } | Stop-Process -Force
    Start-Sleep 1
    Remove-Item $root -Recurse -Force -ErrorAction SilentlyContinue
}
