use axum::{
    routing::{get, post},
    Router, Json,
    extract::Multipart,
    http::{StatusCode, HeaderMap},
};
use base64::{engine::general_purpose, Engine as _};
use bytes::Bytes;
use dashmap::DashMap;
use futures::{stream, StreamExt};
use lru::LruCache;
use once_cell::sync::Lazy;
use regex::Regex;
use serde::Deserialize;
use serenity::{
    async_trait,
    builder::{CreateAttachment, CreateEmbed, CreateEmbedFooter, CreateMessage},
    http::Http,
    model::{channel::Message, gateway::Ready, id::ChannelId},
    prelude::*,
};
use std::{
    collections::{HashMap, HashSet},
    env,
    num::NonZeroUsize,
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::sync::Mutex;
use tower_http::services::{ServeDir, ServeFile};

// ---------------------------------------------------------------------------
// BOT TUNING & CONSTANTS
// ---------------------------------------------------------------------------
const MAX_PAGES: usize = 60;
const PAGE_SIZE: usize = 21;
const CONCURRENCY: usize = 16;
const RETRIES: usize = 2;
const EMBED_COLOR: u32 = 0x9B59B6;
const DAILY_TAG: &str = "urbabydollxo";

const POST_TTL: Duration = Duration::from_secs(120);
const IMG_TTL: Duration = Duration::from_secs(1800);
const POST_CACHE_CAP: usize = 4096;
const IMG_CACHE_CAP: usize = 512;

const BALB_PAGE_TIMEOUT: Duration = Duration::from_secs(8);
const BALB_TOTAL_TIMEOUT: Duration = Duration::from_secs(25);

// ---------------------------------------------------------------------------
// REGEXES
// ---------------------------------------------------------------------------
static THUMB_RE: Lazy<Regex> = Lazy::new(|| {
    Regex::new(r#"<a id="p(\d+)"[^>]*><img src="[^"]*/thumbnails/[^"]*/[^"]*/thumbnail_(\w+)\.\w+" title="([^"]*)""#).unwrap()
});
static BALB_RE: Lazy<Regex> = Lazy::new(|| {
    Regex::new(r#"<a href=["']https://bunkr\.([^"']+)/a/([^"']+)["'].*?<img[^>]+src=["']([^"']+)["'].*?(?:<h3[^>]*>(.*?)</h3>).*?>(\d+)\s+files?<"#).unwrap()
});
static BALB_LINK_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r#"href=["'](?:https?:)?//bunkr\.[a-z.]+/a/([A-Za-z0-9]+)["']"#).unwrap());
static IMG_SRC_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r#"<img[^>]+src=["']([^"']+)["']"#).unwrap());
static TITLE_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r#"(?s)<h[23][^>]*>(.*?)</h[23]>"#).unwrap());
static FILES_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r#"(?i)(\d+)\s*(?:files?|items?|pics?|photos?)"#).unwrap());
static STRIP_TAGS_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r"<[^>]+>").unwrap());

static BLOCKED_WORDS: Lazy<HashSet<&'static str>> = Lazy::new(|| {
    ["loli", "lolicon", "shota", "shotacon", "child", "children", "underage", "underaged", "minor", "toddler", "infant", "preteen", "teen", "teens", "kid", "kids", "cub", "jailbait", "pedo", "pedophile"].into_iter().collect()
});

// ---------------------------------------------------------------------------
// HTTP CLIENT & CACHES
// ---------------------------------------------------------------------------
static HTTP: Lazy<reqwest::Client> = Lazy::new(|| {
    reqwest::Client::builder()
        .user_agent("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36")
        .pool_max_idle_per_host(32).pool_idle_timeout(Duration::from_secs(120))
        .tcp_keepalive(Duration::from_secs(30)).tcp_nodelay(true).build().unwrap()
});

type PostList = Vec<(String, String)>;
struct PostCache { map: DashMap<String, (PostList, Instant)> }
impl PostCache {
    fn new() -> Self { Self { map: DashMap::new() } }
    fn get(&self, key: &str) -> Option<PostList> {
        if let Some(e) = self.map.get(key) { if e.1.elapsed() < POST_TTL { return Some(e.0.clone()); } }
        None
    }
    fn put(&self, key: String, posts: PostList) {
        if self.map.len() >= POST_CACHE_CAP {
            let victims: Vec<_> = self.map.iter().take(POST_CACHE_CAP / 8).map(|e| e.key().clone()).collect();
            for k in victims { self.map.remove(&k); }
        }
        self.map.insert(key, (posts, Instant::now()));
    }
}
static POST_CACHE: Lazy<PostCache> = Lazy::new(PostCache::new);

