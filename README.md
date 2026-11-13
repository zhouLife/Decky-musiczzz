# Decky-musiczzz

Steam Deck 游戏模式的音乐插件。此项目将 QPlayer 的音乐播放能力移植到 Decky Loader。

## 功能

- QQ 音乐与网易云音乐。
- Steam Deck 本机、microSD/TF 卡以及已挂载 NAS 的本地音乐；使用 Decky 原生文件夹选择器选目录，支持添加多个路径。
- 中文和英文界面：默认跟随 SteamOS 系统语言，也可在快捷菜单的「语言 / Language」中手动选择中文或 English，选择会保存到插件设置并持久生效。
- 本地音乐元数据：读取 MP3（ID3v2.3/v2.4）、FLAC、Ogg Vorbis/Opus、M4A/MP4、WAV 的内嵌标签、封面与歌词（含同目录 .lrc 与封面图）。缺失的封面/歌词可在本地音乐页一键在线获取，并显示逐首进度（已处理/总数/已找到/当前歌曲）。

在线封面/歌词来源按优先级依次为：网易云音乐 > QQ 音乐 > 酷狗 > Apple iTunes Search API（免鉴权高清封面）> Deezer > LRCLIB（外文同步歌词）> MusicBrainz / Cover Art Archive（封面最终兜底）> 已登录的 QQ/网易云目录。各接口与匹配规则见 `docs/metadata-sources.md`。

NAS 必须先挂载到 SteamOS 可访问的目录。Spotify、Apple Music、SoundCloud 和 YouTube 尚未移植。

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
