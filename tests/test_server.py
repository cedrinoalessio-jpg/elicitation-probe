import asyncio
import json
import math
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver import Context
from mcp.server.transport_security import TransportSecurityMiddleware
from mcp.shared.exceptions import MCPError, NoBackChannelError
from mcp.types import ElicitResult, InputRequiredResult
from mcp.types.jsonrpc import CONNECTION_CLOSED

from elicitation_probe import server
from elicitation_probe.server import (
    controlla_client,
    prova_elicitazione,
    simula_risposta,
    valida_schema,
)

RADICE = Path(__file__).resolve().parent.parent
MODERNA = "2026-07-28"


def _capacita(form=False, url=False, vuota=False):
    if vuota:
        return SimpleNamespace(elicitation=SimpleNamespace(form=None, url=None))
    return SimpleNamespace(elicitation=SimpleNamespace(form={} if form else None, url={} if url else None))


class SessioneFinta:
    def __init__(self, capacita, risposta=None, attesa=0.0, errore=None, revisione="2025-11-25",
                 puo_inviare=True):
        self.client_capabilities = capacita
        self.protocol_version = revisione
        self.client_params = SimpleNamespace(client_info=SimpleNamespace(name="finto", version="1.0"))
        self.can_send_request = puo_inviare
        self._risposta = risposta
        self._attesa = attesa
        self._errore = errore
        self.inviate = []

    async def elicit_form(self, message, requested_schema, related_request_id=None):
        self.inviate.append((message, requested_schema))
        if self._attesa:
            await asyncio.sleep(self._attesa)
        if self._errore:
            raise self._errore
        return self._risposta


def _ctx(sessione, input_responses=None, request_state=None):
    return SimpleNamespace(session=sessione, request_id="1", protocol_version=None,
                           input_responses=input_responses, request_state=request_state)


def _prova(ctx, **kw):
    return asyncio.run(prova_elicitazione(ctx, **kw))


# --- controlla_client ---

def test_controlla_client_senza_sessione():
    r = controlla_client(Context())
    assert r["connesso"] is False and r["elicitazione"] is False
    assert "No MCP session" in r["messaggio"]


def test_controlla_client_form_e_url():
    r = controlla_client(_ctx(SessioneFinta(_capacita(form=True, url=True))))
    assert r["elicitazione"] and r["form"] and r["url"]
    assert r["revisione_protocollo"] == "2025-11-25"
    assert r["modalita_elicitazione"] == "richiesta dal server"
    assert r["client"] == {"nome": "finto", "versione": "1.0"}


def test_controlla_client_elicitazione_vuota_vale_form():
    r = controlla_client(_ctx(SessioneFinta(_capacita(vuota=True))))
    assert r["form"] is True and r["url"] is False


def test_controlla_client_non_dichiarata():
    r = controlla_client(_ctx(SessioneFinta(SimpleNamespace(elicitation=None))))
    assert r["connesso"] is True and r["elicitazione"] is False


def test_controlla_client_revisione_moderna():
    r = controlla_client(_ctx(SessioneFinta(_capacita(form=True), revisione=MODERNA)))
    assert r["modalita_elicitazione"] == "InputRequiredResult (2026-07-28)"
    assert "InputRequiredResult" in r["messaggio"] and "server-initiated" not in r["messaggio"]


def test_revisione_moderna_senza_supporto_input_required(monkeypatch):
    monkeypatch.setattr(server, "INPUT_REQUIRED_SUPPORTATO", False)
    atteso = ("client uses protocol revision 2026-07-28: elicitation goes through InputRequiredResult, "
              "which this probe cannot exercise yet")
    s = SessioneFinta(_capacita(form=True), revisione=MODERNA)
    c = controlla_client(_ctx(s))
    assert atteso in c["messaggio"]
    assert c["modalita_elicitazione"] == "InputRequiredResult (2026-07-28)"
    p = _prova(_ctx(s))
    assert atteso in p["errore"] and p["inviata"] is False and s.inviate == []
    assert "stateless" not in p["errore"]


# --- prova_elicitazione: revisione con handshake ---

def test_prova_elicitazione_senza_sessione():
    r = _prova(Context(), messaggio="Confermi la prova?", timeout_secondi=10)
    assert r["inviata"] is False and "No MCP session" in r["errore"]


def test_prova_elicitazione_accept():
    s = SessioneFinta(_capacita(form=True), SimpleNamespace(action="accept", content={"conferma": True}))
    r = _prova(_ctx(s), messaggio="Confermi la prova?", timeout_secondi=10)
    assert r["inviata"] and r["esito"] == "accept" and r["errore"] is None
    assert r["contenuto"] == {"conferma": True}
    assert r["modalita_elicitazione"] == "richiesta dal server"
    assert s.inviate[0][0] == "Confermi la prova?"


