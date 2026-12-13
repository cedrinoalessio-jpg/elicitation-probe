"""Server MCP elicitation-probe (SDK ufficiale mcp 2.x: MCPServer e' il vecchio FastMCP).

Banco di prova per l'elicitazione MCP: controlla se il client la supporta, la prova davvero con un timeout,
valida gli schemi di richiesta e simula gli esiti accept / decline / cancel / timeout.

Due modi di elicitazione, secondo la revisione del protocollo negoziata:
- revisioni con handshake (fino a 2025-11-25): il server manda al client una richiesta `elicitation/create`;
- revisioni moderne (2026-07-28): il server non puo' mandare richieste al client; lo strumento restituisce un
  `InputRequiredResult` con la domanda e il client ripete la chiamata con la risposta.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
import unicodedata
from itertools import islice
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from mcp.server.mcpserver import Context, MCPServer, RequestStateSecurity
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError, NoBackChannelError
from mcp.types import ElicitRequest, ElicitRequestFormParams, ElicitResult, InputRequiredResult
from mcp.types.jsonrpc import CONNECTION_CLOSED, REQUEST_TIMEOUT
from mcp.types.version import MODERN_PROTOCOL_VERSIONS

from . import pro

NOME_SERVER = "elicitation-probe"
logger = logging.getLogger(__name__)
CHIAVE_STATO_MIN = 32


def sicurezza_stato_richiesta() -> RequestStateSecurity | None:
    """Chiave condivisa per sigillare request_state (revisione 2026-07-28), da ELICITATION_PROBE_STATE_KEY.

    Senza la variabile: None, cioe' la chiave per processo che l'SDK genera all'avvio (va bene per stdio e per
    un servizio HTTP in un solo processo). Con la variabile, tutti i processi che la condividono accettano lo
    stato sigillato dagli altri. Piu' chiavi separate da virgola fanno da anello di rotazione: la prima
    sigilla, tutte aprono. Chiavi sotto i 32 byte: errore nel log e chiave per processo."""
    grezzo = os.environ.get("ELICITATION_PROBE_STATE_KEY", "")
    chiavi = [c.strip() for c in grezzo.split(",") if c.strip()]
    if not chiavi:
        return None
    if any(len(c.encode()) < CHIAVE_STATO_MIN for c in chiavi):
        logger.error("ELICITATION_PROBE_STATE_KEY: every key must be at least %d bytes of secret randomness "
                     "(e.g. 64 hex characters); falling back to a per-process key, so request_state only "
                     "works when the service runs in a single process.", CHIAVE_STATO_MIN)
        return None
    try:
        return RequestStateSecurity(keys=chiavi, audience=NOME_SERVER)
    except (ValueError, TypeError) as exc:
        logger.error("ELICITATION_PROBE_STATE_KEY is not usable (%s); falling back to a per-process key.", exc)
        return None


app = MCPServer(NOME_SERVER, request_state_security=sicurezza_stato_richiesta())

TIMEOUT_MIN = 1.0
TIMEOUT_DEFAULT = 10.0
TIMEOUT_MAX_DEFAULT = 300.0
# L'SDK fa scadere lo stato sigillato (requestState) dopo 600 s: il tetto resta sotto, con un margine.
TIMEOUT_MAX_LIMITE = 590.0
# Un cancel arrivato prima di questa soglia (secondi) e' troppo veloce per una persona: il client ha
# probabilmente annullato da solo, senza mostrare il modulo (es. `claude -p` senza hook Elicitation).
CANCEL_TROPPO_VELOCE = 1.0
MESSAGGIO_MAX = 1000
# Etichetta fissa davanti a ogni messaggio di prova: l'utente vede che e' una prova, non una richiesta vera.
ETICHETTA_PROVA = "[elicitation-probe TEST] "

MODALITA_RICHIESTA = "richiesta dal server"
CHIAVE_PROVA = "elicitation_probe"
NESSUNA_SESSIONE = "No MCP session available: run this tool from a connected MCP client."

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


# --- configurazione -------------------------------------------------------------------------------------

def _timeout_massimo() -> tuple[float, list[str]]:
    """Tetto del timeout, da ELICITATION_PROBE_MAX_TIMEOUT (secondi), con gli avvisi per il risultato.

    Vuota, non numerica, non finita o sotto 1: 300. Sopra 590 (lo stato sigillato dell'SDK scade a 600 s): 590."""
    grezzo = os.environ.get("ELICITATION_PROBE_MAX_TIMEOUT", "").strip()
    if not grezzo:
        return TIMEOUT_MAX_DEFAULT, []
    try:
        valore = float(grezzo)
    except ValueError:
        valore = math.nan
    if not math.isfinite(valore) or valore < TIMEOUT_MIN:
        return TIMEOUT_MAX_DEFAULT, [f"ELICITATION_PROBE_MAX_TIMEOUT {grezzo[:40]!r} is not valid: using "
                                     f"{TIMEOUT_MAX_DEFAULT:g} s."]
    if valore > TIMEOUT_MAX_LIMITE:
        return TIMEOUT_MAX_LIMITE, [f"ELICITATION_PROBE_MAX_TIMEOUT {valore:g} is above {TIMEOUT_MAX_LIMITE:g} s "
                                    "(the SDK expires the sealed request state after 600 s): using "
                                    f"{TIMEOUT_MAX_LIMITE:g} s."]
    return valore, []


def _host_ammessi() -> list[str]:
    """Host pubblici in piu', da ELICITATION_PROBE_ALLOWED_HOSTS (separati da virgola). Vuota: solo locale.

    Le voci con uno schema (`https://...`) e gli IPv6 senza parentesi quadre vengono ignorate con un avviso
    nel log: un host si scrive `example.com`, `example.com:8443` o `[2001:db8::1]`."""
    grezzo = os.environ.get("ELICITATION_PROBE_ALLOWED_HOSTS", "")
    host: list[str] = []
    for pezzo in grezzo.split(","):
        h = pezzo.strip()
        if not h or h in host:
            continue
        if "://" in h:
            logger.warning("ELICITATION_PROBE_ALLOWED_HOSTS: ignoring %r, write the host without a scheme "
                           "(e.g. mcp.example.com)", h)
            continue
        if not h.startswith("[") and h.count(":") > 1:
            logger.warning("ELICITATION_PROBE_ALLOWED_HOSTS: ignoring %r, write IPv6 addresses in square "
                           "brackets (e.g. [2001:db8::1] or [2001:db8::1]:8443)", h)
            continue
        if h.startswith("[") and not re.fullmatch(r"\[[0-9A-Fa-f:.]+\](:(\d+|\*))?", h):
            logger.warning("ELICITATION_PROBE_ALLOWED_HOSTS: ignoring %r, not a valid bracketed IPv6 address", h)
            continue
        if re.search(r"\]?:(443|80)$", h):
            logger.warning("ELICITATION_PROBE_ALLOWED_HOSTS: %r has a default port: browsers omit it in the Host "
                           "and Origin headers (https://host), so those requests are rejected. Write the host "
                           "without a port.", h)
        host.append(h)
    return host


def sicurezza_trasporto() -> TransportSecuritySettings:
    """Protezione DNS rebinding per l'HTTP: host locali sempre, piu' quelli di ELICITATION_PROBE_ALLOWED_HOSTS.

    Un host senza porta (es. `example.com` o `[2001:db8::1]`) ammette sia `host` sia `host:<porta>`, e come
    Origin `https://host` e `http://host` (anche con porta). Si chiama all'avvio: le voci scartate finiscono
    nel log."""
    host = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    origini = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
    for h in _host_ammessi():
        con_porta = re.search(r":(\d+|\*)$", h) is not None and not h.endswith("]")
        nuovi_host = [h] if con_porta else [h, f"{h}:*"]
        for n in nuovi_host:
            if n not in host:
                host.append(n)
        for schema in ("https", "http"):
            for n in nuovi_host:
                o = f"{schema}://{n}"
                if o not in origini:
                    origini.append(o)
    return TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=host,
                                     allowed_origins=origini)


