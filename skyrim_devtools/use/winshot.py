"""Window capture of the game as it is shown on screen, with web overlays (OStim VN's panel) drawn.

The plugin's Screen.capture reads the game's own frame and never contains Prisma/Magelight web views. This module
copies the game window's client area from the screen instead (what tools/skyrim-play/winshot.ps1 does), in a short
PowerShell child, so it needs the window visible and in front on the machine running the MCP server.
"""

import asyncio
import base64
import os
import sys
import tempfile

SCRIPT = r"""
param([string]$Out, [int]$MaxWidth = 0)
Add-Type -AssemblyName System.Drawing
Add-Type @"
using System; using System.Runtime.InteropServices;
public static class WS2 {
 [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
 [DllImport("user32.dll")] public static extern bool GetClientRect(IntPtr h, out RECT r);
 [DllImport("user32.dll")] public static extern bool ClientToScreen(IntPtr h, ref POINT p);
 public struct RECT { public int L; public int T; public int R; public int B; }
 public struct POINT { public int X; public int Y; } }
"@
[WS2]::SetProcessDPIAware() | Out-Null
$p = Get-Process SkyrimSE -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
if (-not $p) { 'no-window'; exit 1 }
$h = $p.MainWindowHandle
$r = New-Object WS2+RECT; [WS2]::GetClientRect($h, [ref]$r) | Out-Null
$pt = New-Object WS2+POINT; [WS2]::ClientToScreen($h, [ref]$pt) | Out-Null
if ($r.R -lt 16 -or $r.B -lt 16) { 'minimised'; exit 1 }
$bmp = New-Object System.Drawing.Bitmap $r.R, $r.B
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($pt.X, $pt.Y, 0, 0, $bmp.Size)
if ($MaxWidth -gt 0 -and $r.R -gt $MaxWidth) { $small = New-Object System.Drawing.Bitmap $bmp, $MaxWidth, ([int]($r.B * $MaxWidth / $r.R)); $bmp.Dispose(); $bmp = $small }
$bmp.Save($Out, [System.Drawing.Imaging.ImageFormat]::Png); $g.Dispose(); $bmp.Dispose()
'ok'
"""


def available():
    return sys.platform == "win32"


async def capture_window(max_width=1024, timeout=20):
    """(png bytes, None) of the game window's client area, scaled down to max_width (never up); (None, reason) on failure."""
    if not available():
        return None, "window-capture-needs-windows"
    handle, out = tempfile.mkstemp(suffix=".png", prefix="skyrim-win-")
    os.close(handle)
    script = tempfile.NamedTemporaryFile("w", suffix=".ps1", delete=False, encoding="utf-8-sig")
    try:
        script.write(SCRIPT)
        script.close()
        proc = await asyncio.create_subprocess_exec(
            "powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", script.name, "-Out", out, "-MaxWidth", str(int(max_width or 0)),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            return None, "window-capture-timeout"
        said = stdout.decode("utf-8", "replace").strip().splitlines()
        if proc.returncode != 0 or not said or said[-1] != "ok":
            return None, (said[-1] if said else "window-capture-failed")
        data = open(out, "rb").read()
        return data, None
    finally:
        for path in (out, script.name):
            try:
                os.remove(path)
            except OSError:
                pass

