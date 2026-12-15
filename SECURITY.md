# Security Model

This document describes the security measures implemented in the Go 3D server.

## Authentication

Move requests (`/set`, `/pass`) require a Bearer token in the `Authentication` header:

```
Authentication: Bearer <token>
```

Tokens are issued at player registration (`GET /register/{gameId}/{color}`) and are:
- Random 32-character alphanumeric strings
- Scoped to a specific game and color (cannot be used across games)
- Valid for 24 hours after issuance
- Automatically cleaned up when the game is archived or deleted

Unauthenticated move attempts return HTTP 401 Unauthorized.

## Rate Limiting

The game-creation and player-registration endpoints are rate-limited per client IP
to prevent automated abuse:

- Endpoint: `GET /new/{size}[?komi=k]` — create a new game
- Endpoint: `GET /register/{gameId}/{color}` — register a player

Limit: **10 requests per 60-second sliding window per IP address**.

Requests that exceed this limit receive HTTP 429 Too Many Requests.

The IP address is determined from (in order of preference):
1. `X-Forwarded-For` header (first entry, for reverse-proxy deployments)
2. `X-Real-IP` header
3. Direct connection remote address

Read-only endpoints (`/status`, `/openGames`, `/health`) and move endpoints
(`/set`, `/pass`) are not rate-limited.

## Transport Security

The server itself does not implement TLS. In production, it should be deployed
behind a TLS-terminating reverse proxy (e.g., nginx, Caddy, or a cloud load
balancer) to encrypt traffic in transit.

## Input Validation

- Board size: validated against `MinBoardSize` and `MaxBoardSize` constants
- Game IDs: validated to match the 6-character alphanumeric format
- Color: validated against the allowed color values (`@` for Black, `O` for White)
- Coordinates: validated to be within the board bounds on move submission
- Request path length: capped at 100 characters (HTTP 414 for longer paths)

## DAST

`.github/workflows/dast.yml` builds the Docker image, starts the http4s server and runs an
OWASP ZAP API scan against it from `docs/openapi.json`: weekly, or by hand with
`gh workflow run dast.yml`. It does not run on pull requests. The ZAP report (HTML, JSON and
Markdown) is the run's `zap_scan` artifact, and the findings are kept in one GitHub issue,
"ZAP API scan findings", which the scan comments on when they change and closes when none are
left. Rules ignored as false positives for this API are listed with their reasons in
`.github/workflows/dast-rules.tsv`. The scan runs into the rate limit of `/new` and
`/register`, so some of its requests there are answered 429 instead of reaching the handler.

To run the same scan locally against an image built from the checkout (the spec copy and the
reports land in the checkout; ZAP runs as uid 1000 and needs write access to it):

```
docker build -t go-3-dast .
docker run -d --name go3-server -p 6030:6030 --entrypoint bin/go-server go-3-dast \
  --port 6030 --save-dir saves
jq '.openapi = "3.0.3"' docs/openapi.json > openapi-3.0.json
docker run --rm -v "$PWD:/zap/wrk:rw" --network=host ghcr.io/zaproxy/zaproxy:stable \
  zap-api-scan.py -t openapi-3.0.json -f openapi -c .github/workflows/dast-rules.tsv \
  -r report_html.html -J report_json.json
docker stop go3-server
```

## Known Limitations

- No support for user accounts or persistent identity across sessions
- Move endpoints use GET (not POST/PUT) for client simplicity; this is a
  deliberate design trade-off and not a security issue given token auth
