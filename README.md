# elicitation-probe

A test-bench MCP server for **elicitation**. It tells you whether the connected client supports elicitation
and how elicitation travels on the protocol revision it negotiated, probes it with a real request and a
timeout, checks that request schemas follow the MCP spec (flat primitive fields only) and do not ask for
secrets, and simulates the accept, decline, cancel and timeout outcomes so you can test how a server handles
each one.

Works offline: no network, account or API key needed.

## How elicitation travels

- **Protocol revisions up to 2025-11-25** (initialize handshake): the server sends the client an
  `elicitation/create` request and waits for the answer (`modalita_elicitazione: "richiesta dal server"`).
- **Protocol revision 2026-07-28**: the server cannot send requests to the client. The tool returns an
  `InputRequiredResult` carrying the question; the client asks the user and retries the tool call with the
  answer (`modalita_elicitazione: "InputRequiredResult (2026-07-28)"`). A client that hangs here does not
  handle `InputRequiredResult`. `prova_elicitazione` exercises both paths.

## Tools

| Tool | What it does | Example arguments |
|------|--------------|-------------------|
| `controlla_client` | Tells whether the connected client declared the elicitation capability (form and/or url mode), which protocol revision it negotiated, how elicitation travels on it (`modalita_elicitazione`) and the client name/version. Sends nothing to the client. | `{}` |
| `prova_elicitazione` | Sends the client a real form-mode test request (one boolean field) and reports the outcome (`accept`, `decline`, `cancel`), the elapsed time and, on failure, the error kind (`tipo_errore`: MCP error from the client with its code, connection closed, malformed answer, no channel to the client, timeout). The user always sees the message prefixed with the fixed label `[elicitation-probe TEST] `, with at most one line break in a row and at most 5 lines; a best-effort filter refuses suspicious messages (see *Anti-phishing* below). `messaggio` is at most 1000 characters. An accepted answer whose content does not match the one-boolean schema is reported with `tipo_errore: "contenuto_non_conforme"`. `timeout_secondi` is clamped between 1 and the maximum (`ELICITATION_PROBE_MAX_TIMEOUT`); NaN or infinite values fall back to min(10, maximum) with a warning in `avvisi`. On 2026-07-28 the server cannot wait for the client, so an answer that arrives after the timeout is reported as `timeout` (`tipo_errore: "timeout"`); the timeout and the warnings of the first call travel in the sealed `request_state`, so the retried call uses that timeout (not its own `timeout_secondi`) and the final result repeats those warnings. If the client answers `cancel` in less than 1 second, `avvisi` gets a warning that this is too fast for a person: the client most likely cancelled on its own without showing the form (for example a non-interactive client such as `claude -p`, which cancels every elicitation unless an `Elicitation` hook answers it); run the test in an interactive session to see the form. The outcome itself is not changed. Nothing is sent if the client did not declare form elicitation. | `{"messaggio": "Confermi la prova?", "timeout_secondi": 10}` |
| `valida_schema` | Checks a `requestedSchema`: root `object`, only flat primitive properties (string with `email`/`uri`/`date`/`date-time` format, number, integer, boolean, `enum`/`oneOf` single-select, multi-select arrays), no nesting, `$ref` or `anyOf`, well-typed keywords, consistent `required`. Any JSON object gets a report instead of an error (an argument of the wrong type, e.g. a string instead of an object, is rejected by the MCP SDK before the tool runs). Each problem is reported once: when the tool's own checks already flag a field, the generic JSON Schema error for the same field is not repeated. Fields asking for passwords, API keys, tokens or other secrets (whole-word match, so `max_tokens` or `secretary` are not flagged) make the schema **strongly discouraged** (`sconsigliato: true`, warning in `avvisi`): secrets must use URL mode. Doubtful matches are reported as warnings only. Follows the spec types of the MCP SDK: `oneOf` and `items.anyOf` options need both `const` and `title`; `properties` may be empty; root `title`/`description` are only warnings (not part of `requestedSchema`); `minLength > maxLength`, `minimum > maximum`, `minItems > maxItems` and defaults outside the allowed values are problems. To stay fast on any input it examines only the first 300 characters of each property's name, title and description, the first 200 properties and 10 nesting levels; schemas with more than 200 properties or over 256 KB of JSON are meta-validated (JSON Schema `check_schema`) on a reduced copy (first 200 entries of each object and list). When something is left out the report says so and `completo` is `false`. | `{"schema": {"type": "object", "properties": {"api_key": {"type": "string"}}}}` |
| `simula_risposta` | Returns a fake `accept`, `decline`, `cancel` or `timeout` result plus advice on how a well-behaved server should handle it. For `accept`, optional `contenuto` sets the data and must be `ElicitResult`-compliant (flat object of strings, numbers, booleans, null or lists of strings), otherwise the tool lists what is wrong. The timeout explains that `-32001` is an internal code of the server's own SDK, not something the client sends. | `{"esito": "decline"}` |