def test_prova_elicitazione_contenuto_non_valido():
    s = SessioneFinta(_capacita(form=True), SimpleNamespace(action="accept", content={"conferma": "si"}))
    r = _prova(_ctx(s), timeout_secondi=10)
    assert r["esito"] == "accept" and "does not match" in r["errore"]


def test_prova_elicitazione_decline():
    s = SessioneFinta(_capacita(form=True), SimpleNamespace(action="decline", content=None))
    assert _prova(_ctx(s))["esito"] == "decline"


def test_prova_elicitazione_timeout():
    s = SessioneFinta(_capacita(form=True), attesa=5)
    r = _prova(_ctx(s), timeout_secondi=0.01)
    assert r["timeout_secondi"] == 1.0 and r["avvisi"]
    assert r["esito"] == "timeout" and "did not answer" in r["errore"]


def test_prova_elicitazione_client_senza_form():
    s = SessioneFinta(_capacita(url=True))
    r = _prova(_ctx(s))
    assert r["inviata"] is False and s.inviate == []


def test_prova_elicitazione_canale_assente_su_revisione_vecchia():
    s = SessioneFinta(_capacita(form=True), puo_inviare=False)
    r = _prova(_ctx(s))
    assert r["tipo_errore"] == "canale_assente" and s.inviate == []


# --- prova_elicitazione: errori distinti ---

def test_prova_elicitazione_errore_mcp_del_client():
    s = SessioneFinta(_capacita(form=True), errore=MCPError(code=-32603, message="user refused"))
    r = _prova(_ctx(s))
    assert r["tipo_errore"] == "errore_mcp" and r["codice_errore"] == -32603
    assert "-32603" in r["errore"] and "user refused" in r["errore"]


def test_prova_elicitazione_connessione_chiusa():
    s = SessioneFinta(_capacita(form=True), errore=MCPError(code=CONNECTION_CLOSED, message="Connection closed"))
    r = _prova(_ctx(s))
    assert r["tipo_errore"] == "connessione_chiusa" and "closed" in r["errore"]
    s2 = SessioneFinta(_capacita(form=True), errore=ConnectionResetError("reset"))
    assert _prova(_ctx(s2))["tipo_errore"] == "connessione_chiusa"


def test_prova_elicitazione_risposta_malformata():
    try:
        ElicitResult.model_validate({"action": "forse"})
    except Exception as exc:
        errore = exc
    s = SessioneFinta(_capacita(form=True), errore=errore)
    r = _prova(_ctx(s))
    assert r["tipo_errore"] == "risposta_malformata" and "ElicitResult" in r["errore"]


def test_prova_elicitazione_canale_assente_eccezione():
    s = SessioneFinta(_capacita(form=True), errore=NoBackChannelError("elicitation/create"))
    r = _prova(_ctx(s))
    assert r["tipo_errore"] == "canale_assente" and "no channel" in r["errore"]


def test_prova_elicitazione_errore_inatteso():
    s = SessioneFinta(_capacita(form=True), errore=RuntimeError("boom"))
    r = _prova(_ctx(s))
    assert r["tipo_errore"] == "errore_inatteso" and "boom" in r["errore"]


# --- prova_elicitazione: timeout e messaggio ---

@pytest.mark.parametrize("valore", [math.nan, math.inf, -math.inf])
def test_timeout_non_finito_usa_predefinito(valore):
    r = _prova(Context(), timeout_secondi=valore)
    assert r["timeout_secondi"] == 10.0
    assert any("not finite" in a for a in r["avvisi"])


@pytest.mark.parametrize("valore", [0, -5, -0.5])
def test_timeout_zero_o_negativo_va_al_minimo(valore):
    r = _prova(Context(), timeout_secondi=valore)
    assert r["timeout_secondi"] == 1.0 and r["avvisi"]


def test_timeout_oltre_il_massimo():
    r = _prova(Context(), timeout_secondi=10_000)
    assert r["timeout_secondi"] == 300.0 and "maximum" in r["avvisi"][0]


def test_timeout_valido_senza_avvisi():
    r = _prova(Context(), timeout_secondi=10)
    assert r["timeout_secondi"] == 10.0 and r["avvisi"] == []


