use axum::{routing::get, Router};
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
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::sync::Mutex;
use futures::{stream, StreamExt};

// --- Constants ---
const MAX_PAGES: usize = 60;
const PAGE_SIZE: usize = 21;
const CONCURRENCY: usize = 4;
const RETRIES: usize = 3;
const EMBED_COLOR: u32 = 0x9B59B6;
const DAILY_TAG: &str = "urbabydollxo";

static THUMB_RE: Lazy<Regex> = Lazy::new(|| {
    Regex::new(r#"<a id="p(\d+)"[^>]*><img src="[^"]*/thumbnails/[^"]*/[^"]*/thumbnail_(\w+)\.\w+" title="([^"]*)""#).unwrap()
});

static BALB_RE: Lazy<Regex> = Lazy::new(|| {
    Regex::new(r#"<a href="https://bunkr\.([^"]+)/a/([^"]+)".*?<img[^>]+src="([^"]+)".*?(?:<h3[^>]*>(.*?)</h3>).*?>(\d+)\s+files?<"#).unwrap()
});

static BLOCKED_WORDS: Lazy<HashSet<&'static str>> = Lazy::new(|| {
    [
        "loli", "lolicon", "shota", "shotacon", "child", "children", "underage",
        "underaged", "minor", "toddler", "infant", "preteen", "teen", "teens",
        "kid", "kids", "cub", "jailbait", "pedo", "pedophile",
    ].into_iter().collect()
});

// --- Structs ---
pub struct Data {
    daily_cooldowns: Mutex<HashMap<u64, Instant>>,
    auto_daily_channels: Mutex<HashMap<u64, Instant>>,
}

struct Handler;

pub struct ContextKey;
impl TypeMapKey for ContextKey {
    type Value = Arc<Data>;
}

#[derive(Deserialize, Debug)]
struct Rule34Post {
    file_url: Option<String>,
    #[serde(default)]
    tags: String,
    id: serde_json::Value,
}

// --- Helper Functions ---
fn is_blocked(text: &str) -> bool {
    let lower = text.to_lowercase();
    let words: HashSet<&str> = lower.split(|c| c == ' ' || c == ',' || c == '_' || c == '/').collect();
    words.intersection(&BLOCKED_WORDS).next().is_some()
}

async fn get_html(client: &reqwest::Client, url: &str, params: &[(&str, String)]) -> Option<String> {
    for attempt in 0..RETRIES {
        match client.get(url).query(params).send().await {
            Ok(res) if res.status().is_success() => {
                if let Ok(text) = res.text().await { return Some(text); }
            }
            _ => tokio::time::sleep(Duration::from_millis(1500 * (attempt as u64 + 1))).await,
        }
    }
    None
}

// --- Scrapers ---

