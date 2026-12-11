"""Server MCP elicitation-probe (SDK ufficiale mcp 2.x: MCPServer e' il vecchio FastMCP).

Banco di prova per l'elicitazione MCP: controlla se il client la supporta, la prova davvero con un timeout,
valida gli schemi di richiesta e simula gli esiti accept / decline / cancel / timeout."""
from __future__ import annotations

import asyncio
import os
import re
import time
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from mcp.server.mcpserver import Context, MCPServer

from . import pro

app = MCPServer("elicitation-probe")

TIMEOUT_MIN = 1.0
TIMEOUT_MAX_DEFAULT = 300.0

# Schema della richiesta di prova: un solo campo booleano, valido per la specifica.
SCHEMA_PROVA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "conferma": {
            "type": "boolean",
            "title": "Confirm",
            "description": "Tick to confirm the elicitation test.",
            "default": True,
        }
    },
    "required": ["conferma"],
}

# Nomi/titoli/descrizioni che fanno pensare a un segreto. La specifica vieta di chiederli in modalita' form.
_SENSIBILI = [
    ("password", re.compile(r"pass(word|wd|phrase|code)?\b|\bpwd\b|parola[\s_-]?d[' ]?ordine", re.I)),
    ("api key", re.compile(r"api[\s_-]?key|apikey|chiave[\s_-]?api", re.I)),
    ("token", re.compile(r"token|bearer|\bjwt\b", re.I)),
    ("secret", re.compile(r"secret|segreto", re.I)),
    ("private key", re.compile(r"private[\s_-]?key|chiave[\s_-]?privata|\bssh[\s_-]?key", re.I)),
    ("credential", re.compile(r"credential|credenzial", re.I)),
    ("access key", re.compile(r"access[\s_-]?key|client[\s_-]?secret", re.I)),
    ("one-time code", re.compile(r"\botp\b|\b2fa\b|\bmfa\b|\btotp\b", re.I)),
    ("PIN", re.compile(r"\bpin\b|pin[\s_-]?code", re.I)),
    ("payment card", re.compile(r"credit[\s_-]?card|card[\s_-]?number|\bcvv\b|\bcvc\b|\biban\b", re.I)),
    ("national ID", re.compile(r"\bssn\b|social[\s_-]?security|codice[\s_-]?fiscale", re.I)),
]

_FORMATI_STRINGA = {"email", "uri", "date", "date-time"}
_CHIAVI_STRINGA = {"type", "title", "description", "minLength", "maxLength", "format", "default",
                   "enum", "enumNames", "oneOf"}
_CHIAVI_NUMERO = {"type", "title", "description", "minimum", "maximum", "default"}
_CHIAVI_BOOLEANO = {"type", "title", "description", "default"}
_CHIAVI_ARRAY = {"type", "title", "description", "minItems", "maxItems", "items", "default"}
_CHIAVI_RADICE = {"$schema", "type", "properties", "required", "title", "description"}


def _timeout_massimo() -> float:
    """Tetto del timeout, da ELICITATION_PROBE_MAX_TIMEOUT (secondi). Valori non validi: 300."""
    grezzo = os.environ.get("ELICITATION_PROBE_MAX_TIMEOUT", "").strip()
    try:
        valore = float(grezzo) if grezzo else TIMEOUT_MAX_DEFAULT
    except ValueError:
        return TIMEOUT_MAX_DEFAULT
    return valore if valore >= TIMEOUT_MIN else TIMEOUT_MAX_DEFAULT


def _sessione(ctx: Any) -> Any | None:
    """La sessione del client, o None se lo strumento gira fuori da una richiesta MCP."""
    if ctx is None:
        return None
    try:
        return ctx.session
    except (ValueError, AttributeError):
        return None


def _modi_elicitazione(capacita: Any) -> dict[str, bool]:
    """Quali modi di elicitazione il client ha dichiarato. `elicitation: {}` vuol dire form (retrocompatibilita')."""
    elic = getattr(capacita, "elicitation", None) if capacita is not None else None
    if elic is None:
        return {"dichiarata": False, "form": False, "url": False}
    form = getattr(elic, "form", None) is not None
    url = getattr(elic, "url", None) is not None
    if not form and not url:
        form = True
    return {"dichiarata": True, "form": form, "url": url}


