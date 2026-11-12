# Decky-musiczzz

A music plugin for Steam Deck Gaming Mode, maintained by 每次醒来. It ports QPlayer playback features to Decky Loader.

## Features

- QQ Music and NetEase Cloud Music.
- Music from Steam Deck folders, microSD cards, and NAS folders mounted and accessible in SteamOS.
- Simplified Chinese and English UI, selected automatically from the system/WebView language.

Local tracks currently use file names as titles and do not read embedded tags or cover art. Mount NAS shares in SteamOS before adding their paths. Spotify, Apple Music, Deezer, SoundCloud, and YouTube have not been ported yet.

## Build

Build the Rust player/provider in Linux with the pinned Decky Holo Rust toolchain:

```sh
bash scripts/build-rust.sh -p player -p provider
python3 scripts/check-binaries.py target/release/player target/release/provider
DECKY_BUILD_SUDO=0 bash scripts/decky-build.sh --build-as-root
bash scripts/full-package.sh
```

The self-contained installer is `Decky-musiczzz.full.zip`. The Decky CLI archive under `out/` is an intermediate package without the bundled player/provider binaries.

## Credits and license

This port is based on [TIMER-err/qplayer](https://github.com/TIMER-err/qplayer). Its Apache License 2.0 text is included in `LICENSE-QPLAYER.md`. Also see this repository's `LICENSE`.