# --- sessione e capacita' -------------------------------------------------------------------------------

def _sessione(ctx: Any) -> Any | None:
    """La sessione del client, o None se lo strumento gira fuori da una richiesta MCP."""
    if ctx is None:
        return None
    try:
        return ctx.session
    except (ValueError, AttributeError):
        return None


def _revisione(ctx: Any, sessione: Any) -> str | None:
    revisione = getattr(sessione, "protocol_version", None)
    if not revisione:
        try:
            revisione = getattr(ctx, "protocol_version", None)
        except Exception:
            revisione = None
    return revisione if isinstance(revisione, str) else None


def _moderna(revisione: str | None) -> bool:
    """True se la revisione e' moderna (2026-07-28 e successive note all'SDK): niente richieste dal server."""
    return revisione in MODERN_PROTOCOL_VERSIONS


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
    """Tell whether the connected client declared elicitation support (form and/or url mode),
    which MCP protocol revision it negotiated and how elicitation travels on that revision
    (`modalita_elicitazione`: a server-initiated request, or InputRequiredResult on 2026-07-28).
    Sends nothing to the client."""
    sessione = _sessione(ctx)
    if sessione is None:
        return {
            "connesso": False,
            "elicitazione": False,
            "form": False,
            "url": False,
            "revisione_protocollo": None,
            "modalita_elicitazione": None,
            "client": None,
            "messaggio": NESSUNA_SESSIONE,
        }
    capacita = getattr(sessione, "client_capabilities", None)
    modi = _modi_elicitazione(capacita)
    revisione = _revisione(ctx, sessione)
    moderna = _moderna(revisione)
    modalita = f"InputRequiredResult ({revisione})" if moderna else MODALITA_RICHIESTA
    parametri = getattr(sessione, "client_params", None)
    info = getattr(parametri, "client_info", None) if parametri is not None else None
    client = ({"nome": getattr(info, "name", None), "versione": getattr(info, "version", None)}
              if info is not None else None)

    if not modi["dichiarata"]:
        messaggio = ("The client did not declare the elicitation capability: servers must not send "
                     "elicitation requests.")
    else:
        attivi = ", ".join(m for m in ("form", "url") if modi[m])
        if moderna:
            messaggio = (f"The client supports elicitation in mode(s): {attivi}. It uses protocol revision "
                         f"{revisione}: the server cannot send requests, elicitation goes through "
                         "InputRequiredResult (the client must answer and retry the tool call). A client that "
                         "hangs here does not handle InputRequiredResult.")
        else:
            messaggio = (f"The client supports elicitation in mode(s): {attivi}, through server-initiated "
                         "elicitation/create requests.")
    return {
        "connesso": True,
        "elicitazione": modi["dichiarata"],
        "form": modi["form"],
        "url": modi["url"],
        "revisione_protocollo": revisione,
        "modalita_elicitazione": modalita,
        "client": client,
        "messaggio": messaggio,
    }


# --- prova_elicitazione ---------------------------------------------------------------------------------

def _normalizza_timeout(valore: Any) -> tuple[float, list[str]]:
    """Porta timeout_secondi fra 1 e il tetto; valori non numerici o non finiti: min(10, tetto), con un avviso."""
    massimo, avvisi = _timeout_massimo()
    predefinito = min(TIMEOUT_DEFAULT, massimo)
    try:
        t = float(valore)
    except (TypeError, ValueError):
        return predefinito, avvisi + [f"timeout_secondi {valore!r} is not a number: using {predefinito:g} s."]
    if not math.isfinite(t):
        return predefinito, avvisi + [f"timeout_secondi {valore!r} is not finite: using the default "
                                      f"{predefinito:g} s."]
    if t < TIMEOUT_MIN:
        return TIMEOUT_MIN, avvisi + [f"timeout_secondi {t:g} is below the minimum: using {TIMEOUT_MIN:g} s."]
    if t > massimo:
        return massimo, avvisi + [f"timeout_secondi {t:g} is above the maximum (ELICITATION_PROBE_MAX_TIMEOUT): "
                                  f"using {massimo:g} s."]
    return t, avvisi


# Parole che, in un messaggio di prova, vogliono dire "dammi un segreto": oltre a quelle di valida_schema.
_PAROLE_SEGRETE_MESSAGGIO = {
    "code", "codes", "codice", "codici", "key", "keys", "chiave", "chiavi", "pin", "pins", "password",
    "passwords", "otp", "cvv", "cvc", "seed", "mnemonic",
}


RIGHE_MAX = 5
# Caratteri che sembrano ":" e "/" (o che i browser trattano come "/"): "https∶//x" o "https:\\x" sono link.
_DUE_PUNTI = ":∶：︓﹕꞉ː˸։׃܃܄᛬᠃⁚⸬"
_BARRE = "/\\∕⁄／⧸╱᜵Ⳇ〳ノ㇓丿⼃﹨＼⧵⧹∖"
_RE_SCHEMA = re.compile(f"[{re.escape(_DUE_PUNTI)}]\\s*[{re.escape(_BARRE)}]\\s*[{re.escape(_BARRE)}]")
_RE_SCHEMA_SENZA_BARRE = re.compile(r"(?<![\w-])(mailto|javascript|vbscript|data|file|tel|sms|intent)\s*:")
_RE_WWW = re.compile(r"(?<![\w-])www\d{0,3}\.")
# Un dominio contiene sempre almeno "etichetta.tld": basta cercare quello. Il lookbehind fa partire il
# confronto solo all'inizio di una parola, cosi' il tempo resta lineare anche su testi lunghi.
_RE_DOMINIO = re.compile(r"(?<![\w-])[\w-]+\.[^\W\d_]{2,}(?![\w-])")
_RE_IPV4 = re.compile(r"(?<![\w.])\d{1,3}(\.\d{1,3}){3}(?![\w.])")
_ALFABETI_CONFONDIBILI = ("LATIN", "CYRILLIC", "GREEK")


def _carattere_vietato(testo: str) -> str | None:
    """Il primo carattere di formato/direzione (Cf), di controllo (Cc, tranne \\n), surrogato o separatore di
    riga/paragrafo, come U+XXXX; None se non ce ne sono. Sono caratteri che cambiano come il testo appare
    (per esempio U+202E lo mostra al contrario) senza che il controllo li veda."""
    for c in testo:
        if c == "\n":
            continue
        if unicodedata.category(c) in ("Cf", "Cc", "Cs", "Zl", "Zp"):
            return f"U+{ord(c):04X}"
    return None


