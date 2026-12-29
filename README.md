# Presenter Remote

Control a Windows or macOS computer from a phone or tablet: slide buttons, per-app Pad buttons, media and volume, a touchpad with keyboard, and a soundboard. The host app lives in the tray (menu bar on macOS), has its own settings window, and updates itself from GitHub Releases.

## Install (people using it)
1. Open this repository's **Releases** page and download the zip for your computer:
   `PresenterRemote-windows-x64.zip`, `PresenterRemote-macos-arm64.zip` (Apple Silicon) or `PresenterRemote-macos-x64.zip` (Intel Mac).
2. Unzip it into a folder on your computer's own drive (macOS: the Applications folder; Windows: a normal folder such as `C:\Users\<you>\PresenterRemote`). Don't run it from a cloud-synced or network drive such as Google Drive, OneDrive or a network share; Windows can block programs there and updates can't be written. On Windows, right-click the downloaded zip, choose Properties and tick Unblock before unzipping.
3. Start **PresenterRemote**. A tray icon appears and the settings window opens. Open "Pair a phone" and scan the QR code with a phone on the same Wi-Fi.

The app is not signed by a paid developer account, so the first start shows a warning:
- **Windows (SmartScreen):** click "More info", then "Run anyway".
- **macOS (Gatekeeper):** right-click the app, choose Open, then Open. If that is not offered, go to System Settings > Privacy & Security and choose "Open Anyway".

macOS also asks for permissions: **Accessibility** (so the phone can press keys and move the mouse) and, for the Media tab, **Automation** for Spotify/Music if you use them. Windows may ask to allow the app through the firewall on private networks.

## Updates
The app checks GitHub for a newer release at start and every 12 hours and downloads it in the background (turn this off under "About and updates"). A tray notification says when it is ready; choose **Restart to install update** from the tray menu, or it installs the next time you start the app. Your settings, sounds and pairing live in a separate folder and are kept:
- Windows: `%APPDATA%\PresenterRemote`
- macOS: `~/Library/Application Support/PresenterRemote`

Downloads are checked against a SHA-256 checksum published with the release. Updates need a **public** repository.

## Publish it on GitHub (you)
1. Create a repository and push this folder to it.
2. Create a release by pushing a version tag:
   ```
   git tag v1.0.0
   git push origin v1.0.0
   ```
   The workflow in `.github/workflows/release.yml` builds Windows, Apple Silicon and Intel Mac versions, and attaches the zips and `.sha256` files to a new GitHub Release. The version number comes from the tag, and the app learns which repository to update from by itself.
3. For a new version, push a higher tag (`v1.0.1`, `v1.1.0`...). Installed apps find it and update.
4. You can also run the workflow by hand (Actions tab > Release > Run workflow) to test the build; that only produces downloadable build files, not a release.

### Keep macOS permissions across updates (optional)
Without a stable signature, macOS may ask for Accessibility permission again after each update. To avoid that, sign every build with the same certificate:
1. Keychain Access > Certificate Assistant > Create a Certificate: name it (for example "Presenter Remote Signing"), type "Code Signing", self-signed.
2. Export it as a `.p12` file with a password.
3. In the repository's Settings > Secrets and variables > Actions, add `MACOS_CERT_P12` (the file as base64: `base64 -i cert.p12 | pbcopy`), `MACOS_CERT_PASSWORD` and `MACOS_CERT_NAME` (the certificate name).
The workflow then signs the macOS builds. This step has not been tested.

## Run from source (developers)
```
pip install -r requirements.txt
python host.py            # Windows: double-click start.pyw
```
Starts in the background with a tray icon; `--foreground` stays in the terminal, `--no-window` skips opening settings. When run from source, settings and sounds are stored next to `host.py` and updates are only reported, not installed. Set `PRESENTER_REPO=owner/name` to test the update check.
To build locally: `pip install pyinstaller pillow`, `python tools/make_icon.py`, `pyinstaller presenter-remote.spec`.

## Using it
Everything is organized into **remotes**. A remote is one screen on the phone. Present, General, Media, Mouse, Keyboard and Sounds are built in; add your own for any app.

