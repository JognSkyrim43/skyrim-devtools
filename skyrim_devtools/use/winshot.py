"""Window capture of the game as it is shown on screen, with web overlays (OStim VN's panel) drawn.

The plugin's Screen.capture reads the game's own frame and never contains Prisma/Magelight web views. This module
copies the game window's client area from the screen instead (what tools/skyrim-play/winshot.ps1 does), in a short
PowerShell child, so it needs the window visible and in front on the machine running the MCP server.
"""

import asyncio
import os
import sys
import tempfile

SCRIPT = r"""
param([string]$Out, [int]$MaxWidth = 0, [string]$Crop = '', [switch]$Upscale)
$ErrorActionPreference = 'Stop'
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
if ($Crop) {
  $c = $Crop.Split(',') | ForEach-Object { [double]::Parse($_, [Globalization.CultureInfo]::InvariantCulture) }
  $pt.X += [int][Math]::Floor($c[0] * $r.R)
  $pt.Y += [int][Math]::Floor($c[1] * $r.B)
  $r.R = [int][Math]::Max(1, [Math]::Floor($c[2] * $r.R))
  $r.B = [int][Math]::Max(1, [Math]::Floor($c[3] * $r.B))
}
$bmp = New-Object System.Drawing.Bitmap $r.R, $r.B
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($pt.X, $pt.Y, 0, 0, $bmp.Size)
$g.Dispose()
if ($MaxWidth -gt 0 -and ($r.R -gt $MaxWidth -or ($Upscale -and $r.R -lt $MaxWidth))) {
  $outHeight = [Math]::Max(1, [Math]::Floor($r.B * $MaxWidth / $r.R))
  if ($Upscale -and ($outHeight -gt 16384 -or $MaxWidth * $outHeight -gt 16777216)) {
    $bmp.Dispose(); 'output-too-large'; exit 1
  }
  $scaled = New-Object System.Drawing.Bitmap $bmp, $MaxWidth, ([int]$outHeight)
  $bmp.Dispose()
  $bmp = $scaled
}
$bmp.Save($Out, [System.Drawing.Imaging.ImageFormat]::Png); $bmp.Dispose()
'ok'
"""


def available():
    return sys.platform == "win32"


async def capture_window(max_width=1024, timeout=20, *, crop=None, upscale=False):
    """Return (PNG bytes, None) of the scaled game window, or (None, reason) on failure."""
    if not available():
        return None, "window-capture-needs-windows"
    handle, out = tempfile.mkstemp(suffix=".png", prefix="skyrim-win-")
    os.close(handle)
    script = tempfile.NamedTemporaryFile("w", suffix=".ps1", delete=False, encoding="utf-8-sig")
    try:
        script.write(SCRIPT)
        script.close()
        crop_args = ["-Crop", ",".join(str(crop[k]) for k in ("x", "y", "w", "h"))] if crop is not None else []
        if upscale:
            crop_args.append("-Upscale")
        proc = await asyncio.create_subprocess_exec(
            "powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", script.name, "-Out", out, "-MaxWidth", str(int(max_width or 0)),
            *crop_args,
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

