"""Server MCP elicitation-probe (SDK ufficiale mcp 2.x: MCPServer e' il vecchio FastMCP)."""
from mcp.server.mcpserver import MCPServer

from . import pro

app = MCPServer("elicitation-probe")


@app.tool()
def esempio_eco(testo: str) -> str:
    """Restituisce il testo ricevuto. Da sostituire con gli strumenti della scheda."""
    return testo


pro.registra(app)


def main(argv: list[str] | None = None) -> None:
    """Senza argomenti: stdio (client sullo stesso PC). Con --http PORTA: HTTP su 127.0.0.1, dietro la cassa."""
    import argparse
    ap = argparse.ArgumentParser(prog="elicitation-probe")
    ap.add_argument("--http", type=int, metavar="PORTA", help="serve via HTTP su 127.0.0.1:PORTA/mcp")
    a = ap.parse_args(argv)
    if a.http is None:
        app.run()
    else:
        from . import correzione_proactor
        correzione_proactor.applica()   # Windows + Python 3.12: un 10054 bloccava lo spegnimento
        app.run("streamable-http", host="127.0.0.1", port=a.http, streamable_http_path="/mcp")
