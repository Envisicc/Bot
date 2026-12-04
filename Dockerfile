# Build Stage
FROM rust:latest AS builder
WORKDIR /usr/src/app

# 1. Copy just the Cargo files
COPY Cargo.toml Cargo.lock* ./

# 2. Create a dummy main.rs so Cargo downloads and compiles all dependencies
RUN mkdir src && echo "fn main() {}" > src/main.rs

# 3. Build the dependencies (This layer gets cached by Docker)
RUN cargo build --release

# 4. Delete the dummy build so Cargo forces a rebuild of your actual code later
RUN rm -rf src target/release/deps/realb_bot*

# 5. Now copy your actual code
COPY src ./src

# 6. Build the real bot (it will only compile your code, not the deps)
RUN cargo build --release

# Runtime Stage
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y ca-certificates && rm -rf /var/lib/apt/lists/*

# Copy the compiled binary
COPY --from=builder /usr/src/app/target/release/realb_bot /usr/local/bin/realb_bot

ENV PORT=10000
EXPOSE 10000

CMD ["realb_bot"]
