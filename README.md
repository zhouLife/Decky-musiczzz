# Decky-musiczzz

Steam Deck 游戏模式的音乐插件。此项目将 QPlayer 的音乐播放能力移植到 Decky Loader。

## 功能

- QQ 音乐与网易云音乐。
- Steam Deck 本机、microSD/TF 卡以及已挂载 NAS 的本地音乐；使用 Decky 原生文件夹选择器选目录，支持添加多个路径。
- 中文和英文界面：根据 SteamOS/Decky WebView 提供的系统语言自动选择，中文环境显示简体中文，其余环境显示英文。

本地曲库当前按文件名显示歌曲，不读取音频标签或封面。NAS 必须先挂载到 SteamOS 可访问的目录。Spotify、Apple Music、Deezer、SoundCloud 和 YouTube 尚未移植。

## 构建

Rust player/provider 需在 Linux 环境使用仓库固定的 Decky Holo Rust 工具链构建：

```sh
bash scripts/build-rust.sh -p player -p provider
python3 scripts/check-binaries.py target/release/player target/release/provider
DECKY_BUILD_SUDO=0 bash scripts/decky-build.sh --build-as-root
bash scripts/full-package.sh
```

独立安装包输出为 `Decky-musiczzz.full.zip`。`out/` 中 Decky CLI 的 ZIP 是中间包，不包含本地 player/provider 二进制。

## 致谢与许可

播放器移植基于 [TIMER-err/qplayer](https://github.com/TIMER-err/qplayer)，其 Apache License 2.0 文本保存在 `LICENSE-QPLAYER.md`。请同时遵守本仓库的 `LICENSE`。
