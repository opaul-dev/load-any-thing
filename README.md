# LAT: Load Any Thing

A small, modern download manager for Windows. Paste a link to download a file or a video. Downloads can be paused, resumed and queued.

![LAT screenshot](docs/screenshot.png)

## Features

- **Resumable downloads.** Pause and resume HTTP(S) downloads. Unfinished files are kept as `.part` files.
- **Video pages and streams** through [yt-dlp](https://github.com/yt-dlp/yt-dlp). The highest resolution is chosen by default; you can cap it at 4K, 1440p, 1080p, 720p or 480p.
- **Smart link handling.** Direct file links (`.zip`, `.exe`, `.pdf`, `.mp4` …) download as normal files, even in video mode.
- **Queue.** Up to 3 downloads at once; others wait and start automatically.
- **Open file / open file location** from each finished download, the toolbar or the right-click menu.
- **Settings** for the default download folder, video mode and video quality. They are kept between sessions.
- Dark Windows 11-style interface with live speed, progress and time left.

## Download

Get `LAT.exe` from the [Releases](../../releases) page. No Python is needed.

For the best video quality, put [`ffmpeg.exe`](https://ffmpeg.org/download.html) in the same folder as `LAT.exe`. Many sites send video and audio separately, and FFmpeg merges them.

## Run from source

Needs Python 3.10 or newer with Tk (included in the standard Windows installer).

```powershell
python -m pip install -U -r requirements.txt
python lat.py
```

## Build the exe

```powershell
python -m pip install -U -r requirements.txt pyinstaller
powershell -ExecutionPolicy Bypass -File .\build_exe.ps1
```

The exe is written to `dist\LAT.exe`. If `ffmpeg.exe` is beside the script, it is copied there too.

## Shortcuts

| Key | Action |
| --- | --- |
| Enter | Start the link in the box |
| Ctrl+L | Focus the link box |
| ↑ / ↓ | Select the previous / next download |
| Delete | Remove the selected download |
| Esc | Clear the selection |
| Double-click | Open the file location |

## Troubleshooting

**YouTube says "Sign in to confirm you're not a bot".** YouTube sometimes blocks downloads that aren't signed in. LAT does not sign in to YouTube. Try this:

1. Wait a minute, select the failed download and click **Resume**. This often works on the second try.
2. If it keeps failing, wait longer or switch networks, for example from a VPN back to your normal connection.
3. Make sure you have the latest `LAT.exe`. YouTube changes often, and new releases include an updated yt-dlp.

**"Windows protected your PC" when you open the exe.** The exe is not code-signed, so Windows SmartScreen warns about it. Click **More info**, then **Run anyway**. You can also build the exe yourself from source.

**Videos download in lower quality than expected.** Without FFmpeg, LAT can only get formats that already have video and audio together, which are often 720p or lower. Put `ffmpeg.exe` beside `LAT.exe`; see [Download](#download).

## Notes

- The download queue and settings are stored in `downloads.sqlite3` beside the app.
- Resuming needs the server to support HTTP range requests; otherwise the download restarts safely.
- Video support covers sites that yt-dlp recognizes. It does not bypass DRM or site access controls. Only download content you have the right to download.

## Support this project

LAT is free. If it saves you time, you can [sponsor my open-source work](https://github.com/sponsors/opaul-dev). Starring it, reporting bugs and sharing it help too.

## License

[MIT](LICENSE)