def test_prova_elicitazione_timeout_massimo_da_env(monkeypatch):
    monkeypatch.setenv("ELICITATION_PROBE_MAX_TIMEOUT", "2")
    assert _prova(Context(), timeout_secondi=100)["timeout_secondi"] == 2.0
    monkeypatch.setenv("ELICITATION_PROBE_MAX_TIMEOUT", "nan")
    assert _prova(Context(), timeout_secondi=100)["timeout_secondi"] == 100.0


def test_messaggio_troppo_lungo_non_invia_niente():
    s = SessioneFinta(_capacita(form=True), SimpleNamespace(action="accept", content={"conferma": True}))
    r = _prova(_ctx(s), messaggio="x" * 1001)
    assert r["inviata"] is False and s.inviate == []
    assert "1000" in r["errore"]
    ok = _prova(_ctx(s), messaggio="x" * 1000)
    assert ok["inviata"] is True


# --- prova_elicitazione: revisione 2026-07-28 (InputRequiredResult) ---

def test_prova_moderna_primo_giro_restituisce_input_required():
    s = SessioneFinta(_capacita(form=True), revisione=MODERNA)
    r = _prova(_ctx(s), messaggio="Confermi?")
    assert isinstance(r, InputRequiredResult)
    richiesta = r.input_requests[server.CHIAVE_PROVA]
    assert richiesta.params.message == "Confermi?"
    assert json.loads(r.request_state)["timeout"] == 10.0
    assert s.inviate == []


def test_prova_moderna_secondo_giro_accept():
    s = SessioneFinta(_capacita(form=True), revisione=MODERNA)
    stato = json.dumps({"inizio": time.time() - 0.5})
    risposte = {server.CHIAVE_PROVA: ElicitResult(action="accept", content={"conferma": True})}
    r = _prova(_ctx(s, risposte, stato))
    assert r["esito"] == "accept" and r["contenuto"] == {"conferma": True} and r["errore"] is None
    assert r["modalita_elicitazione"] == "InputRequiredResult (2026-07-28)"
    assert 0.4 <= r["secondi"] < 60


def test_prova_moderna_risposta_tardiva_e_timeout():
    s = SessioneFinta(_capacita(form=True), revisione=MODERNA)
    stato = json.dumps({"inizio": time.time() - 100})
    risposte = {server.CHIAVE_PROVA: ElicitResult(action="accept", content={"conferma": True})}
    r = _prova(_ctx(s, risposte, stato), timeout_secondi=5)
    assert r["esito"] == "timeout" and "beyond the timeout" in r["errore"]


def test_prova_moderna_ritentata_senza_risposta_o_stato_rotto():
    s = SessioneFinta(_capacita(form=True), revisione=MODERNA)
    r = _prova(_ctx(s, {}, "non json"))
    assert r["tipo_errore"] == "risposta_malformata"
    assert any("request_state" in a for a in r["avvisi"])


# --- valida_schema ---

def test_valida_schema_esempio_api_key():
    r = valida_schema({"type": "object", "properties": {"api_key": {"type": "string"}}})
    assert r["valido"] is True and r["sconsigliato"] is True and r["problemi"] == []
    assert r["campi_sensibili"][0]["campo"] == "api_key"
    assert any("STRONGLY DISCOURAGED" in a for a in r["avvisi"])


def test_valida_schema_valido():
    r = valida_schema({
        "type": "object",
        "properties": {
            "nome": {"type": "string", "title": "Name"},
            "email": {"type": "string", "format": "email"},
            "eta": {"type": "integer", "minimum": 0},
            "colore": {"type": "string", "enum": ["rosso", "verde"]},
            "taglia": {"type": "string", "oneOf": [{"const": "s", "title": "Small"}]},
            "tag": {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}},
            "ok": {"type": "boolean"},
        },
        "required": ["nome"],
    })
    assert r["valido"] is True, r["problemi"]
    assert r["sconsigliato"] is False


def test_valida_schema_annidato_e_required_errato():
    r = valida_schema({
        "type": "object",
        "properties": {"indirizzo": {"type": "object", "properties": {}}},
        "required": ["manca"],
    })
    assert r["valido"] is False
    testo = " ".join(r["problemi"])
    assert "flat" in testo and "manca" in testo


def test_valida_schema_radice_non_oggetto():
    assert valida_schema({"type": "string"})["valido"] is False


def test_valida_schema_password_in_titolo():
    r = valida_schema({"type": "object", "properties": {"campo": {"type": "string", "title": "Password"}}})
    assert r["campi_sensibili"][0]["sembra"] == ["password"]
    assert r["sconsigliato"] is True


def test_valida_schema_format_lista_non_solleva():
    r = valida_schema({"type": "object", "properties": {"e": {"type": "string", "format": ["email"]}}})
    assert r["valido"] is False and any("format" in p for p in r["problemi"])


