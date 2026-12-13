"""Prove con un client MCP vero in memoria: il Client dell'SDK collegato al server nello stesso processo.

mode="legacy" usa l'handshake (2025-11-25): il server manda una richiesta elicitation/create.
Il modo predefinito, in processo, usa la revisione 2026-07-28: l'elicitazione passa da InputRequiredResult."""
import asyncio
import json

from mcp import Client
from mcp.types import ElicitResult, ErrorData

from elicitation_probe.server import app


def _rispondi(azione, contenuto=None, attesa=0.0):
    async def callback(context, params):
        if attesa:
            await asyncio.sleep(attesa)
        return ElicitResult(action=azione, content=contenuto)
    return callback


def _dati(risultato):
    assert not risultato.is_error, risultato.content
    sc = risultato.structured_content
    if sc is not None:
        return sc["result"] if list(sc) == ["result"] else sc
    return json.loads(risultato.content[0].text)


def _chiama(strumento, argomenti=None, **opzioni_client):
    async def corri():
        async with Client(app, **opzioni_client) as client:
            return _dati(await client.call_tool(strumento, argomenti or {}))
    return asyncio.run(corri())


# --- revisione con handshake: richiesta dal server ---

def test_client_vero_legacy_controlla_client():
    r = _chiama("controlla_client", mode="legacy", elicitation_callback=_rispondi("accept", {"conferma": True}))
    assert r["elicitazione"] is True and r["form"] is True
    assert r["revisione_protocollo"] != "2026-07-28"
    assert r["modalita_elicitazione"] == "richiesta dal server"


def test_client_vero_legacy_accept():
    r = _chiama("prova_elicitazione", {"messaggio": "Confermi la prova?", "timeout_secondi": 10},
                mode="legacy", elicitation_callback=_rispondi("accept", {"conferma": True}))
    assert r["inviata"] is True and r["esito"] == "accept"
    assert r["contenuto"] == {"conferma": True} and r["errore"] is None


def test_client_vero_legacy_decline():
    r = _chiama("prova_elicitazione", {"messaggio": "Confermi?"}, mode="legacy",
                elicitation_callback=_rispondi("decline"))
    assert r["esito"] == "decline" and r["errore"] is None


def test_client_vero_legacy_errore_mcp():
    async def rifiuta(context, params):
        return ErrorData(code=-32042, message="no thanks")
    r = _chiama("prova_elicitazione", {}, mode="legacy", elicitation_callback=rifiuta)
    assert r["tipo_errore"] == "errore_mcp" and r["codice_errore"] == -32042


def test_client_vero_legacy_timeout():
    r = _chiama("prova_elicitazione", {"timeout_secondi": 1}, mode="legacy",
                elicitation_callback=_rispondi("accept", {"conferma": True}, attesa=5))
    assert r["esito"] == "timeout" and 0.9 <= r["secondi"] < 4


def test_client_vero_senza_capacita_di_elicitazione():
    c = _chiama("controlla_client", mode="legacy")
    assert c["connesso"] is True and c["elicitazione"] is False
    p = _chiama("prova_elicitazione", {}, mode="legacy")
    assert p["inviata"] is False and "did not declare" in p["errore"]


# --- revisione 2026-07-28: InputRequiredResult ---

def test_client_vero_moderno_controlla_client():
    r = _chiama("controlla_client", elicitation_callback=_rispondi("accept", {"conferma": True}))
    assert r["revisione_protocollo"] == "2026-07-28"
    assert r["modalita_elicitazione"] == "InputRequiredResult (2026-07-28)"
    assert r["elicitazione"] is True


def test_client_vero_moderno_accept():
    r = _chiama("prova_elicitazione", {"messaggio": "Confermi la prova?", "timeout_secondi": 10},
                elicitation_callback=_rispondi("accept", {"conferma": True}))
    assert r["inviata"] is True and r["esito"] == "accept"
    assert r["contenuto"] == {"conferma": True} and r["errore"] is None
    assert r["modalita_elicitazione"] == "InputRequiredResult (2026-07-28)"
    assert "stateless" not in json.dumps(r)


def test_client_vero_moderno_decline():
    r = _chiama("prova_elicitazione", {}, elicitation_callback=_rispondi("decline"))
    assert r["esito"] == "decline"


def test_client_vero_moderno_risposta_tardiva_e_timeout():
    r = _chiama("prova_elicitazione", {"messaggio": "Confermi?", "timeout_secondi": 1},
                elicitation_callback=_rispondi("accept", {"conferma": True}, attesa=1.5))
    assert r["revisione_protocollo"] == "2026-07-28"
    assert r["esito"] == "timeout" and r["tipo_errore"] == "timeout"
    assert r["secondi"] >= 1.4 and "beyond the timeout" in r["errore"]
    assert r["contenuto"] is None


