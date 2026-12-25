# SyncSomeShi - tray app

Location: `<SyncSomeShi-dir>\` (next to your `JxrTools` folder).

## Quick Start Scripts
- **Start App / Tray**: Double-click `Start_SyncSomeShi.bat` or `SyncSomeShi.pyw` (runs silently in tray with zero console windows).
- **Stop App**: Double-click `Stop_SyncSomeShi.bat` or right-click the tray icon and select **Quit**.
- **Game Mode**: Double-click `Game_Mode.bat` (pauses everything immediately).
- **Migrate Files to D: Drive**: Double-click `Migrate_GShots.bat` (prompts for options and asks for **final (Y/N) confirmation** before moving).
- **Apply Latest Rules**: Double-click `Apply_Routes_Rules.bat` (scans C:, D:, or both, shows preview of moves matching latest `routes.json` rules, and asks for **final (Y/N) confirmation** before reorganizing).

## System Tray Controls
- **Left-click**: Start / Stop everything (Syncthing + converter + watchers).
- **Right-click menu**:
  - Live status + RAM/CPU resource monitoring for Syncthing and the Converter.
  - **Game Mode** (pauses everything immediately, frees all resources).
  - **Modules**:
    - `Syncthing`: Toggle Syncthing on/off.
    - `Converter (JXR -> AVIF)`: Pause or resume the converter independently from Syncthing.
    - `Ghost Mode`: Protects CPU during heavy tasks (pauses conversion if CPU > 85%).
    - `GShots (Captures)`: Toggle monitoring %USERPROFILE%\Videos\Captures.
    - `sort GShots into game folders`: Toggle sorting into game folders.
    - `NVIDIA folder conversion`: Convert NVIDIA folder JXRs in place or to target.
    - `PNG Auto-Cleanup`: Send Game Bar duplicate PNGs to Windows Recycle Bin.
  - **Tools**:
    - `Scan existing files now`: Rescans all folders for unconverted JXRs.
    - `Clean old PNGs now (Recycle Bin)`: Clean old PNGs safely.
    - `Apply latest routes.json rules...`: Reorganizes existing files according to latest patterns with Y/N confirmation.
    - `Migrate GShots to D: drive...`: Opens the migration tool.
  - **Open**: Direct shortcuts to Syncthing Web UI, Captures, NVIDIA folder, `routes.json`, `config.json`, logs, and app folder.
  - **Quit**: Fully stops Syncthing, kills any running conversions, and exits.

## Smart Grouping Rules (`routes.json`)
Avoid creating separate folders for every browser tab or emulator build by configuring `patterns` in `routes.json`:
```json
"patterns": [
  { "enabled": true, "contains": "Firefox Developer Edition", "folder": "Firefox Developer Edition" },
  { "enabled": true, "contains": "Google Chrome", "folder": "Google Chrome" },
  { "enabled": true, "contains": "Brave", "folder": "Brave" },
  { "enabled": true, "contains": "13 Sentinels", "folder": "13 Sentinels - Aegis Rim" },
  { "enabled": true, "contains": "CarX Street", "folder": "CarX Street" }
]
```
Add your own keywords (`"contains"`) to instantly group matching screenshots into unified folders.

## Migrating Files to D: Drive (`migrate.py`)
Launch from Tray (**Tools -> Migrate GShots to D: drive...**) or run:
```bash
python migrate.py
```
- Selectively moves or copies `.avif`, `.jxr`, and/or `.png` files to `D:\(D)Games\GShots`.
- Preserves the exact folder hierarchy and creation/modification timestamps.
- Can automatically update `routes.json` so future conversions go directly to D:.

## Hotspot Auto Start/Stop
Run in PowerShell:
```powershell
powershell -ExecutionPolicy Bypass -File install_tasks.ps1
```
- Creates Windows Task Scheduler tasks using Event ID 8001/8003.
- When your laptop connects to your phone's hotspot (`wifi_ssid` in `config.json`, default `MyPhoneHotspot`), SyncSomeShi starts automatically.
- When disconnected, it stops cleanly.
- To remove: `powershell -ExecutionPolicy Bypass -File install_tasks.ps1 -Remove`.