**Settings window** (tray icon > Open Settings)
- **Remotes:** choose a remote to edit its name, the apps that activate it, whether it is a favorite, whether it shows the global buttons, and its controls in order: button, slide buttons, media controls, touchpad, key bar and keyboard, sound grid, label, divider. A button sends a shortcut, runs an action (follows the remote's shortcuts), types text, opens something or plays a sound. **General** holds the default shortcuts. **Global buttons** form a strip under any remote that shows them.
- **Templates, import and export:** add a ready-made remote for PowerPoint, Keynote (Mac), VLC, Spotify or OBS Studio. Export saves a remote to your Downloads folder; Import adds one after showing what its buttons do (buttons that open files or play sounds are left out). Only import files you trust, since buttons can press keys and type. Drag the dotted handle to reorder controls; a preview shows the result.
- **Devices:** rename phones, choose which remotes each shows, or remove a phone to sign it out.
- **Soundboard**, **Pairing** and **Updates** work as before.

**On the phone**
- The bottom bar shows your first three favorites, **All** and **Settings**. **All** shows your Favorites, then everything else. **Basic Input** is one entry for the mouse and keyboard: opening it changes the bottom bar to Back, Mouse and Keyboard. Tap **Edit** to star favorites and reorder with the arrows; each phone keeps its own choice.
- The look follows the phone's (and computer's) light or dark mode.
- When an app with its own remote comes to the front, that remote opens by itself if you are on General or another app's remote. On Present, Media, Mouse or Sounds you get an "Open" button instead.
- Buttons in an app's remote are meant for that app: if it isn't in front, the computer switches to it, sends, and switches back. Turn this off in the phone's Settings. The lock button (top right) pins an app.
- Mouse is a touchpad (tap = left click, two-finger tap = right click, two fingers = scroll, tap then hold and drag = drag); Keyboard has its own screen. Media follows the computer's playback.

Settings from earlier versions are converted to remotes on first start; a copy of the old file is kept as `config.backup.json`.

## OBS live panel
1. In OBS (version 28 or later): Tools > WebSocket Server Settings > Enable WebSocket server, then Show Connect Info to copy the password.
2. In Presenter Remote: Integrations > paste the password > Test connection > Save.
3. In Remotes, add the **OBS Studio** template (or add an "OBS live panel" control to your own remote).

The phone shows your scenes (highlighting the live one; in Studio Mode a tap previews and **Transition** takes it), recording and streaming with their timers, your desktop and mic audio with mute, and a button that shows the program on a second screen. Starting or ending a stream and stopping a recording need a second tap. OBS can't close that projector itself, so Presenter Remote closes its window (Windows, if OBS runs in English) or presses Esc in OBS (macOS).

## Security and finding your computer
- Each phone gets its own key when it is paired and keeps it. The pairing link is only used to ask to join: a new device has to be approved in the settings window (a banner appears, and a notification if the window is closed), and optionally needs a PIN (5 wrong PINs block that address for 5 minutes). "Generate new link" replaces the QR code and link; paired phones stay connected. Removing a device under Devices signs it out, and it must be approved again to return.
- If the computer's address on your Wi-Fi changes, the phone page notices it lost the connection, looks for the computer on the same network and reconnects by itself. The computer also announces a stable name (`presenter-xxxxxx.local`), shown under Pairing, which suits bookmarks and works on iPhone, iPad and most computers but not on some Android phones.
- A phone can remember several computers: in its Settings menu, Computers lists them (with Online/Offline), switches between them and adds more (paste the other computer's pairing link). Browsers keep each address's data separate, so the list travels with you when you switch, and each computer is paired on its own.

## Notes
- Traffic stays on your Wi-Fi and is not encrypted. Keep the pairing link private.
- **macOS keys not reaching apps:** macOS only lets Presenter Remote press keys and move the mouse after you allow it under System Settings > Privacy & Security > Accessibility. The settings window shows a banner with the steps until it is allowed, and the phone shows a message. After installing or updating, macOS can treat the app as new: select Presenter Remote in the Accessibility list, click − to remove it, add it again with +, and reopen the app. Signing every build with your own certificate (see above) avoids this. Messages are kept in `~/Library/Application Support/PresenterRemote/host.log`.
- On Windows the settings open in an Edge (or Chrome) app window, which every Windows 10/11 PC has. On macOS they use the built-in web view.
- Switching to a locked app is checked only in part; if it can't reach the app, the phone shows a message. Windows may refuse to bring some apps to the front.
- Not built yet: internet backup (relay) and approving new phones.
- The build workflow was checked only in part: the packaging layout was verified on Linux and the update logic with a simulated GitHub, but the Windows and macOS builds and a real update have not been run.