def test_valida_schema_enum_numero_con_enumnames_non_solleva():
    r = valida_schema({"type": "object", "properties": {"x": {"type": "string", "enum": 5, "enumNames": ["a"]}}})
    assert r["valido"] is False and any("enum must be" in p for p in r["problemi"])


def test_valida_schema_oneof_anyof_items_enum_strani():
    r = valida_schema({"type": "object", "properties": {
        "a": {"type": "string", "oneOf": "x"},
        "b": {"type": "string", "oneOf": [{"const": 1}]},
        "c": {"type": "string", "anyOf": [{"const": "x"}]},
        "d": {"type": "array", "items": {"type": "string", "enum": 5}},
        "e": {"type": "array", "items": {"anyOf": [{"const": ["x"]}]}},
        "f": {"type": "array", "items": [1, 2]},
    }})
    testo = " ".join(r["problemi"])
    assert r["valido"] is False
    for campo in "abcdef":
        assert f"'{campo}'" in testo, campo


@pytest.mark.parametrize("schema", [
    {"type": "object", "properties": []},
    {"type": "object", "properties": {"x": []}},
    {"type": "object", "properties": {"x": {"type": {"a": 1}}}},
    {"type": "object", "properties": {"x": {"type": ["string", "null"]}}},
    {"type": "object", "properties": {"x": {"type": "string", "title": 5, "description": [1]}}},
    {"type": "object", "properties": {"x": {"type": "string", "minLength": "3", "default": 4}}},
    {"type": "object", "properties": {"x": {"type": "number", "minimum": "0", "default": [1]}}},
    {"type": "object", "properties": {"x": {"type": "boolean", "default": "yes"}}},
    {"type": "object", "properties": {"x": {"type": "string"}}, "required": {"x": 1}},
    {"type": "object", "properties": {"x": {"type": "string"}}, "required": [1, None]},
    {"type": ["object"], "properties": {"x": {"type": "string", "enumNames": {"a": 1}}}},
    {"type": "object", "properties": {"x": {"oneOf": [{"type": "string"}, {"type": "number"}]}}},
    {"type": "object", "properties": {"x": {"anyOf": [{"type": "string"}]}}},
    {"type": "object", "title": 3, "$schema": 1, "properties": {"x": {"type": "array", "minItems": -1,
                                                                    "default": "a", "items": {}}}},
    {"type": "object", "properties": {"x": {"type": "string", "pattern": {"bad": True}}}},
    {"type": "object", "properties": {"x": {"type": "string", "format": {"a": 1}, "enum": [[1]]}}},
    {"properties": None},
    {},
])
def test_valida_schema_mai_eccezioni(schema):
    r = valida_schema(schema)
    assert r["valido"] is False and r["problemi"]
    assert set(r) >= {"valido", "sconsigliato", "problemi", "avvisi", "campi_sensibili", "messaggio"}


def test_valida_schema_input_non_dizionario():
    for valore in (None, 5, "x", [1, 2]):
        assert valida_schema(valore)["valido"] is False


def test_valida_schema_protezione_generale(monkeypatch):
    def rotto(schema):
        raise KeyError("imprevisto")
    monkeypatch.setattr(server, "_valida", rotto)
    r = valida_schema({"type": "object"})
    assert r["valido"] is False and "KeyError" in r["problemi"][0]


@pytest.mark.parametrize("nome", ["max_tokens", "secretary", "compass", "bypass", "maxTokens", "passport_no"])
def test_valida_schema_falsi_positivi(nome):
    r = valida_schema({"type": "object", "properties": {nome: {"type": "string"}}})
    assert r["campi_sensibili"] == [], nome
    assert r["valido"] is True and r["sconsigliato"] is False


@pytest.mark.parametrize("nome", ["password", "api_key", "apiKey", "secret", "access_token", "API-Key",
                                  "client.secret", "userPassword"])
def test_valida_schema_veri_segreti(nome):
    r = valida_schema({"type": "object", "properties": {nome: {"type": "string"}}})
    assert r["campi_sensibili"] and r["campi_sensibili"][0]["certezza"] == "alta", nome
    assert r["sconsigliato"] is True and r["valido"] is True and r["problemi"] == []
    assert any("STRONGLY DISCOURAGED" in a for a in r["avvisi"])


def test_valida_schema_corrispondenze_dubbie_negli_avvisi():
    r = valida_schema({"type": "object", "properties": {
        "nota": {"type": "string", "description": "Do not paste your token here"},
        "pin": {"type": "string"},
    }})
    assert r["sconsigliato"] is False and r["valido"] is True
    assert all(s["certezza"] == "dubbia" for s in r["campi_sensibili"])
    assert len(r["campi_sensibili"]) == 2
    assert any("might ask" in a for a in r["avvisi"])