Without a connected MCP session (e.g. when called outside a request), `controlla_client` and
`prova_elicitazione` return a clear message instead of raising.

### Anti-phishing in `prova_elicitazione`

The test message is chosen by the model, but the user sees it as a request coming from this server. The
real protection is the label: the message is **always** shown with the fixed prefix
`[elicitation-probe TEST] ` (returned as `messaggio_mostrato`). Line breaks are reduced (at most one in a
row, at most 5 lines) so the label stays visible.

On top of that, a **best-effort** filter refuses messages that look like phishing. It checks the whole
NFKC-normalized text and refuses:

- invisible formatting, direction or control characters (Unicode category Cf such as U+202E or U+2066,
  control characters other than a line break, line/paragraph separators), which can change how the text
  is displayed;
- links and addresses: any `scheme://` (also written with look-alike colons and slashes, or a backslash),
  `mailto:`/`javascript:`-style schemes, `www.`, bare domain names such as `example.com`, IPv4 addresses;
- words that mix Latin letters with Cyrillic or Greek ones;
- requests for passwords, codes, PINs, keys, tokens or other secrets.

The filter is not a guarantee: some deceptive text can get through, and some harmless text (e.g. `file.txt`)
is refused. A refused message returns `tipo_errore: "messaggio_rifiutato"` with a clear error, and no request
is sent.

## Environment variables

| Variable | Default | Meaning |
|----------|---------|---------|
| `ELICITATION_PROBE_MAX_TIMEOUT` | `300` | Upper bound, in seconds, for `timeout_secondi` in `prova_elicitazione`. At most `590`: the MCP SDK expires the sealed request state after 600 s, so higher values are capped to 590 with a warning in the result. Values below 1, not numeric or not finite fall back to the default (300). The lower bound is always 1 second. |
| `ELICITATION_PROBE_ALLOWED_HOSTS` | empty | Only for `--http`. Comma-separated extra hosts accepted in the `Host`/`Origin` headers. An entry without a port (`mcp.example.com`) accepts both `mcp.example.com` and `mcp.example.com:<any port>`; an entry with a port (`mcp.example.com:8443`) accepts only that port. Do not write the default ports: with `mcp.example.com:443` a browser sends `Host: mcp.example.com` and `Origin: https://mcp.example.com` without the port, and those requests are rejected; write `mcp.example.com` (a warning is logged at startup for `:443` and `:80`). `https://` and `http://` origins are derived automatically: write hosts **without** a scheme (entries containing `://` are ignored with a warning in the log at startup). IPv6 addresses must be written in square brackets, e.g. `[2001:db8::1]` or `[2001:db8::1]:8443` (unbracketed ones are ignored with a warning). Empty means local only (`127.0.0.1`, `localhost`, `[::1]`). The server binds to `127.0.0.1` with DNS rebinding protection on, so behind a reverse proxy with a public domain you must list that domain here or requests are rejected. |
| `ELICITATION_PROBE_STATE_KEY` | empty | Only for your own HTTP deployment (`--http`) on protocol 2026-07-28. Secret key (at least 32 bytes, e.g. 64 hex characters from `python -c "import secrets; print(secrets.token_hex(32))"`) used by the MCP SDK (`RequestStateSecurity`) to seal `request_state`. Set the same value in every process so a retried call can land on any of them. Several comma-separated keys form a rotation ring: the first seals, all of them open. Empty means a per-process key generated at startup: fine for stdio, but then **your own HTTP deployment must run in a single process** (one worker), otherwise a retry reaching another process is rejected. A key shorter than 32 bytes is ignored with an error in the log. |

## Run it locally (free)

Requires [uv](https://docs.astral.sh/uv/). In Claude Code:

```bash
claude mcp add elicitation-probe -- uvx elicitation-probe
```

In Claude Desktop or Cursor, in the MCP servers configuration:

```json
{ "mcpServers": { "elicitation-probe": { "command": "uvx", "args": ["elicitation-probe"] } } }
```

You can also install it with `pip install elicitation-probe` and run `elicitation-probe` (stdio), or
`elicitation-probe --http 8000` to serve streamable HTTP on `127.0.0.1:8000/mcp`, on your own machine or
behind your own reverse proxy:

```bash
ELICITATION_PROBE_ALLOWED_HOSTS=mcp.example.com ELICITATION_PROBE_MAX_TIMEOUT=30 elicitation-probe --http 8000
```

## License

MIT

<!-- mcp-name: io.github.cedrinoalessio-jpg/elicitation-probe -->
