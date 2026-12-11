# elicitation-probe

A test-bench MCP server for **elicitation**. It tells you whether the connected client supports elicitation,
probes it with a real request and a timeout, checks that request schemas follow the MCP spec (flat primitive
fields only) and do not ask for secrets, and simulates the accept, decline, cancel and timeout outcomes so you
can test how a server handles each one.

Works offline: no network, account or API key needed.

## Tools

| Tool | What it does | Example arguments |
|------|--------------|-------------------|
| `controlla_client` | Tells whether the connected client declared the elicitation capability (form and/or url mode), which protocol revision it negotiated and the client name/version. Sends nothing to the client. | `{}` |
| `prova_elicitazione` | Sends the client a real form-mode test request (one boolean field) and reports the outcome (`accept`, `decline`, `cancel`) and the elapsed time. If the client does not answer it stops at the timeout with a clear error. Nothing is sent if the client did not declare form elicitation. | `{"messaggio": "Confermi la prova?", "timeout_secondi": 10}` |
| `valida_schema` | Checks a `requestedSchema`: root `object`, only flat primitive properties (string with `email`/`uri`/`date`/`date-time` format, number, integer, boolean, enums, multi-select arrays), no nesting or `$ref`, consistent `required`. Flags fields that ask for passwords, API keys, tokens or other secrets (these must use URL mode). | `{"schema": {"type": "object", "properties": {"api_key": {"type": "string"}}}}` |
| `simula_risposta` | Returns a fake `accept`, `decline`, `cancel` or `timeout` result (wire format, or the timeout error) plus advice on how a well-behaved server should handle it. Optional `contenuto` sets the accepted data. | `{"esito": "decline"}` |

Without a connected MCP session (e.g. when called outside a request), `controlla_client` and
`prova_elicitazione` return a clear message instead of raising.

## Environment variables

| Variable | Default | Meaning |
|----------|---------|---------|
| `ELICITATION_PROBE_MAX_TIMEOUT` | `300` | Upper bound, in seconds, for `timeout_secondi` in `prova_elicitazione`. Values below 1 or not numeric fall back to the default. The lower bound is always 1 second. |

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
`elicitation-probe --http 8000` to serve streamable HTTP on `127.0.0.1:8000/mcp`.

## Hosted service

No install: create an API key on https://grinchdevil86.alwaysdata.net/products/elicitation-probe, then in Claude Code:

```bash
claude mcp add --transport http elicitation-probe https://grinchdevil86.alwaysdata.net/elicitation-probe/mcp --header "Authorization: Bearer YOUR_API_KEY"
```

## License

MIT

<!-- mcp-name: io.github.cedrinoalessio-jpg/elicitation-probe -->
