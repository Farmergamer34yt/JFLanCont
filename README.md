================================================================================
JFLanCont — LAN Node & AI Compute Controller
Complete Setup, Installation, & API Documentation
================================================================================

A lightweight, self-hosted Docker web dashboard for ZimaOS, CasaOS, and Linux
home servers. JFLanCont lets you wake, sleep, shut down, and execute remote
shell or AI inference commands across Windows and Linux PCs on your local
network from a single browser tab—or automate them via REST API.

--------------------------------------------------------------------------------
KEY FEATURES
--------------------------------------------------------------------------------
* Wake-on-LAN & Wake-on-Wireless-LAN (WoWLAN):
  Broadcasts Layer-2 UDP magic packets (port 9) directly over your LAN to
  cold-boot Ethernet machines (S5 power-off) or wake Wi-Fi workstations from
  Sleep (S3 / Modern Standby).
* Remote Power & Shell Execution:
  Sleep, shut down, reboot, or run arbitrary PowerShell, Command Prompt, or
  Bash commands over SSH with real-time output.
* On-Demand AI Compute Offloading:
  Wake a desktop GPU rig remotely, launch Ollama or local AI workers in the
  background, pull or remove models over the network, and connect Open WebUI
  directly to your workstation's GPU.
* Built-In Web Documentation:
  Interactive setup instructions and REST API endpoints built directly into
  the dashboard header.

================================================================================
PART 1: INSTALL JFLanCont ON ZIMAOS / CASAOS
================================================================================

1. Open your ZimaOS or CasaOS dashboard and click:
   + > Install a customized app > Import
2. Select the Docker Compose tab, paste the configuration below, and click
   Submit > Install:

--- BEGIN docker-compose.yml ---
name: jflancont
services:
  jflancont:
    image: ghcr.io/farmergamer34yt/jflancont:latest
    container_name: jflancont
    network_mode: host
    restart: unless-stopped
    environment:
      - PORT=47291
    volumes:
      - type: bind
        source: /DATA/AppData/jflancont/data
        target: /data
    x-casaos:
      envs:
        - container: PORT
          description:
            en_us: Web UI Port
      volumes:
        - container: /data
          description:
            en_us: Saved network devices JSON storage

x-casaos:
  architectures:
    - amd64
  main: jflancont
  title:
    en_us: JFLanCont
  tagline:
    en_us: Wake, shut down, and send commands to PCs on your network
  description:
    en_us: A lightweight web dashboard to manage Windows and Linux PCs over LAN using Wake-on-LAN and SSH.
  category: Utilities
  author: Farmergamer34yt
  icon: https://raw.githubusercontent.com/Farmergamer34yt/JFLanCont/main/icon.png
  port_map: "47291"
  scheme: http
  index: /
--- END docker-compose.yml ---

3. Open http://<YOUR_SERVER_IP>:47291 in your browser.

NOTE ON NETWORKING:
"network_mode: host" is required because standard Docker bridge networks
isolate broadcast traffic. Host networking allows JFLanCont to send Layer-2
Wake-on-LAN magic packets directly onto your physical local network.

================================================================================
PART 2: PREPARE A WINDOWS TARGET PC
================================================================================

STEP 1: MOTHERBOARD BIOS CONFIGURATION
--------------------------------------------------------------------------------
1. Reboot your PC and repeatedly tap Delete (or F2) to enter UEFI BIOS.
   Switch to Advanced Mode if needed.
2. Disable ErP:
   Navigate to Settings > Platform Power (or Power Management) and set ErP to
   Disabled. When ErP is enabled, the motherboard cuts standby power to
   network adapters during sleep and shutdown, blocking magic packets.
3. Enable Network / PCIe Wake:
   Navigate to Settings > IO Ports (or Advanced > APM Configuration) and
   verify OnBoard LAN Controller and Power On By PCI-E / PCI (if listed) are
   set to Enabled.
4. (Optional — Smart Plug Cold-Boot):
   Under Platform Power, set AC BACK to Always On if you plan to power-cycle
   a smart outlet to cold-boot the machine.
5. Press F10 and select Yes to save and reboot into Windows.

STEP 2: WINDOWS ADAPTER POWER MANAGEMENT & FAST STARTUP
--------------------------------------------------------------------------------
1. Press Win + X, open Device Manager > Network adapters, right-click your
   active Ethernet or Wi-Fi adapter, and select Properties.
2. Open the Power Management tab and check:
   - Allow this device to wake the computer
   - Only allow a magic packet to wake the computer
3. Open the Advanced tab, locate Wake on Magic Packet (and Shutdown
   Wake-On-Lan, if listed), and set it to Enabled. Click OK.
4. Disable Windows Fast Startup:
   Open Control Panel > Hardware and Sound > Power Options > Choose what the
   power buttons do, click "Change settings that are currently unavailable",
   uncheck "Turn on fast startup (recommended)", and click Save changes.
5. Confirm your network adapter is armed to wake the PC by running in
   Command Prompt:
   powercfg /devicequery wake_armed

ETHERNET VS. WI-FI WAKE BEHAVIOR:
* Wired Ethernet: Supports full cold-boot from Shut Down (S5) as well as
  waking from Sleep.
* Built-In Wi-Fi (WoWLAN): Reliably wakes the PC from Sleep (S3 / Modern
  Standby), whereas a full Windows shutdown typically powers down the wireless
  radio and disconnects it from your router. For Wi-Fi machines, use the
  "Sleep PC" preset chip instead of "Shut Down".

