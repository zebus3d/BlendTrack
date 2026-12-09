"""``net.urlopen`` no lleva la autenticación a otro host al redirigir.

Se prueba contra dos servidores HTTP de verdad en ``127.0.0.1`` (sin red de
fuera): uno redirige y el otro apunta qué cabeceras le llegan. Con el
``urlopen`` de ``urllib`` a pelo, ``Authorization`` pasaba al segundo.
"""

import http.server
import ssl
import threading
import unittest
import urllib.request

from services import net


class _Recorder(http.server.BaseHTTPRequestHandler):
    """Contesta 200 y guarda la cabecera ``Authorization`` que recibe."""

    seen = []

    def do_GET(self):
        if self.path.startswith("/go"):
            # ``/go?<url>`` redirige a esa URL.
            self.send_response(302)
            self.send_header("Location", self.path.split("?", 1)[1])
            self.end_headers()
            return
        type(self).seen.append(self.headers.get("Authorization"))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


def _serve():
    handler = type("Handler", (_Recorder,), {"seen": []})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, handler


class SameHostAuthRedirectTests(unittest.TestCase):
    def setUp(self):
        self.origin, self.origin_seen = _serve()
        self.other, self.other_seen = _serve()
        for server in (self.origin, self.other):
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

    def _get(self, target):
        port = self.origin.server_address[1]
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/go?{target}",
            headers={"Authorization": "Basic secreto"})
        with net.urlopen(request, timeout=5,
                         context=ssl.create_default_context()) as response:
            return response.read()

    def test_no_pasa_la_autenticacion_a_otro_host(self):
        other = f"http://127.0.0.1:{self.other.server_address[1]}/file"
        self.assertEqual(self._get(other), b"ok")
        self.assertEqual(self.other_seen.seen, [None])

    def test_la_conserva_dentro_del_mismo_host(self):
        same = f"http://127.0.0.1:{self.origin.server_address[1]}/file"
        self.assertEqual(self._get(same), b"ok")
        self.assertEqual(self.origin_seen.seen, ["Basic secreto"])


if __name__ == "__main__":
    unittest.main()
