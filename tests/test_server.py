import asyncio
from types import SimpleNamespace

from mcp.server.mcpserver import Context

from elicitation_probe.server import (
    controlla_client,
    prova_elicitazione,
    simula_risposta,
    valida_schema,
)


def _capacita(form=False, url=False, vuota=False):
    if vuota:
        return SimpleNamespace(elicitation=SimpleNamespace(form=None, url=None))
    return SimpleNamespace(elicitation=SimpleNamespace(form={} if form else None, url={} if url else None))


class SessioneFinta:
    def __init__(self, capacita, risposta=None, attesa=0.0, errore=None):
        self.client_capabilities = capacita
        self.protocol_version = "2025-11-25"
        self.client_params = SimpleNamespace(client_info=SimpleNamespace(name="finto", version="1.0"))
        self.can_send_request = True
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


def _ctx(sessione):
    return SimpleNamespace(session=sessione, request_id="1", protocol_version=None)


# --- controlla_client ---

def test_controlla_client_senza_sessione():
    r = controlla_client(Context())
    assert r["connesso"] is False and r["elicitazione"] is False
    assert "No MCP session" in r["messaggio"]


def test_controlla_client_form_e_url():
    r = controlla_client(_ctx(SessioneFinta(_capacita(form=True, url=True))))
    assert r["elicitazione"] and r["form"] and r["url"]
    assert r["revisione_protocollo"] == "2025-11-25"
    assert r["client"] == {"nome": "finto", "versione": "1.0"}


def test_controlla_client_elicitazione_vuota_vale_form():
    r = controlla_client(_ctx(SessioneFinta(_capacita(vuota=True))))
    assert r["form"] is True and r["url"] is False


def test_controlla_client_non_dichiarata():
    r = controlla_client(_ctx(SessioneFinta(SimpleNamespace(elicitation=None))))
    assert r["connesso"] is True and r["elicitazione"] is False


# --- prova_elicitazione ---

def test_prova_elicitazione_senza_sessione():
    r = asyncio.run(prova_elicitazione(Context(), messaggio="Confermi la prova?", timeout_secondi=10))
    assert r["inviata"] is False and "No MCP session" in r["errore"]


def test_prova_elicitazione_accept():
    s = SessioneFinta(_capacita(form=True), SimpleNamespace(action="accept", content={"conferma": True}))
    r = asyncio.run(prova_elicitazione(_ctx(s), messaggio="Confermi la prova?", timeout_secondi=10))
    assert r["inviata"] and r["esito"] == "accept" and r["errore"] is None
    assert r["contenuto"] == {"conferma": True}
    assert s.inviate[0][0] == "Confermi la prova?"


def test_prova_elicitazione_contenuto_non_valido():
    s = SessioneFinta(_capacita(form=True), SimpleNamespace(action="accept", content={"conferma": "si"}))
    r = asyncio.run(prova_elicitazione(_ctx(s), timeout_secondi=10))
    assert r["esito"] == "accept" and "does not match" in r["errore"]


def test_prova_elicitazione_decline():
    s = SessioneFinta(_capacita(form=True), SimpleNamespace(action="decline", content=None))
    r = asyncio.run(prova_elicitazione(_ctx(s)))
    assert r["esito"] == "decline"


def test_prova_elicitazione_timeout():
    s = SessioneFinta(_capacita(form=True), attesa=5)
    r = asyncio.run(prova_elicitazione(_ctx(s), timeout_secondi=0.01))
    assert r["timeout_secondi"] == 1.0
    assert r["esito"] == "timeout" and "did not answer" in r["errore"]


def test_prova_elicitazione_client_senza_form():
    s = SessioneFinta(_capacita(url=True))
    r = asyncio.run(prova_elicitazione(_ctx(s)))
    assert r["inviata"] is False and s.inviate == []


def test_prova_elicitazione_errore_client():
    s = SessioneFinta(_capacita(form=True), errore=RuntimeError("boom"))
    r = asyncio.run(prova_elicitazione(_ctx(s)))
    assert r["esito"] == "errore" and "boom" in r["errore"]


def test_prova_elicitazione_timeout_massimo_da_env(monkeypatch):
    monkeypatch.setenv("ELICITATION_PROBE_MAX_TIMEOUT", "2")
    r = asyncio.run(prova_elicitazione(Context(), timeout_secondi=100))
    assert r["timeout_secondi"] == 2.0


# --- valida_schema ---

def test_valida_schema_esempio_api_key():
    r = valida_schema({"type": "object", "properties": {"api_key": {"type": "string"}}})
    assert r["valido"] is False
    assert r["campi_sensibili"][0]["campo"] == "api_key"


def test_valida_schema_valido():
    r = valida_schema({
        "type": "object",
        "properties": {
            "nome": {"type": "string", "title": "Name"},
            "email": {"type": "string", "format": "email"},
            "eta": {"type": "integer", "minimum": 0},
            "colore": {"type": "string", "enum": ["rosso", "verde"]},
            "ok": {"type": "boolean"},
        },
        "required": ["nome"],
    })
    assert r["valido"] is True, r["problemi"]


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
    r = valida_schema({"type": "string"})
    assert r["valido"] is False


def test_valida_schema_password_in_titolo():
    r = valida_schema({"type": "object", "properties": {"campo": {"type": "string", "title": "Password"}}})
    assert r["campi_sensibili"][0]["sembra"] == ["password"]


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


def test_simula_risposta_esito_sconosciuto():
    r = simula_risposta("forse")
    assert r["risultato"] is None and "Unknown outcome" in r["messaggio"]
