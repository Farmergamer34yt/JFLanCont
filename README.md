# JFLanCont — LAN Node & AI Compute Controller

A self-hosted Docker web dashboard for ZimaOS / CasaOS and Linux servers that lets you wake, shut down, and run remote shell or AI commands across Windows and Linux PCs on your local network.

## Features
- **Wake-on-LAN (WoL):** Cold-boot sleeping or powered-off PCs over Ethernet via UDP magic packets.
- **Remote Power & Shell Control:** Shut down, reboot, or execute arbitrary commands over SSH with live terminal output.
- **AI Compute Offloading:** Wake a desktop GPU rig on demand, launch Ollama or local AI workers remotely, and power it down when idle.
- **Built-in Web Docs:** Interactive setup guide and REST API reference accessible directly from the dashboard header.

## Quick Install on ZimaOS / CasaOS
1. Open the ZimaOS dashboard and click **`+` > Install a customized app > Import**.
2. Paste the contents of [`docker-compose.yml`](docker-compose.yml) and click **Submit > Install**.
3. Open `http://<your-server-ip>:47291`.

## Target PC Preparation

### Windows
Run in **PowerShell as Administrator**:
```powershell
Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
Start-Service sshd
Set-Service -Name sshd -StartupType Automatic
