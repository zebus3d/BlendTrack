"""Lo que comparten todas las peticiones HTTP de la aplicación.

Son dos cosas. La primera, **cómo nos presentamos** (``User-Agent``). Hace
falta mandar uno propio porque varios servidores rechazan el de ``urllib``
(``Python-urllib/3.x``): ``download.blender.org`` contesta 403 y la API de
GitHub exige uno. Antes había cuatro copias de la cadena repartidas por
``api``, ``downloader``, ``forks`` y ``sources``, cada una con su versión
(alguna, una ``0.2`` de hace mucho). Una sola, con la versión real de la
aplicación, deja ver en los registros de los servidores qué versión pregunta.

``services/updater.py`` tiene la suya propia, ya construida igual.

La segunda, **abrir una petición que lleva credenciales** (``urlopen``): ver
su docstring.

No importa Qt.
"""

import urllib.parse
import urllib.request

from version import __version__

PROJECT_URL = "https://github.com/zebus3d/BlendTrack"

USER_AGENT = f"BlendTrack/{__version__} (+{PROJECT_URL})"


class _SameHostAuthRedirect(urllib.request.HTTPRedirectHandler):
    """Sigue las redirecciones, pero no lleva la autenticación a otro host.

    El ``HTTPRedirectHandler`` de ``urllib`` copia **todas** las cabeceras de
    la petición original a la nueva, ``Authorization`` incluida, vaya adonde
    vaya la redirección. Es lo contrario de lo que hacen ``requests`` o
    ``curl``: si el servidor del share de Bforartists redirigiera a un CDN (o
    a cualquier otro sitio), le entregaríamos las credenciales. Dentro del
    mismo host se conservan, porque ahí sí hacen falta.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            before = urllib.parse.urlparse(req.full_url)
            after = urllib.parse.urlparse(new.full_url)
            if (before.scheme, before.hostname, before.port) != (
                    after.scheme, after.hostname, after.port):
                new.remove_header("Authorization")
        return new


def urlopen(request, *, timeout, context):
    """``urllib.request.urlopen`` que no filtra ``Authorization`` al redirigir.

    Para las peticiones que pueden llevar credenciales (las descargas, que
    reciben las cabeceras de cada fuente, y el WebDAV de Bforartists). Se
    monta un *opener* propio en cada llamada en vez de ``install_opener``:
    cambiar el global afectaría a todas las peticiones de la app.
    """
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context), _SameHostAuthRedirect())
    return opener.open(request, timeout=timeout)
