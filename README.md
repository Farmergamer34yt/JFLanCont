<img src="icon.png" width="96" alt="">

# JFLanCont

Wake, watch and control the Windows and Linux PCs on your network from one browser tab.

![A live terminal in JFLanCont](docs/terminal.png)

- **Live terminal** over a direct connection, with the real round-trip time shown while you type. It survives a page reload or a dropped connection for 10 minutes.
- **Wake-on-LAN** and Home Assistant smart plugs, with a message when the PC is actually online.
- **Live readings** for processor, memory, disk and NVIDIA graphics cards.
- **File browser** with upload and download.
- **Saved commands**, a REST API, and a layout that works on phones.

## Install on ZimaOS or CasaOS

In a terminal on the server:

```bash
curl -fsSL https://raw.githubusercontent.com/Farmergamer34yt/JFLanCont/main/zimaos-install.sh | sudo bash
```

Then open `http://SERVER_IP:47291` and **set a password straight away**. The first person to open it chooses the password.

Run the same command again to update. Your PCs and settings are kept.

<details>
<summary>Install from the dashboard instead</summary>

Choose **+ > Install a customized app > Import**, paste [docker-compose.yml](docker-compose.yml) and install.
</details>

## Set up a Windows PC

1. In PowerShell as administrator, turn on the SSH server:

   ```powershell
   Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
   Start-Service sshd
   Set-Service -Name sshd -StartupType Automatic
   if (!(Get-NetFirewallRule -Name "OpenSSH-Server-In-TCP" -ErrorAction SilentlyContinue)) {
     New-NetFirewallRule -Name "OpenSSH-Server-In-TCP" -DisplayName "OpenSSH Server (sshd)" -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22
   }
   ```

2. Get the details to type into JFLanCont:

   ```powershell
   $nic = Get-NetAdapter | Where-Object { $_.Status -eq "Up" -and $_.InterfaceDescription -notmatch "Virtual|VPN|Bluetooth" } | Select-Object -First 1
   Write-Host "IP:   $((Get-NetIPAddress -InterfaceIndex $nic.ifIndex -AddressFamily IPv4).IPAddress)"
   Write-Host "MAC:  $($nic.MacAddress -replace '-', ':')"
   Write-Host "User: $env:USERNAME"
   ```

3. Choose **Add PC** in JFLanCont. Use your Windows account password, not a Hello PIN.

**To wake it from off:** in the BIOS, turn ErP off and turn on wake by LAN or PCI-E. In Device Manager, open the network adapter's **Power Management** tab and allow a magic packet to wake the computer. Turn off Fast Startup in Power Options.

Wired PCs can wake from fully off. Wi-Fi PCs usually wake only from sleep.

## Set up a Linux PC

```bash
sudo apt update && sudo apt install -y openssh-server ethtool
sudo ethtool -s eth0 wol g
```

Replace `eth0` with your network interface. To allow shutdown and reboot, run `sudo visudo` and add:

```
your_username ALL=(ALL) NOPASSWD: /sbin/shutdown, /sbin/reboot
```

## Run Ollama on a PC's graphics card

In PowerShell as administrator on the PC:

```powershell
[System.Environment]::SetEnvironmentVariable("OLLAMA_HOST", "0.0.0.0:11434", "Machine")
New-NetFirewallRule -Name "Ollama-LAN-In" -DisplayName "Ollama LAN API" -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 11434
winget install -e --id Ollama.Ollama --accept-package-agreements --accept-source-agreements
```

Restart Ollama, then add `http://PC_IP:11434` under **Admin Panel > Settings > Connections** in Open WebUI. To start it from JFLanCont, set the PC's custom action to:

```
powershell -Command "Start-Process ollama -ArgumentList 'serve' -WindowStyle Hidden"
```

Anyone on your network can use Ollama while it is open like this. Never forward port 11434 to the internet.

## Settings

| Variable | Default | What it does |
| --- | --- | --- |
| `PORT` | `47291` | Web page port |
| `HA_URL`, `HA_TOKEN` | empty | Home Assistant address and long-lived token, for smart plugs |
| `AUTH` | `on` | `off` removes the password. Anyone on your network could then run commands on your PCs |

## API

Make a token under **Settings > API token** and send it with every request.

```bash
curl -X POST -H "Authorization: Bearer YOUR_TOKEN" http://SERVER_IP:47291/api/devices/NODE_ID/wake
```

| Request | What it does |
| --- | --- |
| `GET /api/devices` | Lists PCs with status and latency |
| `GET /api/devices/ID/metrics` | Processor, memory, disk, graphics card and uptime |
| `POST /api/devices/ID/wake` | Wakes the PC |
| `POST /api/devices/ID/reboot` | Reboots it |
| `POST /api/devices/ID/shutdown` | Shuts it down, then cuts its smart plug if it has one |
| `POST /api/devices/ID/exec` | Runs `{"command": "..."}` and returns the output |

## Fastest connection

- Wire the server and the PCs if you can. Wi-Fi adds delay that no app can remove.
- Away from home, use a VPN that connects directly, such as Tailscale or WireGuard. Do not open port 47291 to the internet.

## Good to know

- **Forgot the password?** Delete `/DATA/AppData/jflancont/data/auth.json` and restart the app.
- **SSH passwords** are stored in `devices.json` on the server so it can sign in for you. Backup files contain them too.
- **"SSH identity has changed"** means the PC is not the one JFLanCont saw before. If you reinstalled it, edit the PC and tick **Trust its new identity**.