# --- simula_risposta ---

def test_simula_risposta_decline():
    r = simula_risposta("decline")
    assert r["risultato"] == {"action": "decline"} and r["errore"] is None


def test_simula_risposta_accept_cancel_timeout():
    assert simula_risposta("accept")["risultato"]["content"] == {"conferma": True}
    assert simula_risposta("accept", {"x": 1})["risultato"]["content"] == {"x": 1}
    assert simula_risposta("CANCEL")["risultato"] == {"action": "cancel"}
    t = simula_risposta("timeout")
    assert t["risultato"] is None and t["errore"]["code"] == -32001


def test_simula_risposta_accept_conforme_a_elicitresult():
    dati = {"s": "a", "n": 1.5, "i": 2, "b": False, "z": None, "l": ["a", "b"]}
    r = simula_risposta("accept", dati)
    assert r["conforme"] is True
    assert ElicitResult.model_validate(r["risultato"]).content == dati


@pytest.mark.parametrize("dati", [{"x": {"annidato": 1}}, {"x": [1, 2]}, {"x": [{"a": 1}]}, {"x": math.nan}])
def test_simula_risposta_accept_non_conforme(dati):
    r = simula_risposta("accept", dati)
    assert r["conforme"] is False and r["risultato"] is None
    assert r["problemi_contenuto"] and "not a valid ElicitResult" in r["messaggio"]


def test_simula_risposta_timeout_spiega_codice_interno():
    m = simula_risposta("timeout")["messaggio"]
    assert "-32001" in m and "internal" in m and "not something the client returns" in m


def test_simula_risposta_esito_sconosciuto():
    r = simula_risposta("forse")
    assert r["risultato"] is None and "Unknown outcome" in r["messaggio"]


# --- servizio HTTP: host ammessi ---

def test_host_ammessi_vuoti_solo_locale(monkeypatch):
    monkeypatch.delenv("ELICITATION_PROBE_ALLOWED_HOSTS", raising=False)
    s = server.sicurezza_trasporto()
    assert s.enable_dns_rebinding_protection is True
    mw = TransportSecurityMiddleware(s)
    assert mw._validate_host("127.0.0.1:8000") and mw._validate_host("localhost:8000")
    assert not mw._validate_host("mcp.example.com")


def test_host_ammessi_da_env(monkeypatch):
    monkeypatch.setenv("ELICITATION_PROBE_ALLOWED_HOSTS", " mcp.example.com , altro.example.org:8443,")
    s = server.sicurezza_trasporto()
    mw = TransportSecurityMiddleware(s)
    assert mw._validate_host("mcp.example.com") and mw._validate_host("mcp.example.com:443")
    assert mw._validate_host("altro.example.org:8443") and not mw._validate_host("altro.example.org:9999")
    assert mw._validate_origin("https://mcp.example.com")
    assert not mw._validate_host("cattivo.example.net")
    assert mw._validate_host("127.0.0.1:8000")


def test_main_http_passa_transport_security(monkeypatch):
    monkeypatch.setenv("ELICITATION_PROBE_ALLOWED_HOSTS", "mcp.example.com")
    chiamate = []
    monkeypatch.setattr(server.app, "run", lambda *a, **kw: chiamate.append((a, kw)))
    from elicitation_probe import correzione_proactor
    monkeypatch.setattr(correzione_proactor, "applica", lambda: False)
    server.main(["--http", "8123"])
    args, kw = chiamate[0]
    assert args == ("streamable-http",) and kw["port"] == 8123 and kw["host"] == "127.0.0.1"
    assert "mcp.example.com" in kw["transport_security"].allowed_hosts


# --- metadati e README ---

def test_descrizione_identica_inglese_e_breve():
    pyproject = tomllib.loads((RADICE / "pyproject.toml").read_text(encoding="utf-8"))
    server_json = json.loads((RADICE / "server.json").read_text(encoding="utf-8"))
    d = pyproject["project"]["description"]
    assert d == server_json["description"]
    assert len(d) <= 100 and d.endswith(".") and "elicitation" in d


def test_readme_documenta_le_variabili():
    readme = (RADICE / "README.md").read_text(encoding="utf-8")
    for v in ("ELICITATION_PROBE_MAX_TIMEOUT", "ELICITATION_PROBE_ALLOWED_HOSTS", "<!-- mcp-name:"):
        assert v in readme
