"""Correzione del difetto CPython gh-160429 per Windows con Python 3.12.

Quando un client resetta la connessione, `_ProactorBasePipeTransport._call_connection_lost` può
ricevere `ConnectionResetError` [WinError 10054] da `self._sock.shutdown()`. In quel caso Python 3.12
salta `close()` e `server._detach()`: in console compare il traceback, il socket resta aperto e
uvicorn non si spegne più, perché aspetta `server.wait_closed()` per sempre.

Python ha corretto il difetto il 5/11/2026 soltanto per 3.14 e 3.15 (https://github.com/python/cpython/issues/160429).
Qui riportiamo la stessa correzione: un `ConnectionError` di `shutdown()` vuol dire che la connessione
non c'è già più, quindi si ignora e si chiude comunque. Il corpo è quello di Python 3.12, con il solo
`try/except` in più. Per questo la correzione si applica soltanto su Windows con Python 3.12, l'unica
versione su cui il corpo è stato confrontato riga per riga; sulle altre versioni non tocca niente."""
import socket
import sys
from asyncio import proactor_events

ORIGINALE = proactor_events._ProactorBasePipeTransport._call_connection_lost


def _call_connection_lost(self, exc):
    if self._called_connection_lost:
        return
    try:
        self._protocol.connection_lost(exc)
    finally:
        if hasattr(self._sock, "shutdown") and self._sock.fileno() != -1:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except ConnectionError:     # il client ha già resettato: la connessione non c'è più
                pass
        self._sock.close()
        self._sock = None
        server = self._server
        if server is not None:
            server._detach()
            self._server = None
        self._called_connection_lost = True


_call_connection_lost._correzione_gh160429 = True


def applica() -> bool:
    """Applica la correzione se serve. Restituisce True se la correzione è attiva."""
    if sys.platform != "win32" or sys.version_info[:2] != (3, 12):
        return False
    classe = proactor_events._ProactorBasePipeTransport
    if not getattr(classe._call_connection_lost, "_correzione_gh160429", False):
        classe._call_connection_lost = _call_connection_lost
    return True
