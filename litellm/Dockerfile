FROM golang:1.23-alpine AS builder

WORKDIR /src
COPY go.mod main.go ./
RUN go mod tidy && CGO_ENABLED=0 go build -ldflags="-s -w" -o /llm-proxy .

FROM alpine:3.21

RUN apk add --no-cache ca-certificates \
    && adduser -D -u 1000 appuser \
    && mkdir -p /app /data \
    && chown -R appuser:appuser /app /data

COPY --from=builder /llm-proxy /usr/local/bin/llm-proxy

USER appuser
EXPOSE 4000

CMD ["/usr/local/bin/llm-proxy"]
