<p align="center">
  <img src="docs/img/banner.svg" alt="NetOptimizer: find, fix and stop lag in online games" width="100%">
</p>

<p align="center">
  <img alt="Windows 10 and 11" src="https://img.shields.io/badge/Windows-10%20%7C%2011-0078D4?logo=windows&logoColor=white">
  <img alt="Python 3.9+" src="https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white">
  <img alt="No dependencies" src="https://img.shields.io/badge/dependencies-none-3fb950">
  <img alt="Tests: 24 passing" src="https://img.shields.io/badge/tests-24%20passing-3fb950">
  <img alt="MIT license" src="https://img.shields.io/badge/license-MIT-8b949e">
</p>

<p align="center">
  <a href="#install">Install</a> ·
  <a href="#results">Results</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#use-cases">Use cases</a> ·
  <a href="#screenshots">Screenshots</a> ·
  <a href="#safety">Safety</a>
</p>

NetOptimizer is a free Windows tool for people who play online games. It finds out **what** makes
your connection lag and **where** (your PC, Wi-Fi, router, ISP or the route to the game server),
fixes what can be fixed on the PC, keeps the line clean while you play, and can undo every change
exactly.

It runs in a terminal window, needs only Python, and works with any network adapter (Intel,
Realtek, Killer, MediaTek, Qualcomm, USB dongles) in any Windows language.

<p align="center">
  <a href="docs/media/netoptimizer-2.1.mp4"><img src="docs/media/netoptimizer-2.1.gif" alt="NetOptimizer 2.1 in 30 seconds: the live home dashboard, the 12-check diagnosis, the upload shaper taking ping under upload from 180 ms to 36 ms, and Game Mode turning itself on when a game starts" width="100%"></a>
  <br>
  <sub><a href="docs/media/netoptimizer-2.1.mp4"><b>Watch the 30-second film with sound</b></a> (MP4, 1080p, 60 fps) · made by <b>ZeroVis_</b></sub>
</p>

## Objectives

| | |
|---|---|
| **Find the cause** | Measure every hop from your PC to the game server, so you know whose problem the lag is before anything is changed. |
| **Fix only what helps** | Apply only fixes that apply to *this* PC and that made a large, repeatable difference in real measurements. |
| **Keep the line clean while you play** | Game Mode stops uploads, Wi-Fi scans and background downloads from getting in the way of game packets. |
| **Never leave a mess** | Every original value is saved before it changes, and one key puts it back. |

## Results

Measured on a real ~100 Mbps home line while a large upload ran (like a cloud backup or a clip
upload). Same PC, same game server, 10 seconds each.

<p align="center">
  <img src="docs/img/results.svg" alt="Median ping while uploading fell from 180 ms to 36 ms; the worst 5% from 488 ms to 118 ms; the upload kept running at 29 Mbps" width="100%">
</p>
<p align="center">
  <img src="docs/img/ping-under-upload.svg" alt="Line chart: ping to the game server while uploading. Without Game Mode it swings between 100 and 690 ms; with Game Mode it stays near the idle 36 ms" width="100%">
</p>

