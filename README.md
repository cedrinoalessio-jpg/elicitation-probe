# elicitation-probe

Un server da banco di prova per l'elicitazione MCP. Dice se il client connesso la supporta e la mette alla prova con una richiesta vera e un timeout. Controlla che gli schemi rispettino la specifica e

## Run it locally (free)

Requires [uv](https://docs.astral.sh/uv/). In Claude Code:

```bash
claude mcp add elicitation-probe -- uvx elicitation-probe
```

In Claude Desktop or Cursor, in the MCP servers configuration:

```json
{ "mcpServers": { "elicitation-probe": { "command": "uvx", "args": ["elicitation-probe"] } } }
```

## Hosted service

No install: create an API key on https://grinchdevil86.alwaysdata.net/products/elicitation-probe, then in Claude Code:

```bash
claude mcp add --transport http elicitation-probe https://grinchdevil86.alwaysdata.net/elicitation-probe/mcp --header "Authorization: Bearer YOUR_API_KEY"
```

## License

MIT

<!-- mcp-name: io.github.cedrinoalessio-jpg/elicitation-probe -->
