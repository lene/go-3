# Security Model

This document describes the security measures implemented in the Go 3D server.

## Authentication

Move requests (`/set`, `/pass`) require a Bearer token in the `Authentication` header:

```
Authentication: Bearer <token>
```

Tokens are issued at player registration (`GET /register/{gameId}/{color}`) and are:
- Random 10-character base-62 strings from a `SecureRandom` (`IdGenerator`)
- Scoped to a specific game and color (cannot be used across games)
- On the http4s server: held in memory, valid for 24 hours after registration (`Tokens`) and
  removed when the game is archived or deleted
- On AWS Lambda: stored only as their SHA-256 hash, with the player in DynamoDB, and expiring
  with the game: 30 days after its last write while it is played
  (`DynamoDBGameStore.InactiveRetentionSeconds`), 7 days after it ends
  (`GameService.RetentionSeconds`)

A move without a token, with another method than `Bearer`, with `Bearer` and no token or with a
token not registered in the game returns HTTP 401 Unauthorized, without details. A status request
with such a header shows the board without the player's moves on the http4s server and returns
401 on Lambda.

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

The only inputs are the path segments, the `komi` query parameter of `/new/{size}` and the
`Authentication`, `X-Forwarded-For` and `X-Real-IP` headers; no endpoint reads a request body.
Both servers validate them the same way, the http4s server with the extractors of
`GoHttpService` and the Lambda with those of `LambdaHandler`, after URL-decoding each segment:

- Game id: exactly 6 base-62 characters (`IdGenerator.isValidId`); anything else matches no
  route and returns 404, a valid but unknown id returns 404
- Color: the first character of the segment must be `@` (Black) or `O` (White); the other
  characters are ignored, and the other stone characters ` ` and `·` return 400. An empty color
  segment (`/register/{gameId}/`) still makes the http4s server answer 500: the fix is in its
  route extractor `ColorVar`, which another change is editing
- Coordinates and move count: decimal `Int`s, else 404; a coordinate outside `1..size` is an
  illegal move (400), a move count is clamped to the moves played
- Board size: between `MinBoardSize` and `MaxBoardSize` and odd (`Goban.checkSize`, 400)
- Komi: a plain decimal number, a half-integer within the bound for the board size, given once
  (`KomiQuery`, `Komi.parse`); anything else returns 400 without echoing the text
- `Authentication`: `Bearer <token>`, looked up in the game (see above), else 401
- `X-Forwarded-For`, `X-Real-IP`: only the key of the rate limiter; like every header, echoed
  only in the http4s debug object (see below)
- Request path length: no route matches a path with a long segment; past the routes, the
  http4s handlers reject a path of more than 100 characters with HTTP 414

A malformed percent escape in a path matches no route and returns 404. `TestHostileInput`
(http4s) and `TestLambdaHostileInput` send hostile values (quotes, backslashes, `\u0000`, JSON
fragments such as `{"injected":1}`, `</script>`, CR/LF, `../`, 10000 characters, their
percent-encoded forms, and numbers that are no `Int` or no coordinate) in every path parameter of
every path of `docs/openapi.json`, in the komi and in the headers. Each answers with a 4xx, never
a 5xx, and in a path parameter with a status the spec documents for the path; only a status
request with a bad `Authentication` header on http4s and a new game with odd client-address
headers get their normal answer. The one exception is the empty color segment above.

### JSON injection

Every response body is built by the circe encoders of `Jsonify.scala`, and every error message by
circe too (the http4s `BaseHandler` sends it as a JSON string, the Lambda's `errorResponse` with
`Json.fromString`); no JSON is assembled from strings. circe escapes quotes, backslashes and
control characters, so an input can end up in a response only as the content of a JSON string,
never as a key or a value of its own. The inputs that are echoed at all are the validated game id
and color, the Lambda's "Not found" path, and on the http4s server the request's headers, query
and path in the `debug` object of the `/d` endpoints with a bearer token. Every response that
carries an input is `application/json`, so a `</script>` in one is text, not markup; a client
that puts response text into HTML must escape it there. The server parses no JSON from requests:
it reads JSON only from its own save files and archives.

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

## Container

The Docker image runs the server as the unprivileged user `go-3d`. CI (`test-docker-read-only`)
starts it with a read-only root file system (`--read-only`), `/tmp` on a tmpfs and the save
directory on a volume, and checks that it serves, creates a game and saves a move. The
`container-scan` job (Trivy) scans the image for vulnerable packages and libraries and takes the
place of a separate checksec run.