@app.tool()
def controlla_client(ctx: Context) -> dict[str, Any]:
    """Tell whether the connected client declared elicitation support (form and/or url mode)
    and which MCP protocol revision it negotiated. Sends nothing to the client."""
    sessione = _sessione(ctx)
    if sessione is None:
        return {
            "connesso": False,
            "elicitazione": False,
            "form": False,
            "url": False,
            "revisione_protocollo": None,
            "client": None,
            "messaggio": "No MCP session available: run this tool from a connected MCP client.",
        }
    capacita = getattr(sessione, "client_capabilities", None)
    modi = _modi_elicitazione(capacita)
    revisione = getattr(sessione, "protocol_version", None) or getattr(ctx, "protocol_version", None)
    parametri = getattr(sessione, "client_params", None)
    info = getattr(parametri, "client_info", None) if parametri is not None else None
    client = {"nome": info.name, "versione": info.version} if info is not None else None

    if not modi["dichiarata"]:
        messaggio = "The client did not declare the elicitation capability: servers must not send elicitation requests."
    else:
        attivi = [m for m in ("form", "url") if modi[m]]
        messaggio = f"The client supports elicitation in mode(s): {', '.join(attivi)}."
    return {
        "connesso": True,
        "elicitazione": modi["dichiarata"],
        "form": modi["form"],
        "url": modi["url"],
        "revisione_protocollo": revisione,
        "client": client,
        "messaggio": messaggio,
    }


@app.tool()
async def prova_elicitazione(
    ctx: Context,
    messaggio: str = "Confermi la prova?",
    timeout_secondi: float = 10,
) -> dict[str, Any]:
    """Send a real form-mode test elicitation (one boolean field) to the connected client and report
    the outcome (accept, decline, cancel) and the elapsed time. If the client does not answer within
    `timeout_secondi` (clamped between 1 and ELICITATION_PROBE_MAX_TIMEOUT, default 300) the probe stops
    with a clear timeout error. Nothing is sent if the client did not declare form elicitation."""
    timeout = min(max(float(timeout_secondi), TIMEOUT_MIN), _timeout_massimo())
    base: dict[str, Any] = {"messaggio": messaggio, "timeout_secondi": timeout, "inviata": False,
                            "esito": None, "contenuto": None, "secondi": None, "errore": None}

    sessione = _sessione(ctx)
    if sessione is None:
        base["errore"] = "No MCP session available: run this tool from a connected MCP client."
        return base
    if not messaggio.strip():
        base["errore"] = "The message is empty: write the question to show to the user."
        return base
    modi = _modi_elicitazione(getattr(sessione, "client_capabilities", None))
    if not modi["form"]:
        base["errore"] = ("The client did not declare form-mode elicitation, so no request was sent "
                          "(the spec forbids it). Run controlla_client for details.")
        return base
    if getattr(sessione, "can_send_request", True) is False:
        base["errore"] = ("This connection cannot carry server-initiated requests right now "
                          "(e.g. stateless HTTP): the elicitation could not be sent.")
        return base

    base["inviata"] = True
    inizio = time.monotonic()
    try:
        async with asyncio.timeout(timeout):
            risultato = await sessione.elicit_form(
                message=messaggio,
                requested_schema=SCHEMA_PROVA,
                related_request_id=getattr(ctx, "request_id", None),
            )
    except TimeoutError:
        base["secondi"] = round(time.monotonic() - inizio, 3)
        base["esito"] = "timeout"
        base["errore"] = (f"The client did not answer within {timeout:g} s: the probe stopped. "
                          "The client may be waiting for the user or may ignore elicitation requests.")
        return base
    except Exception as exc:  # il client puo' rispondere con un errore JSON-RPC
        base["secondi"] = round(time.monotonic() - inizio, 3)
        base["esito"] = "errore"
        base["errore"] = f"The client answered with an error: {exc}"
        return base

    base["secondi"] = round(time.monotonic() - inizio, 3)
    base["esito"] = getattr(risultato, "action", None)
    base["contenuto"] = getattr(risultato, "content", None)
    if base["esito"] == "accept":
        try:
            Draft202012Validator(SCHEMA_PROVA).validate(base["contenuto"] or {})
        except Exception as exc:
            base["errore"] = f"The client accepted but the content does not match the schema: {exc}"
    return base


