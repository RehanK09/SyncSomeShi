Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

# --- CONFIGURATION ---
# Set the current folder as the working directory
$ScriptPath = $PSScriptRoot
$WatcherScript = Join-Path $ScriptPath "auto_convert_watcher.bat"
$SyncthingExe = "syncthing.exe"  # Make sure this is in your PATH or put full path here

# --- FUNCTION: Start Processes ---
function Start-Sync {
    # Start Watcher (Hidden)
    $w = Get-Process -Name "cmd" -ErrorAction SilentlyContinue | Where-Object {$_.MainWindowTitle -like "*JXR to AVIF Auto-Converter*"}
    if (!$w) {
        Start-Process -FilePath "cmd.exe" -ArgumentList "/c `"$WatcherScript`"" -WindowStyle Hidden
        $NotifyIcon.ShowBalloonTip(1000, "Sync Manager", "Converter Started (Hidden)", [System.Windows.Forms.ToolTipIcon]::Info)
    }

    # Start Syncthing (Hidden)
    $s = Get-Process -Name "syncthing" -ErrorAction SilentlyContinue
    if (!$s) {
        # If syncthing is in the same folder, use Join-Path. If installed globally, just use "syncthing.exe"
        Start-Process -FilePath $SyncthingExe -WindowStyle Hidden -ErrorAction SilentlyContinue
        $NotifyIcon.ShowBalloonTip(1000, "Sync Manager", "Syncthing Started", [System.Windows.Forms.ToolTipIcon]::Info)
    }
}

# --- FUNCTION: Stop Processes ---
function Stop-Sync {
    # Kill the Watcher (Finds cmd with specific title)
    # Note: This relies on the title set in your bat file: "title JXR to AVIF Auto-Converter (Watching...)"
    Get-WmiObject Win32_Process | Where-Object { $_.CommandLine -like "*$WatcherScript*" } | Stop-Process -Force -ErrorAction SilentlyContinue
    
    # Kill Converter Tool if running
    Stop-Process -Name "jxr_to_avif" -Force -ErrorAction SilentlyContinue

    # Kill Syncthing
    Stop-Process -Name "syncthing" -Force -ErrorAction SilentlyContinue

    $NotifyIcon.ShowBalloonTip(1000, "Sync Manager", "All Stopped. Resources Freed.", [System.Windows.Forms.ToolTipIcon]::Warning)
}

# --- TRAY ICON SETUP ---
$NotifyIcon = New-Object System.Windows.Forms.NotifyIcon
# Extract a standard icon from shell32.dll (Icon #44 is a Star/Favorite icon, generic and safe)
$IconPath = "$env:SystemRoot\system32\shell32.dll"
$NotifyIcon.Icon = [System.Drawing.Icon]::ExtractAssociatedIcon($PSCommandPath) 
$NotifyIcon.Text = "JXR Sync Manager"
$NotifyIcon.Visible = $true

# --- MENU SETUP ---
$ContextMenu = New-Object System.Windows.Forms.ContextMenu

$MenuItemStart = New-Object System.Windows.Forms.MenuItem
$MenuItemStart.Text = "🟢 START Syncing"
$MenuItemStart.Add_Click({ Start-Sync })

$MenuItemStop = New-Object System.Windows.Forms.MenuItem
$MenuItemStop.Text = "🔴 STOP All"
$MenuItemStop.Add_Click({ Stop-Sync })

$MenuItemExit = New-Object System.Windows.Forms.MenuItem
$MenuItemExit.Text = "Exit Manager"
$MenuItemExit.Add_Click({ 
    Stop-Sync
    $NotifyIcon.Visible = $false
    $NotifyIcon.Dispose()
    [System.Windows.Forms.Application]::Exit()
})

$ContextMenu.MenuItems.Add($MenuItemStart)
$ContextMenu.MenuItems.Add($MenuItemStop)
$ContextMenu.MenuItems.Add("-") # Separator
$ContextMenu.MenuItems.Add($MenuItemExit)

$NotifyIcon.ContextMenu = $ContextMenu

# --- START APP LOOP ---
# This creates a hidden application loop to keep the icon alive
[System.Windows.Forms.Application]::Run()