struct ByteCache { inner: Mutex<LruCache<String, (Bytes, Instant)>> }
impl ByteCache {
    fn new(cap: usize) -> Self { Self { inner: Mutex::new(LruCache::new(NonZeroUsize::new(cap).unwrap())) } }
    async fn get(&self, url: &str) -> Option<Bytes> {
        let mut g = self.inner.lock().await;
        if let Some((b, ts)) = g.get(url) {
            if ts.elapsed() < IMG_TTL { return Some(b.clone()); }
            g.pop(url);
        }
        None
    }
    async fn put(&self, url: String, bytes: Bytes) {
        let mut g = self.inner.lock().await;
        g.put(url, (bytes, Instant::now()));
    }
}
static BYTE_CACHE: Lazy<ByteCache> = Lazy::new(|| ByteCache::new(IMG_CACHE_CAP));

// ---------------------------------------------------------------------------
// SERENITY STATE & HELPERS
// ---------------------------------------------------------------------------
pub struct Data {
    daily_cooldowns: Mutex<HashMap<u64, Instant>>,
    auto_daily_channels: Mutex<HashMap<u64, Instant>>,
}
struct Handler;
pub struct ContextKey;
impl TypeMapKey for ContextKey { type Value = Arc<Data>; }

#[derive(Deserialize, Debug)]
struct Rule34Post { file_url: Option<String>, #[serde(default)] tags: String, id: serde_json::Value }

fn is_blocked(text: &str) -> bool {
    let lower = text.to_lowercase();
    lower.split(|c| c == ' ' || c == ',' || c == '_' || c == '/').any(|w| BLOCKED_WORDS.contains(w))
}

async fn get_html(url: &str, params: &[(&str, String)]) -> Option<String> {
    for attempt in 0..RETRIES {
        match HTTP.get(url).query(params).send().await {
            Ok(res) => {
                if res.status().is_success() {
                    if let Ok(t) = res.text().await { return Some(t); }
                } else { println!("[HTTP] Failed status {} on {}", res.status(), url); }
            }
            Err(e) => println!("[HTTP] Network error on {}: {}", url, e),
        }
        if attempt + 1 < RETRIES { tokio::time::sleep(Duration::from_millis(300 * (attempt as u64 + 1))).await; }
    }
    None
}

// ---------------------------------------------------------------------------
// SCRAPERS
// ---------------------------------------------------------------------------
async fn fetch_realbooru(tag: &str, want: usize, kind: &str) -> PostList {
    if is_blocked(tag) { return vec![]; }
    let cache_key = format!("rb:{}:{}:{}", tag, want, kind);
    if let Some(cached) = POST_CACHE.get(&cache_key) { if cached.len() >= want { return cached; } }

    let mut found: HashMap<String, String> = HashMap::new();
    for page in 0..MAX_PAGES {
        if found.len() >= want { break; }
        let params = vec![("page", "post".to_string()), ("s", "list".to_string()), ("tags", tag.to_string()), ("pid", (page * PAGE_SIZE).to_string())];
        let listing = match get_html("https://realbooru.com/index.php", &params).await { Some(h) => h, None => break };

        let mut jobs: Vec<(String, String)> = Vec::new();
        for cap in THUMB_RE.captures_iter(&listing) {
            let post_id = cap[1].to_string();
            if found.contains_key(&post_id) { continue; }
            let tags_str = &cap[3];
            if is_blocked(tags_str) { continue; }
            let is_video = tags_str.contains("webm") || tags_str.contains("mp4") || tags_str.contains("video");
            if is_video != (kind == "video") { continue; }
            jobs.push((post_id, cap[2].to_string()));
        }

        let resolved: Vec<Option<(String, String)>> = stream::iter(jobs)
            .map(|(post_id, file_hash)| async move {
                let params = vec![("page", "post".to_string()), ("s", "view".to_string()), ("id", post_id.clone())];
                let html = get_html("https://realbooru.com/index.php", &params).await?;
                let exts = if kind == "video" { r"(?:mp4|webm|mov|m4v)" } else { r"(?:jpe?g|png|gif|webp)" };
                let re = Regex::new(&format!(r#"((?:https?:)?/[^"\'\s<>]*?/{}\.{})"#, regex::escape(&file_hash), exts)).ok()?;
                let cap = re.captures(&html)?;
                let u = cap[1].to_string();
                let full = if u.starts_with("http") { u } else if u.starts_with("//") { format!("https:{}", u) } else { format!("https://realbooru.com{}", u) };
                Some((full, post_id))
            }).buffer_unordered(CONCURRENCY).collect().await;

        for r in resolved.into_iter().flatten() {
            found.insert(r.1.clone(), r.0);
            if found.len() >= want { break; }
        }
    }
    let out: PostList = found.into_iter().map(|(id, url)| (url, id)).collect();
    POST_CACHE.put(cache_key, out.clone());
    out
}

async fn fetch_rule34(tag: &str, want: usize, kind: &str) -> PostList {
    if is_blocked(tag) { return vec![]; }
    let api_key = env::var("RULE34_API_KEY").unwrap_or_default();
    let user_id = env::var("RULE34_USER_ID").unwrap_or_default();
    if api_key.is_empty() { return vec![]; }

    let cache_key = format!("r34:{}:{}:{}", tag, want, kind);
    if let Some(cached) = POST_CACHE.get(&cache_key) { if cached.len() >= want { return cached; } }

    let mut found = Vec::new();
    for page in 0..MAX_PAGES {
        if found.len() >= want { break; }
        let params = vec![
            ("page", "dapi".to_string()), ("s", "post".to_string()), ("q", "index".to_string()),
            ("json", "1".to_string()), ("limit", "100".to_string()), ("pid", page.to_string()),
            ("tags", tag.to_string()), ("api_key", api_key.clone()), ("user_id", user_id.clone()),
        ];
        match get_html("https://api.rule34.xxx/index.php", &params).await {
            Some(text) => match serde_json::from_str::<Vec<Rule34Post>>(&text) {
                Ok(posts) => {
                    for p in posts {
                        if let Some(url) = p.file_url {
                            if is_blocked(&p.tags) { continue; }
                            let is_video = url.ends_with(".mp4") || url.ends_with(".webm");
                            if is_video != (kind == "video") { continue; }
                            found.push((url, p.id.to_string()));
                            if found.len() >= want { break; }
                        }
                    }
                }, Err(_) => break,
            }, None => break,
        }
    }
    POST_CACHE.put(cache_key, found.clone());
    found
}

async fn fetch_coomer(query: &str, want: usize) -> PostList {
    if is_blocked(query) { return vec![]; }
    
    let mut service = "onlyfans";
    let mut user = query;
    let mut target_post_id: Option<String> = None;

    // Universal URL parser
    if query.contains("coomer.st") {
        let path = query.split("coomer.st").last().unwrap_or("").trim_start_matches('/');
        let parts: Vec<&str> = path.split('/').collect();
        
        if parts.len() >= 3 && parts[1] == "user" {
            service = parts[0];
            user = parts[2].split('?').next().unwrap_or(parts[2]);
            
            // Check for specific post URL
            if parts.len() >= 5 && parts[3] == "post" {
                target_post_id = Some(parts[4].split('?').next().unwrap_or(parts[4]).to_string());
            }
        } else if parts.len() >= 2 {
            service = parts[0];
            user = parts[1].split('?').next().unwrap_or(parts[1]);
        }
    } else if query.contains('/') {
        let parts: Vec<&str> = query.splitn(2, '/').collect();
        service = parts[0];
        user = parts[1].split('?').next().unwrap_or(parts[1]);
    }

    user = user.split('/').next().unwrap_or(user);

    let cache_key = format!("coomer:{}:{}:{}:{:?}", service, user, want, target_post_id);
    if let Some(cached) = POST_CACHE.get(&cache_key) { return cached; }

    let mut found = Vec::new();
    let mut offset = 0;
    let mut posts_collected = 0;

    for _ in 0..MAX_PAGES {
        // Stop if we have the specific post OR if we've collected enough posts
        if target_post_id.is_none() && posts_collected >= want { break; }
        if target_post_id.is_some() && !found.is_empty() { break; } 

        let url = format!("https://coomer.st/api/v1/{}/user/{}?o={}", service, user, offset);
        
        let res = HTTP.get(&url)
            .header("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36")
            .header("Accept", "text/css") 
            .header("Referer", "https://coomer.st/")
            .send()
            .await;
            
        if let Ok(res) = res {
            if res.status().is_success() {
                if let Ok(json) = res.json::<serde_json::Value>().await {
                    if let Some(posts) = json.as_array() {
                        if posts.is_empty() { break; }
                        
                        for post in posts {
                            if target_post_id.is_none() && posts_collected >= want { break; }
                            if target_post_id.is_some() && !found.is_empty() { break; }

                            let post_id = post["id"].as_str().unwrap_or("0").to_string();
                            
                            // Skip if we are looking for a specific post and it doesn't match
                            if let Some(ref target) = target_post_id {
                                if &post_id != target { continue; }
                            }

                            let mut has_media = false;

                            if let Some(attachments) = post["attachments"].as_array() {
                                for att in attachments {
                                    if let Some(path) = att["path"].as_str() {
                                        let full_url = if path.starts_with("http") {
                                            path.to_string()
                                        } else {
                                            format!("https://coomer.st{}", path)
                                        };
                                        
                                        found.push((full_url, post_id.clone()));
                                        has_media = true;
                                    }
                                }
                            }

                            // Count this post towards the limit (whether it had media or not)
                            posts_collected += 1;
                        }
                    } else {
                        break;
                    }
                }
            } else if res.status() == 404 {
                println!("[HTTP] Coomer 404: User '{}' not found on service '{}'.", user, service);
                break;
            } else {
                println!("[HTTP] Coomer failed status: {}", res.status());
                break;
            }
        } else {
            break;
        }
        offset += 50;
    }

    POST_CACHE.put(cache_key, found.clone());
    found
}

async fn fetch_balbums(query: &str, want: usize) -> (Vec<CreateEmbed>, Option<String>) {
    if is_blocked(query) { return (vec![], Some("Query blocked.".into())); }
    let inner = async {
        let mut embeds = Vec::new();
        let mut seen: HashSet<String> = HashSet::new();
        let mut last_error: Option<String> = None;
        let mut any_page_ok = false;
        let mut first_page_len = 0usize;
        let mut strict_hits_total = 0usize;

        for page in 1..=MAX_PAGES {
            if embeds.len() >= want { break; }
            let params = vec![("search", query.to_string()), ("mode", "broad".to_string()), ("sort", "latest".to_string()), ("per", "100".to_string()), ("page", page.to_string())];
            let html = match tokio::time::timeout(BALB_PAGE_TIMEOUT, get_html("https://balbums.st/", &params)).await {
                Ok(Some(h)) => h,
                Ok(None) => { last_error = Some(format!("page {} returned no HTML", page)); break; }
                Err(_) => { last_error = Some(format!("page {} timed out", page)); break; }
            };
            any_page_ok = true;
            if page == 1 { first_page_len = html.len(); }

            if page == 1 && (html.len() < 2000 || html.to_lowercase().contains("just a moment")) {
                last_error = Some(format!("balbums.st returned challenge page ({} bytes).", html.len())); break;
            }

            let mut strict_hits = 0usize;
            for cap in BALB_RE.captures_iter(&html) {
                strict_hits += 1;
                let album_id = cap[2].to_string();
                if !seen.insert(album_id.clone()) { continue; }
                let title = cap[4].to_string();
                if is_blocked(&title) { continue; }
                let thumb = if cap[3].starts_with("//") { format!("https:{}", &cap[3]) } else { cap[3].to_string() };
                embeds.push(CreateEmbed::new().title(&title).url(format!("https://bunkr.cr/a/{}", album_id)).image(thumb).footer(CreateEmbedFooter::new(format!("{} • {} files • {}/{}", query, &cap[5], embeds.len() + 1, want))).colour(EMBED_COLOR));
                if embeds.len() >= want { break; }
            }
            strict_hits_total += strict_hits;

            let mut loose_added = 0usize;
            if strict_hits == 0 {
                for link in BALB_LINK_RE.captures_iter(&html) {
                    let m = link.get(0).unwrap();
                    let album_id = link[1].to_string();
                    if !seen.insert(album_id.clone()) { continue; }
                    let start = m.start().saturating_sub(2000);
                    let end = (m.end() + 2000).min(html.len());
                    let window = html.get(start..end).unwrap_or("");
                    let thumb = IMG_SRC_RE.captures(window).map(|c| { let s = &c[1]; if s.starts_with("//") { format!("https:{}", s) } else if s.starts_with('/') { format!("https://balbums.st{}", s) } else { s.to_string() } }).unwrap_or_default();
                    let title = TITLE_RE.captures(window).map(|c| STRIP_TAGS_RE.replace_all(&c[1], "").trim().to_string()).filter(|s| !s.is_empty()).unwrap_or_else(|| format!("album {}", album_id));
                    if is_blocked(&title) { continue; }
                    let files = FILES_RE.captures(window).map(|c| c[1].to_string()).unwrap_or_else(|| "?".to_string());
                    let mut e = CreateEmbed::new().title(&title).url(format!("https://bunkr.cr/a/{}", album_id)).footer(CreateEmbedFooter::new(format!("{} • {} files • {}/{}", query, files, embeds.len() + 1, want))).colour(EMBED_COLOR);
                    if !thumb.is_empty() { e = e.image(thumb); }
                    embeds.push(e);
                    loose_added += 1;
                    if embeds.len() >= want { break; }
                }
            }
            if strict_hits == 0 && loose_added == 0 { break; }
            if embeds.len() >= want { break; }
        }
        let diag = if embeds.is_empty() {
            Some(if !any_page_ok { format!("Could not reach balbums.st — {}", last_error.unwrap_or_else(|| "unknown".into())) } else { format!("Reached balbums.st ({} bytes, strict: {}) but extracted 0 albums for `{}`.", first_page_len, strict_hits_total, query) })
        } else { None };
        (embeds, diag)
    };
    match tokio::time::timeout(BALB_TOTAL_TIMEOUT, inner).await {
        Ok(res) => res,
        Err(_) => (vec![], Some(format!("balbums fetch timed out after {:?}.", BALB_TOTAL_TIMEOUT))),
    }
}

// ---------------------------------------------------------------------------
// IMAGE DOWNLOAD & UPLOAD
// ---------------------------------------------------------------------------
async fn send_images(http: &Http, channel_id: ChannelId, posts: PostList, tag: &str) -> usize {
    let total = posts.len();
    let mut sent = 0usize;
    let mut errors: Vec<String> = Vec::new();
    let mut files: Vec<CreateAttachment> = Vec::new();
    let mut embeds: Vec<CreateEmbed> = Vec::new();

    let mut dl = stream::iter(posts).map(|(url, id)| async move {
        if let Some(b) = BYTE_CACHE.get(&url).await { return (Some((b, id, url)), None); }
        
        let res = HTTP.get(&url)
            .header("Referer", "https://coomer.st/")
            .header("Accept", "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8") 
            .send()
            .await;
            
        match res {
            Ok(r) if r.status().is_success() => match r.bytes().await {
                Ok(b) => { let b = Bytes::from(b.to_vec()); BYTE_CACHE.put(url.clone(), b.clone()).await; (Some((b, id, url)), None) }
                Err(e) => (None, Some(format!("bytes err {}: {}", id, e))),
            },
            Ok(r) => (None, Some(format!("HTTP {} for {}", r.status(), id))),
            Err(e) => (None, Some(format!("req err {}: {}", id, e))),
        }
    }).buffer_unordered(CONCURRENCY);

    while let Some((res, err)) = dl.next().await {
        if let Some(e) = err { errors.push(e); continue; }
        let Some((bytes, id, url)) = res else { continue };
        let ext = url.split('?').next().unwrap_or("").split('.').last().unwrap_or("png");
        let name = format!("{}_{}.{}", id, sent, ext);
        files.push(CreateAttachment::bytes(bytes, name.clone()));
        embeds.push(CreateEmbed::new().title(format!("Post #{}", id)).url(format!("https://coomer.st/",)).image(format!("attachment://{}", name)).footer(CreateEmbedFooter::new(format!("{} • {}/{}", tag, sent + 1, total))).colour(EMBED_COLOR));
        sent += 1;
        if files.len() >= 10 {
            let msg = CreateMessage::new().embeds(std::mem::take(&mut embeds)).files(std::mem::take(&mut files));
            let _ = channel_id.send_message(http, msg).await;
        }
    }
    if !files.is_empty() { let msg = CreateMessage::new().embeds(embeds).files(files); let _ = channel_id.send_message(http, msg).await; }
    if sent == 0 && !errors.is_empty() { let _ = channel_id.say(http, format!("Download errors:\n{}", errors.join("\n"))).await; }
    sent
}

async fn run_command(http: &Http, channel_id: ChannelId, tag: &str, amount: usize, source: &str, kind: &str) {
    if source == "balbums" {
        let ack = channel_id.say(http, format!("🔍 Searching balbums for `{}`…", tag)).await;
        let (embeds, diag) = fetch_balbums(tag, amount).await;
        if let Ok(m) = ack { let _ = m.delete(http).await; }
        if embeds.is_empty() { let msg = diag.unwrap_or_else(|| format!("No balbums results for `{}`.", tag)); let _ = channel_id.say(http, format!("⚠️ {}", msg)).await; return; }
        let mut sent = 0usize;
        for e in embeds {
            match channel_id.send_message(http, CreateMessage::new().embed(e)).await {
                Ok(_) => sent += 1,
                Err(err) => { let _ = channel_id.say(http, format!("Send failed: {}", err)).await; break; }
            }
            tokio::time::sleep(Duration::from_millis(300)).await;
        }
        if sent < amount { let _ = channel_id.say(http, format!("Sent {} of {}.", sent, amount)).await; }
        return;
    }
    let posts = match source {
        "realbooru" => fetch_realbooru(tag, amount, kind).await,
        "rule34" => fetch_rule34(tag, amount, kind).await,
        "coomer" => fetch_coomer(tag, amount).await,
        _ => vec![],
    };
    if posts.is_empty() { let _ = channel_id.say(http, "No results.").await; return; }
    let sent = send_images(http, channel_id, posts, tag).await;
    if sent < amount { let _ = channel_id.say(http, format!("Sent {} of {}.", sent, amount)).await; }
}

// ---------------------------------------------------------------------------
// DISCORD EVENT HANDLER
// ---------------------------------------------------------------------------
#[async_trait]
impl EventHandler for Handler {
    async fn message(&self, ctx: Context, msg: Message) {
        if msg.author.bot { return; }
        let content = msg.content.trim();
        let mut parts = content.split_whitespace();
        let cmd = parts.next().unwrap_or("");

        match cmd {
            "L.daily" => {
                let read = ctx.data.read().await;
                let dref = read.get::<ContextKey>().unwrap();
                let mut cd = dref.daily_cooldowns.lock().await;
                let now = Instant::now();
                if let Some(last) = cd.get(&msg.author.id.get()) {
                    if now.duration_since(*last).as_secs() < 86400 { drop(cd); drop(read); let _ = msg.reply(&ctx.http, "⏳ You already claimed your daily!").await; return; }
                }
                cd.insert(msg.author.id.get(), now);
                drop(cd); drop(read);
                run_command(&ctx.http, msg.channel_id, DAILY_TAG, 1, "realbooru", "image").await;
            }
            "L.request" | "L.req" | "!sendnow" => run_command(&ctx.http, msg.channel_id, DAILY_TAG, 1, "realbooru", "image").await,
            "L.realb" => {
                let tag = parts.next().unwrap_or("");
                let amount = parts.next().and_then(|s| s.parse().ok()).unwrap_or(1);
                run_command(&ctx.http, msg.channel_id, tag, amount, "realbooru", "image").await;
            }
            "L.realbv" => {
                let tag = parts.next().unwrap_or("");
                let amount = parts.next().and_then(|s| s.parse().ok()).unwrap_or(1);
                run_command(&ctx.http, msg.channel_id, tag, amount, "realbooru", "video").await;
            }
            "L.34" => {
                let tag = parts.next().unwrap_or("");
                let amount = parts.next().and_then(|s| s.parse().ok()).unwrap_or(1);
                run_command(&ctx.http, msg.channel_id, tag, amount, "rule34", "image").await;
            }
            "L.34v" => {
                let tag = parts.next().unwrap_or("");
                let amount = parts.next().and_then(|s| s.parse().ok()).unwrap_or(1);
                run_command(&ctx.http, msg.channel_id, tag, amount, "rule34", "video").await;
            }
            "L.balb" => {
                let args: Vec<&str> = parts.collect();
                if args.is_empty() { let _ = msg.reply(&ctx.http, "⚠️ Usage: `L.balb <tags> [amount]`").await; return; }
                let mut amount = 1;
                let mut tag_parts = args.clone();
                if args.len() > 1 {
                    if let Ok(amt) = args.last().unwrap().parse::<usize>() { amount = amt; tag_parts.pop(); }
                }
                let tag = tag_parts.join(" ");
                run_command(&ctx.http, msg.channel_id, &tag, amount, "balbums", "image").await;
            }
            "L.coomer" => {
                let args: Vec<&str> = parts.collect();
                if args.is_empty() { let _ = msg.reply(&ctx.http, "⚠️ Usage: `L.coomer <url, username, or service/username> [amount of posts]`").await; return; }
                
                let mut amount = 1;
                let query = args[0];
                
                if args.len() > 1 {
                    if let Ok(amt) = args[1].parse::<usize>() { amount = amt; }
                }
                
                run_command(&ctx.http, msg.channel_id, query, amount, "coomer", "image").await;
            }
            "L.setdaily" => {
                let read = ctx.data.read().await;
                let dref = read.get::<ContextKey>().unwrap();
                let mut chans = dref.auto_daily_channels.lock().await;
                chans.insert(msg.channel_id.get(), Instant::now());
                drop(chans); drop(read);
                let _ = msg.reply(&ctx.http, "✅ Auto-Daily enabled here.").await;
            }
            _ => {}
        }
    }

    async fn ready(&self, ctx: Context, ready: Ready) {
        println!("{} is connected!", ready.user.name);
        tokio::spawn(async {
            let _ = HTTP.get("https://realbooru.com/").send().await;
            let _ = HTTP.get("https://api.rule34.xxx/").send().await;
            let _ = HTTP.get("https://balbums.st/").send().await;
            let _ = HTTP.get("https://coomer.st/").send().await;
        });
        let ctx_clone = ctx.clone();
        tokio::spawn(async move { auto_daily_loop(ctx_clone).await; });
    }
}

async fn auto_daily_loop(ctx: Context) {
    loop {
        tokio::time::sleep(Duration::from_secs(60)).await;
        let read = ctx.data.read().await;
        let dref = read.get::<ContextKey>().unwrap();
        let mut chans = dref.auto_daily_channels.lock().await;
        for (chan_id, last_sent) in chans.iter_mut() {
            if last_sent.elapsed().as_secs() >= 86400 {
                *last_sent = Instant::now();
                let channel_id = ChannelId::new(*chan_id);
                let http_clone = ctx.http.clone();
                tokio::spawn(async move { run_command(&http_clone, channel_id, DAILY_TAG, 1, "realbooru", "image").await; });
            }
        }
    }
}

// ---------------------------------------------------------------------------
// WEB DASHBOARD API
// ---------------------------------------------------------------------------
fn check_auth(headers: &HeaderMap) -> bool {
    let expected_pass = env::var("DASHBOARD_PASSWORD").unwrap_or_default();
    if expected_pass.is_empty() { return false; }
    if let Some(auth) = headers.get("Authorization") {
        if let Ok(auth_str) = auth.to_str() {
            return auth_str == format!("Bearer {}", expected_pass);
        }
    }
    false
}

async fn get_code(headers: HeaderMap) -> Result<Json<serde_json::Value>, StatusCode> {
    if !check_auth(&headers) { return Err(StatusCode::UNAUTHORIZED); }
    let token = env::var("GITHUB_TOKEN").unwrap_or_default();
    let repo = env::var("GITHUB_REPO").unwrap_or_default();
    let url = format!("https://api.github.com/repos/{}/contents/src/main.rs", repo);
    
    let res = HTTP.get(&url).header("User-Agent", "Rust-Bot").header("Authorization", format!("Bearer {}", token)).send().await.map_err(|_| StatusCode::INTERNAL_SERVER_ERROR)?;
    let json: serde_json::Value = res.json().await.map_err(|_| StatusCode::INTERNAL_SERVER_ERROR)?;
    
    if let Some(content) = json["content"].as_str() {
        let clean = content.replace("\n", "");
        let decoded = general_purpose::STANDARD.decode(clean).unwrap_or_default();
        let text = String::from_utf8(decoded).unwrap_or_default();
        return Ok(Json(serde_json::json!({ "content": text })));
    }
    Err(StatusCode::NOT_FOUND)
}

#[derive(Deserialize)]
struct CodeUpdate { code: String }

async fn push_code(headers: HeaderMap, Json(payload): Json<CodeUpdate>) -> Result<Json<serde_json::Value>, StatusCode> {
    if !check_auth(&headers) { return Err(StatusCode::UNAUTHORIZED); }
    let token = env::var("GITHUB_TOKEN").unwrap_or_default();
    let repo = env::var("GITHUB_REPO").unwrap_or_default();
    let url = format!("https://api.github.com/repos/{}/contents/src/main.rs", repo);

    let res = HTTP.get(&url).header("User-Agent", "Rust-Bot").header("Authorization", format!("Bearer {}", token)).send().await.map_err(|_| StatusCode::INTERNAL_SERVER_ERROR)?;
    let json: serde_json::Value = res.json().await.map_err(|_| StatusCode::INTERNAL_SERVER_ERROR)?;
    let sha = json["sha"].as_str().unwrap_or("");

    let encoded = general_purpose::STANDARD.encode(payload.code.as_bytes());
    let body = serde_json::json!({ "message": "🤖 Auto-update via Dashboard", "content": encoded, "sha": sha });

    let res = HTTP.put(&url).header("User-Agent", "Rust-Bot").header("Authorization", format!("Bearer {}", token)).json(&body).send().await.map_err(|_| StatusCode::INTERNAL_SERVER_ERROR)?;
    Ok(Json(serde_json::json!({ "status": res.status().to_string() })))
}

async fn update_profile(headers: HeaderMap, mut multipart: Multipart) -> Result<Json<serde_json::Value>, StatusCode> {
    if !check_auth(&headers) { return Err(StatusCode::UNAUTHORIZED); }
    let token = env::var("DISCORD_TOKEN").unwrap_or_default();
    let url = "https://discord.com/api/v10/users/@me";

    while let Some(field) = multipart.next_field().await.unwrap_or(None) {
        let name = field.name().unwrap_or("");
        if name == "name" {
            let username = field.text().await.unwrap_or_default();
            let body = serde_json::json!({ "username": username });
            let _ = HTTP.patch(url).header("Authorization", format!("Bot {}", token)).json(&body).send().await;
        } else if name == "pfp" {
            let data = field.bytes().await.unwrap_or_default();
            let encoded = general_purpose::STANDARD.encode(data);
            let data_uri = format!("data:image/png;base64,{}", encoded);
            let body = serde_json::json!({ "avatar": data_uri });
            let _ = HTTP.patch(url).header("Authorization", format!("Bot {}", token)).json(&body).send().await;
        }
    }
    Ok(Json(serde_json::json!({ "status": "success" })))
}

async fn start_web_server() {
    let serve_dir = ServeDir::new("public")
        .not_found_service(ServeFile::new("public/index.html"));

    let app = Router::new()
        .route("/api/code", get(get_code).post(push_code))
        .route("/api/profile", post(update_profile))
        .fallback_service(serve_dir);

    let port = env::var("PORT").unwrap_or_else(|_| "10000".to_string());
    let listener = tokio::net::TcpListener::bind(format!("0.0.0.0:{}", port)).await.expect("failed to bind PORT");
    println!("Web Dashboard listening on 0.0.0.0:{}", port);
    axum::serve(listener, app).await.unwrap();
}

async fn keep_alive_forever() -> ! { loop { tokio::time::sleep(Duration::from_secs(3600)).await; } }

// ---------------------------------------------------------------------------
// MAIN FUNCTION
// ---------------------------------------------------------------------------
#[tokio::main]
async fn main() {
    dotenvy::dotenv().ok();
    
    tokio::spawn(async { start_web_server().await; });
    tokio::time::sleep(Duration::from_millis(300)).await;

    let token = match env::var("DISCORD_TOKEN") {
        Ok(t) if !t.trim().is_empty() => t,
        _ => { eprintln!("DISCORD_TOKEN missing."); keep_alive_forever().await; }
    };

    let intents = GatewayIntents::GUILD_MESSAGES | GatewayIntents::DIRECT_MESSAGES | GatewayIntents::MESSAGE_CONTENT;
    let mut client = match Client::builder(&token, intents).event_handler(Handler).await {
        Ok(c) => c,
        Err(e) => { eprintln!("client build failed: {:?}", e); keep_alive_forever().await; }
    };

    {
        let mut data = client.data.write().await;
        data.insert::<ContextKey>(Arc::new(Data {
            daily_cooldowns: Mutex::new(HashMap::new()),
            auto_daily_channels: Mutex::new(HashMap::new()),
        }));
    }

    if let Err(e) = client.start().await { eprintln!("client error: {:?}", e); keep_alive_forever().await; }
                              }
