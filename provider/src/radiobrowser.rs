//! Radio Browser 后端:公开电台目录(radio-browser.info),无账号、无凭证、无登录流程。
//!
//! 建模(见 workspace/provider-expansion/PLAN.md §5.5):电台是一首“永不结束的歌”——
//! station → Song 简表(mid=stationuuid、duration=0、cover=favicon),song_url 返回
//! url_resolved 直播流地址。Tier-0 命令按约返回,内容命令只实现搜索/播放/账号
//! 占位,其余一律 unknown_cmd,由 Python 侧按既有模式降级为空结果。

use std::collections::HashMap;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};
use wire::ErrorCode;

use crate::Out;

/// API 镜像主机:依次尝试,任一可用即可(目录数据全镜像同步)。
const HOSTS: [&str; 2] = ["de1.api.radio-browser.info", "de2.api.radio-browser.info"];
/// 单条命令的上游预算,小于 bridge 的 30s 通道超时,对齐 QQ/NCM。
const UPSTREAM_TIMEOUT: Duration = Duration::from_secs(15);
/// radio-browser 社区惯例:客户端须带可识别的 UA。
const USER_AGENT: &str = "Decky-musiczzz/0.2.0";

pub struct RadioBrowser {
    client: reqwest::Client,
    /// stationuuid → 直播流地址:搜索结果顺手缓存,song_url 命中时零上游往返。
    cache: Arc<Mutex<HashMap<String, String>>>,
}

impl RadioBrowser {
    pub fn new() -> Self {
        let mut builder = reqwest::Client::builder()
            .user_agent(USER_AGENT)
            .timeout(UPSTREAM_TIMEOUT);
        // 尊重标准代理环境变量(HTTPS_PROXY/ALL_PROXY),与 curl/Python 等系统工具一致:
        // Deck 上通常未设置、无影响;代理/受限网络环境下则能正常出网。
        if let Ok(proxy) = std::env::var("HTTPS_PROXY")
            .or_else(|_| std::env::var("https_proxy"))
            .or_else(|_| std::env::var("ALL_PROXY"))
            .or_else(|_| std::env::var("all_proxy"))
        {
            if let Ok(proxy) = reqwest::Proxy::all(&proxy) {
                builder = builder.proxy(proxy);
            }
        }
        let client = builder.build().unwrap_or_default();
        Self {
            client,
            cache: Arc::new(Mutex::new(HashMap::new())),
        }
    }

    pub fn receive(&mut self, out: &Out, req: wire::Request) {
        match req.cmd.as_str() {
            // Tier-0 进程契约:无凭证可存,统一受控应答,绝不挂起 bridge 的注入/切换流程。
            "set_credential" => {
                let _ = out.send(wire::ok(req.id, json!({ "refreshed": null })));
            }
            "login" | "cancel_login" | "logout" => {
                let _ = out.send(wire::ok_empty(req.id));
            }
            _ => {
                let (client, cache, out) = (self.client.clone(), self.cache.clone(), out.clone());
                tokio::spawn(async move {
                    let response = run_command(&client, &cache, &req).await;
                    let _ = out.send(response);
                });
            }
        }
    }
}

async fn run_command(
    client: &reqwest::Client,
    cache: &Arc<Mutex<HashMap<String, String>>>,
    req: &wire::Request,
) -> String {
    let id = req.id;
    match req.cmd.as_str() {
        // 无账号体系:回固定占位账号,前端 get_provider 的 loggedIn 由 Python 的
        // NO_AUTH_PROVIDERS 决定;这里只保证形状正确,齿轮页据此显示来源名与就绪态。
        "account" => wire::ok(id, json!({ "nickname": "Radio Browser", "avatar": "", "vip": "" })),
        "search_songs" => match search_songs(client, cache, &req.args).await {
            Ok(songs) => wire::ok(id, json!({ "songs": songs })),
            Err((code, msg)) => wire::err(id, code, msg),
        },
        "song_url" => {
            let mid = req.args["id"].as_str().unwrap_or_default().to_string();
            match song_url(client, cache, &mid).await {
                Ok(url) => wire::ok(id, json!({ "url": url, "quality": "standard" })),
                Err((code, msg)) => wire::err(id, code, msg),
            }
        }
        "lyric" => wire::ok(id, json!({ "word_by_word": false, "lines": [] })),
        "liked_ids" => wire::ok(id, json!({ "ids": [] })),
        "playlist_songs" => wire::ok(id, json!({ "songs": [] })),
        _ => wire::err(id, ErrorCode::UnknownCmd, "unknown_cmd"),
    }
}

/// GET 一个 radio-browser JSON 路径,依次试镜像;区分超时与一般失败供上层映射错误码。
/// 失败只回稳定错误码与同名消息(与 qq/ncm 一致),上游细节不进响应。
async fn get_json(client: &reqwest::Client, path: &str) -> Result<Value, (ErrorCode, &'static str)> {
    let mut failure = (ErrorCode::ProviderError, "provider_error");
    for host in HOSTS {
        let url = format!("https://{host}/json/{path}");
        match client.get(&url).send().await {
            Ok(resp) => match resp.json::<Value>().await {
                Ok(value) => return Ok(value),
                Err(_) => return Err((ErrorCode::ProviderError, "provider_error")),
            },
            Err(e) => {
                failure = if e.is_timeout() {
                    (ErrorCode::UpstreamTimeout, "upstream_timeout")
                } else {
                    (ErrorCode::ProviderError, "provider_error")
                };
                continue;
            }
        }
    }
    Err(failure)
}