def _campi_sensibili(nome: str, prop: Any) -> list[str]:
    testi = [nome]
    if isinstance(prop, dict):
        testi += [str(prop.get("title", "")), str(prop.get("description", ""))]
    trovati = []
    for etichetta, regex in _SENSIBILI:
        if any(regex.search(t) for t in testi):
            trovati.append(etichetta)
    return trovati


def _controlla_enum_oneof(nome: str, prop: dict, problemi: list[str]) -> None:
    if "enum" in prop:
        valori = prop["enum"]
        if not isinstance(valori, list) or not valori or not all(isinstance(v, str) for v in valori):
            problemi.append(f"'{nome}': enum must be a non-empty list of strings.")
        nomi = prop.get("enumNames")
        if nomi is not None and (not isinstance(nomi, list) or len(nomi) != len(valori or [])):
            problemi.append(f"'{nome}': enumNames must have the same length as enum.")
    if "oneOf" in prop:
        opzioni = prop["oneOf"]
        if not isinstance(opzioni, list) or not opzioni or not all(
            isinstance(o, dict) and isinstance(o.get("const"), str) for o in opzioni
        ):
            problemi.append(f"'{nome}': oneOf must be a non-empty list of {{const, title}} string options.")


def _controlla_proprieta(nome: str, prop: Any, problemi: list[str], avvisi: list[str]) -> None:
    if not isinstance(prop, dict):
        problemi.append(f"'{nome}': the property definition must be an object.")
        return
    if "$ref" in prop:
        problemi.append(f"'{nome}': $ref is not allowed, properties must be inline primitives.")
        return
    tipo = prop.get("type")
    if isinstance(tipo, list):
        problemi.append(f"'{nome}': type must be a single primitive, not a list {tipo}.")
        return
    if tipo == "string":
        ammesse = _CHIAVI_STRINGA
        fmt = prop.get("format")
        if fmt is not None and fmt not in _FORMATI_STRINGA:
            problemi.append(f"'{nome}': format '{fmt}' not allowed (use one of {sorted(_FORMATI_STRINGA)}).")
        _controlla_enum_oneof(nome, prop, problemi)
    elif tipo in ("number", "integer"):
        ammesse = _CHIAVI_NUMERO
    elif tipo == "boolean":
        ammesse = _CHIAVI_BOOLEANO
    elif tipo == "array":
        ammesse = _CHIAVI_ARRAY
        items = prop.get("items")
        ok = isinstance(items, dict) and (
            (items.get("type") == "string" and isinstance(items.get("enum"), list) and items["enum"])
            or (isinstance(items.get("anyOf"), list) and items["anyOf"]
                and all(isinstance(o, dict) and isinstance(o.get("const"), str) for o in items["anyOf"]))
        )
        if not ok:
            problemi.append(f"'{nome}': arrays are only allowed as multi-select: items must be "
                            "{type: string, enum: [...]} or {anyOf: [{const, title}, ...]}.")
    elif tipo in ("object", "null"):
        problemi.append(f"'{nome}': type '{tipo}' is not allowed, the schema must be flat (string, number, "
                        "integer, boolean or enum).")
        return
    elif tipo is None:
        problemi.append(f"'{nome}': missing 'type'.")
        return
    else:
        problemi.append(f"'{nome}': unknown type '{tipo}'.")
        return
    extra = sorted(set(prop) - ammesse)
    if extra:
        avvisi.append(f"'{nome}': keywords {extra} are not part of the elicitation spec and clients may ignore them.")


