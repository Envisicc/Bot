# ---------- Build Stage ----------
FROM rust:latest AS builder
WORKDIR /usr/src/app

# 1. Copy manifest files only
COPY Cargo.toml Cargo.lock* ./

# 2. Create a dummy main so Cargo can compile deps
RUN mkdir -p src && echo "fn main() {}" > src/main.rs

# 3. Build dependencies (this layer is cached)
RUN cargo build --release

# 4. Remove ONLY the dummy binary + its artifacts, keep the dep cache
RUN rm -f target/release/realb_bot \
    && rm -f target/release/deps/realb_bot*

# 5. Copy the real source AND the public folder
COPY src ./src
COPY public ./public

# 6. Force Cargo to notice the source changed, then build
RUN touch src/main.rs && cargo build --release

# ---------- Runtime Stage ----------
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y ca-certificates && rm -rf /var/lib/apt/lists/*

# Set the working directory for the final container
WORKDIR /app

# Copy the compiled binary
COPY --from=builder /usr/src/app/target/release/realb_bot /usr/local/bin/realb_bot

# 👇 THIS IS THE MISSING LINE 👇
# Copy the public folder so Axum's ServeDir can find it
COPY --from=builder /usr/src/app/public ./public

ENV PORT=10000
EXPOSE 10000

CMD ["realb_bot"]