async fn search_songs(
    client: &reqwest::Client,
    cache: &Arc<Mutex<HashMap<String, String>>>,
    args: &Value,
) -> Result<Vec<Value>, (ErrorCode, &'static str)> {
    let keyword = args["keyword"].as_str().unwrap_or_default().trim().to_string();
    let limit = args["limit"].as_u64().unwrap_or(30).clamp(1, 100) as usize;
    let offset = args["offset"].as_u64().unwrap_or(0) as usize;
    // 空关键词 = 热门台(GenericApp 首页);topvote 只收条数,多取后本地切片分页。
    let path = if keyword.is_empty() {
        format!("stations/topvote/{}", (offset + limit).min(200))
    } else {
        format!(
            "stations/search?name={}&order=votes&reverse=true&hidebroken=true&offset={}&limit={}",
            percent_encode(&keyword),
            offset,
            limit
        )
    };
    let value = get_json(client, &path).await?;
    let rows = value.as_array().cloned().unwrap_or_default();
    let mut songs = Vec::new();
    for row in rows.iter().skip(if keyword.is_empty() { offset } else { 0 }) {
        if songs.len() >= limit {
            break;
        }
        if row["lastcheckok"].as_i64() != Some(1) {
            continue;
        }
        let stream = row["url_resolved"].as_str().unwrap_or_default();
        if stream.is_empty() {
            continue;
        }
        let uuid = row["stationuuid"].as_str().unwrap_or_default();
        if uuid.is_empty() {
            continue;
        }
        if let Ok(mut map) = cache.lock() {
            map.insert(uuid.to_string(), stream.to_string());
        }
        songs.push(station_song(row));
    }
    Ok(songs)
}

async fn song_url(
    client: &reqwest::Client,
    cache: &Arc<Mutex<HashMap<String, String>>>,
    mid: &str,
) -> Result<String, (ErrorCode, &'static str)> {
    if mid.is_empty() {
        return Err((ErrorCode::NoPlayable, "no_playable"));
    }
    if let Ok(map) = cache.lock() {
        if let Some(url) = map.get(mid) {
            return Ok(url.clone());
        }
    }
    let value = get_json(client, &format!("stations/byuuid?uuids={}", percent_encode(mid))).await?;
    let row = value
        .as_array()
        .and_then(|rows| rows.first().cloned())
        .unwrap_or(Value::Null);
    let stream = row["url_resolved"].as_str().unwrap_or_default().to_string();
    if stream.is_empty() || row["lastcheckok"].as_i64() != Some(1) {
        return Err((ErrorCode::NoPlayable, "no_playable"));
    }
    if let Ok(mut map) = cache.lock() {
        map.insert(mid.to_string(), stream.clone());
    }
    Ok(stream)
}

/// 电台 → 归一化 Song 简表(形状与 ncm/commands.rs::song_brief、qq/brief.rs::song 一致)。
fn station_song(row: &Value) -> Value {
    let name = row["name"].as_str().unwrap_or_default().trim();
    let country = row["country"].as_str().unwrap_or_default().trim();
    let tags = row["tags"].as_str().unwrap_or_default().trim();
    let codec = row["codec"].as_str().unwrap_or_default().trim();
    let bitrate = row["bitrate"].as_u64().unwrap_or(0);
    // singer 行承载“国家 · 标签”,空时用编码/码率兜底,让列表行不至于空白。
    let mut singer_parts: Vec<String> = Vec::new();
    if !country.is_empty() {
        singer_parts.push(country.to_string());
    }
    if !tags.is_empty() {
        singer_parts.push(tags.to_string());
    }
    if singer_parts.is_empty() && !codec.is_empty() {
        singer_parts.push(if bitrate > 0 {
            format!("{codec} {bitrate}kbps")
        } else {
            codec.to_string()
        });
    }
    json!({
        "mid": row["stationuuid"].as_str().unwrap_or_default(),
        "name": name,
        "singer": singer_parts.join(" · "),
        "album": "",
        "duration": 0,
        "cover": row["favicon"].as_str().unwrap_or_default(),
        "vip": false,
        "media_mid": "",
        "max_quality": ""
    })
}

/// 最小百分号编码:radio-browser 的 name 参数需编码空格与非 ASCII 关键词(中文台名)。
fn percent_encode(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for byte in text.bytes() {
        match byte {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(byte as char)
            }
            _ => out.push_str(&format!("%{byte:02X}")),
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn station_maps_to_song_brief() {
        let row = json!({
            "stationuuid": "abc", "name": " Test FM ", "country": "China",
            "tags": "pop,mandopop", "favicon": "https://x/favicon.png",
            "codec": "MP3", "bitrate": 128, "lastcheckok": 1,
            "url_resolved": "https://stream.example/live"
        });
        let song = station_song(&row);
        assert_eq!(song["mid"], "abc");
        assert_eq!(song["name"], "Test FM");
        assert_eq!(song["singer"], "China · pop,mandopop");
        assert_eq!(song["duration"], 0);
        assert_eq!(song["cover"], "https://x/favicon.png");
        assert_eq!(song["vip"], false);
    }

    #[test]
    fn percent_encode_keeps_unreserved() {
        assert_eq!(percent_encode("bbc radio"), "bbc%20radio");
        assert_eq!(percent_encode("音乐"), "%E9%9F%B3%E4%B9%90");
    }
}