STEP 3: INSTALL OPENSSH SERVER & FIREWALL RULES
--------------------------------------------------------------------------------
Open Terminal (Admin) or PowerShell (Admin) (Win + X > Terminal (Admin) — if
your prompt starts with C:\Windows\system32>, type "powershell" and press
Enter first) and run:

Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
Start-Service sshd
Set-Service -Name sshd -StartupType Automatic
if (!(Get-NetFirewallRule -Name "OpenSSH-Server-In-TCP" -ErrorAction SilentlyContinue)) {
  New-NetFirewallRule -Name "OpenSSH-Server-In-TCP" -DisplayName "OpenSSH Server (sshd)" -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22
}

(Optional) Set PowerShell as your default SSH shell instead of cmd.exe:

New-ItemProperty -Path "HKLM:\SOFTWARE\OpenSSH" -Name DefaultShell -Value "C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe" -PropertyType String -Force

STEP 4: INSTALL OLLAMA & EXPOSE IT ON YOUR LOCAL NETWORK
--------------------------------------------------------------------------------
1. In PowerShell (Admin), set OLLAMA_HOST to listen on all local interfaces
   (0.0.0.0:11434) and allow port 11434 through Windows Firewall:

[System.Environment]::SetEnvironmentVariable("OLLAMA_HOST", "0.0.0.0:11434", "Machine")
if (!(Get-NetFirewallRule -Name "Ollama-LAN-In" -ErrorAction SilentlyContinue)) {
  New-NetFirewallRule -Name "Ollama-LAN-In" -DisplayName "Ollama LAN API (11434)" -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 11434
}

2. Install Ollama using winget or the official Windows installer:

winget install -e --id Ollama.Ollama --accept-package-agreements --accept-source-agreements

(If winget is not recognized, download and run OllamaSetup.exe from
https://ollama.com/download/windows)

3. If Ollama was already running in your system tray, right-click its icon,
   select Quit Ollama, and reopen it from the Start menu so
   OLLAMA_HOST=0.0.0.0:11434 takes effect.

4. Pull your preferred AI model(s):

ollama pull qwen3.5:9b

SECURITY WARNING:
Exposing 0.0.0.0:11434 allows any device on your local network to run, pull,
or delete models on your PC without authentication. Never forward port 11434
on your router to the public internet.

STEP 5: RETRIEVE YOUR PC'S IP, MAC ADDRESS, AND SSH USERNAME
--------------------------------------------------------------------------------
Run this snippet in PowerShell to print the exact values to enter into
JFLanCont:

$nic = Get-NetAdapter | Where-Object { $_.Status -eq "Up" -and $_.InterfaceDescription -notmatch "Virtual|VPN|Bluetooth" } | Select-Object -First 1
$ip = (Get-NetIPAddress -InterfaceIndex $nic.ifIndex -AddressFamily IPv4).IPAddress
Write-Host "IP Address : $ip"
Write-Host "MAC Address: $($nic.MacAddress -replace '-', ':')"
Write-Host "SSH User   : $env:USERNAME"

(Tip: Assign a static DHCP reservation for your PC in your router's admin
panel so its LAN IP address never changes after a reboot.)

================================================================================
PART 3: REGISTER YOUR PC & CONNECT OPEN WEBUI
================================================================================

1. Open http://<YOUR_SERVER_IP>:47291 and fill out "+ Register Network Node":
   - Name: Workstation-PC (or any label)
   - IP / MAC: Values printed in Step 5
   - OS: Windows
   - SSH Username & Password: Your Windows username and actual Windows account
     password (not a Windows Hello PIN)
   - Start AI Cmd:
     powershell -Command "Start-Process ollama -ArgumentList 'serve' -WindowStyle Hidden"

2. Connect Open WebUI to Your PC's GPU:
   - In Open WebUI on your server, go to Admin Panel > Settings > Connections.
   - Click + next to Ollama API and enter http://<YOUR_PC_IP>:11434.
   - Click the Manage (download) icon next to the new connection to install or
     delete models on your Windows PC directly from Open WebUI.

================================================================================
PART 4: PREPARE A LINUX TARGET PC (OPTIONAL)
================================================================================

1. Install OpenSSH Server and ethtool:
   sudo apt update && sudo apt install -y openssh-server ethtool

2. Enable Wake-on-LAN on your Ethernet interface (replace eth0 with your
   interface name from "ip a"):
   sudo ethtool -s eth0 wol g

3. Allow passwordless shutdown and reboot via "sudo visudo":
   <YOUR_USERNAME> ALL=(ALL) NOPASSWD: /sbin/shutdown, /sbin/reboot

================================================================================
PART 5: REST API REFERENCE (FOR SCRIPTS & AI AGENTS)
================================================================================

Each registered node displays its #<NODE_ID> on its dashboard card:

* GET /api/devices
  Lists all registered nodes and live TCP port 22 online status.

* POST /api/devices/<NODE_ID>/wake
  Broadcasts a Wake-on-LAN UDP magic packet to the node's MAC address.

* POST /api/devices/<NODE_ID>/shutdown
  Powers off the node via SSH ("shutdown /s /t 0" or "shutdown -h now").

* POST /api/devices/<NODE_ID>/exec
  JSON Body: {"command": "..."}
  Executes a shell command via SSH and returns stdout / stderr.

================================================================================
PART 6: UPDATING THE CONTAINER ON YOUR SERVER
================================================================================

To pull the latest build and restart the container via SSH on your server:

sudo docker pull ghcr.io/farmergamer34yt/jflancont:latest && sudo docker restart jflancont