In the earlier on/off tests that decided what went into the app, lag while uploading went from
**+130 to +400 ms** without Game Mode to **+2 to +7 ms** with it. See
[Measured, not guessed](#measured-not-guessed) for everything that was tested.

## Install

You need Windows 10 or 11. NetOptimizer asks for administrator rights when it starts: without them,
Diagnose, Live Monitor and Network Lab still work, but fixes and Game Mode are switched off.

### Option 1: one line

Open **PowerShell** (Start menu → type `PowerShell` → Enter) and paste:

```powershell
irm https://raw.githubusercontent.com/dhirajnofilter/NetOptimizer/main/install.ps1 | iex
```

This downloads NetOptimizer to `%LOCALAPPDATA%\NetOptimizer`, adds Start menu and desktop
shortcuts, and starts it. If Python 3.9+ is missing, it offers to install it for you with winget.
Run the same line again later to update: your settings and undo journal are kept. You can
[read the installer](install.ps1) before you run it.

### Option 2: step by step

1. **Get Python 3.9 or newer** from [python.org](https://www.python.org/downloads/) and tick
   *Add python.exe to PATH* in the installer. (Or skip this: step 4 offers to install it with winget.)
2. **Download NetOptimizer:** click **Code → Download ZIP** at the top of this page, or run
   `git clone https://github.com/dhirajnofilter/NetOptimizer.git`
3. **Unzip it to a folder you keep,** for example `C:\NetOptimizer`. Your settings and the undo
   journal are stored in that folder.
4. **Double-click `NetOptimizer.bat`** and accept the administrator prompt.

### First run

**1 Diagnose** → **4 Optimize → Recommended** → **5 Game Mode → C** (calibrate) and **A**
(automatic). After that there is nothing to remember: Game Mode turns itself on when a game starts.

Move with **↑↓** and **Enter**, or press an item's number or letter. **Esc** goes back.

<details>
<summary><b>Update or uninstall</b></summary>

* **Update:** run the one-line installer again, or download the ZIP again and copy it over your
  folder (keep `state\`, `backups\` and `logs\`).
* **Uninstall:** in NetOptimizer, **6 Restore Center → Restore everything**, then **5 Game Mode → A**
  to switch off the automatic profile (this removes its scheduled task). Then delete the folder and
  the shortcuts.

</details>

## How it works

<p align="center">
  <img src="docs/img/how-it-works.svg" alt="Four steps: Diagnose, Optimize, Game Mode, Restore" width="100%">
</p>
<p align="center">
  <img src="docs/img/where-lag-hides.svg" alt="Where lag hides: your PC, Wi-Fi, router, ISP, internet and game server, and what NetOptimizer checks or fixes at each" width="100%">
</p>

### Why uploads cause lag, and how Game Mode stops it

<p align="center">
  <img src="docs/img/upload-shaper.svg" alt="Without Game Mode, game packets wait behind a full modem upload queue (180 ms). With Game Mode, uploads are capped so the queue stays empty (36 ms)" width="100%">
</p>

Your modem sends packets one at a time. When something uploads at full speed (a cloud backup, a
browser or Discord upload, Windows sharing updates), its queue fills up and every game packet
waits behind it. Game Mode caps all upload that is *not* the game at 60% of your measured upload
speed, so that queue stays empty. The game, DNS lookups and voice chat are never capped, and
background uploads keep running at the capped speed.

## Use cases

| You notice... | What NetOptimizer finds | What it does |
|---|---|---|
| Lag only when someone else is online, or while a backup or upload runs | **Bufferbloat:** the router lets a long queue build up | Game Mode's upload shaper; Router & ISP Advisor gives the exact SQM limits for your router |
| A lag spike about once a minute on Wi-Fi | **Background Wi-Fi scans** (1-2 s bursts) | Game Mode's Wi-Fi scan lock, plus roaming and 5 GHz fixes |
| "Is it me or my ISP?" | Path analysis and Live Monitor show **where** loss starts | Tells you whose problem it is, with the hop to report to your ISP |
| Rubber-banding with a normal ping | **Real UDP loss**, the same kind of traffic games use | Measures it, and shows if it starts at home, at the ISP or past it |
| Another "optimizer" made things worse | Broken stack settings (BBR2, TCP auto-tuning, RSS, QoS Packet Scheduler) | Optimize repairs them |
| Downloads and updates start mid-match | Delivery Optimization, BITS and OEM update agents | Game Mode pauses them while you play, then resumes them |
| A LAN party, a phone hotspot or a new router | Every network is different | Calibration is saved per network, so each gets its own cap |

## Screenshots

<table>
  <tr>
    <td width="50%"><img src="docs/img/diagnose-checklist.png" alt="Diagnose: a checklist ticks off each measurement"><br><b>Diagnose.</b> A checklist ticks off each of the 11 checks as it finishes.</td>
    <td width="50%"><img src="docs/img/diagnose-report.png" alt="The diagnosis report with health score, measurements and findings"><br><b>Report.</b> A health score, every measurement, and plain-English findings, each with a fix.</td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/img/monitor.png" alt="Live Monitor with a graph per target and an incident log"><br><b>Live Monitor.</b> Router, internet, game region and UDP, 4 pings a second. Each loss is blamed on home, ISP or route.</td>
    <td width="50%"><img src="docs/img/game-mode.png" alt="Game Mode menu"><br><b>Game Mode.</b> Automatic or manual, with the last session's log.</td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/img/path-analysis.png" alt="Path analysis: loss and latency per hop"><br><b>Path analysis.</b> Hop by hop, ignoring routers that only slow down their replies.</td>
    <td width="50%"><img src="docs/img/home.png" alt="Home screen with live ping graphs"><br><b>Home.</b> Live ping graphs, the last diagnosis and Game Mode at a glance.</td>
  </tr>
</table>

<sub>Screenshots use demo data (made-up network names and addresses).</sub>

## Features

| Menu | What it does |
|---|---|
| **1 Diagnose** | Quick (~15 s) or full (~40 s) check: the router, an internet anchor, your game region, **real UDP loss** (STUN, the same kind of traffic games use), DNS, path MTU and the route hop by hop. The full check adds bufferbloat and speed. |
| **2 Live Monitor** | Pings the router, internet, game region and UDP 4 times a second, with a live graph for each. Each loss or spike is logged as an incident with the likely cause: *home network*, *ISP/upstream* or *route to the game region*. On Wi-Fi it also flags roams and signal drops. S saves a CSV. |
| **3 Network Lab** | Path analysis, MTU and black-hole test, DNS benchmark, bufferbloat and speed, Wi-Fi analyzer (nearby networks, channel congestion, DFS), latency to every region, VALORANT log analysis, adapters and driver age. |
| **4 Optimize** | **Recommended**, **Maximum** or **Custom**. Every fix that applies to *this* PC, with why it helps and the exact before → after values. Nothing changes until you confirm, and each change is checked again afterwards. |
| **5 Game Mode** | While a game runs: the upload shaper, the Wi-Fi scan lock and paused background downloads. Start it by hand, or let the automatic profile switch it on and off with your games. |
| **6 Restore Center** | Put back the original value of anything NetOptimizer changed: everything, by area, or only what v1 changed. |
| **7 Router & ISP Advisor** | Advice for what can't be fixed from the PC: SQM limits from your measured speeds, double NAT, CGNAT, DS-Lite, Wi-Fi channel, reporting a bad hop to the ISP. |
| **8 Settings** | Main game, game region (auto-detected), VALORANT network buffering, QoS scope, Game Mode timeout, optional restore point. |

Supported games (QoS tags and Game Mode detection): VALORANT, League of Legends, CS2, Dota 2,
Fortnite, Apex Legends, Overwatch 2, Rainbow Six Siege, Rocket League, PUBG, Call of Duty and
Marvel Rivals. Games installed through Steam, Epic, the Xbox app or Windows' own game list are
found automatically. Add more in `config\games.json`, or in Game Mode → G.

<details>
<summary><b>Game Mode keys</b></summary>

| Key | |
|---|---|
| **C** | **Calibrate** (~25 s, admin). Uploads at full speed for 8 s, then again for 8 s with the cap, and shows the lag before and after. Saved per network (adapter, router and Wi-Fi name). Without a calibration the cap comes from the last full Diagnose (up to 14 days old); with neither, the shaper stays off and Game Mode says so. |
| **A** | **Automatic profile** (admin). A small background program checks every 3 s for a game. When one starts, Game Mode turns on; 15 s after the last game closes, it turns off. It starts at log-on through one scheduled task, `NetOptimizer_AutoGaming`. Press A again to remove it. |
| **G** | **Detected games**: the built-in list plus everything found in Steam, Epic, the Xbox app and Windows' game list. Launchers and helpers (Steam, Riot Client, Battle.net, Discord, browsers, anything named "Launcher") never count. I ignores a program, A adds any program, D undoes either. |
| **P** | Cap size: 40-90% of the measured upload speed (default 60%). |
| **U / V / L** | Shaper on/off; voice chat bypasses the cap yes/no; Wi-Fi lock type (soft/strong) for automatic sessions. |
| **1-4** | Start now; start and launch VALORANT; start with the strong Wi-Fi lock; stop now. |

The shaper controls only what *this PC* uploads. Another device uploading, and download
bufferbloat, need SQM on the router: Router & ISP Advisor gives the numbers to use.

</details>

<details>
<summary><b>What Optimize can change</b></summary>

Fixes are planned from the live system. A setting that is already right is never touched, and NIC
settings are matched against the driver's own list of allowed values.

| Area | Recommended | Maximum adds |
|---|---|---|
| Network adapter | stop Windows powering the NIC down; restore Ethernet auto-negotiation if forced to a lower speed; disable packet coalescing; disable Energy-Efficient / Green / Gigabit-Lite modes | disable interrupt moderation |
| Wi-Fi | lowest roaming aggressiveness; prefer 5/6 GHz; no MIMO power save; no U-APSD; stop auto-switching to the 2.4 GHz twin network | disable Throughput Booster and channel-load scanning |
| Power | wireless adapter Maximum Performance; PCIe link power off; USB selective suspend off (USB adapters only) | |
| IP & DNS | MTU = measured path MTU (only when the path is smaller); keep LAN-VPN adapters below the real adapter; faster DNS (only if yours is clearly slower or failing) | disable Teredo |
| QoS | DSCP 46 tag for every supported game | disable multimedia network throttling |
| Network stack | disable packet coalescing filter and UDP receive coalescing; **repair** BBR2 back to CUBIC, TCP auto-tuning back to normal, RSS back on, QoS Packet Scheduler back on | disable UDP send offload; immediate TCP ACKs |
| Background | stop Windows Update peer-to-peer uploads | OEM/telemetry services to manual; disable the Ndu monitor |
| Game | VALORANT: minimum network buffering + packet-loss stats | |

Popular registry "tweaks" with no measurable effect on modern Windows were left out on purpose (TCP
window/TTL/MaxUserPort folklore, Nagle on UDP games, and similar).

</details>

## Measured, not guessed

Each candidate was tested on a real ~100 Mbps home line. It was switched on and off while latency to
the router, the internet and a game region was measured under full upload and download, then
switched back. Identical runs differed by up to a few hundred ms of upload lag, so only large,
repeatable effects were accepted.

| Candidate | Result | In NetOptimizer |
|---|---|---|
| Cap non-game upload below line speed (games exempt) | lag under upload +130 to +400 ms → +2 to +7 ms, for UDP and TCP games | ✅ **Game Mode upload shaper** |
| BBR2 congestion control | no lower lag under upload; traffic inside the PC fell from ~5,000 MB/s to 20 MB/s | ❌ rejected; Optimize repairs it |
| TCP pacing | no consistent change over 12 runs | ❌ not used |
| TCP auto-tuning restricted | no consistent change | ❌ not used; Optimize repairs it |
| Ethernet flow control off | no change | ❌ not used |
| Wi-Fi radio off while on Ethernet | no change | ❌ not used |
| DSCP 46 priority tag | ignored by the ISP | ➖ optional, low impact |

## Safety

* **Undo journal.** The original value of every setting is saved *before* it changes, and only the
  first time, so re-applying never overwrites the true original. Restore puts exactly that value
  back, including "this value didn't exist". Registry keys are also exported to `backups\`.
* **Read-only until you confirm.** Diagnose, Live Monitor, Network Lab and the Advisor never change
  anything. Optimize shows every change first.
* **Game Mode can't get stuck.** The Wi-Fi lock is owned by the Game Mode process, and Windows
  reverts it if that process ends. The upload shaper's rules live only in memory, so a restart
  always clears them. Only one session can run at a time.
* **Automatic profile:** one scheduled task and one background process, both removed when you
  switch it off.

## Command line

```
netopt.py --diagnose [--full] [--json]      read-only check, prints and exits
netopt.py --plan [--preset recommended|maximum|all] [--json]
netopt.py --apply --preset recommended [--yes]                    (admin)
netopt.py --restore [--layer adapter ...] [--v1-only] [--yes]     (admin)
netopt.py --status [--json]
netopt.py --monitor                          open Live Monitor directly
netopt.py --guardian-start [--mode soft|strong] [--launch valorant] [--idle 20]   (admin)
netopt.py --guardian-stop | --guardian-cleanup
netopt.py --calibrate [--json]               measure upload speed and lag, prove the shaper (admin)
netopt.py --auto on|off                      automatic gaming profile (admin)
netopt.py --games [--rescan]                 list the programs that switch Game Mode on
netopt.py --no-elevate                       don't ask for admin rights
```

## Project layout

```
NetOptimizer.bat    launcher: finds Python 3.9+ (or offers to install it), then starts netopt.py
install.ps1         one-line installer and updater
netopt.py           the app (terminal UI) and the command line
engine\             measurement, planning, apply/restore, Game Mode (Python standard library only)
config\games.json   games, process names, regions
tests\              unit tests, a Game Mode simulation and a screen-layout test
docs\img\           pictures for this page
```

Created when it runs, and never uploaded: `state\` (settings, undo journal, last diagnosis),
`backups\` and `logs\`.

## Tests

```
python -m unittest discover -s tests -v
```

The Game Mode simulation runs the real session code in several processes with every system change
faked. The screen test draws every screen at 80x24, 110x32 and 160x50 with demo data and checks
that nothing overflows. Neither changes anything on your PC.

<details>
<summary><b>Troubleshooting</b></summary>

* **"not admin":** press E on the home screen, or right-click `NetOptimizer.bat` → Run as administrator.
* **Something feels worse after a change:** Restore Center → choose the area → Y.
* **Wi-Fi seems stuck after a crash or power cut:** run `NetOptimizer.bat --guardian-cleanup` as administrator.
* **Game Mode turns on when you aren't playing:** Game Mode → G → I, then type the program's file name. `logs\watcher.log` shows which program started it.
* **Uploads are slow while you play:** that is the cap working. Raise it with P, or turn the shaper off with U. If you stream with OBS, keep the cap above your stream bitrate.
* **"not calibrated for this network yet":** Game Mode → C, once on each network you play on.
* **Details of any error:** `logs\netopt.log`.

</details>

## Credits

NetOptimizer and its launch film are made by **ZeroVis_**.

The film's screens show demo data (made-up network names and addresses), apart from the
upload-shaper chart, which is a real measurement. Music: "Happy Beats / Business Moves Vol. 12" by
Sascha Ende ([ende.app](https://ende.app)), licensed
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Sound effects:
[Kenney](https://kenney.nl) (CC0).

## License

[MIT](LICENSE) © 2026 [dhirajnofilter](https://github.com/dhirajnofilter)