def test_client_vero_vede_l_etichetta_di_prova():
    visti = []

    async def callback(context, params):
        visti.append(params.message)
        return ElicitResult(action="decline")
    _chiama("prova_elicitazione", {"messaggio": "Confermi?"}, elicitation_callback=callback)
    _chiama("prova_elicitazione", {"messaggio": "Confermi?"}, mode="legacy", elicitation_callback=callback)
    assert visti == ["[elicitation-probe TEST] Confermi?"] * 2


def test_client_vero_messaggio_con_link_non_arriva():
    visti = []

    async def callback(context, params):
        visti.append(params.message)
        return ElicitResult(action="accept", content={"conferma": True})
    r = _chiama("prova_elicitazione", {"messaggio": "Login su https://example.com"}, elicitation_callback=callback)
    assert r["tipo_errore"] == "messaggio_rifiutato" and visti == []


def test_client_vero_moderno_senza_capacita():
    c = _chiama("controlla_client")
    assert c["elicitazione"] is False
    p = _chiama("prova_elicitazione", {})
    assert p["inviata"] is False and "did not declare" in p["errore"]


# --- avviso sul cancel troppo veloce (client non interattivo) ---

def _ha_avviso_cancel_veloce(r):
    return any("too fast for a person" in a for a in r["avvisi"])


def test_client_vero_legacy_cancel_veloce_avvisa():
    r = _chiama("prova_elicitazione", {"messaggio": "Confermi?"}, mode="legacy",
                elicitation_callback=_rispondi("cancel"))
    assert r["esito"] == "cancel" and r["errore"] is None and r["tipo_errore"] is None
    assert r["secondi"] < 1 and _ha_avviso_cancel_veloce(r)
    assert any("claude -p" in a for a in r["avvisi"])


def test_client_vero_moderno_cancel_veloce_avvisa():
    r = _chiama("prova_elicitazione", {"messaggio": "Confermi?"}, elicitation_callback=_rispondi("cancel"))
    assert r["modalita_elicitazione"] == "InputRequiredResult (2026-07-28)"
    assert r["esito"] == "cancel" and r["errore"] is None and r["tipo_errore"] is None
    assert r["secondi"] < 1 and _ha_avviso_cancel_veloce(r)


def test_client_vero_cancel_lento_non_avvisa():
    for opzioni in ({"mode": "legacy"}, {}):
        r = _chiama("prova_elicitazione", {"messaggio": "Confermi?", "timeout_secondi": 10},
                    elicitation_callback=_rispondi("cancel", attesa=1.1), **opzioni)
        assert r["esito"] == "cancel" and r["secondi"] >= 1
        assert not _ha_avviso_cancel_veloce(r)


def test_client_vero_accept_e_decline_veloci_non_avvisano():
    for opzioni in ({"mode": "legacy"}, {}):
        a = _chiama("prova_elicitazione", {"messaggio": "Confermi?"},
                    elicitation_callback=_rispondi("accept", {"conferma": True}), **opzioni)
        d = _chiama("prova_elicitazione", {"messaggio": "Confermi?"},
                    elicitation_callback=_rispondi("decline"), **opzioni)
        assert a["esito"] == "accept" and d["esito"] == "decline"
        assert a["secondi"] < 1 and d["secondi"] < 1
        assert not _ha_avviso_cancel_veloce(a) and not _ha_avviso_cancel_veloce(d)


def test_avviso_cancel_veloce_senza_secondi_o_al_limite():
    from elicitation_probe.server import CANCEL_TROPPO_VELOCE, _avvisa_cancel_veloce
    for secondi, esito in ((None, "cancel"), (CANCEL_TROPPO_VELOCE, "cancel"), (0.01, "timeout"),
                           (0.01, "errore")):
        base = {"esito": esito, "secondi": secondi, "avvisi": [], "errore": None, "tipo_errore": None}
        _avvisa_cancel_veloce(base)
        assert base["avvisi"] == [] and base["esito"] == esito
    base = {"esito": "cancel", "secondi": 0.006, "avvisi": [], "errore": None, "tipo_errore": None}
    _avvisa_cancel_veloce(base)
    assert len(base["avvisi"]) == 1 and "0.006 s" in base["avvisi"][0]
    assert base["esito"] == "cancel" and base["errore"] is None and base["tipo_errore"] is None


def test_client_vero_altri_strumenti():
    v = _chiama("valida_schema", {"schema": {"type": "object", "properties": {"api_key": {"type": "string"}}}})
    assert v["sconsigliato"] is True
    s = _chiama("simula_risposta", {"esito": "decline"})
    assert s["risultato"] == {"action": "decline"}
