use axum::{
    routing::{get, post},
    Router, Json,
    extract::Multipart,
    http::StatusCode,
    response::Html,
    http::HeaderMap,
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

// ... [KEEP ALL YOUR EXISTING CONSTANTS, REGEXES, CACHES, SCRAPERS, AND BOT LOGIC HERE] ...
// To save space in this message, I am assuming you have the previous Rust code. 
// Just paste the API handlers and new main() below into your existing file.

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

async fn serve_dashboard() -> Html<&'static str> {
    Html(include_str!("../public/index.html"))
}

async fn get_code(headers: HeaderMap) -> Result<Json<serde_json::Value>, StatusCode> {
    if !check_auth(&headers) { return Err(StatusCode::UNAUTHORIZED); }

    let token = env::var("GITHUB_TOKEN").unwrap_or_default();
    let repo = env::var("GITHUB_REPO").unwrap_or_default();
    let url = format!("https://api.github.com/repos/{}/contents/src/main.rs", repo);
    
    let res = HTTP.get(&url)
        .header("User-Agent", "Rust-Bot-Dashboard")
        .header("Authorization", format!("Bearer {}", token))
        .send().await.map_err(|_| StatusCode::INTERNAL_SERVER_ERROR)?;
        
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

    let res = HTTP.get(&url)
        .header("User-Agent", "Rust-Bot-Dashboard")
        .header("Authorization", format!("Bearer {}", token))
        .send().await.map_err(|_| StatusCode::INTERNAL_SERVER_ERROR)?;
    let json: serde_json::Value = res.json().await.map_err(|_| StatusCode::INTERNAL_SERVER_ERROR)?;
    let sha = json["sha"].as_str().unwrap_or("");

    let encoded = general_purpose::STANDARD.encode(payload.code.as_bytes());
    let body = serde_json::json!({
        "message": "🤖 Auto-update via Web Dashboard",
        "content": encoded,
        "sha": sha
    });

    let res = HTTP.put(&url)
        .header("User-Agent", "Rust-Bot-Dashboard")
        .header("Authorization", format!("Bearer {}", token))
        .json(&body)
        .send().await.map_err(|_| StatusCode::INTERNAL_SERVER_ERROR)?;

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
        } 
        else if name == "pfp" {
            let data = field.bytes().await.unwrap_or_default();
            let encoded = general_purpose::STANDARD.encode(data);
            let data_uri = format!("data:image/png;base64,{}", encoded);
            let body = serde_json::json!({ "avatar": data_uri });
            let _ = HTTP.patch(url).header("Authorization", format!("Bot {}", token)).json(&body).send().await;
        }
    }

    Ok(Json(serde_json::json!({ "status": "success" })))
}

// ---------------------------------------------------------------------------
// MAIN & ROUTER
// ---------------------------------------------------------------------------

async fn start_web_server() {
    let app = Router::new()
        .route("/", get(serve_dashboard))
        .route("/api/code", get(get_code).post(push_code))
        .route("/api/profile", post(update_profile));

    let port = env::var("PORT").unwrap_or_else(|_| "10000".to_string());
    let listener = tokio::net::TcpListener::bind(format!("0.0.0.0:{}", port))
        .await.expect("failed to bind PORT");
    println!("Web Dashboard listening on 0.0.0.0:{}", port);
    axum::serve(listener, app).await.unwrap();
}

// ... [Keep your `#[tokio::main] async fn main()` exactly as it was] ...
