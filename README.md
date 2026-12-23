<div align="center">
<img src="assets/Kyberlink.png" alt="KyberLink — Drive it Anywhere" width="800" />



# KyberLink


**Connect it, Drive it Anywhere.**

Don't have a Sim-Racing Setup?

KyberLink turns your phone into a Sim-Racing Rig with Force Feedback.

<br />

[![GitHub stars](https://img.shields.io/github/stars/itzjeshme/KyberLink?style=flat-square&logo=github)](https://github.com/itzjeshme/KyberLink/stargazers)
[![GitHub release](https://img.shields.io/github/v/release/itzjeshme/KyberLink?style=flat-square)](https://github.com/itzjeshme/KyberLink/releases)
[![License](https://img.shields.io/github/license/itzjeshme/KyberLink?style=flat-square)](LICENSE)

<br />
<a href="#get-started"><img alt="Get started" src="https://img.shields.io/badge/Get%20started-4493F8?style=for-the-badge" height="40" /></a>
<a href="https://www.youtube.com/watch?v=TfuaY1hvEZE" target="_blank"><img alt="YouTube" src="https://img.shields.io/badge/YouTube-FF0000?style=for-the-badge&logo=youtube&logoColor=white" height="40" /></a>

<br /><br />
<img src="assets/serverclient.png" alt="KyberLink mobile app connected to the running Python server" width="1000" />

<sub>KyberLink host server running on Windows alongside the mobile web controller connected via Chromium.</sub>

</div>

## What is KyberLink?

KyberLink is a zero-install, browser-based sim-racing controller with low-latency, responsive force feedback that translates DirectInput telemetry from Windows racing games into browser-native wheel torque and tactile phone vibrations—without requiring any native app installation.

------

```mermaid
flowchart TD
    subgraph Phone["Mobile Web App (index.html)"]
        UI["Inputs<br/>Touch Wheel / Gyro Roll<br/>Pedals (Click, Slide, Curve)<br/>Buttons, Aux & Forza Controls"]
        FFB_Client["Client FFB & Haptics<br/>Wheel Physics Loop<br/>Vibration API Pulses"]
    end

    subgraph Server["PC Host Server (server.py)"]
        HTTP["HTTP(S) Server :8000<br/>Static UI + /api/info<br/>(Optional TLS for Gyro)"]
        WS["WebSocket Server :8765<br/>Telemetry, Config & Profiles"]
        DB[("settings.txt<br/>User Profiles DB")]
        OutLoop["120Hz Output Loop<br/>Shaping, Ramping, Forza Mode<br/>Watchdog (0.75s) & F9 Pause"]
        FFB_Eng["VJoyFfb & FfbEngine<br/>HID PID Decoder & Texture Synth<br/>60Hz FFB Loop"]
    end

    subgraph Windows["Windows OS & Game"]
        vJoy["vJoy Virtual Joystick<br/>(vJoyInterface.dll)"]
        KB["Keyboard Emulation<br/>(pynput)"]
        Game["PC Racing Game<br/>(DirectInput / Forza)"]
    end

    HTTP -. "Serves UI & WS info" .-> UI
    UI -- "60Hz JSON + instant events (WS/WSS)" --> WS
    WS <--> DB
    WS --> OutLoop
    WS -- "Custom & Aux Keys" --> KB
    OutLoop -- "Axes & Forza Buttons" --> vJoy
    vJoy --> Game
    KB --> Game

    Game -. "DirectInput FFB Effects" .-> vJoy
    vJoy -. "HID PID Callbacks" .-> FFB_Eng
    FFB_Eng -. "60Hz Force, Shake & Conditions" .-> WS
    WS -. "FFB Stream" .-> FFB_Client
    FFB_Client -. "Updates Wheel Angle" .-> UI
```

- **Two Steering Modes:** KyberLink supports both Touch (on-screen wheel) and Gyro (device tilt) steering modes.

- **Low-latency Force Feedback:** Streams 60Hz game torque and road texture to the browser with customisable phone haptics.

- **Custom Bézier Pedal Curves:** Shape throttle, brake, and clutch press/release response curves to simulate progressive analog pedals.

<div align="center">

<img src="assets/dualmode.png" width="1000" />

<sub>KyberLink's dual steering modes: Gyro tilt steering (left) and virtual touch wheel steering (right).</sub>

<img src="assets/bezier.png" width="1000" />

<sub>KyberLink's customisable Bézier Pedal Curve Editor with playback option.</sub>

</div>

------


## Get started

<a href="https://www.youtube.com/watch?v=TfuaY1hvEZE" target="_blank">
  <img src="https://img.youtube.com/vi/TfuaY1hvEZE/maxresdefault.jpg" alt="Watch the KyberLink trailer on YouTube" width="1000">
</a>

<p align="center"><sub>Click to watch the KyberLink trailer on YouTube</sub></p>

### Requirements

- **vJoy Driver:** Install the maintained [vJoy 2.1.9.x fork](https://github.com/jshafer817/vJoy) (required for virtual controller axes and Force Feedback).
  - Open **Configure vJoy** and enable **Device 1** with:
    - **Axes:** `X`, `Z`, `RX`, `RY` (plus `RZ` if using Forza Mode for handbrake)
    - **Buttons:** `128` (minimum `18+` required for Forza Mode)
    - **POV Hat Switch:** `0`
    - **Force Feedback:** Tick **Enable Effects** and enable the desired FFB effect checkboxes
- **ViGEmBus Driver *(optional, for Controller Mode)*:** Install [ViGEmBus](https://github.com/nefarius/ViGEmBus/releases) to emulate a virtual Xbox 360 controller (`ViGEmClient.dll` is included next to `server.py`).
- **Python:** Python 3.10+ (tested on 3.11+)
- **Host OS:** Windows 10/11
- **Mobile Device:** Android 7.0+ (or iOS 13+) with a modern browser
- **Network:** The host PC and mobile device must be on the same local network (a fast 5 GHz Wi-Fi connection or USB tethering is recommended)

### 1. Set up the Python server

Clone the repository and install dependencies:

```bash
git clone https://github.com/itzjeshme/KyberLink.git
cd KyberLink
# Install requirements
pip install -r requirements.txt
```

Start the server:

```bash
python server.py
```

Sample Output:

```bash
================================================================
  KyberLink — vJoy Server
================================================================

  Direct Link (auto-connect):
    http://127.0.0.1:8000/?host=127.0.0.1&port=8765

  Alternative (short URL / manual):
    URL:  http://127.0.0.1:8000/
    Host: 127.0.0.1  |  Port: 8765

----------------------------------------------------------------
  vJoy:     Device 1 (Steer=X, Throttle=RX, Brake=Z, Clutch=RY)
  FFB:      Ready (enable in app settings)
  TLS:      Disabled (HTTP/WS — add cert.pem & key.pem for gyro)
  Profiles: D:\KyberLink-main\settings.txt
----------------------------------------------------------------
  F9: Engage / Pause  |  Ctrl+C: Stop
================================================================
```

### 2. Set up the mobile app

1. **Connect to the server:** Open a browser on your phone or tablet connected to the same local network as your PC. Open the direct link displayed by the server in your PC's terminal (for example: `http://127.0.0.1:8000/?host=127.0.0.1&port=8765`), or manually open the short URL and enter the host IP address to connect.

2. **Create a user profile:** After opening the app in your browser, create a user profile to save your settings on your PC so they are automatically loaded next time you open the app.

3. **Configure your game:** Open your game and map your controls by pressing each button, pedal, and turning the steering wheel.

   <img src="assets/label.png" width="1000" />

## Enabling Gyro Mode

Enabling Gyro Mode requires additional steps, since by default KyberLink cannot access the gyroscope or accelerometer sensors because it is served over HTTP (**"Not Secure"**). For Chrome:

1. In Chrome, open **`chrome://flags/`** by typing it in the address bar.
2. Search for the **Insecure origins treated as secure** flag.
3. Copy your **Short Connection URL** (for example, `http://127.0.0.1:8000`) and paste it into the entry box.
4. Change **Disabled** to **Enabled** in the dropdown menu.
5. **Relaunch** Chrome and enable Gyro Steering Mode.

## Forza Mode

To play Forza games, a few additional steps are required:

- Ensure the `RZ` axis (handbrake) and buttons are enabled for Device 1 in **Configure vJoy**.
- Apply the Windows Registry entries by double-clicking [`vjoy.reg`](vjoy.reg) in Windows (requires Administrator permission; this only adds the GameInput `RacingWheel` mapping under `HKEY_LOCAL_MACHINE\SYSTEM\CurrentControlSet\Control\GameInput\Devices\1234BEAD00010004`).
- In the KyberLink mobile controller, turn on Forza Mode (**Settings → General → Forza Mode**).

## Controller Mode (Xbox 360)

For games that do not support steering wheels or DirectInput devices, KyberLink can emulate a virtual **Xbox 360 controller** via **ViGEmBus**:

- **Driver requirement:** Install [ViGEmBus](https://github.com/nefarius/ViGEmBus/releases) and keep `ViGEmClient.dll` next to `server.py` (included; uses built-in `ctypes`, no extra pip dependencies), or optionally install `vgamepad` (`pip install vgamepad`) as a fallback.
- If **vJoy** is not installed, `server.py` can still start in Controller Mode as long as ViGEm is available.
- Enable it under **Settings → General → Controller Mode (Xbox 360)** (or add `&controller=1` to the bookmark URL). It is mutually exclusive with Forza Mode and neutralizes vJoy while active.
- **Default mapping:** Steering → Left Stick X (`sThumbLX`), Throttle → Right Trigger (`bRightTrigger`), Brake → Left Trigger (`bLeftTrigger`), Clutch → optional `LB` (when Clutch is enabled), plus top-bar `VIEW` (Back), `MENU` (Start), `A`, and `B` buttons.
- **Customizable buttons:** Remap the 6-button grid (Xbox 360 buttons) and wheel auxiliary controls (Xbox 360 buttons or PC keyboard fallback keys) under **Settings → Buttons Grid**.
- **Rumble haptics:** XInput `LargeMotor` / `SmallMotor` vibration notifications from the game are streamed back to phone vibration and reflected on the `X360` badge.

## Recommended settings

- For Assetto Corsa, use **"Inverted"** Direction for Force Feedback.
- Turn off **Damper**, **Friction**, and **Road Texture** vibration effects or reduce their intensity (if you don't want to wear out your phone's haptic motor), as these effects continuously vibrate your phone.
- Using **Grid Lock** is recommended in **Gyro** steering mode so the center grid buttons remain horizontally level while rotating your phone.

## Controls & Default Keybinds Reference

### Server Hotkeys

| Hotkey | Action |
| :--- | :--- |
| `F9` | Toggle Engage / Pause (centers wheel, zeroes pedals, releases held keys/buttons) |
| `Ctrl+C` | Stop the server |

### vJoy Axis Mapping

| Input | Normal Mode | Forza Mode (`vjoy.reg`) |
| :--- | :--- | :--- |
| Steering | `X` | `X` |
| Throttle | `RX` | `Z` (inverted) |
| Brake | `Z` | `RX` (inverted) |
| Clutch | `RY` | `RY` (inverted) |
| Handbrake | — | `RZ` |

### Wheel-Mounted Auxiliary Controls

| Control | Normal Mode (Keyboard) | Forza Mode (vJoy Button) |
| :--- | :--- | :--- |
| Horn (wheel center) | `H` | Button `9` |
| Left Indicator (toggle) | `9` | Button `10` |
| Right Indicator (toggle) | `0` | Button `11` |
| Lights — Flash (tap) | `6` | Button `14` |
| Lights — Steady (long-press) | `7` | Button `12` |
| Wipers | `8` | Button `13` |

### 6-Button Grid & Forza Navigation

*(Normal Mode buttons can be relabeled and rebound under **Settings → Buttons Grid**; accepted special keys include `space`, `shift`, `ctrl`, `alt`, `enter`, `tab`, `esc`, `up`, `down`, `left`, `right`, `f1`–`f12`, `backspace`, `delete`, `capslock`.)*

| Slot | Normal Mode Default | Forza Mode Mapping |
| :--- | :--- | :--- |
| Grid 1 | `KERS` (`L`) | `CANCEL` — vJoy Button `4` (Xbox B) |
| Grid 2 | `DRS` (`I`) | `BUTTON 8` — vJoy Button `8` |
| Grid 3 | `GEAR UP` (`E`) | `GEAR UP` — vJoy Button `18` |
| Grid 4 | `LOOK BACK` (`K`) | `ACCEPT` — vJoy Button `3` (Xbox A) |
| Grid 5 | `HANDBRAKE` (`SPACE`) | `HANDBRAKE` — vJoy Button `7` |
| Grid 6 | `GEAR DOWN` (`Q`) | `GEAR DOWN` — vJoy Button `17` |
| Top Bar | — | `MAP` (`6`), `REWIND` (`5`), `VIEW` (`2`), `PAUSE` (`1`) |

## Tips / Usage

- **Use USB tethering:** Use USB tethering for lower latency and input lag if your Wi-Fi is unstable.
- **Auto-Rotate:** Enable **Auto-Rotate** on your mobile phone because KyberLink only works in landscape mode. If pedals or touch controls behave unexpectedly due to wrong orientation, tilt/rotate your phone back to landscape to re-center the screen orientation (and tap **CENTER** in Gyro mode to zero steering).
- **Lights:** Long-press the Lights button to toggle headlights, and tap it to flash headlights.

## Quick Troubleshooting / Common Problems

- **Phone cannot connect / stays `offline`:**
  - Verify your phone and PC are on the same Wi-Fi network (disable AP/client isolation or VPNs if enabled).
  - Allow Python through **Windows Firewall** for TCP ports `8000` (Web UI) and `8765` (WebSocket).
  - If the server prints `127.0.0.1` (for example, if started before connecting to Wi-Fi), check your PC's LAN IPv4 address via `ipconfig` and use that IP on your phone.
- **vJoy startup errors (`vJoyInterface.dll not found`, `not configured`, or `missing axis`):**
  - Install the [vJoy 2.1.9.x fork](https://github.com/jshafer817/vJoy) (or place `vJoyInterface.dll` next to `server.py`).
  - Open **Configure vJoy**, enable **Device 1**, and confirm axes `X`, `Z`, `RX`, `RY` (plus `RZ` for Forza) are checked.
  - If Device 1 reports it is in use/busy, close any other vJoy feeder application and restart `server.py`.
- **Force Feedback is missing, too weak, or pushes the wrong way:**
  - Tick **Enable Effects** and the desired effect checkboxes in **Configure vJoy**.
  - If the wheel pulls *away* from center instead of centering, set **Direction** to **Inverted** in KyberLink FFB settings.
  - If FFB feels dead or overly strong, check the `[FFB]` scale output in the server terminal or manually set `FFB_FORCE_RANGE` (`255` or `10000`) in `server.py`.
  - **iOS Safari:** Apple Safari does not support `navigator.vibrate`, so phone vibration is unavailable on iOS (on-screen FFB wheel physics still work).
- **Gyroscope shows blocked / no sensor data:**
  - On Android Chrome over HTTP, confirm you entered your origin in `chrome://flags` without a trailing slash and tapped **Relaunch**.
  - On iOS Safari (or without Chrome flags), place `cert.pem` and `key.pem` (e.g., via `mkcert`) next to `server.py` so it serves over `https://`/`wss://`, and tap **TAP TO ENABLE MOTION** when prompted.
  - Hold the phone upright like a wheel (laying it flat pauses gyro updates).
- **Custom keyboard buttons don't register in-game:**
  - If your game runs as **Administrator**, Windows blocks simulated keystrokes (`pynput`) from non-admin processes—run your terminal / `python server.py` as **Administrator** as well.
  - Make sure KyberLink isn't paused (press `F9` to toggle Engage/Pause).
- **Forza Horizon pedals stuck at 100% or controls ignored:**
  - Confirm **Forza Mode** is enabled in KyberLink settings **and** `vjoy.reg` has been imported with `RZ` and buttons enabled in Configure vJoy.

## License

Licensed under the [MIT License](LICENSE).

---

Still stuck or found bugs? [Open an issue](https://github.com/itzjeshme/KyberLink/issues) on GitHub.