async fn fetch_realbooru(client: &reqwest::Client, tag: &str, want: usize, kind: &str) -> Vec<(String, String)> {
    if is_blocked(tag) { return vec![]; }
    let mut found = HashMap::new();

    for page in 0..MAX_PAGES {
        if found.len() >= want { break; }
        let params = vec![
            ("page", "post".to_string()), ("s", "list".to_string()),
            ("tags", tag.to_string()), ("pid", (page * PAGE_SIZE).to_string()),
        ];

        let listing = match get_html(client, "https://realbooru.com/index.php", &params).await {
            Some(html) => html,
            None => break,
        };

        let mut jobs = Vec::new();
        for cap in THUMB_RE.captures_iter(&listing) {
            let post_id = cap[1].to_string();
            let file_hash = cap[2].to_string();
            let tags_str = &cap[3];

            if found.contains_key(&post_id) || is_blocked(tags_str) { continue; }

            let is_video = tags_str.contains("webm") || tags_str.contains("mp4") || tags_str.contains("video");
            if is_video != (kind == "video") { continue; }

            jobs.push((post_id, file_hash));
        }

        let urls = stream::iter(jobs)
            .map(|(post_id, file_hash)| {
                let client = client.clone();
                let kind_str = kind.to_string();
                async move {
                    let params = vec![("page", "post".to_string()), ("s", "view".to_string()), ("id", post_id.clone())];
                    if let Some(page_html) = get_html(&client, "https://realbooru.com/index.php", &params).await {
                        let exts = if kind_str == "video" { r"(?:mp4|webm|mov|m4v)" } else { r"(?:jpe?g|png|gif|webp)" };
                        let re = Regex::new(&format!(r#"((?:https?:)?/[^"\'\s<>]*?/{}\.{})"#, regex::escape(&file_hash), exts)).unwrap();
                        if let Some(cap) = re.captures(&page_html) {
                            let url = cap[1].to_string();
                            let full_url = if url.starts_with("http") {
                                url
                            } else if url.starts_with("//") {
                                format!("https:{}", url)
                            } else {
                                format!("https://realbooru.com{}", url)
                            };
                            return Some((full_url, post_id));
                        }
                    }
                    None
                }
            })
            .buffer_unordered(CONCURRENCY)
            .collect::<Vec<_>>()
            .await;

        for res in urls.into_iter().flatten() {
            found.insert(res.1.clone(), res.0);
            if found.len() >= want { break; }
        }
        tokio::time::sleep(Duration::from_millis(300)).await;
    }

    found.into_iter().map(|(id, url)| (url, id)).collect()
}

async fn fetch_rule34(client: &reqwest::Client, tag: &str, want: usize, kind: &str) -> Vec<(String, String)> {
    if is_blocked(tag) { return vec![]; }
    let api_key = env::var("RULE34_API_KEY").unwrap_or_default();
    let user_id = env::var("RULE34_USER_ID").unwrap_or_default();
    if api_key.is_empty() { return vec![]; }

    let mut found = Vec::new();
    for page in 0..MAX_PAGES {
        if found.len() >= want { break; }
        let params = vec![
            ("page", "dapi".to_string()), ("s", "post".to_string()), ("q", "index".to_string()),
            ("json", "1".to_string()), ("limit", "100".to_string()), ("pid", page.to_string()),
            ("tags", tag.to_string()), ("api_key", api_key.clone()), ("user_id", user_id.clone())
        ];

        if let Some(text) = get_html(client, "https://api.rule34.xxx/index.php", &params).await {
            if let Ok(posts) = serde_json::from_str::<Vec<Rule34Post>>(&text) {
                for p in posts {
                    if let Some(url) = p.file_url {
                        if is_blocked(&p.tags) { continue; }
                        let is_video = url.ends_with(".mp4") || url.ends_with(".webm");
                        if is_video != (kind == "video") { continue; }
                        found.push((url, p.id.to_string()));
                        if found.len() >= want { break; }
                    }
                }
            } else { break; }
        } else { break; }
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
    found
}

async fn fetch_balbums(client: &reqwest::Client, query: &str, want: usize) -> Vec<CreateEmbed> {
    if is_blocked(query) { return vec![]; }
    let mut embeds = Vec::new();
    let mut seen = HashSet::new();

    for page in 1..=MAX_PAGES {
        if embeds.len() >= want { break; }
        let params = vec![
            ("search", query.to_string()), ("mode", "broad".to_string()),
            ("sort", "latest".to_string()), ("per", "100".to_string()),
            ("page", page.to_string())
        ];

        if let Some(html) = get_html(client, "https://balbums.st/", &params).await {
            let mut page_had_new = false;
            for cap in BALB_RE.captures_iter(&html) {
                let album_id = cap[2].to_string();
                if seen.contains(&album_id) { continue; }
                seen.insert(album_id.clone());

                let title = cap[4].to_string();
                if is_blocked(&title) { continue; }

                let thumb = if cap[3].starts_with("//") { format!("https:{}", &cap[3]) } else { cap[3].to_string() };
                let url = format!("https://bunkr.cr/a/{}", album_id);
                let files = cap[5].to_string();

                let embed = CreateEmbed::new()
                    .title(&title)
                    .url(url)
                    .image(thumb)
                    .footer(CreateEmbedFooter::new(format!("{} • {} files • {}/{}", query, files, embeds.len()+1, want)))
                    .colour(EMBED_COLOR);

                embeds.push(embed);
                page_had_new = true;
                if embeds.len() >= want { break; }
            }
            if !page_had_new && page > 1 { break; }
        } else { break; }
        tokio::time::sleep(Duration::from_millis(400)).await;
    }
    embeds
}

async fn send_images(http: &Http, channel_id: ChannelId, posts: Vec<(String, String)>, tag: &str) -> usize {
    let client = reqwest::Client::builder()
        .user_agent("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36")
        .build()
        .unwrap();

    let total = posts.len();
    let results = stream::iter(posts)
        .map(|(url, id)| {
            let client = client.clone();
            async move {
                let res = client.get(&url)
                    .header("Referer", "https://realbooru.com/")
                    .header("Accept", "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8")
                    .header("Sec-Fetch-Dest", "image")
                    .header("Sec-Fetch-Mode", "no-cors")
                    .header("Sec-Fetch-Site", "cross-site")
                    .send().await;

                match res {
                    Ok(r) => {
                        if r.status().is_success() {
                            if let Ok(bytes) = r.bytes().await {
                                return (Some((bytes.to_vec(), id, url)), None);
                            } else {
                                return (None, Some(format!("Failed to read bytes for post {}", id)));
                            }
                        } else {
                            return (None, Some(format!("HTTP {} for post {}", r.status(), id)));
                        }
                    }
                    Err(e) => return (None, Some(format!("ReqError for post {}: {}", id, e))),
                }
            }
        })
        .buffer_unordered(CONCURRENCY)
        .collect::<Vec<_>>()
        .await;

    let mut files = Vec::new();
    let mut embeds = Vec::new();
    let mut sent = 0;
    let mut errors = Vec::new();

    for (res, err) in results {
        if let Some(e) = err { errors.push(e); }

        if let Some((bytes, id, url)) = res {
            if files.len() >= 10 {
                let _ = channel_id.send_message(http, CreateMessage::new().embeds(embeds).files(files)).await;
                files = Vec::new();
                embeds = Vec::new();
                tokio::time::sleep(Duration::from_millis(1500)).await;
            }

            let ext = url.split('?').next().unwrap_or("").split('.').last().unwrap_or("png");
            let name = format!("{}_{}.{}", id, sent, ext);
            files.push(CreateAttachment::bytes(bytes, name.clone()));
            embeds.push(CreateEmbed::new()
                .title(format!("Post #{}", id))
                .url(format!("https://realbooru.com/index.php?page=post&s=view&id={}", id))
                .image(format!("attachment://{}", name))
                .footer(CreateEmbedFooter::new(format!("{} • {}/{}", tag, sent + 1, total)))
                .colour(EMBED_COLOR)
            );
            sent += 1;
        }
    }

    if !files.is_empty() {
        let _ = channel_id.send_message(http, CreateMessage::new().embeds(embeds).files(files)).await;
    }

    if sent == 0 && !errors.is_empty() {
        let _ = channel_id.say(http, format!("Download errors:\n{}", errors.join("\n"))).await;
    }

    sent
}

async fn run_command(http: &Http, channel_id: ChannelId, tag: &str, amount: usize, source: &str, kind: &str) {
    let _ = channel_id.broadcast_typing(http).await;
    let client = reqwest::Client::builder().user_agent("Mozilla/5.0").build().unwrap();

    if source == "balbums" {
        let embeds = fetch_balbums(&client, tag, amount).await;
        for e in embeds {
            let _ = channel_id.send_message(http, CreateMessage::new().embed(e)).await;
            tokio::time::sleep(Duration::from_millis(1200)).await;
        }
        return;
    }

    let posts = match source {
        "realbooru" => fetch_realbooru(&client, tag, amount, kind).await,
        "rule34" => fetch_rule34(&client, tag, amount, kind).await,
        _ => vec![],
    };

    if posts.is_empty() {
        let _ = channel_id.say(http, "No results.").await;
        return;
    }
    let sent = send_images(http, channel_id, posts, tag).await;
    if sent < amount {
        let _ = channel_id.say(http, format!("Sent {} of {}.", sent, amount)).await;
    }
}

// --- Serenity Event Handler ---
#[async_trait]
impl EventHandler for Handler {
    async fn message(&self, ctx: Context, msg: Message) {
        if msg.author.bot { return; }
        let content = msg.content.trim();
        let mut parts = content.split_whitespace();
        let cmd = parts.next().unwrap_or("");

        match cmd {
            "L.daily" => {
                let data = ctx.data.read().await;
                let data = data.get::<ContextKey>().unwrap();
                let mut cooldowns = data.daily_cooldowns.lock().await;
                let now = Instant::now();
                if let Some(last) = cooldowns.get(&msg.author.id.get()) {
                    if now.duration_since(*last).as_secs() < 86400 {
                        let _ = msg.reply(&ctx.http, "⏳ You already claimed your daily!").await;
                        return;
                    }
                }
                cooldowns.insert(msg.author.id.get(), now);
                drop(cooldowns);
                run_command(&ctx.http, msg.channel_id, DAILY_TAG, 1, "realbooru", "image").await;
            }
            "L.request" | "L.req" | "!sendnow" => {
                run_command(&ctx.http, msg.channel_id, DAILY_TAG, 1, "realbooru", "image").await;
            }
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
                let tag = parts.next().unwrap_or("");
                let amount = parts.next().and_then(|s| s.parse().ok()).unwrap_or(10);
                run_command(&ctx.http, msg.channel_id, tag, amount, "balbums", "image").await;
            }
            "L.setdaily" => {
                let data = ctx.data.read().await;
                let data = data.get::<ContextKey>().unwrap();
                let mut chans = data.auto_daily_channels.lock().await;
                chans.insert(msg.channel_id.get(), Instant::now());
                let _ = msg.reply(&ctx.http, "✅ Auto-Daily enabled here.").await;
            }
            _ => {}
        }
    }
    async fn ready(&self, ctx: Context, ready: Ready) {
        println!("{} is connected!", ready.user.name);
        let ctx_clone = ctx.clone();
        tokio::spawn(async move {
            auto_daily_loop(ctx_clone).await;
        });
    }
}

// --- Background Auto-Daily Loop ---
async fn auto_daily_loop(ctx: Context) {
    loop {
        tokio::time::sleep(Duration::from_secs(60)).await;
        let data = ctx.data.read().await;
        let data = data.get::<ContextKey>().unwrap();
        let mut chans = data.auto_daily_channels.lock().await;

        for (chan_id, last_sent) in chans.iter_mut() {
            if last_sent.elapsed().as_secs() >= 86400 {
                *last_sent = Instant::now();
                let channel_id = ChannelId::new(*chan_id);
                let _ = channel_id.say(&ctx.http, "📅 **Daily Drop**:").await;
                let http_clone = ctx.http.clone();
                tokio::spawn(async move {
                    run_command(&http_clone, channel_id, DAILY_TAG, 1, "realbooru", "image").await;
                });
            }
        }
    }
}

// --- Web Server ---
async fn start_web_server() {
    let app = Router::new().route("/", get(|| async { "ok" }));
    let port = env::var("PORT").unwrap_or_else(|_| "10000".to_string());
    let listener = tokio::net::TcpListener::bind(format!("0.0.0.0:{}", port))
        .await
        .expect("failed to bind PORT");
    println!("Web server listening on 0.0.0.0:{}", port);
    axum::serve(listener, app).await.unwrap();
}

// --- Keep-alive helper: never let the process exit ---
async fn keep_alive_forever() -> ! {
    loop {
        tokio::time::sleep(Duration::from_secs(3600)).await;
    }
}

#[tokio::main]
async fn main() {
    dotenvy::dotenv().ok();

    // 1. Start the web server FIRST so Render sees an open port immediately.
    tokio::spawn(async { start_web_server().await; });
    tokio::time::sleep(Duration::from_millis(500)).await;

    // 2. Read the token — if missing, keep the web server alive instead of panicking.
    let token = match env::var("DISCORD_TOKEN") {
        Ok(t) if !t.trim().is_empty() => t,
        _ => {
            eprintln!("DISCORD_TOKEN not set — keeping web server alive, skipping Discord login.");
            keep_alive_forever().await;
        }
    };

    let intents = GatewayIntents::GUILD_MESSAGES
        | GatewayIntents::DIRECT_MESSAGES
        | GatewayIntents::MESSAGE_CONTENT;

    // 3. Build the client — if it fails, keep the web server alive instead of panicking.
    let mut client = match Client::builder(&token, intents)
        .event_handler(Handler)
        .await
    {
        Ok(c) => c,
        Err(e) => {
            eprintln!("Failed to create Discord client: {:?} — keeping web server alive.", e);
            keep_alive_forever().await;
        }
    };

    // 4. Insert shared state.
    {
        let mut data = client.data.write().await;
        data.insert::<ContextKey>(Arc::new(Data {
            daily_cooldowns: Mutex::new(HashMap::new()),
            auto_daily_channels: Mutex::new(HashMap::new()),
        }));
    }

    // 5. Start the Discord client — if it errors, keep the web server alive.
    if let Err(why) = client.start().await {
        eprintln!("Client error: {:?} — keeping web server alive.", why);
        keep_alive_forever().await;
    }
                            }
