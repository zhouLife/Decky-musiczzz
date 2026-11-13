# 本地音乐封面 / 歌词来源说明

本地曲目优先使用文件内嵌标签与同目录旁挂文件（`.lrc`、`cover.jpg` 等）。
缺失时，本地音乐页的「在线获取封面 / 在线获取歌词」按以下优先级逐个来源尝试，
命中即停；获取过程通过 `local_library` 事件向界面推送进度
（`scan` 扫描阶段与 `fetch` 获取阶段的 done/total/found/current）。

## 封面优先级

| 顺序 | 来源 | 接口 | 说明 |
| --- | --- | --- | --- |
| 1 | 网易云音乐 | `music.163.com/api/cloudsearch/pc` | 专辑 `picUrl`，拼 `?param=600y600` 取高清 |
| 2 | QQ 音乐 | `c.y.qq.com/soso/fcgi-bin/search_for_qq_cp` | 封面为确定性地址 `y.qq.com/music/photo_new/T002R800x800M000<albummid>.jpg` |
| 3 | 酷狗 | `songsearch.kugou.com/song_search_v2` | 结果自带封面模板 `imge.kugou.com/stdmusic/{size}/...` |
| 4 | Apple iTunes Search | `itunes.apple.com/search` | 官方免鉴权；`artworkUrl100` 改 `1200x1200bb.jpg` 取高清。CN 商店缺部分华语曲目，依次尝试 CN/TW/HK/JP/US |
| 5 | Deezer | `api.deezer.com/search` | 官方公开 API 免鉴权，`album.cover_xl`（1000×1000）；搜索排序较乱，靠严格匹配把关 |
| 6 | MusicBrainz / Cover Art Archive | `musicbrainz.org/ws/2` + `coverartarchive.org` | 官方限速 1 次/秒，按专辑去重缓存，只作最终兜底 |
| 7 | 已登录目录 | 插件 provider（QQ / 网易云账号） | 在 `local_library_rpc` 中作为最后一层兜底 |

## 歌词优先级

| 顺序 | 来源 | 接口 | 说明 |
| --- | --- | --- | --- |
| 1 | 网易云音乐 | `music.163.com/api/song/lyric` | 同步 LRC 质量与覆盖最好 |
| 2 | QQ 音乐 | `c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg` | 需带 `Referer: y.qq.com`，返回明文 LRC |
| 3 | 酷狗 | `lyrics.kugou.com/search` + `/download?fmt=lrc` | 用 `fmt=lrc` 取普通 LRC，避免解 KRC 加密格式；候选时长单位 ms/s 混杂，按时长最接近排序 |
| 4 | LRCLIB | `lrclib.net/api/get`、`/api/search` | 开放同步歌词库，免鉴权，外文歌曲覆盖最好 |
| 5 | 已登录目录 | 插件 provider（QQ / 网易云账号） | 同上兜底 |

未选用：Spotify / Musixmatch / Genius 等需要 API Key 或只有纯文本歌词，不适合开箱即用。

## 匹配规则（宁缺毋错）

- 歌名规范化（去括号附注、feat. 等）后必须相等或互为子串；
- 歌手必须重叠（多人歌手可部分命中）；
- 本地时长与候选时长相差超过 8 秒直接否决（MP3 时长由逐帧解析得到，VBR 也准确）；
- 本地歌名未提及的 live / remix / 翻唱 / 现场等版本一律拒绝；
- 综合评分 < 0.86 视为未命中，继续下一个来源；
- 结果按「歌名+歌手+专辑(+时长)」缓存，同一专辑的多首歌共享一次封面查询。

## 本地解析要点

- 封面大小上限 1MB（旧版 64KB 会丢弃绝大多数内嵌封面），单个扫描的 data-URI 封面总预算 24MB；
- ID3v2.4 帧长按 synchsafe 解析（旧版误按普通大端，导致 v2.4 文件解析错位）；
- 歌词兼容 USLT、TXXX（描述为 lyrics/USLT）与纯文本歌词（旧版纯文本会被当作 LRC 解析成空）；
- M4A/MP4 解析 `ilst` 中的 ©nam/©ART/aART/©alb/©lyr/covr；Ogg/Opus 解析 Vorbis 注释与 `METADATA_BLOCK_PICTURE`；WAV 解析 ID3 chunk。