def _riduci_a_capo(messaggio: str) -> tuple[str, list[str]]:
    """Al massimo un a capo consecutivo e al massimo 5 righe (le righe in piu' vanno in coda alla quinta,
    separate da uno spazio): l'etichetta TEST resta visibile in cima. Restituisce il testo e gli avvisi."""
    if "\n" not in messaggio:
        return messaggio, []
    righe = [r.strip() for r in messaggio.strip().split("\n")]
    righe = [r for r in righe if r]
    avvisi = []
    if len(righe) > RIGHE_MAX:
        righe = righe[:RIGHE_MAX - 1] + [" ".join(righe[RIGHE_MAX - 1:])]
        avvisi.append(f"The message had more than {RIGHE_MAX} lines: the extra lines were joined to the last one.")
    ridotto = "\n".join(righe)
    if ridotto != messaggio and not avvisi:
        avvisi.append("Blank lines in the message were removed (at most one line break in a row).")
    return ridotto, avvisi


def _mescola_alfabeti(testo: str) -> bool:
    """True se una parola mescola lettere latine con cirilliche o greche (es. "pаypal" con una "а" cirillica)."""
    for parola in re.findall(r"\w+", testo):
        alfabeti = set()
        for c in parola:
            if c.isalpha():
                nome = unicodedata.name(c, "")
                alfabeti.update(a for a in _ALFABETI_CONFONDIBILI if nome.startswith(a + " "))
                if len(alfabeti) > 1:
                    return True
    return False


def _motivo_messaggio_rifiutato(messaggio: str) -> str | None:
    """Perche' il messaggio non si puo' mostrare all'utente come richiesta del server, o None se va bene.

    Il messaggio lo sceglie il modello: niente link (phishing), niente caratteri che cambiano come il testo
    appare, niente richieste di password, codici, chiavi. E' un filtro che fa il possibile, non una garanzia:
    per questo il messaggio e' sempre preceduto dall'etichetta di prova."""
    normale = unicodedata.normalize("NFKC", messaggio)
    vietato = _carattere_vietato(messaggio) or _carattere_vietato(normale)
    if vietato:
        return (f"The message contains an invisible formatting, direction or control character ({vietato}): it "
                "could change how the text is displayed. Only plain text and single line breaks are allowed. "
                "No request was sent.")
    # Tutto il testo normalizzato, senza tagli: NFKC puo' allungarlo (U+FDFA diventa 18 caratteri).
    basso = normale.casefold()
    if (_RE_SCHEMA.search(basso) or _RE_SCHEMA_SENZA_BARRE.search(basso) or _RE_WWW.search(basso)
            or _RE_DOMINIO.search(basso) or _RE_IPV4.search(basso)):
        return ("The message contains a link or an address (scheme://, www., a domain name such as example.com "
                "or an IP address): test messages must not carry links, the user would see them as a request "
                "from this server. No request was sent.")
    if _mescola_alfabeti(normale):
        return ("The message mixes Latin letters with Cyrillic or Greek ones in the same word (a common trick "
                "to imitate names and addresses). No request was sent.")
    parole = _parole(normale, limite=len(normale))
    segreti = _tipi_segreto_parole(parole)
    segreti += sorted({p for p in parole if p in _PAROLE_SEGRETE_MESSAGGIO} - set(segreti))
    if segreti:
        return (f"The message asks for secrets ({', '.join(segreti)}): test messages must not ask for passwords, "
                "codes or keys. No request was sent.")
    return None


def _controlla_contenuto_prova(base: dict[str, Any]) -> None:
    if base["esito"] == "accept":
        try:
            Draft202012Validator(SCHEMA_PROVA).validate(base["contenuto"] or {})
        except Exception as exc:
            base["tipo_errore"] = "contenuto_non_conforme"
            base["errore"] = f"The client accepted but the content does not match the schema: {getattr(exc, 'message', exc)}"


def _avvisa_cancel_veloce(base: dict[str, Any]) -> None:
    """Aggiunge un avviso se il client ha annullato troppo in fretta perche' una persona abbia visto il modulo.
    Non cambia esito, errore o tipo_errore."""
    secondi = base.get("secondi")
    if base.get("esito") != "cancel" or not isinstance(secondi, (int, float)) or secondi >= CANCEL_TROPPO_VELOCE:
        return
    base["avvisi"].append(
        f"The client cancelled after {secondi:g} s, too fast for a person: the client most likely cancelled on "
        "its own without showing the form (for example a non-interactive or headless client such as `claude -p`, "
        "which cancels every elicitation unless an Elicitation hook answers it). Run the test in an interactive "
        "session to see the form.")


def _e_validazione_pydantic(exc: BaseException) -> bool:
    return any(c.__name__ == "ValidationError" and c.__module__.startswith("pydantic") for c in type(exc).__mro__)


def _e_connessione_chiusa(exc: BaseException) -> bool:
    nomi = {"ClosedResourceError", "BrokenResourceError", "EndOfStream"}
    return isinstance(exc, (ConnectionError, EOFError)) or any(c.__name__ in nomi for c in type(exc).__mro__)


def _errore_invio(base: dict[str, Any], exc: BaseException, timeout: float) -> None:
    """Distingue i motivi per cui la richiesta al client non ha dato un risultato."""
    base["esito"] = "errore"
    if isinstance(exc, NoBackChannelError):
        base["tipo_errore"] = "canale_assente"
        base["errore"] = ("There is no channel to send requests to the client on this connection "
                          f"(e.g. stateless HTTP): the elicitation could not be delivered. Details: {exc.error.message}")
    elif isinstance(exc, MCPError) and exc.code == CONNECTION_CLOSED:
        base["tipo_errore"] = "connessione_chiusa"
        base["errore"] = "The connection to the client closed before it answered the elicitation."
    elif isinstance(exc, MCPError) and exc.code == REQUEST_TIMEOUT:
        base["esito"] = "timeout"
        base["tipo_errore"] = "timeout"
        base["errore"] = (f"The client did not answer within {timeout:g} s (the SDK stopped waiting with its "
                          "internal code -32001).")
    elif isinstance(exc, MCPError):
        base["tipo_errore"] = "errore_mcp"
        base["codice_errore"] = exc.code
        base["errore"] = f"The client answered with MCP error {exc.code}: {exc.error.message}"
    elif _e_validazione_pydantic(exc):
        base["tipo_errore"] = "risposta_malformata"
        base["errore"] = f"The client answer is not a valid ElicitResult: {exc}"
    elif _e_connessione_chiusa(exc):
        base["tipo_errore"] = "connessione_chiusa"
        base["errore"] = f"The connection to the client closed before it answered: {type(exc).__name__}."
    else:
        base["tipo_errore"] = "errore_inatteso"
        base["errore"] = f"Unexpected error while waiting for the client: {type(exc).__name__}: {exc}"


STATO_MAX = 8000
AVVISI_STATO_MAX = 10
AVVISO_STATO_MAX = 500


