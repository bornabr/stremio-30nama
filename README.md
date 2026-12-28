# 30nama for Stremio

Install a private Stremio add-on on Home Assistant OS. Open a movie or episode in Stremio to see the available files from your 30nama Gold account. Each release has a separate entry, including multiple releases at the same resolution. Stremio plays the selected file from 30nama at its original quality. The app relies on an unofficial client and can break if 30nama changes its service.

## Prerequisites

- Home Assistant OS on ARM64 or AMD64.
- Your own active 30nama Gold subscription.
- A private network address and a hostname with a trusted HTTPS certificate. See [the network setup guide](30nama/DOCS.md).

## Install

1. In Home Assistant, go to **Settings → Apps → App store**. Open the menu, choose **Repositories**, and add `https://github.com/bornabr/stremio-30nama`.
2. Open **30nama for Stremio**, install it, and set `hostname` to the HTTPS name for your Home Assistant machine. If you use different certificate filenames or change the mapped port, update the app configuration to match.
3. Start the app and choose **Open Web UI**. Select **Sign in with QR code**, then approve the sign-in on 30nama using a browser signed in to your Gold account.
4. Copy the private add-on URL and paste it into the Stremio add-on search. Open a movie or TV episode and select a 30nama source. Keep the install URL private.

## Playback and access

The app verifies the IMDb ID before listing files. For series it also matches the selected season and episode. The selected file's codec, container and audio must be supported by your Stremio client and device. Your device fetches the video from 30nama. The app does not download video, relay video or transcode files.

Start on home Wi-Fi. There are two connections. Stremio asks the Home Assistant app for the file list, then asks 30nama for the video. A private VPN route to the Home Assistant machine can deliver the list while the video request still goes out through cellular or another Wi-Fi network. The player may keep loading if 30nama expects the same public IP that requested the file link. Verify remote use with 30nama before relying on it. [30nama terms](https://30nama.com/ToS)

## Development

From the repository root, run `python -m pip install -r 30nama/requirements.txt` in an isolated environment and run `python -m unittest discover -s tests -v`. Tests use synthetic responses and do not connect to a 30nama account.

This independent project uses the MIT-licensed [sinama client](https://github.com/DrSaeedHub/30nama-API) and the [Stremio add-on protocol](https://github.com/Stremio/stremio-addon-sdk).
