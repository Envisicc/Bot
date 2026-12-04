# Build Stage
FROM rust:1.75-slim as builder
WORKDIR /usr/src/app

# Copy project files
COPY Cargo.toml Cargo.lock* ./
COPY src ./src

# Build the binary
RUN cargo build --release

# Runtime Stage
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y ca-certificates && rm -rf /var/lib/apt/lists/*

# Copy the compiled binary
COPY --from=builder /usr/src/app/target/release/realb_bot /usr/local/bin/realb_bot

# Expose the port Render uses
ENV PORT=10000
EXPOSE 10000

CMD ["realb_bot"]