@app.tool()
def valida_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Check a form-mode elicitation `requestedSchema` against the MCP spec: root must be an object
    whose properties are flat primitives (string with optional email/uri/date/date-time format, number,
    integer, boolean, single-select enum, multi-select enum array); no nesting or $ref. Also flags fields
    that ask for passwords, API keys, tokens or other secrets, which must use URL mode instead."""
    problemi: list[str] = []
    avvisi: list[str] = []
    sensibili: list[dict[str, Any]] = []

    if not isinstance(schema, dict):
        return {"valido": False, "problemi": ["The schema must be a JSON object."], "avvisi": [],
                "campi_sensibili": [], "messaggio": "Invalid schema."}
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        problemi.append(f"Not a valid JSON Schema: {exc.message}")

    if schema.get("type") != "object":
        problemi.append("The root 'type' must be 'object'.")
    extra = sorted(set(schema) - _CHIAVI_RADICE)
    if extra:
        avvisi.append(f"Root keywords {extra} are not part of the elicitation spec.")
    proprieta = schema.get("properties")
    if not isinstance(proprieta, dict) or not proprieta:
        problemi.append("'properties' must be a non-empty object.")
        proprieta = {}
    for nome, prop in proprieta.items():
        _controlla_proprieta(nome, prop, problemi, avvisi)
        tipi = _campi_sensibili(nome, prop)
        if tipi:
            sensibili.append({"campo": nome, "sembra": tipi})
    richiesti = schema.get("required", [])
    if not isinstance(richiesti, list) or not all(isinstance(r, str) for r in richiesti):
        problemi.append("'required' must be a list of property names.")
    else:
        for r in richiesti:
            if r not in proprieta:
                problemi.append(f"'required' lists '{r}', which is not in properties.")

    for s in sensibili:
        problemi.append(f"'{s['campo']}' seems to ask for a secret ({', '.join(s['sembra'])}): servers must not "
                        "request sensitive information in form mode, use URL-mode elicitation instead.")
    valido = not problemi
    if valido:
        messaggio = "The schema is a valid flat elicitation schema and asks for no secrets."
    else:
        messaggio = f"The schema has {len(problemi)} problem(s)."
    return {"valido": valido, "problemi": problemi, "avvisi": avvisi,
            "campi_sensibili": sensibili, "messaggio": messaggio}


_ESITI = ("accept", "decline", "cancel", "timeout")


@app.tool()
def simula_risposta(esito: str, contenuto: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return a fake elicitation outcome to test how a server handles each case.
    `esito` is one of: accept, decline, cancel, timeout. For accept, `contenuto` is the submitted data
    (default: {"conferma": true}). Returns the wire-format result (or the timeout error) plus advice
    on how a well-behaved server should handle it."""
    scelta = (esito or "").strip().lower()
    if scelta not in _ESITI:
        return {"esito": scelta or None, "risultato": None, "errore": None,
                "messaggio": f"Unknown outcome '{esito}': use one of {', '.join(_ESITI)}."}
    if scelta == "accept":
        dati = contenuto if contenuto is not None else {"conferma": True}
        return {"esito": "accept", "risultato": {"action": "accept", "content": dati}, "errore": None,
                "messaggio": "The user submitted the form: validate the content against the requested schema "
                             "before using it."}
    if scelta == "decline":
        return {"esito": "decline", "risultato": {"action": "decline"}, "errore": None,
                "messaggio": "The user explicitly refused: do not ask again right away, continue without the "
                             "data or explain what is missing."}
    if scelta == "cancel":
        return {"esito": "cancel", "risultato": {"action": "cancel"}, "errore": None,
                "messaggio": "The user dismissed the request without choosing: stop the operation gracefully; "
                             "asking again later is acceptable."}
    return {"esito": "timeout", "risultato": None,
            "errore": {"code": -32001, "message": "Request timed out: the client did not answer the elicitation."},
            "messaggio": "No answer arrived: stop waiting, release resources and report a clear error instead "
                         "of hanging."}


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