def _e_finito(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _leggi_stato(grezzo: Any) -> dict[str, Any] | None:
    """Lo stato del giro precedente. L'SDK (RequestStateBoundary) lo sigilla in uscita e, quando il client lo
    rimanda, lo ha gia' decifrato e verificato (integrita', scadenza, legame con la chiamata) prima di passarlo
    allo strumento: qui arriva il testo che abbiamo prodotto noi. Lo si legge comunque con prudenza:
    `inizio` e' obbligatorio; `timeout` e `avvisi` non validi vengono scartati (None / lista vuota)."""
    if not isinstance(grezzo, str) or len(grezzo) > STATO_MAX:
        return None
    try:
        stato = json.loads(grezzo)
    except ValueError:
        return None
    if not isinstance(stato, dict) or not _e_finito(stato.get("inizio")):
        return None
    timeout = stato.get("timeout")
    stato["timeout"] = (float(timeout) if _e_finito(timeout) and TIMEOUT_MIN <= timeout <= TIMEOUT_MAX_LIMITE
                        else None)
    avvisi = stato.get("avvisi")
    stato["avvisi"] = ([str(a)[:AVVISO_STATO_MAX] for a in avvisi[:AVVISI_STATO_MAX] if isinstance(a, str)]
                       if isinstance(avvisi, list) else [])
    return stato


async def _prova_input_required(ctx: Any, base: dict[str, Any], mostrato: str,
                                timeout: float) -> dict[str, Any] | InputRequiredResult:
    """Revisione moderna: primo giro restituisce InputRequiredResult, il giro dopo legge la risposta."""
    base["modalita_elicitazione"] = f"InputRequiredResult ({base['revisione_protocollo']})"
    try:
        risposte = getattr(ctx, "input_responses", None)
        stato_grezzo = getattr(ctx, "request_state", None)
    except Exception:
        risposte, stato_grezzo = None, None

    if risposte is None and stato_grezzo is None:
        # Il timeout e gli avvisi di questo giro vanno nello stato: il giro dopo usa questi, non gli argomenti
        # della chiamata ripetuta, e gli avvisi ricompaiono nel risultato finale.
        avvisi = [a[:AVVISO_STATO_MAX] for a in base["avvisi"][:AVVISI_STATO_MAX]]
        stato = json.dumps({"inizio": time.time(), "timeout": timeout, "avvisi": avvisi})
        return InputRequiredResult(
            input_requests={CHIAVE_PROVA: ElicitRequest(
                params=ElicitRequestFormParams(message=mostrato, requested_schema=SCHEMA_PROVA))},
            request_state=stato,
        )

    base["inviata"] = True
    stato = _leggi_stato(stato_grezzo)
    secondi = None
    if stato is None:
        base["avvisi"].append("The client did not echo a valid request_state: elapsed time unknown.")
    else:
        secondi = round(max(0.0, time.time() - float(stato["inizio"])), 3)
        base["avvisi"] = list(stato["avvisi"])
        if stato["timeout"] is not None:
            timeout = stato["timeout"]
            base["timeout_secondi"] = timeout
        else:
            base["avvisi"].append(f"The request_state carries no valid timeout: using {timeout:g} s from this call.")
    base["secondi"] = secondi

    risposta = risposte.get(CHIAVE_PROVA) if isinstance(risposte, dict) else None
    if risposta is None:
        base["esito"] = "errore"
        base["tipo_errore"] = "risposta_malformata"
        base["errore"] = ("The client retried the tool call without an answer to the elicitation "
                          f"'{CHIAVE_PROVA}' in inputResponses.")
        return base
    if not isinstance(risposta, ElicitResult):
        base["esito"] = "errore"
        base["tipo_errore"] = "risposta_malformata"
        base["errore"] = f"The client answered the elicitation with a {type(risposta).__name__}, not an ElicitResult."
        return base
    if secondi is not None and secondi > timeout:
        base["esito"] = "timeout"
        base["tipo_errore"] = "timeout"
        base["errore"] = (f"The client answered ({risposta.action}) after {secondi:g} s, beyond the timeout of "
                          f"{timeout:g} s.")
        return base
    base["esito"] = risposta.action
    base["contenuto"] = risposta.content
    _controlla_contenuto_prova(base)
    _avvisa_cancel_veloce(base)
    return base


@app.tool()
async def prova_elicitazione(
    ctx: Context,
    messaggio: str = "Confermi la prova?",
    timeout_secondi: float = TIMEOUT_DEFAULT,
) -> dict[str, Any] | InputRequiredResult:
    """Send the connected client a real form-mode test elicitation (one boolean field) and report the
    outcome (accept, decline, cancel), the elapsed time and the error kind if it fails (MCP error from the
    client, connection closed, malformed answer, no channel to the client).
    The user always sees `messaggio` prefixed with the fixed label "[elicitation-probe TEST] "
    (`messaggio_mostrato`), with at most one line break in a row and at most 5 lines. `messaggio` is at
    most 1000 characters. A best-effort anti-phishing filter (not a guarantee) refuses it, with nothing
    sent, if it contains invisible formatting/direction or control characters, a link or address
    (scheme:// also with look-alike characters, www., a domain name, an IP address), words mixing Latin
    with Cyrillic or Greek letters, or a request for passwords, codes or keys.
    `timeout_secondi` is clamped between 1 and ELICITATION_PROBE_MAX_TIMEOUT (default 300, at most 590);
    NaN or infinite values fall back to min(10, that maximum).
    On protocol revisions up to 2025-11-25 the server sends an elicitation/create request and stops waiting
    at the timeout. On 2026-07-28 the server cannot send requests: the tool returns an InputRequiredResult
    with the question, the client answers and retries the call, and a late answer is reported as timeout.
    A cancel in less than 1 s adds a warning: no person likely saw the form (e.g. a non-interactive client).
    Nothing is sent if the client did not declare form elicitation."""
    timeout, avvisi = _normalizza_timeout(timeout_secondi)
    base: dict[str, Any] = {"messaggio": messaggio, "messaggio_mostrato": None, "timeout_secondi": timeout,
                            "inviata": False, "esito": None, "contenuto": None, "secondi": None, "errore": None,
                            "tipo_errore": None, "revisione_protocollo": None, "modalita_elicitazione": None,
                            "avvisi": avvisi}

    if not isinstance(messaggio, str) or not messaggio.strip():
        base["errore"] = "The message is empty: write the question to show to the user."
        return base
    if len(messaggio) > MESSAGGIO_MAX:
        base["messaggio"] = messaggio[:80] + "..."
        base["errore"] = (f"The message is {len(messaggio)} characters long, the limit is {MESSAGGIO_MAX}: "
                          "no request was sent.")
        return base
    motivo = _motivo_messaggio_rifiutato(messaggio)
    if motivo is not None:
        base["tipo_errore"] = "messaggio_rifiutato"
        base["errore"] = motivo
        return base
    ridotto, avvisi_righe = _riduci_a_capo(messaggio)
    avvisi.extend(avvisi_righe)
    mostrato = ETICHETTA_PROVA + ridotto
    base["messaggio_mostrato"] = mostrato

    sessione = _sessione(ctx)
    if sessione is None:
        base["errore"] = NESSUNA_SESSIONE
        return base
    revisione = _revisione(ctx, sessione)
    base["revisione_protocollo"] = revisione
    modi = _modi_elicitazione(getattr(sessione, "client_capabilities", None))
    if not modi["form"]:
        base["errore"] = ("The client did not declare form-mode elicitation, so no request was sent "
                          "(the spec forbids it). Run controlla_client for details.")
        return base

    if _moderna(revisione):
        return await _prova_input_required(ctx, base, mostrato, timeout)

    base["modalita_elicitazione"] = MODALITA_RICHIESTA
    if getattr(sessione, "can_send_request", True) is False:
        base["esito"] = "errore"
        base["tipo_errore"] = "canale_assente"
        base["errore"] = ("This connection has no channel for server-initiated requests (e.g. stateless HTTP): "
                          "the elicitation could not be sent.")
        return base

    base["inviata"] = True
    inizio = time.monotonic()
    try:
        async with asyncio.timeout(timeout):
            risultato = await sessione.elicit_form(
                message=mostrato,
                requested_schema=SCHEMA_PROVA,
                related_request_id=getattr(ctx, "request_id", None),
            )
    except TimeoutError:
        base["secondi"] = round(time.monotonic() - inizio, 3)
        base["esito"] = "timeout"
        base["tipo_errore"] = "timeout"
        base["errore"] = (f"The client did not answer within {timeout:g} s: the probe stopped. "
                          "The client may be waiting for the user or may ignore elicitation requests.")
        return base
    except Exception as exc:
        base["secondi"] = round(time.monotonic() - inizio, 3)
        _errore_invio(base, exc, timeout)
        return base

    base["secondi"] = round(time.monotonic() - inizio, 3)
    base["esito"] = getattr(risultato, "action", None)
    base["contenuto"] = getattr(risultato, "content", None)
    _controlla_contenuto_prova(base)
    _avvisa_cancel_veloce(base)
    return base


# --- valida_schema --------------------------------------------------------------------------------------

# Parole (o sequenze di parole) che fanno pensare a un segreto. Si confrontano parole intere, dopo aver
# separato camelCase e i separatori _ - . e spazi: cosi' max_tokens, secretary, compass, bypass non scattano.
_SENSIBILI: list[tuple[str, list[tuple[str, ...]]]] = [
    ("password", [("password",), ("passwords",), ("passwd",), ("passphrase",), ("pwd",), ("passcode",),
                  ("parola", "d", "ordine")]),
    ("api key", [("api", "key"), ("api", "keys"), ("apikey",), ("chiave", "api")]),
    ("token", [("token",), ("bearer",), ("jwt",)]),
    ("secret", [("secret",), ("secrets",), ("segreto",)]),
    ("private key", [("private", "key"), ("privatekey",), ("chiave", "privata"), ("ssh", "key")]),
    ("credential", [("credential",), ("credentials",), ("credenziale",), ("credenziali",)]),
    ("access key", [("access", "key"), ("accesskey",)]),
    ("one-time code", [("otp",), ("totp",), ("2fa",), ("2", "fa"), ("mfa",)]),
    ("PIN", [("pin",)]),
    ("payment card", [("credit", "card"), ("card", "number"), ("cvv",), ("cvc",), ("iban",)]),
    ("national ID", [("ssn",), ("social", "security"), ("codice", "fiscale")]),
]
# Plurali che indicano segreti solo dopo un prefisso da segreto: auth_tokens si', max_tokens o sort_keys no.
_PLURALI_SEGRETI = {"tokens": "token", "secrets": "secret", "passwords": "password", "keys": "secret key",
                    "credentials": "credential", "passcodes": "password"}
_PREFISSI_SEGRETI = {"auth", "access", "refresh", "api", "bearer", "session", "client", "private", "secret",
                     "oauth", "id", "ssh", "signing", "encryption", "master", "admin", "root", "user",
                     "personal", "app", "service", "deploy"}
# Corrispondenze dubbie anche nel nome (es. "pin" puo' essere una puntina sulla mappa).
_SEMPRE_DUBBIE = {"PIN"}

_FORMATI_STRINGA = ("email", "uri", "date", "date-time")
_CHIAVI_STRINGA = {"type", "title", "description", "minLength", "maxLength", "format", "default",
                   "enum", "enumNames", "oneOf"}
_CHIAVI_NUMERO = {"type", "title", "description", "minimum", "maximum", "default"}
_CHIAVI_BOOLEANO = {"type", "title", "description", "default"}
_CHIAVI_ARRAY = {"type", "title", "description", "minItems", "maxItems", "items", "default"}
# Le chiavi di RequestedSchema nell'SDK (mcp_types): $schema, type, properties, required. Niente title o
# description alla radice.
_CHIAVI_RADICE = {"$schema", "type", "properties", "required"}

# Limiti di lavoro di valida_schema: l'input lo sceglie il chiamante, il tempo deve restare lineare e breve.
TESTO_MAX = 300        # caratteri di nome, titolo e descrizione esaminati per proprieta'
PROPRIETA_MAX = 200    # proprieta' esaminate
PROFONDITA_MAX = 10    # livelli di annidamento esaminati (uno schema valido ne usa al piu' 6)
JSON_MAX = 256 * 1024  # oltre questa dimensione jsonschema lavora su una copia ridotta
NODI_COPIA_MAX = 10_000  # voci (chiavi e elementi) al massimo nella copia ridotta
NOME_MOSTRATO_MAX = 80


def _breve(valore: Any, limite: int = 60) -> str:
    try:
        testo = json.dumps(valore, ensure_ascii=False, default=str)
    except Exception:
        try:
            testo = repr(valore)
        except Exception:
            testo = f"<{type(valore).__name__}>"
    return testo if len(testo) <= limite else testo[:limite] + "..."


def _parole(testo: str, limite: int = TESTO_MAX) -> list[str]:
    """Parole intere di un testo (solo i primi `limite` caratteri), separando camelCase, sigle e cifre.

    Le regex sono solo lookaround a larghezza fissa: tempo lineare, niente backtracking."""
    testo = testo[:limite]
    testo = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", testo)   # HTTPServer -> HTTP Server
    testo = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", testo)     # userPassword, 2FA -> 2 FA
    testo = re.sub(r"(?<=[a-z])(?=[0-9])", " ", testo)        # my2 -> my 2
    return [p for p in re.split(r"[^0-9a-zA-Z]+", testo.lower()) if p]


def _contiene(parole: list[str], sequenza: tuple[str, ...]) -> bool:
    n = len(sequenza)
    return any(tuple(parole[i:i + n]) == sequenza for i in range(len(parole) - n + 1))


def _tipi_segreto_parole(parole: list[str]) -> list[str]:
    tipi = [etichetta for etichetta, sequenze in _SENSIBILI if any(_contiene(parole, s) for s in sequenze)]
    for i in range(1, len(parole)):
        etichetta = _PLURALI_SEGRETI.get(parole[i])
        if etichetta and parole[i - 1] in _PREFISSI_SEGRETI and etichetta not in tipi:
            tipi.append(etichetta)
    return tipi


def _tipi_segreto(testo: str) -> list[str]:
    return _tipi_segreto_parole(_parole(testo))


def _campo_sensibile(nome: str, mostrato: str, prop: Any) -> dict[str, Any] | None:
    """Tipi di segreto chiesti da un campo; certezza alta se nel nome o nel titolo, dubbia se solo nella
    descrizione o per parole ambigue. Di nome, titolo e descrizione si guardano i primi 300 caratteri."""
    forti = _tipi_segreto(nome)
    deboli: list[str] = []
    if isinstance(prop, dict):
        if isinstance(prop.get("title"), str):
            forti += [t for t in _tipi_segreto(prop["title"]) if t not in forti]
        if isinstance(prop.get("description"), str):
            deboli = [t for t in _tipi_segreto(prop["description"]) if t not in forti]
    dubbi = [t for t in forti if t in _SEMPRE_DUBBIE] + deboli
    certi = [t for t in forti if t not in _SEMPRE_DUBBIE]
    if not certi and not dubbi:
        return None
    return {"campo": mostrato, "sembra": certi + dubbi, "certezza": "alta" if certi else "dubbia"}


def _oltre_profondita(valore: Any, limite: int) -> bool:
    """True se `valore` ha oggetti o liste annidati oltre `limite` livelli (visita iterativa, niente ricorsione)."""
    pila = [(valore, 0)]
    while pila:
        v, livello = pila.pop()
        if isinstance(v, dict):
            figli = v.values()
        elif isinstance(v, list):
            figli = v
        else:
            continue
        if livello >= limite:
            return True
        pila.extend((f, livello + 1) for f in figli)
    return False


def _e_intero(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _e_numero(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _lista_stringhe(v: Any) -> bool:
    return isinstance(v, list) and bool(v) and all(isinstance(x, str) for x in v)


def _opzioni_const(v: Any) -> bool:
    return isinstance(v, list) and bool(v) and all(isinstance(o, dict) and isinstance(o.get("const"), str) for o in v)


def _controlla_comuni(nome: str, prop: dict, problemi: list[str]) -> None:
    for chiave in ("title", "description"):
        if chiave in prop and not isinstance(prop[chiave], str):
            problemi.append(f"'{nome}': '{chiave}' must be a string, got {_breve(prop[chiave])}.")


def _controlla_stringa(nome: str, prop: dict, problemi: list[str], avvisi: list[str]) -> None:
    if "format" in prop:
        fmt = prop["format"]
        if not isinstance(fmt, str):
            problemi.append(f"'{nome}': 'format' must be a string, got {_breve(fmt)}.")
        elif fmt not in _FORMATI_STRINGA:
            problemi.append(f"'{nome}': format '{fmt}' not allowed (use one of {list(_FORMATI_STRINGA)}).")
    for chiave in ("minLength", "maxLength"):
        if chiave in prop and not (_e_intero(prop[chiave]) and prop[chiave] >= 0):
            problemi.append(f"'{nome}': '{chiave}' must be a non-negative integer, got {_breve(prop[chiave])}.")
    _controlla_intervallo(nome, prop, "minLength", "maxLength", problemi)
    if "enum" in prop:
        valori = prop["enum"]
        if not _lista_stringhe(valori):
            problemi.append(f"'{nome}': enum must be a non-empty list of strings, got {_breve(valori)}.")
        if "enumNames" in prop:
            nomi = prop["enumNames"]
            avvisi.append(f"'{nome}': enumNames is deprecated, prefer oneOf with {{const, title}}.")
            if not isinstance(nomi, list) or not all(isinstance(x, str) for x in nomi):
                problemi.append(f"'{nome}': enumNames must be a list of strings, got {_breve(nomi)}.")
            elif isinstance(valori, list) and len(nomi) != len(valori):
                problemi.append(f"'{nome}': enumNames must have the same length as enum.")
    elif "enumNames" in prop:
        problemi.append(f"'{nome}': enumNames without enum.")
    ammessi: set[str] | None = None
    if _lista_stringhe(prop.get("enum")):
        ammessi = set(prop["enum"])
    if "oneOf" in prop:
        if not _opzioni_const(prop["oneOf"]):
            problemi.append(f"'{nome}': oneOf must be a non-empty list of {{const, title}} string options.")
        else:
            _controlla_titoli_opzioni(nome, "oneOf", prop["oneOf"], problemi)
            ammessi = {o["const"] for o in prop["oneOf"]}
    if "default" in prop:
        if not isinstance(prop["default"], str):
            problemi.append(f"'{nome}': default must be a string, got {_breve(prop['default'])}.")
        elif ammessi is not None and prop["default"] not in ammessi:
            problemi.append(f"'{nome}': default {_breve(prop['default'])} is not one of the allowed values.")


def _controlla_titoli_opzioni(nome: str, chiave: str, opzioni: list, problemi: list[str]) -> None:
    """Nell'SDK (OneOfItem, AnyOfItem) ogni opzione ha `const` e `title` obbligatori, entrambi stringhe."""
    senza_titolo = [o["const"] for o in opzioni if not isinstance(o.get("title"), str)]
    if senza_titolo:
        problemi.append(f"'{nome}': {chiave} options {_breve(senza_titolo)} have no string title "
                        "(title is required by the spec).")


def _controlla_intervallo(nome: str, prop: dict, basso: str, alto: str, problemi: list[str]) -> None:
    a, b = prop.get(basso), prop.get(alto)
    if _e_numero(a) and _e_numero(b) and a > b:
        problemi.append(f"'{nome}': '{basso}' ({_breve(a)}) is greater than '{alto}' ({_breve(b)}): "
                        "no value can satisfy it.")


def _controlla_numero(nome: str, tipo: str, prop: dict, problemi: list[str]) -> None:
    for chiave in ("minimum", "maximum", "default"):
        if chiave in prop:
            v = prop[chiave]
            ok = _e_intero(v) if (tipo == "integer" and chiave == "default") else _e_numero(v)
            if not ok:
                problemi.append(f"'{nome}': '{chiave}' must be a {'integer' if tipo == 'integer' and chiave == 'default' else 'number'}, got {_breve(v)}.")
    _controlla_intervallo(nome, prop, "minimum", "maximum", problemi)


def _controlla_array(nome: str, prop: dict, problemi: list[str]) -> None:
    items = prop.get("items")
    ammessi: set[str] | None = None
    if isinstance(items, dict) and items.get("type") == "string" and _lista_stringhe(items.get("enum")):
        ammessi = set(items["enum"])
    elif isinstance(items, dict) and _opzioni_const(items.get("anyOf")):
        _controlla_titoli_opzioni(nome, "items.anyOf", items["anyOf"], problemi)
        ammessi = {o["const"] for o in items["anyOf"]}
    else:
        problemi.append(f"'{nome}': arrays are only allowed as multi-select: items must be "
                        "{type: string, enum: [strings]} or {anyOf: [{const, title}, ...]}.")
    for chiave in ("minItems", "maxItems"):
        if chiave in prop and not (_e_intero(prop[chiave]) and prop[chiave] >= 0):
            problemi.append(f"'{nome}': '{chiave}' must be a non-negative integer, got {_breve(prop[chiave])}.")
    _controlla_intervallo(nome, prop, "minItems", "maxItems", problemi)
    if "default" in prop:
        default = prop["default"]
        if not (isinstance(default, list) and all(isinstance(x, str) for x in default)):
            problemi.append(f"'{nome}': default must be a list of strings, got {_breve(default)}.")
        elif ammessi is not None:
            fuori = [x for x in default if x not in ammessi]
            if fuori:
                problemi.append(f"'{nome}': default values {_breve(fuori)} are not among the allowed options.")


def _controlla_proprieta(nome: str, prop: Any, problemi: list[str], avvisi: list[str]) -> None:
    if not isinstance(prop, dict):
        problemi.append(f"'{nome}': the property definition must be an object, got {_breve(prop)}.")
        return
    if "$ref" in prop:
        problemi.append(f"'{nome}': $ref is not allowed, properties must be inline primitives.")
        return
    if "anyOf" in prop or "allOf" in prop or "not" in prop:
        problemi.append(f"'{nome}': anyOf/allOf/not are not allowed on a property (use oneOf on a string "
                        "for titled single-select, or items.anyOf for multi-select).")
    tipo = prop.get("type")
    if isinstance(tipo, list):
        problemi.append(f"'{nome}': type must be a single primitive, not a list {_breve(tipo)}.")
        return
    if tipo is None:
        problemi.append(f"'{nome}': missing 'type'.")
        return
    if not isinstance(tipo, str):
        problemi.append(f"'{nome}': type must be a string, got {_breve(tipo)}.")
        return
    _controlla_comuni(nome, prop, problemi)
    if tipo == "string":
        ammesse = _CHIAVI_STRINGA
        _controlla_stringa(nome, prop, problemi, avvisi)
    elif tipo in ("number", "integer"):
        ammesse = _CHIAVI_NUMERO
        _controlla_numero(nome, tipo, prop, problemi)
    elif tipo == "boolean":
        ammesse = _CHIAVI_BOOLEANO
        if "default" in prop and not isinstance(prop["default"], bool):
            problemi.append(f"'{nome}': default must be a boolean, got {_breve(prop['default'])}.")
    elif tipo == "array":
        ammesse = _CHIAVI_ARRAY
        _controlla_array(nome, prop, problemi)
    elif tipo in ("object", "null"):
        problemi.append(f"'{nome}': type '{tipo}' is not allowed, the schema must be flat (string, number, "
                        "integer, boolean or enum).")
        return
    else:
        problemi.append(f"'{nome}': unknown type '{tipo}'.")
        return
    extra = sorted(_nome_mostrato(k) for k in islice(set(prop) - ammesse - {"anyOf", "allOf", "not"}, 20))
    if extra:
        avvisi.append(f"'{nome}': keywords {extra} are not part of the elicitation spec and clients may ignore them.")


def _nome_mostrato(chiave: Any) -> str:
    nome = str(chiave)
    return nome if len(nome) <= NOME_MOSTRATO_MAX else nome[:NOME_MOSTRATO_MAX] + "..."


def _schema_grande(schema: dict) -> bool:
    """True se lo schema e' troppo grande per la meta-validazione intera di jsonschema: piu' di 200 proprieta'
    o JSON serializzato oltre 256 KB. Si guarda prima il numero di proprieta' (costo costante): se e' gia'
    oltre, non si serializza niente."""
    proprieta = schema.get("properties")
    if isinstance(proprieta, dict) and len(proprieta) > PROPRIETA_MAX:
        return True
    try:
        return len(json.dumps(schema, ensure_ascii=False, default=str).encode("utf-8")) > JSON_MAX
    except Exception:
        return True


def _copia_ridotta(valore: Any) -> Any:
    """Copia per la meta-validazione: ogni oggetto e lista tenuti alle prime 200 voci (quindi le prime 200
    proprieta'), al massimo NODI_COPIA_MAX voci in tutto. Le stringhe restano intere (tagliarle potrebbe
    rendere non valida, per esempio, una regex in `pattern`). Oltre PROFONDITA_MAX + 1 livelli i contenitori
    diventano vuoti: basta per accorgersi che lo schema e' troppo profondo, senza ricorsione illimitata."""
    resto = [NODI_COPIA_MAX]

    def copia(v: Any, livello: int) -> Any:
        if isinstance(v, (dict, list)) and livello > PROFONDITA_MAX + 1:
            return {}
        if isinstance(v, dict):
            fuori: dict = {}
            for k, x in islice(v.items(), PROPRIETA_MAX):
                if resto[0] <= 0:
                    break
                resto[0] -= 1
                fuori[k] = copia(x, livello + 1)
            return fuori
        if isinstance(v, list):
            lista = []
            for x in islice(v, PROPRIETA_MAX):
                if resto[0] <= 0:
                    break
                resto[0] -= 1
                lista.append(copia(x, livello + 1))
            return lista
        return v

    return copia(valore, 0)


def _campo_errore(percorso: Any) -> tuple:
    """A quale campo si riferisce un errore di jsonschema: ("properties", nome) per una proprieta', (chiave,)
    per una chiave della radice, () per la radice."""
    p = list(percorso)
    if len(p) >= 2 and p[0] == "properties":
        return ("properties", p[1])
    return (p[0],) if p else ()


def _meta_validazione(schema: dict) -> tuple[str, tuple] | None:
    """Il primo problema trovato da jsonschema (check_schema) e il campo a cui si riferisce, o None."""
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        return f"Not a valid JSON Schema: {str(exc.message)[:200]}", _campo_errore(exc.absolute_path)
    except Exception as exc:  # meta-validazione su input strani: si riporta, non si solleva
        return f"Not a valid JSON Schema ({type(exc).__name__}).", ()
    return None


def _valida(schema: Any) -> dict[str, Any]:
    problemi: list[str] = []
    avvisi: list[str] = []
    sensibili: list[dict[str, Any]] = []
    # Campi per cui i controlli propri hanno gia' trovato un problema: jsonschema non lo ripete.
    con_problemi: set[tuple] = set()

    def segna(campo: tuple, prima: int) -> None:
        if len(problemi) > prima:
            con_problemi.add(campo)

    if not isinstance(schema, dict):
        return {"valido": False, "sconsigliato": False, "problemi": ["The schema must be a JSON object."],
                "avvisi": [], "campi_sensibili": [], "completo": True, "messaggio": "Invalid schema."}
    completo = True
    # Schema grande: profondita' e meta-validazione si guardano su una copia ridotta, non sull'intero schema.
    grande = _schema_grande(schema)
    esaminato = _copia_ridotta(schema) if grande else schema
    troppo_profondo = _oltre_profondita(esaminato, PROFONDITA_MAX)
    if troppo_profondo:
        # Uno schema piatto valido non supera 6 livelli: oltre il limite non si scende (ne' qui ne' in jsonschema).
        completo = False
        problemi.append(f"The schema is nested deeper than {PROFONDITA_MAX} levels: it cannot be a flat elicitation "
                        "schema, and the deeper levels were not examined.")

    prima = len(problemi)
    if schema.get("type") != "object":
        problemi.append(f"The root 'type' must be 'object', got {_breve(schema.get('type'))}.")
    segna(("type",), prima)
    # RequestedSchema nell'SDK (mcp_types): solo $schema, type, properties, required.
    for chiave in ("title", "description"):
        if chiave in schema:
            avvisi.append(f"Root '{chiave}' is not part of the elicitation requestedSchema: clients ignore it, "
                          "put the text in the request message instead.")
    extra = sorted(_nome_mostrato(k) for k in islice(set(schema) - _CHIAVI_RADICE - {"title", "description"}, 50))
    if extra:
        avvisi.append(f"Root keywords {extra} are not part of the elicitation spec.")
    if "$schema" in schema and not isinstance(schema["$schema"], str):
        problemi.append("Root '$schema' must be a string.")
        con_problemi.add(("$schema",))
    proprieta = schema.get("properties")
    if not isinstance(proprieta, dict):
        problemi.append("'properties' must be an object (it may be empty).")
        con_problemi.add(("properties",))
        proprieta = {}
    if len(proprieta) > PROPRIETA_MAX:
        completo = False
        avvisi.append(f"The schema has {len(proprieta)} properties: only the first {PROPRIETA_MAX} were examined, "
                      "the rest was not checked.")
    for chiave, prop in islice(proprieta.items(), PROPRIETA_MAX):
        nome = _nome_mostrato(chiave)
        prima = len(problemi)
        _controlla_proprieta(nome, prop, problemi, avvisi)
        segna(("properties", chiave), prima)
        trovato = _campo_sensibile(str(chiave), nome, prop)
        if trovato:
            sensibili.append(trovato)
    richiesti = schema.get("required", [])
    prima = len(problemi)
    if not isinstance(richiesti, list) or not all(isinstance(r, str) for r in richiesti):
        problemi.append("'required' must be a list of property names.")
    else:
        mancanti = [r for r in richiesti if r not in proprieta]
        for r in mancanti[:20]:
            problemi.append(f"'required' lists '{_nome_mostrato(r)}', which is not in properties.")
        if len(mancanti) > 20:
            problemi.append(f"'required' lists {len(mancanti) - 20} more names that are not in properties.")
    segna(("required",), prima)

    if not troppo_profondo:
        if grande:
            # check_schema esaminerebbe tutto lo schema: lo si fa sulla copia ridotta.
            completo = False
            avvisi.append(f"The schema is large (over {PROPRIETA_MAX} properties or {JSON_MAX // 1024} KB of "
                          f"JSON): the JSON Schema meta-validation ran on a reduced copy (first {PROPRIETA_MAX} "
                          "entries of each object and list), the rest was not checked.")
        errore = _meta_validazione(esaminato)
        if errore is not None and errore[1] not in con_problemi:
            problemi.insert(0, errore[0])

    for s in sensibili:
        if s["certezza"] == "alta":
            avvisi.append(f"STRONGLY DISCOURAGED: '{s['campo']}' asks for a secret ({', '.join(s['sembra'])}). "
                          "Servers must not request sensitive information in form mode: use URL-mode "
                          "elicitation instead.")
        else:
            avvisi.append(f"'{s['campo']}' might ask for sensitive data ({', '.join(s['sembra'])}): check it "
                          "is not a secret, otherwise use URL-mode elicitation.")
    valido = not problemi
    sconsigliato = any(s["certezza"] == "alta" for s in sensibili)
    if valido and sconsigliato:
        messaggio = "The schema follows the spec but asks for secrets: strongly discouraged, use URL mode."
    elif valido:
        messaggio = "The schema is a valid flat elicitation schema and asks for no secrets."
    else:
        messaggio = f"The schema has {len(problemi)} problem(s)."
    if not completo:
        messaggio += " Part of the schema was not examined (see problemi/avvisi)."
    return {"valido": valido, "sconsigliato": sconsigliato, "problemi": problemi, "avvisi": avvisi,
            "campi_sensibili": sensibili, "completo": completo, "messaggio": messaggio}


@app.tool()
def valida_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Check a form-mode elicitation `requestedSchema` against the MCP spec: root must be an object
    whose properties are flat primitives (string with optional email/uri/date/date-time format, number,
    integer, boolean, single-select enum or oneOf, multi-select enum array); no nesting, $ref or anyOf.
    oneOf / items.anyOf options need both const and title; properties may be empty; root title and
    description are reported as warnings; minLength > maxLength, minimum > maximum, minItems > maxItems
    and defaults outside the allowed values are problems.
    Fields that ask for passwords, API keys, tokens or other secrets make the schema strongly discouraged
    (`sconsigliato`, warning in `avvisi`): secrets must use URL mode. Only the first 300 characters of each
    property's name, title and description, the first 200 properties and 10 nesting levels are examined;
    schemas over 200 properties or 256 KB of JSON are meta-validated on a reduced copy. `completo` is
    false (with a note in the report) when something was left out.
    Any JSON object gets a report instead of an error; an argument that is not an object is rejected by
    the MCP SDK before the tool runs."""
    try:
        return _valida(schema)
    except Exception as exc:  # protezione generale: un rapporto invece di un errore
        return {"valido": False, "sconsigliato": False,
                "problemi": [f"The schema could not be fully checked ({type(exc).__name__}): it has an "
                             "unexpected shape."],
                "avvisi": [], "campi_sensibili": [], "completo": False,
                "messaggio": "The schema has 1 problem(s)."}


# --- simula_risposta ------------------------------------------------------------------------------------

_ESITI = ("accept", "decline", "cancel", "timeout")


def _problemi_contenuto(contenuto: Any) -> list[str]:
    """Cosa rende il contenuto non conforme a ElicitResult.content (valori primitivi o liste di stringhe)."""
    if not isinstance(contenuto, dict):
        return [f"content must be an object, got {_breve(contenuto)}."]
    problemi = []
    for chiave, valore in contenuto.items():
        if not isinstance(chiave, str):
            problemi.append(f"key {_breve(chiave)} must be a string.")
        if valore is None or isinstance(valore, (str, bool, int)):
            continue
        if isinstance(valore, float):
            if not math.isfinite(valore):
                problemi.append(f"'{chiave}': {valore} is not a valid JSON number.")
            continue
        if isinstance(valore, list) and all(isinstance(x, str) for x in valore):
            continue
        problemi.append(f"'{chiave}': {_breve(valore)} is not allowed (only string, number, boolean, null or "
                        "list of strings).")
    return problemi


@app.tool()
def simula_risposta(esito: str, contenuto: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return a fake elicitation outcome to test how a server handles each case.
    `esito` is one of: accept, decline, cancel, timeout. For accept, `contenuto` is the submitted data
    (default: {"conferma": true}); it must be ElicitResult-compliant (flat object of strings, numbers,
    booleans, null or lists of strings), otherwise the tool says what is wrong. Returns the wire-format
    result (or, for timeout, the error the server's own SDK raises) plus advice on how to handle it."""
    scelta = (esito if isinstance(esito, str) else "").strip().lower()
    if scelta not in _ESITI:
        return {"esito": scelta or None, "risultato": None, "errore": None, "conforme": None,
                "messaggio": f"Unknown outcome '{esito}': use one of {', '.join(_ESITI)}."}
    if scelta == "accept":
        dati = contenuto if contenuto is not None else {"conferma": True}
        problemi = _problemi_contenuto(dati)
        if problemi:
            return {"esito": "accept", "risultato": None, "errore": None, "conforme": False,
                    "problemi_contenuto": problemi,
                    "messaggio": "This content is not a valid ElicitResult content: a client cannot send it "
                                 "(only a flat object of strings, numbers, booleans, null or lists of strings)."}
        risultato = ElicitResult(action="accept", content=dati).model_dump(mode="json", exclude_none=True)
        return {"esito": "accept", "risultato": risultato, "errore": None, "conforme": True,
                "messaggio": "The user submitted the form: validate the content against the requested schema "
                             "before using it."}
    if scelta == "decline":
        return {"esito": "decline", "risultato": {"action": "decline"}, "errore": None, "conforme": True,
                "messaggio": "The user explicitly refused: do not ask again right away, continue without the "
                             "data or explain what is missing."}
    if scelta == "cancel":
        return {"esito": "cancel", "risultato": {"action": "cancel"}, "errore": None, "conforme": True,
                "messaggio": "The user dismissed the request without choosing: stop the operation gracefully; "
                             "asking again later is acceptable."}
    return {"esito": "timeout", "risultato": None, "conforme": True,
            "errore": {"code": REQUEST_TIMEOUT, "message": "Request 'elicitation/create' timed out"},
            "messaggio": "No answer arrived. The client sends nothing on a timeout: -32001 (REQUEST_TIMEOUT) is an "
                         "internal code that the server's own MCP SDK raises when its read timeout elapses, not "
                         "something the client returns. On protocol 2026-07-28 there is not even that: the client "
                         "simply never retries the tool call. Stop waiting, release resources and report a clear "
                         "error instead of hanging."}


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
        app.run("streamable-http", host="127.0.0.1", port=a.http, streamable_http_path="/mcp",
                transport_security=sicurezza_trasporto())
