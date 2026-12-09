import json
import os
import struct
import sys
import tarfile
import tempfile
import unittest
import zipfile
from unittest import mock
from pathlib import Path

import services.settings as settings_module
from model.build import Build, favorite_key
from services import (api, channels, detector, elevate, exe_version, installed,
                      macos_dmg, tls)
from services.extractor import extract, is_archive


def fake_windows_exe(major, minor, patch):
    """Un ``.exe`` mínimo con un recurso de versión, para probar el lector.

    Se monta a mano porque el CI corre en Linux y no hay ningún binario de
    Windows cerca: cabecera DOS que apunta a la de PE, una sección ``.rsrc`` y,
    dentro, el árbol de recursos (tipo 16 → nombre → idioma) con el bloque
    ``VS_VERSIONINFO`` que lee ``services.exe_version``.
    """
    key = "VS_VERSION_INFO".encode("utf-16-le") + b"\0\0"
    padding = b"\0" * (-(6 + len(key)) % 4)
    high = (major << 16) | minor
    low = patch << 16
    fixed = struct.pack("<13I", 0xFEEF04BD, 0x10000, high, low, high, low,
                        0x3F, 0, 0x40004, 1, 0, 0, 0)
    info = struct.pack("<HHH", 6 + len(key) + len(padding) + len(fixed), 52, 0)
    info += key + padding + fixed

    data = bytearray(0x300 + len(info))
    data[0:2] = b"MZ"
    struct.pack_into("<I", data, 0x3C, 0x40)         # dónde empieza la PE
    data[0x40:0x44] = b"PE\0\0"
    struct.pack_into("<H", data, 0x46, 1)            # una sección
    struct.pack_into("<H", data, 0x54, 0xE0)         # tamaño de la opcional
    struct.pack_into("<H", data, 0x58, 0x10B)        # PE32
    # Directorio de recursos: la entrada número 2 de la tabla.
    struct.pack_into("<II", data, 0x58 + 96 + 16, 0x1000, 0x200)
    data[0x138:0x13D] = b".rsrc"
    struct.pack_into("<IIII", data, 0x140, 0x200, 0x1000, 0x200, 0x200)
    # Raíz → tipo 16 → nombre 1 → idioma 1033 → bloque de datos.
    struct.pack_into("<HH", data, 0x20C, 0, 1)
    struct.pack_into("<II", data, 0x210, 16, 0x80000018)
    struct.pack_into("<HH", data, 0x224, 0, 1)
    struct.pack_into("<II", data, 0x228, 1, 0x80000030)
    struct.pack_into("<HH", data, 0x23C, 0, 1)
    struct.pack_into("<II", data, 0x240, 1033, 0x48)
    struct.pack_into("<IIII", data, 0x248, 0x1100, len(info), 0, 0)
    data[0x300:] = info
    return bytes(data)


def make_build(version, risk, branch, filename, platform="linux", arch="x86_64", mtime=0,
               build_hash="", experimental=False):
    return Build(version, branch, risk, platform, arch, "https://example/" + filename, filename,
                 mtime=mtime, build_hash=build_hash, experimental=experimental)


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.builds = [
            make_build("5.2.1", "stable", "v52", "b-5.2.1-linux.x86_64.tar.xz", mtime=100),
            make_build("5.3.0", "alpha", "main", "b-5.3.0-alpha-linux.x86_64.tar.xz", mtime=200),
            make_build("4.5.5", "stable", "v45", "b-4.5.5-linux.x86_64.tar.xz", mtime=50),
            make_build("5.2.0", "stable", "v52", "b-5.2.0-windows.amd64.zip", platform="windows", arch="amd64"),
        ]

    def test_available_filters_platform_and_arch(self):
        result = api.available_for(self.builds, "linux", "x86_64")
        self.assertEqual(len(result), 3)
        self.assertTrue(all(build.platform == "linux" for build in result))

    def test_available_sorted_desc(self):
        result = api.available_for(self.builds, "linux", "x86_64")
        self.assertEqual(result[0].version, "5.3.0")
        self.assertEqual(result[-1].version, "4.5.5")

    def test_available_prefers_extension(self):
        builds = [
            make_build("5.2.1", "stable", "v52", "b-linux.x86_64.tar.xz", mtime=1),
            make_build("5.2.1", "stable", "v52", "b-linux.x86_64.zip", mtime=2),
        ]
        result = api.available_for(builds, "linux", "x86_64")
        self.assertEqual(len(result), 1)
        self.assertTrue(result[0].filename.endswith(".tar.xz"))

    def test_to_build(self):
        entry = {
            "version": "5.2.1",
            "branch": "v52",
            "risk_id": "stable",
            "platform": "linux",
            "architecture": "x86_64",
            "url": "https://example/f.tar.xz",
            "file_name": "f.tar.xz",
            "file_size": 123,
            "checksum": "ABC",
            "file_mtime": 10,
            "hash": "b787619620d1",
        }
        build = api._to_build(entry)
        self.assertEqual(build.version, "5.2.1")
        self.assertEqual(build.checksum, "ABC")
        self.assertEqual(build.build_hash, "b787619620d1")
        self.assertTrue(build.is_lts)

    def test_to_build_experimental_flag(self):
        entry = {
            "version": "4.5.0", "branch": "geometry-nodes", "risk_id": "alpha",
            "platform": "linux", "architecture": "x86_64", "url": "u",
            "file_name": "f.tar.xz",
        }
        self.assertTrue(api._to_build(entry, experimental=True).experimental)
        self.assertFalse(api._to_build(entry).experimental)

    def test_available_no_mezcla_blender_y_fork_de_la_misma_version(self):
        """Bforartists 5.2.0 y Blender 5.2.0 comparten número: no se pisan."""
        blender = make_build("5.2.0", "stable", "v52", "b.tar.xz", mtime=1)
        bfa = make_build("5.2.0", "stable", "bforartists", "f.tar.xz", mtime=1)
        bfa.fork = "bforartists"
        result = api.available_for([blender, bfa], "linux", "x86_64")
        self.assertEqual(len(result), 2)
        self.assertEqual(sorted(b.fork for b in result), ["", "bforartists"])

    def test_una_plataforma_de_fork_sin_el_formato_preferido_no_desaparece(self):
        """UPBGE en Linux solo publica .tar.gz: no puede caer por no ser .xz.

        La preferencia de formato se aplicaba al conjunto entero, así que en
        cuanto hubiera un .tar.xz de Blender, todas las versiones de UPBGE
        (Linux) desaparecían de la tienda.
        """
        blender = make_build("5.2.0", "stable", "v52", "b.tar.xz", mtime=1)
        upbge = make_build("0.53", "alpha", "upbge-weekly",
                           "upbge-0.53.tar.gz", mtime=1)
        upbge.fork = "upbge"
        result = api.available_for([blender, upbge], "linux", "x86_64")
        self.assertEqual(sorted(b.fork for b in result), ["", "upbge"])

    def test_windows_amd64_se_normaliza_y_coincide_con_el_filtro(self):
        # La API llama "amd64" a la arquitectura de Windows; la barra de filtros
        # pide "x86_64". Sin normalizar, elegir Windows dejaba la tienda vacía.
        entry = {
            "version": "5.2.1", "branch": "v52", "risk_id": "stable",
            "platform": "windows", "architecture": "amd64", "url": "u",
            "file_name": "blender-5.2.1-windows-x64.zip",
            "file_extension": "zip",
        }
        build = api._to_build(entry)
        self.assertEqual(build.arch, "x86_64")
        self.assertEqual(len(api.available_for([build], "windows", "x86_64")), 1)
        # Y el nombre sin normalizar (el que pedía el filtro antes) no encuentra
        # nada: eso era el bug.
        self.assertEqual(api.available_for([build], "windows", "amd64"), [])

    def test_available_prefers_dmg_on_darwin(self):
        # En macOS la API solo publica .dmg; que quede claro en los tests,
        # porque de ahí viene que no se pueda extraer.
        builds = [
            make_build("5.2.1", "stable", "v52", "b-darwin.arm64.dmg",
                       platform="darwin", arch="arm64"),
        ]
        result = api.available_for(builds, "darwin", "arm64")
        self.assertEqual(len(result), 1)
        self.assertTrue(result[0].filename.endswith(".dmg"))

    def test_load_cache_ignores_unknown_fields(self):
        # Un caché escrito por una versión anterior de la app no debe dejar la
        # tienda vacía por traer un campo que ya no existe.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "builds.json"
            payload = {
                "saved_at": 10 ** 12,
                "builds": [{
                    "version": "5.2.1", "branch": "v52", "risk": "stable",
                    "platform": "linux", "arch": "x86_64", "url": "u",
                    "filename": "f.tar.xz", "campo_que_ya_no_existe": "x",
                }],
            }
            path.write_text(json.dumps(payload), encoding="utf-8")
            original = api.cache_path
            api.cache_path = lambda: path
            try:
                builds = api.load_cache()
            finally:
                api.cache_path = original
            self.assertEqual(len(builds), 1)
            self.assertEqual(builds[0].version, "5.2.1")

    def test_304_reutiliza_la_cache(self):
        """Si el listado no cambió, no se vuelve a bajar: se usa la caché."""
        cached = [
            make_build("5.2.1", "stable", "v52", "b.tar.xz"),
            make_build("5.3.0", "alpha", "main", "b.tar.xz", experimental=True),
        ]
        with mock.patch.object(api, "_fetch_json",
                               return_value=(None, "etag")):
            builds, etags = api.fetch_builds(
                etags={api.API_URL: "e1", api.EXPERIMENTAL_URL: "e2"},
                cached=cached)
        self.assertEqual(builds, cached)
        # Sin respuesta nueva, se conserva el etag que ya teníamos.
        self.assertEqual(etags[api.API_URL], "e1")

    def test_guarda_y_lee_los_etags(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "builds.json"
            original = api.cache_path
            api.cache_path = lambda: path
            try:
                api.save_cache([], {api.API_URL: "abc"})
                self.assertEqual(api.load_etags(), {api.API_URL: "abc"})
            finally:
                api.cache_path = original

    def test_fetch_json_304_devuelve_none(self):
        import urllib.error

        error = urllib.error.HTTPError("https://x", 304, "Not Modified", {},
                                       None)
        with mock.patch.object(api.urllib.request, "urlopen", side_effect=error):
            self.assertEqual(api._fetch_json("https://x", etag="e"),
                             (None, "e"))


class GetBuildsTests(unittest.TestCase):
    """``api.get_builds``: el listado y su caché en disco, sin red."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.object(api, "cache_dir",
                                    lambda: Path(self.tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        self.blender = make_build("5.2.1", "stable", "v52", "blender-5.2.1.tar.xz")
        self.bfa = Build("5.2.0", "bforartists", "stable", "linux", "x86_64",
                         "https://cloud.bforartists.de/x", "Bforartists-5.2.0.tar.xz",
                         fork="bforartists")

    def test_si_no_se_puede_guardar_el_cache_se_devuelve_lo_descargado(self):
        """Un disco lleno o sin permiso no puede tirar el listado recién bajado."""
        fresh = [self.blender]
        with mock.patch.object(api, "fetch_builds", return_value=(fresh, {})), \
                mock.patch.object(api, "save_cache",
                                  side_effect=OSError("disco lleno")):
            self.assertEqual(api.get_builds(force=True), fresh)

    def test_el_cache_no_trae_versiones_de_un_fork_apagado(self):
        """Un caché escrito con Bforartists encendido no la enseña al apagarlo."""
        api.save_cache([self.blender, self.bfa])
        self.assertEqual(api.get_builds(forks=()), [self.blender])
        self.assertEqual(api.get_builds(forks=("bforartists",)),
                         [self.blender, self.bfa])

    def test_sin_red_el_cache_viejo_tampoco_trae_forks_apagados(self):
        api.save_cache([self.blender, self.bfa])
        with mock.patch.object(api, "fetch_builds",
                               side_effect=OSError("sin red")):
            self.assertEqual(api.get_builds(force=True, forks=()),
                             [self.blender])


class ChannelFilterTests(unittest.TestCase):
    """Filtro de canal de la tienda (incluidas las ramas experimentales)."""

    def _builds(self):
        return [
            make_build("5.2.1", "stable", "v52", "b.tar.xz", mtime=1),
            make_build("5.3.0", "alpha", "main", "b.tar.xz", mtime=2),
            make_build("4.5.13", "stable", "v45", "b.tar.xz", mtime=3),
            make_build("4.5.0", "alpha", "geometry-nodes", "b.tar.xz", mtime=4,
                       experimental=True),
        ]

    def test_experimental_only_in_its_own_channel(self):
        builds = self._builds()
        experimental = api.filter_builds(builds, "experimental")
        self.assertEqual([build.branch for build in experimental], ["geometry-nodes"])
        # "Todas" las incluye (es literalmente todas); los canales concretos no.
        self.assertIn("geometry-nodes",
                      [b.branch for b in api.filter_builds(builds, "all")])
        for channel in ("lts", "stable", "daily"):
            selected = api.filter_builds(builds, channel)
            self.assertNotIn("geometry-nodes", [build.branch for build in selected])

    def test_channels_keep_their_meaning(self):
        builds = self._builds()
        self.assertEqual(len(api.filter_builds(builds, "lts")), 2)
        self.assertEqual(len(api.filter_builds(builds, "stable")), 0)
        self.assertEqual(len(api.filter_builds(builds, "daily")), 1)
        # "Todas" enseña el catálogo entero, experimentales incluidas.
        self.assertEqual(len(api.filter_builds(builds, "all")), 4)

    def test_search(self):
        builds = self._builds()
        result = api.filter_builds(builds, "all", "5.3")
        self.assertEqual([build.version for build in result], ["5.3.0"])

    def test_cada_fork_en_su_canal_y_fuera_de_los_demas(self):
        bfa = make_build("5.2.0", "stable", "bforartists", "f.tar.xz")
        bfa.fork = "bforartists"
        upbge = make_build("0.53", "alpha", "upbge-weekly", "f.tar.gz")
        upbge.fork = "upbge"
        upbge.experimental = True
        builds = self._builds() + [bfa, upbge]

        self.assertEqual(
            [b.fork for b in api.filter_builds(builds, "bforartists")],
            ["bforartists"])
        self.assertEqual(
            [b.fork for b in api.filter_builds(builds, "upbge")], ["upbge"])
        # "Todas" mezcla los forks con Blender (es el catálogo entero).
        self.assertEqual(
            {b.fork for b in api.filter_builds(builds, "all")},
            {"", "bforartists", "upbge"})
        # Los canales concretos de Blender no mezclan forks: son otros programas.
        for channel in ("lts", "stable", "daily"):
            selected = api.filter_builds(builds, channel)
            self.assertTrue(all(not b.fork for b in selected), channel)
        # El de experimentales tampoco se traga las alfa de UPBGE.
        self.assertTrue(all(not b.fork
                            for b in api.filter_builds(builds, "experimental")))

    def test_favoritos_incluye_forks(self):
        bfa = make_build("5.2.0", "stable", "bforartists", "f.tar.xz")
        bfa.fork = "bforartists"
        marked = [bfa.favorite_key]
        result = api.filter_builds([bfa], "favorites", favorites=marked)
        self.assertEqual([b.fork for b in result], ["bforartists"])


class FavoriteFilterTests(unittest.TestCase):
    """El canal "Favoritos" es transversal: no es un canal de Blender."""

    def _builds(self):
        return [
            make_build("4.5.13", "stable", "v45", "a.tar.xz"),
            make_build("5.3.0", "alpha", "main", "b.tar.xz"),
            make_build("4.5.0", "alpha", "geometry-nodes", "c.tar.xz",
                       experimental=True),
        ]

    def test_solo_las_marcadas(self):
        builds = self._builds()
        marked = [favorite_key("v45", "4.5.13")]
        selected = api.filter_builds(builds, "favorites", "", marked)
        self.assertEqual([b.version for b in selected], ["4.5.13"])

    def test_incluye_experimentales_si_estan_marcadas(self):
        # A diferencia del resto de canales, aquí no se excluyen: si la has
        # marcado, la quieres ver.
        builds = self._builds()
        marked = [favorite_key("geometry-nodes", "4.5.0")]
        selected = api.filter_builds(builds, "favorites", "", marked)
        self.assertEqual([b.version for b in selected], ["4.5.0"])

    def test_la_busqueda_sigue_aplicando(self):
        builds = self._builds()
        marked = [b.favorite_key for b in builds]
        selected = api.filter_builds(builds, "favorites", "5.3", marked)
        self.assertEqual([b.version for b in selected], ["5.3.0"])

    def test_sin_marcadas_sale_vacio(self):
        self.assertEqual(api.filter_builds(self._builds(), "favorites"), [])


class ExeVersionTests(unittest.TestCase):
    """La versión exacta dentro del ``.exe`` de Windows.

    El instalador oficial crea ``Blender 5.2`` aunque sea la 5.2.3, así que el
    nombre de la carpeta no basta: el número de verdad está en el recurso de
    versión del ejecutable (el que enseña el Explorador en Propiedades).
    """

    def _write(self, folder, data):
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "blender.exe"
        path.write_bytes(data)
        return path

    def test_lee_los_numeros_del_recurso_de_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(Path(tmp), fake_windows_exe(5, 2, 3))
            self.assertEqual(exe_version.file_version(path), "5.2.3")

    def test_el_parche_en_cero_se_conserva(self):
        # ``5.2.0`` es una versión de verdad: recortarla a ``5.2`` la dejaría
        # sin emparejar con la 5.2.0 de la tienda.
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(Path(tmp), fake_windows_exe(5, 2, 0))
            self.assertEqual(exe_version.file_version(path), "5.2.0")

    def test_la_revision_se_ignora(self):
        # Blender deja el cuarto número a cero: la versión comparable es la de
        # la tienda (5.2.3), no 5.2.3.0.
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(Path(tmp), fake_windows_exe(4, 5, 13))
            self.assertEqual(exe_version.file_version(path), "4.5.13")

    def test_un_fichero_que_no_es_un_ejecutable_no_inventa_nada(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(Path(tmp), b"#!/bin/sh\necho hola\n")
            self.assertEqual(exe_version.file_version(path), "")

    def test_un_ejecutable_cortado_no_revienta(self):
        with tempfile.TemporaryDirectory() as tmp:
            completo = fake_windows_exe(5, 2, 3)
            for corte in (0, 10, 0x50, 0x150, 0x250, 0x310):
                with self.subTest(corte=corte):
                    path = self._write(Path(tmp), completo[:corte])
                    self.assertEqual(exe_version.file_version(path), "")

    def test_sin_recurso_de_version_se_queda_en_blanco(self):
        # Un PE válido pero sin sección de recursos (o con ella vacía).
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(Path(tmp), fake_windows_exe(5, 2, 3)[:0x200])
            self.assertEqual(exe_version.file_version(path), "")

    def test_una_ruta_que_no_existe_no_revienta(self):
        self.assertEqual(exe_version.file_version("/nonexistent/blender.exe"), "")


class InstalledTests(unittest.TestCase):
    def test_scan_finds_versions_and_executable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "blender-4.5.13-linux-x64"
            folder.mkdir()
            (folder / "blender").write_text("#!/bin/sh\n")
            (root / "not-a-build").mkdir()
            results = installed.scan_folders([root], "linux")
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0].version, "4.5.13")
            self.assertIsNotNone(results[0].executable)

    def test_una_instalacion_del_instalador_lee_su_parche(self):
        """El instalador oficial crea ``Blender 5.2`` aunque sea la 5.2.3.

        Leyendo solo el nombre, la app la tenía por una 5.2 y le ofrecía
        "actualizar" a la 5.2.3 que ya estaba instalada. El parche se lee del
        recurso de versión del ejecutable.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "Blender 5.2"
            folder.mkdir()
            (folder / "blender.exe").write_bytes(fake_windows_exe(5, 2, 3))
            results = installed.scan_folders([root], "windows")
            self.assertEqual([entry.version for entry in results], ["5.2.3"])

    def test_una_instalacion_del_instalador_ya_no_pide_actualizarse(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "Blender 5.2"
            folder.mkdir()
            (folder / "blender.exe").write_bytes(fake_windows_exe(5, 2, 3))
            entries = installed.scan_folders([root], "windows")
            builds = [make_build("5.2.3", "stable", "v52", "b.zip",
                                 platform="windows")]
            self.assertEqual(installed.available_updates(entries, builds), [])

    def test_un_nombre_que_dice_la_serie_a_proposito_no_se_toca(self):
        """``blender-2.79b-windows64`` dice 2.79 y así empareja con la tienda.

        El ejecutable sabe más, pero cambiar 2.79 por 2.79.7 dejaría de
        emparejarlo con la build 2.79b de la tienda, y la app volvería a
        ofrecer descargarla.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "blender-2.79b-windows64"
            folder.mkdir()
            (folder / "blender.exe").write_bytes(fake_windows_exe(2, 79, 7))
            results = installed.scan_folders([root], "windows")
            self.assertEqual([entry.version for entry in results], ["2.79"])

    def test_apuntar_la_propia_instalacion_la_reconoce(self):
        """Quien añade ``...\\Blender Foundation\\Blender 5.2`` tal cual.

        Antes solo se miraban los hijos de cada carpeta (``5.2/``) y la lista
        salía vacía.
        """
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "Blender 5.2"
            (folder / "5.2" / "scripts").mkdir(parents=True)
            (folder / "blender.exe").write_bytes(fake_windows_exe(5, 2, 3))
            results = installed.scan_folders([folder], "windows")
            self.assertEqual([(entry.version, entry.path, entry.root)
                              for entry in results],
                             [("5.2.3", folder, folder)])

    def test_una_biblioteca_sin_ejecutable_sigue_mirando_dentro(self):
        # El nombre dice "Blender 4.5", pero es una carpeta que guarda
        # versiones: sin ejecutable en la raíz no se toma por una instalación.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Blender 4.5 builds"
            inner = root / "blender-4.5.13-linux-x64"
            inner.mkdir(parents=True)
            (inner / "blender").write_text("")
            results = installed.scan_folders([root], "linux")
            self.assertEqual([entry.version for entry in results], ["4.5.13"])

    def test_sin_poder_leer_el_ejecutable_se_queda_la_serie(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "Blender 5.2"
            folder.mkdir()
            (folder / "blender.exe").write_text("no es un ejecutable")
            results = installed.scan_folders([root], "windows")
            self.assertEqual([entry.version for entry in results], ["5.2"])

    def test_scan_missing_folder(self):
        self.assertEqual(
            installed.scan_folders(["/nonexistent/path/xyz"], "linux"), [])

    def test_scan_apunta_la_fecha_de_descarga_de_la_carpeta(self):
        # No guardamos cuándo se descargó una versión, así que la fecha sale de
        # la carpeta instalada (su ``st_mtime``). Se toca la fecha a mano y el
        # escaneo tiene que devolverla.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "blender-5.2.1-linux-x64"
            folder.mkdir()
            cuando = 1700000000
            os.utime(folder, (cuando, cuando))
            results = installed.scan_folders([root], "linux")
            self.assertEqual(len(results), 1)
            # El modelo guarda el epoch; el formato (orden de campos y barras)
            # lo pone la interfaz con ``i18n.format_date`` según el idioma, así
            # que aquí solo se comprueba el dato crudo.
            self.assertEqual(results[0].downloaded, cuando)

    def test_scan_ignora_carpetas_sin_permiso(self):
        # Al apuntar al home del usuario aparece ~/.gvfs (montaje FUSE): en
        # Python 3.12 ``is_dir()``/``is_file()`` lanzan PermissionError al no
        # poder recorrerla, y eso tumbaba la app entera. Se simula ese
        # comportamiento para no depender de la version de Python del CI.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".gvfs").mkdir()
            (root / "blender-5.2.1-linux-x64").mkdir()
            (root / "blender-5.2.1-linux-x64" / "blender").write_text("#!/bin/sh\n")

            real_is_dir, real_is_file = Path.is_dir, Path.is_file

            def is_dir(path):
                if ".gvfs" in str(path):
                    raise PermissionError(13, "Permiso denegado", str(path))
                return real_is_dir(path)

            def is_file(path):
                if ".gvfs" in str(path):
                    raise PermissionError(13, "Permiso denegado", str(path))
                return real_is_file(path)

            with mock.patch.object(Path, "is_dir", is_dir), \
                    mock.patch.object(Path, "is_file", is_file):
                results = installed.scan_folders([root], "linux")
            # La carpeta ilegible se ignora; la build válida se encuentra igual.
            self.assertEqual([entry.version for entry in results], ["5.2.1"])

    def test_scan_encuentra_una_biblioteca_de_blender_launcher(self):
        """Blender Launcher reparte su biblioteca en carpetas por tipo.

        Quien viene de esa app apunta la biblioteca (``F:/APPS/BLENDER``), no
        la carpeta de dentro, así que el listado salía vacío aunque las
        versiones estuvieran ahí. La V1 usaba ``versions/``; la V2, una carpeta
        por canal (``stable/``, ``daily/``, ``bforartists/``...).
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for canal, versiones in (
                    ("versions", ("4.5.13", "2.79b")),
                    ("stable", ("3.3.21",)),
                    ("daily", ("5.2.0-alpha",))):
                for version in versiones:
                    folder = root / canal / version
                    folder.mkdir(parents=True)
                    (folder / "blender").write_text("#!/bin/sh\n")
            # Lo que Blender Launcher deja al lado de las carpetas.
            (root / ".temp").mkdir()
            (root / "template").mkdir()
            (root / "blender_launcher.json").write_text("{}")
            results = installed.scan_folders([root], "linux")
            self.assertEqual(sorted(entry.version for entry in results),
                             ["2.79", "3.3.21", "4.5.13", "5.2.0"])
            # La raíz que se guarda es la que configuró el usuario: de ella
            # cuelgan el candado de solo lectura y el borrado.
            self.assertEqual({entry.root for entry in results}, {root})

    def test_scan_reconoce_los_forks_por_la_carpeta_que_los_agrupa(self):
        """Dentro de ``bforartists/3.6.3`` el nombre ya no dice de quién es.

        Blender Launcher guarda ahí las versiones con el nombre a secas, y su
        ejecutable se llama ``bforartists``: sin mirar la carpeta de arriba
        saldría como un Blender sin nada que lanzar.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for canal, exe in (("bforartists", "bforartists"),
                               ("upbge-stable", "blender")):
                folder = root / canal / "3.6.3"
                folder.mkdir(parents=True)
                (folder / exe).write_text("#!/bin/sh\n")
            results = {entry.fork: entry for entry in
                       installed.scan_folders([root], "linux")}
            self.assertEqual(set(results), {"bforartists", "upbge"})
            self.assertEqual(results["bforartists"].version, "3.6.3")
            self.assertEqual(results["bforartists"].executable.name,
                             "bforartists")
            self.assertEqual(results["upbge"].executable.name, "blender")

    def test_no_se_baja_mas_de_un_nivel(self):
        """Dos niveles dentro de la biblioteca ya no es una biblioteca.

        El tope es lo que evita que apuntar una carpeta grande convierta el
        escaneo (que corre al arrancar y en cada refresco) en un recorrido del
        árbol entero.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fondo = root / "proyectos" / "cosas" / "blender-4.5.13-linux-x64"
            fondo.mkdir(parents=True)
            (fondo / "blender").write_text("#!/bin/sh\n")
            self.assertEqual(installed.scan_folders([root], "linux"), [])

    def test_el_log_dice_que_hay_en_una_carpeta_vacia(self):
        """Un listado vacío tiene que poder diagnosticarse con el log."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "stable" / "no-es-blender").mkdir(parents=True)
            escrito = []
            with mock.patch.object(installed, "log", escrito.append):
                installed.scan_folders([root], "windows")
            texto = "\n".join(escrito)
            self.assertIn(str(root), texto)
            self.assertIn("0 versiones", texto)
            self.assertIn("stable/", texto)
            self.assertIn("[windows]", texto)

    def test_la_biblioteca_y_su_carpeta_versions_no_duplican(self):
        """Si están las dos rutas configuradas, la versión sale una sola vez."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            versions = root / "versions"
            (versions / "4.5.13").mkdir(parents=True)
            (versions / "4.5.13" / "blender").write_text("#!/bin/sh\n")
            results = installed.scan_folders([root, versions], "linux")
            self.assertEqual(len(results), 1)

    def test_scan_folders_une_las_dos_carpetas(self):
        # Las LTS pueden vivir en otra carpeta: hay que ver las dos.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            principal = base / "principal"
            lts = base / "lts"
            (principal / "blender-5.1.2-linux-x64").mkdir(parents=True)
            (lts / "blender-4.5.13-linux-x64").mkdir(parents=True)
            results = installed.scan_folders([principal, lts], "linux")
            self.assertEqual([entry.version for entry in results],
                             ["5.1.2", "4.5.13"])

    def test_scan_folders_no_repite_la_misma_carpeta(self):
        # Si el usuario pone la misma ruta en las dos (o la LTS coincide con la
        # de destino), no puede salir la instalación por duplicado.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "blender-5.2.1-linux-x64").mkdir()
            results = installed.scan_folders([root, str(root), ""], "linux")
            self.assertEqual(len(results), 1)

    def test_scan_encuentra_una_renombrada_con_marcador(self):
        # Al renombrar, el nombre puede dejar de llevar la versión; el marcador
        # sigue diciendo qué es y el escaneo tiene que encontrarla igual.
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "Mi Blender"
            folder.mkdir()
            (folder / "blender").write_text("bin")
            installed.write_marker(
                folder, make_build("5.2.1", "stable", "v52", "f.tar.xz"))
            results = installed.scan_folders([Path(tmp)], "linux")
            self.assertEqual([entry.version for entry in results], ["5.2.1"])

    def test_scan_encuentra_bforartists_con_su_ejecutable(self):
        """Una carpeta de Bforartists no lleva "blender": se reconocía como nada.

        El ejecutable también es ``bforartists``, no ``blender``; sin esto la
        versión salía en la lista pero no se podía lanzar.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "Bforartists-5.2.0-Linux"
            folder.mkdir()
            (folder / "bforartists").write_text("#!/bin/sh\n")
            results = installed.scan_folders([root], "linux")
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0].version, "5.2.0")
            self.assertEqual(results[0].fork, "bforartists")
            self.assertIsNotNone(results[0].executable)

    def test_scan_encuentra_upbge(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "upbge-0.53-alpha-linux-x86_64-2026-09-20"
            folder.mkdir()
            (folder / "blender").write_text("#!/bin/sh\n")
            results = installed.scan_folders([root], "linux")
            self.assertEqual([(e.version, e.fork) for e in results],
                             [("0.53", "upbge")])

    def test_scan_encuentra_una_carpeta_que_se_llama_solo_como_la_version(self):
        """Blender Launcher nombra sus carpetas ``2.79``, sin "blender" dentro.

        Esas builds —una oficial importada o una custom de un estudio— se
        ignoraban por completo: el nombre no casaba con ninguno de los patrones
        (``blender-4.5.13-...``, ``bforartists-...``, ``upbge-...``).
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "2.79"
            folder.mkdir()
            (folder / "blender").write_text("#!/bin/sh\n")
            results = installed.scan_folders([root], "linux")
            self.assertEqual([e.version for e in results], ["2.79"])
            self.assertIsNotNone(results[0].executable)

    def test_scan_acepta_la_letra_de_la_version(self):
        # "2.82a" y "2.79b" son releases de verdad. La letra se cae porque la
        # carpeta de configuración de Blender es "2.82" / "2.79", sin ella.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "2.82a"
            folder.mkdir()
            (folder / "blender").write_text("#!/bin/sh\n")
            self.assertEqual(
                [e.version for e in installed.scan_folders([root], "linux")],
                ["2.82"])

    def test_scan_deduce_la_version_de_dentro_de_la_carpeta(self):
        """Una build con nombre propio no dice su versión por fuera.

        Es el caso del Blender 2.79 custom de NVIDIA (y el de cualquier estudio
        que renombre su compilación): dentro lleva el directorio de su serie
        (``2.79/datafiles``), que es lo único que la identifica.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "NVIDIA Blender"
            (folder / "2.79" / "datafiles").mkdir(parents=True)
            (folder / "blender").write_text("#!/bin/sh\n")
            results = installed.scan_folders([root], "linux")
            self.assertEqual([e.version for e in results], ["2.79"])
            self.assertIsNotNone(results[0].executable)

    def test_no_inventa_una_instalacion_sin_ejecutable(self):
        # Deducir la versión de dentro solo vale si además hay un Blender que
        # lanzar: una carpeta con ``4.5/datafiles`` puede ser una copia de
        # scripts o un backup, y una carpeta que solo se llama ``4.5`` sin nada
        # dentro, el resto de una extracción a medias.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "scripts copiados"
            (folder / "4.5" / "datafiles").mkdir(parents=True)
            (root / "4.5").mkdir()
            self.assertEqual(installed.scan_folders([root], "linux"), [])

    def test_find_installed_no_confunde_un_fork_con_blender(self):
        """Bforartists 5.2.0 y Blender 5.2.0 comparten número, no son lo mismo."""
        bfa_entry = installed.InstalledBuild(
            "Bforartists-5.2.0-Linux", Path("/tmp/bfa"), "5.2.0",
            fork="bforartists")
        plain = installed.InstalledBuild(
            "blender-5.2.0-linux-x64", Path("/tmp/bl"), "5.2.0")
        bfa_build = make_build("5.2.0", "stable", "bforartists", "f.tar.xz")
        bfa_build.fork = "bforartists"
        self.assertIs(installed.find_installed([bfa_entry, plain], bfa_build),
                      bfa_entry)
        blender_build = make_build("5.2.0", "stable", "v52", "f.tar.xz")
        self.assertIs(installed.find_installed([bfa_entry, plain], blender_build),
                      plain)
        self.assertIsNone(installed.find_installed([plain], bfa_build))

    def test_mark_custom_marca_por_ruta(self):
        # La marca es por ruta, no por versión: dos 5.2.0 pueden ser una oficial
        # y una parcheada.
        oficial = installed.InstalledBuild("blender-5.2.0-linux-x64",
                                           Path("/tmp/oficial"), "5.2.0")
        propia = installed.InstalledBuild("mi 5.2", Path("/tmp/propia"), "5.2.0")
        installed.mark_custom([oficial, propia], ["/tmp/propia"])
        self.assertFalse(oficial.custom)
        self.assertTrue(propia.custom)
        # Volver a marcarlas con otra lista las desmarca.
        installed.mark_custom([oficial, propia], [])
        self.assertFalse(propia.custom)

    def test_rename_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "blender-5.2.1-linux-x64"
            folder.mkdir()
            (Path(tmp) / "otra").mkdir()
            self.assertEqual(installed.rename_failure(folder, ""), "empty")
            self.assertEqual(installed.rename_failure(folder, "a/b"), "invalid")
            self.assertEqual(installed.rename_failure(folder, folder.name), "same")
            self.assertEqual(installed.rename_failure(folder, "otra"), "exists")
            self.assertEqual(installed.rename_failure(folder, "Mi Blender"), "")

    def test_rename_cambia_la_carpeta_y_conserva_la_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "blender-5.2.1-linux-x64"
            folder.mkdir()
            (folder / "blender").write_text("bin")
            new_path = installed.rename(folder, "Mi Blender", version="5.2.1",
                                        branch="v52", build_hash="abc123")
            self.assertEqual(new_path.name, "Mi Blender")
            self.assertFalse(folder.exists())
            results = installed.scan_folders([Path(tmp)], "linux")
            self.assertEqual([entry.version for entry in results], ["5.2.1"])
            self.assertEqual(results[0].build_hash, "abc123")

    def test_renombrar_una_diaria_sin_marcador_la_deja_en_diarias(self):
        """Sin marcador, lo único que delataba la diaria era el "alpha" del
        nombre; al renombrarla se perdía y pasaba a contar como estable."""
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "blender-5.3.0-alpha+main.abc-linux-x64"
            folder.mkdir()
            (folder / "blender").write_text("bin")
            self.assertEqual(channels.type_of_installed(
                installed.scan_folders([tmp], "linux")[0]), channels.TYPE_DAILY)
            installed.rename(folder, "Mi Blender", "5.3.0", "", "", "")
            entry = installed.scan_folders([tmp], "linux")[0]
            self.assertEqual(entry.name, "Mi Blender")
            self.assertEqual(channels.type_of_installed(entry),
                             channels.TYPE_DAILY)

    def test_renombrar_guarda_el_risk_que_le_pasen(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "blender-5.2.1-linux-x64"
            folder.mkdir()
            new_path = installed.rename(folder, "Mi Blender", "5.2.1", "v52",
                                        "", "", risk="candidate")
            self.assertEqual(installed.read_marker(new_path)["risk"],
                             "candidate")

    def test_rename_no_pisa_el_marcador_existente(self):
        # Una instalación con marcador conserva el suyo (con su hash) al
        # renombrar; no se reescribe con lo que le pase el escaneo.
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "blender-5.3.0-linux-x64"
            folder.mkdir()
            installed.write_marker(
                folder, make_build("5.3.0", "alpha", "main", "f.tar.xz",
                                   build_hash="original"))
            new_path = installed.rename(folder, "Mi Blender", version="5.3.0",
                                        branch="main", build_hash="otro")
            self.assertEqual(installed.read_marker(new_path)["hash"], "original")

    def test_executable_search_is_depth_limited(self):
        # El ejecutable enterrado a tres niveles no cuenta: si no ponemos
        # tope, un escaneo recorre el árbol entero de Blender.
        with tempfile.TemporaryDirectory() as tmp:
            deep = Path(tmp) / "blender-5.2.0" / "a" / "b" / "c"
            deep.mkdir(parents=True)
            (deep / "blender").write_text("bin")
            results = installed.scan_folders([Path(tmp)], "linux")
            self.assertEqual(len(results), 1)
            self.assertIsNone(results[0].executable)


class InstalledFilterTests(unittest.TestCase):
    """Filtro de canal de la pestaña de instaladas."""

    def _entries(self):
        return [
            installed.InstalledBuild("blender-4.5.13-linux-x64", Path("/tmp/a"), "4.5.13",
                                     branch="v45"),
            installed.InstalledBuild("blender-5.3.0-alpha-linux-x64", Path("/tmp/b"), "5.3.0",
                                     branch="main"),
            installed.InstalledBuild("blender-4.5.0-geometry-nodes-linux-x64", Path("/tmp/c"),
                                     "4.5.0", branch="geometry-nodes"),
        ]

    def test_experimental_only_in_its_own_channel(self):
        entries = self._entries()
        experimental = installed.filter_installed(entries, "experimental")
        self.assertEqual([entry.branch for entry in experimental], ["geometry-nodes"])
        # "Todas" las incluye; los canales concretos no.
        self.assertIn("geometry-nodes",
                      [e.branch for e in installed.filter_installed(entries, "all")])
        for channel in ("lts", "stable", "daily"):
            selected = installed.filter_installed(entries, channel)
            self.assertNotIn("geometry-nodes", [entry.branch for entry in selected])

    def test_daily_and_lts(self):
        entries = self._entries()
        self.assertEqual(len(installed.filter_installed(entries, "lts")), 1)
        self.assertEqual(len(installed.filter_installed(entries, "daily")), 1)

    def test_favoritos_comparten_clave_con_la_tienda(self):
        # La clave no lleva plataforma ni arquitectura a propósito: así marcar
        # una version en la tienda marca también la que tienes instalada.
        build = make_build("4.5.13", "stable", "v45", "b.tar.xz")
        entry = installed.InstalledBuild("blender-4.5.13-linux-x64", Path("/tmp/a"),
                                         "4.5.13", branch="v45")
        self.assertEqual(build.favorite_key, entry.favorite_key)
        self.assertEqual(build.favorite_key, favorite_key("v45", "4.5.13"))
        # Dos builds del mismo día (mismo número, hash distinto) comparten
        # favorito: si no, el de una diaria se perderia al día siguiente.
        otra = make_build("4.5.13", "daily", "v45", "c.tar.xz", build_hash="ffff")
        self.assertEqual(build.favorite_key, otra.favorite_key)

    def test_filtro_de_favoritos(self):
        entries = self._entries()
        marked = [entries[1].favorite_key]
        selected = installed.filter_installed(entries, "favorites", "", marked)
        self.assertEqual([entry.branch for entry in selected], ["main"])
        # Sin marcar nada el canal sale vacío (y no revienta).
        self.assertEqual(installed.filter_installed(entries, "favorites"), [])


class FindInstalledTests(unittest.TestCase):
    """Las diarias comparten número de versión, así que se comparan por hash."""

    def _entry(self, build_hash=""):
        return installed.InstalledBuild(
            "blender-5.3.0-linux-x64", Path("/tmp/x"), "5.3.0", build_hash=build_hash)

    def test_stable_matches_by_version(self):
        entry = installed.InstalledBuild("b", Path("/tmp/b"), "5.2.1")
        build = make_build("5.2.1", "stable", "v52", "f.tar.xz", build_hash="otro")
        self.assertIsNotNone(installed.find_installed([entry], build))

    def test_daily_with_other_hash_is_not_installed(self):
        entry = self._entry(build_hash="aaaaaaaaaaaa")
        build = make_build("5.3.0", "alpha", "main", "f.tar.xz", build_hash="bbbbbbbbbbbb")
        self.assertIsNone(installed.find_installed([entry], build))

    def test_daily_with_same_hash_is_installed(self):
        entry = self._entry(build_hash="aaaaaaaaaaaa")
        build = make_build("5.3.0", "alpha", "main", "f.tar.xz", build_hash="aaaaaaaaaaaa")
        self.assertIsNotNone(installed.find_installed([entry], build))

    def test_daily_without_marker_falls_back_to_version(self):
        # Carpetas instaladas antes de que existiera el marcador: se comportan
        # como siempre en vez de aparecer de golpe como no instaladas.
        entry = self._entry()
        build = make_build("5.3.0", "alpha", "main", "f.tar.xz", build_hash="bbbbbbbbbbbb")
        self.assertIsNotNone(installed.find_installed([entry], build))

    def test_la_candidata_no_es_la_estable_del_mismo_numero(self):
        # Con la 5.3.0 candidate instalada, la 5.3.0 estable no está instalada:
        # si lo estuviera, "Reemplazar" se paraba en "ya está instalada".
        candidate = installed.InstalledBuild(
            "blender-5.3.0", Path("/tmp/rc"), "5.3.0",
            build_hash="f78a5e153839", branch="v53", risk="candidate")
        stable = make_build("5.3.0", "stable", "v53", "f.tar.xz",
                            build_hash="0123456789ab")
        self.assertIsNone(installed.find_installed([candidate], stable))
        # Y al revés: la estable instalada no es la candidata.
        stable_entry = installed.InstalledBuild(
            "blender-5.3.0-linux-x64", Path("/tmp/st"), "5.3.0",
            build_hash="0123456789ab", branch="v53", risk="stable")
        rc_build = make_build("5.3.0", "candidate", "v53", "f.tar.xz",
                              build_hash="f78a5e153839")
        self.assertIsNone(installed.find_installed([stable_entry], rc_build))
        # Las dos juntas: cada una encuentra la suya.
        both = [candidate, stable_entry]
        self.assertIs(installed.find_installed(both, stable), stable_entry)
        self.assertIs(installed.find_installed(both, rc_build), candidate)

    def test_una_custom_no_cuenta_como_la_oficial(self):
        # Una 5.2.0 parcheada y la 5.2.0 oficial son programas distintos: la
        # tienda no puede decir "ya la tienes" (ni lanzar la custom).
        entry = installed.InstalledBuild("blender-5.2.0-linux-x64",
                                         Path("/tmp/custom"), "5.2.0",
                                         custom=True)
        build = make_build("5.2.0", "stable", "v52", "f.tar.xz")
        self.assertIsNone(installed.find_installed([entry], build))

    def test_marker_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "blender-5.3.0-linux-x64"
            folder.mkdir()
            (folder / "blender").write_text("bin")
            build = make_build("5.3.0", "alpha", "main", "f.tar.xz", build_hash="abc123abc123")
            installed.write_marker(folder, build)
            scanned = installed.scan_folders([Path(tmp)], "linux")
            self.assertEqual(scanned[0].build_hash, "abc123abc123")
            self.assertIsNone(installed.find_installed(
                scanned, make_build("5.3.0", "alpha", "main", "f.tar.xz", build_hash="otro")))


class ExtractorTests(unittest.TestCase):
    def _make_tar(self, path, member_name):
        source = Path(path).parent / "payload"
        source.mkdir()
        (source / "blender").write_text("bin")
        with tarfile.open(path, "w:xz") as archive:
            archive.add(source / "blender", arcname=f"{member_name}/blender")

    def test_extract_tar_xz(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive_path = Path(tmp) / "build.tar.xz"
            self._make_tar(archive_path, "blender-9.9.9-linux-x64")
            dest = Path(tmp) / "out"
            target = extract(archive_path, dest)
            self.assertEqual(target.name, "blender-9.9.9-linux-x64")
            self.assertTrue((target / "blender").is_file())

    def test_extract_zip(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive_path = Path(tmp) / "build.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("blender-8.8.8-windows.zip/blender.exe", "bin")
            target = extract(archive_path, Path(tmp) / "out")
            self.assertTrue((target / "blender.exe").is_file())

    def test_dmg_is_not_an_archive(self):
        # macOS: la API sirve .dmg y no sabemos abrirlo. Que no acabe en la
        # rama de tarfile es justo lo que evita el falso "Download failed".
        self.assertFalse(is_archive("blender-5.2.1-macos.dmg"))
        self.assertTrue(is_archive("blender-5.2.1-linux.tar.xz"))
        self.assertTrue(is_archive("blender-5.2.1-windows.zip"))

    def _tar_malicioso(self, path, *infos):
        """Un .tar.gz con un fichero bueno y los miembros trampa de ``infos``."""
        import io

        with tarfile.open(path, "w:gz") as archive:
            good = tarfile.TarInfo("blender-1.0/blender")
            good.size = 3
            archive.addfile(good, io.BytesIO(b"bin"))
            for info in infos:
                payload = b"nope" if info.isfile() else b""
                info.size = len(payload)
                archive.addfile(info, io.BytesIO(payload))

    def test_un_tar_malicioso_no_escribe_fuera_del_destino(self):
        """Rutas con ``..`` y enlaces que salen: todos rechazados."""
        traversal = tarfile.TarInfo("../evil.txt")
        symlink = tarfile.TarInfo("blender-1.0/link")
        symlink.type = tarfile.SYMTYPE
        symlink.linkname = "../../outside"
        # El ``linkname`` de un enlace duro es relativo a la **raíz** del tar,
        # no a la carpeta del miembro: la comprobación vieja lo resolvía mal.
        hardlink = tarfile.TarInfo("blender-1.0/a/b/hard")
        hardlink.type = tarfile.LNKTYPE
        hardlink.linkname = "../outside"
        for trap in (traversal, symlink, hardlink):
            with self.subTest(member=trap.name), \
                    tempfile.TemporaryDirectory() as tmp:
                archive_path = Path(tmp) / "evil.tar.gz"
                self._tar_malicioso(archive_path, trap)
                dest = Path(tmp) / "nivel1" / "out"
                with self.assertRaises(ValueError):
                    extract(archive_path, dest)
                self.assertFalse((Path(tmp) / "evil.txt").exists())
                self.assertFalse((Path(tmp) / "nivel1" / "evil.txt").exists())
                self.assertFalse((Path(tmp) / "outside").exists())
                self.assertFalse((Path(tmp) / "nivel1" / "outside").exists())

    def test_una_ruta_absoluta_del_tar_cae_dentro_del_destino(self):
        """El filtro ``data`` le quita la barra inicial: no sale del destino."""
        name = "blendtrack-test-absoluta.txt"
        with tempfile.TemporaryDirectory() as tmp:
            archive_path = Path(tmp) / "abs.tar.gz"
            self._tar_malicioso(archive_path,
                                tarfile.TarInfo(f"{tmp}/fuera/{name}"))
            dest = Path(tmp) / "out"
            extract(archive_path, dest)
            self.assertFalse((Path(tmp) / "fuera" / name).exists())
            self.assertTrue(list(dest.rglob(name)))

    def test_el_tar_se_lee_de_una_sola_pasada(self):
        """``getmembers()`` antes de extraer obligaba a descomprimir el .tar.xz
        entero dos veces (unos 300 MB de Blender): una para listar y otra
        para extraer, porque un flujo xz no se puede rebobinar."""
        with tempfile.TemporaryDirectory() as tmp:
            archive_path = Path(tmp) / "build.tar.xz"
            self._make_tar(archive_path, "blender-9.9.9-linux-x64")
            with mock.patch.object(tarfile.TarFile, "getmembers",
                                   side_effect=AssertionError("dos pasadas")):
                target = extract(archive_path, Path(tmp) / "out")
            self.assertTrue((target / "blender").is_file())

    def test_devuelve_la_carpeta_del_archivo_aunque_ya_existiera(self):
        """Reinstalar encima: antes, como la carpeta "no era nueva", se
        devolvía el destino y el marcador acababa en la carpeta padre."""
        with tempfile.TemporaryDirectory() as tmp:
            archive_path = Path(tmp) / "build.tar.xz"
            self._make_tar(archive_path, "blender-9.9.9-linux-x64")
            dest = Path(tmp) / "out"
            (dest / "blender-9.9.9-linux-x64").mkdir(parents=True)
            target = extract(archive_path, dest)
            self.assertEqual(target, dest / "blender-9.9.9-linux-x64")

    def test_varias_carpetas_de_primer_nivel_devuelven_el_destino(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive_path = Path(tmp) / "two.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("uno/a.txt", "a")
                archive.writestr("dos/b.txt", "b")
            dest = Path(tmp) / "out"
            self.assertEqual(extract(archive_path, dest), dest)

    def _make_big_tar(self, path, top, files=200):
        """Un .tar.gz con bastantes ficheros, para ver el progreso avanzar.

        Unos 3 MB: el gzip lee el comprimido a bocados de decenas de KB, así
        que con menos el progreso salta del 0 al 100 % sin pasos intermedios.
        """
        source = Path(path).parent / "payload-big"
        source.mkdir()
        with tarfile.open(path, "w:gz") as archive:
            for index in range(files):
                member = source / f"f{index}.bin"
                member.write_bytes(os.urandom(16384))
                archive.add(member, arcname=f"{top}/f{index}.bin")

    def test_extraer_avisa_del_progreso_hasta_el_final(self):
        """Sin progreso, la barra se quedaba en el 100 % de la descarga
        mientras se extraía y parecía que la app se había colgado."""
        for suffix in (".tar.gz", ".zip"):
            with self.subTest(suffix=suffix), \
                    tempfile.TemporaryDirectory() as tmp:
                archive_path = Path(tmp) / f"build{suffix}"
                if suffix == ".zip":
                    with zipfile.ZipFile(archive_path, "w") as archive:
                        for index in range(40):
                            archive.writestr(f"blender-1.0/f{index}.bin",
                                             os.urandom(4096))
                else:
                    self._make_big_tar(archive_path, "blender-1.0")
                calls = []
                extract(archive_path, Path(tmp) / "out",
                        on_progress=lambda done, total, calls=calls:
                            calls.append((done, total)))
                self.assertGreater(len(calls), 2)
                self.assertEqual(calls[-1][0], calls[-1][1])
                hechos = [done for done, _ in calls]
                self.assertEqual(hechos, sorted(hechos))

    def test_cancelar_la_extraccion_borra_lo_extraido(self):
        """Una carpeta a medias aparecería luego como versión instalada."""
        import threading

        from services.extractor import ExtractCancelled

        with tempfile.TemporaryDirectory() as tmp:
            archive_path = Path(tmp) / "build.tar.gz"
            self._make_big_tar(archive_path, "blender-1.0")
            dest = Path(tmp) / "out"
            cancel = threading.Event()

            def on_progress(done, total):
                if done:
                    cancel.set()

            with self.assertRaises(ExtractCancelled):
                extract(archive_path, dest, on_progress=on_progress,
                        cancel=cancel)
            self.assertFalse((dest / "blender-1.0").exists())

    def test_cancelar_no_borra_una_carpeta_que_ya_existia(self):
        """Reinstalar encima y cancelar: la versión de antes no se toca."""
        import threading

        from services.extractor import ExtractCancelled

        with tempfile.TemporaryDirectory() as tmp:
            archive_path = Path(tmp) / "build.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("blender-1.0/blender.exe", "bin")
            dest = Path(tmp) / "out"
            previa = dest / "blender-1.0"
            previa.mkdir(parents=True)
            (previa / "mio.txt").write_text("no me borres")
            cancel = threading.Event()
            cancel.set()
            with self.assertRaises(ExtractCancelled):
                extract(archive_path, dest, cancel=cancel)
            self.assertTrue((previa / "mio.txt").is_file())

    def test_extract_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive_path = Path(tmp) / "evil.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("../evil.txt", "nope")
            with self.assertRaises(ValueError):
                extract(archive_path, Path(tmp) / "out")


class SettingsMigrationTests(unittest.TestCase):
    """Pasar del esquema viejo (tres campos sueltos) a la biblioteca.

    La regla que vigilan todos estos tests es una: **no se mueve ni un byte**.
    Cada carpeta que se escaneaba se sigue escaneando y cada tipo acaba en la
    misma carpeta en la que acababa antes; lo único que cambia es cómo se
    escribe en el JSON.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._original = settings_module.config_dir
        settings_module.config_dir = lambda: Path(self.tmp.name)

    def tearDown(self):
        settings_module.config_dir = self._original
        self.tmp.cleanup()

    def _viejo(self, **campos):
        """Escribe un settings.json del esquema 1 y devuelve lo que se cargó."""
        data = {"dest_folder": "/tmp/datos"}
        data.update(campos)
        (Path(self.tmp.name) / "settings.json").write_text(
            json.dumps(data), encoding="utf-8")
        return settings_module.Settings.load()

    def test_solo_carpeta_de_destino(self):
        loaded = self._viejo()
        self.assertEqual(len(loaded.folders), 1)
        self.assertEqual(loaded.folders[0].path, "/tmp/datos")
        self.assertEqual(loaded.folders[0].types, list(channels.BUILD_TYPES))

    def test_lts_separadas_el_caso_del_ssd(self):
        loaded = self._viejo(lts_folder="/tmp/ssd", separate_lts=True)
        self.assertEqual([f.path for f in loaded.folders],
                         ["/tmp/datos", "/tmp/ssd"])
        # La de siempre se queda con todo MENOS las LTS, que es exactamente lo
        # que hacía destination_for(is_lts). Los tipos de fork entran desde el
        # principio (la carpeta de siempre los recibe por defecto).
        self.assertEqual(loaded.folders[0].types,
                         [channels.TYPE_STABLE, channels.TYPE_DAILY,
                          channels.TYPE_EXPERIMENTAL,
                          channels.TYPE_BFORARTISTS, channels.TYPE_UPBGE])
        self.assertEqual(loaded.folders[1].types, [channels.TYPE_LTS])
        self.assertEqual(
            channels.resolve_destination(loaded.folders, channels.TYPE_LTS),
            "/tmp/ssd")

    def test_lts_con_el_interruptor_apagado_solo_se_escanea(self):
        loaded = self._viejo(lts_folder="/tmp/ssd", separate_lts=False)
        self.assertEqual(loaded.folders[1].types, [])
        self.assertEqual(
            channels.resolve_destination(loaded.folders, channels.TYPE_LTS),
            "/tmp/datos")
        # Pero se sigue mirando: las LTS ya instaladas ahí no desaparecen.
        self.assertIn("/tmp/ssd", loaded.library_roots())

    def test_lts_apuntando_al_destino_no_es_separar(self):
        """Si las dos rutas son la misma no hay nada separado.

        Sin mirarlo, el dedup se llevaba la segunda entrada y las LTS se
        quedaban sin ninguna carpeta que las recibiera.
        """
        loaded = self._viejo(lts_folder="/tmp/datos", separate_lts=True)
        self.assertEqual(len(loaded.folders), 1)
        self.assertEqual(loaded.folders[0].types, list(channels.BUILD_TYPES))
        self.assertEqual(
            channels.resolve_destination(loaded.folders, channels.TYPE_LTS),
            "/tmp/datos")

    def test_carpeta_extra_encendida_entra_con_el_candado_cerrado(self):
        loaded = self._viejo(extra_folder="/tmp/viejos", use_extra_folder=True)
        self.assertEqual(loaded.folders[1].path, "/tmp/viejos")
        self.assertFalse(loaded.folders[1].writable)
        self.assertEqual(loaded.folders[1].types, [])

    def test_carpeta_extra_apagada_desaparece(self):
        loaded = self._viejo(extra_folder="/tmp/viejos", use_extra_folder=False)
        self.assertEqual([f.path for f in loaded.folders], ["/tmp/datos"])

    def test_sin_dest_folder_se_usa_el_de_fabrica(self):
        loaded = self._viejo(dest_folder="")
        self.assertEqual(loaded.folders[0].path,
                         str(settings_module.default_destination()))

    def test_no_se_vuelve_a_migrar(self):
        """Cargar, guardar y volver a cargar deja la lista igual.

        Es para lo que sirve ``settings_version``: sin él, alguien que borrase
        todas sus carpetas se las vería reaparecer en el siguiente arranque.
        """
        primera = self._viejo(lts_folder="/tmp/ssd", separate_lts=True)
        primera.save()
        segunda = settings_module.Settings.load()
        self.assertEqual([(f.path, f.types, f.writable) for f in segunda.folders],
                         [(f.path, f.types, f.writable) for f in primera.folders])
        # Y si el usuario se queda con una sola, no se le añaden de vuelta.
        segunda.folders = [segunda.folders[0]]
        segunda.save()
        self.assertEqual(len(settings_module.Settings.load().folders), 1)

    def test_el_aviso_solo_lo_ve_quien_viene_del_esquema_viejo(self):
        """Marca para presentar la biblioteca de carpetas una sola vez.

        Una instalación nueva no ve nada: la pantalla se comporta igual que
        siempre y no hay novedad que explicar.
        """
        # Esquema viejo sin la marca: hay que avisar.
        self.assertFalse(self._viejo().folders_hint_shown)
        # Esquema viejo que ya la vio: no se repite.
        self.assertTrue(self._viejo(folders_hint_shown=True).folders_hint_shown)
        # Sin fichero (instalación nueva): nada que explicar.
        (Path(self.tmp.name) / "settings.json").unlink()
        self.assertTrue(settings_module.Settings.load().folders_hint_shown)

    def test_se_escriben_los_campos_viejos_por_si_hay_downgrade(self):
        """Una versión anterior de la app tiene que seguir arrancando bien."""
        loaded = self._viejo(lts_folder="/tmp/ssd", separate_lts=True,
                             extra_folder="/tmp/viejos", use_extra_folder=True)
        loaded.save()
        data = json.loads(
            (Path(self.tmp.name) / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(data["dest_folder"], "/tmp/datos")
        self.assertEqual(data["lts_folder"], "/tmp/ssd")
        self.assertTrue(data["separate_lts"])
        self.assertEqual(data["extra_folder"], "/tmp/viejos")
        self.assertTrue(data["use_extra_folder"])

    def test_el_espejo_no_inventa_lts_separadas(self):
        loaded = self._viejo()
        loaded.save()
        data = json.loads(
            (Path(self.tmp.name) / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(data["dest_folder"], "/tmp/datos")
        self.assertEqual(data["lts_folder"], "")
        self.assertFalse(data["separate_lts"])


class WriteJsonAtomicTests(unittest.TestCase):
    """``settings.write_json_atomic``: o el JSON nuevo entero, o el viejo."""

    def test_un_fallo_no_deja_temporales_ni_toca_el_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "datos.json"
            path.write_text('{"viejo": true}', encoding="utf-8")
            with mock.patch.object(settings_module.os, "replace",
                                   side_effect=OSError("disco lleno")):
                with self.assertRaises(OSError):
                    settings_module.write_json_atomic(path, {"nuevo": True})
            self.assertEqual([entry.name for entry in Path(tmp).iterdir()],
                             ["datos.json"])
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                             {"viejo": True})

    def test_dos_escrituras_no_comparten_temporal(self):
        """Dos hilos que guardan el mismo fichero no pueden pisarse el
        temporal: con un nombre fijo (``.tmp``) uno movía el del otro."""
        temporales = []
        real = settings_module.os.replace

        def apuntar(src, dst):
            temporales.append(Path(src).name)
            return real(src, dst)

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(settings_module.os, "replace",
                                  side_effect=apuntar):
            path = Path(tmp) / "datos.json"
            settings_module.write_json_atomic(path, {"a": 1})
            settings_module.write_json_atomic(path, {"a": 2})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                             {"a": 2})
        self.assertEqual(len(set(temporales)), 2)


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._original = settings_module.config_dir
        settings_module.config_dir = lambda: Path(self.tmp.name)

    def tearDown(self):
        settings_module.config_dir = self._original
        self.tmp.cleanup()

    def _build(self, version="5.2.1", branch="v52", risk="stable",
               experimental=False):
        from model.build import Build

        return Build(version=version, branch=branch, risk=risk,
                     platform="linux", arch="x86_64", url="",
                     filename="x.tar.xz", experimental=experimental)

    def _carpeta(self, path, types=(), writable=True):
        return settings_module.Folder(path=path, types=list(types),
                                      writable=writable)

    def _write_settings(self, text):
        (Path(self.tmp.name) / "settings.json").write_text(text,
                                                           encoding="utf-8")

    def test_un_json_que_no_es_un_objeto_da_los_valores_de_fabrica(self):
        """Un ``settings.json`` editado a mano no puede impedir el arranque."""
        for text in ("[1, 2, 3]", '"hola"', "42", "null"):
            with self.subTest(text=text):
                self._write_settings(text)
                loaded = settings_module.Settings.load()
                self.assertEqual(loaded.language, "auto")
                self.assertEqual(loaded.zoom, settings_module.DEFAULT_ZOOM)
                self.assertTrue(loaded.folders)

    def test_numeros_que_no_son_numeros_caen_al_valor_por_defecto(self):
        self._write_settings(json.dumps({
            "settings_version": "dos",
            "window_width": "ancho",
            "window_height": [1],
            "window_x": {"a": 1},
            "window_y": None,
            "zoom": "mucho",
            "reset_zoom": "nan",
            "update_interval_min": "a menudo",
        }))
        loaded = settings_module.Settings.load()
        self.assertEqual(loaded.window_width, 0)
        self.assertEqual(loaded.window_height, 0)
        self.assertEqual(loaded.window_x, 0)
        self.assertEqual(loaded.window_y, 0)
        self.assertEqual(loaded.zoom, settings_module.DEFAULT_ZOOM)
        self.assertEqual(loaded.reset_zoom, settings_module.DEFAULT_ZOOM)
        self.assertEqual(loaded.update_interval_min,
                         settings_module.DEFAULT_UPDATE_INTERVAL)

    def test_roundtrip(self):
        settings = settings_module.Settings(
            folders=[
                self._carpeta("/tmp/ssd", [channels.TYPE_LTS,
                                           channels.TYPE_STABLE]),
                self._carpeta("/tmp/datos", [channels.TYPE_DAILY,
                                             channels.TYPE_EXPERIMENTAL]),
                self._carpeta("/tmp/viejos", [], writable=False),
            ],
            language="es",
            delete_archive=False,
            launch_args="--background",
            layout_mode="list",
            zoom=1.4,
            reset_zoom=1.2,
            auto_update=False,
            window_width=1200,
            window_height=700,
            window_x=-1920,
            window_y=40,
            window_pos_saved=True,
            platform="Windows",
            arch="arm64",
            experimental_features=True,
            snapshot_keep=3,
        )
        settings.save()
        loaded = settings_module.Settings.load()
        self.assertEqual(loaded.settings_version,
                         settings_module.SETTINGS_VERSION)
        self.assertEqual([f.path for f in loaded.folders],
                         ["/tmp/ssd", "/tmp/datos", "/tmp/viejos"])
        self.assertEqual(loaded.folders[0].types,
                         [channels.TYPE_LTS, channels.TYPE_STABLE])
        self.assertFalse(loaded.folders[2].writable)
        self.assertEqual(loaded.language, "es")
        self.assertFalse(loaded.delete_archive)
        self.assertEqual(loaded.layout_mode, "list")
        self.assertAlmostEqual(loaded.zoom, 1.4)
        self.assertAlmostEqual(loaded.reset_zoom, 1.2)
        self.assertFalse(loaded.auto_update)
        self.assertEqual(loaded.window_width, 1200)
        self.assertEqual(loaded.window_height, 700)
        self.assertEqual((loaded.window_x, loaded.window_y), (-1920, 40))
        self.assertTrue(loaded.window_pos_saved)
        self.assertEqual(loaded.platform, "Windows")
        self.assertEqual(loaded.arch, "arm64")
        self.assertTrue(loaded.experimental_features)
        self.assertEqual(loaded.snapshot_keep, 3)

    def test_save_is_atomic(self):
        # Tras guardar no debe quedar ningún .tmp suelto y el JSON debe ser
        # legible (la escritura va a un temporal y luego se mueve encima).
        settings_module.Settings().save()
        directory = Path(self.tmp.name)
        self.assertEqual(list(directory.glob("*.tmp")), [])

    def test_los_forks_vienen_apagados_por_defecto(self):
        settings = settings_module.Settings.load()
        self.assertFalse(settings.enable_bforartists)
        self.assertFalse(settings.enable_upbge)
        self.assertEqual(settings.enabled_forks(), [])
        self.assertNotIn(channels.TYPE_BFORARTISTS,
                         settings.active_build_types())

    def test_los_forks_se_encienden_y_se_guardan(self):
        settings = settings_module.Settings.load()
        settings.enable_bforartists = True
        settings.enable_upbge = True
        settings.save()
        loaded = settings_module.Settings.load()
        self.assertEqual(loaded.enabled_forks(), ["bforartists", "upbge"])
        self.assertIn(channels.TYPE_BFORARTISTS, loaded.active_build_types())
        self.assertIn(channels.TYPE_UPBGE, loaded.active_build_types())

    def test_un_canal_de_fork_apagado_no_se_queda_puesto(self):
        """Su pestaña no existe al arrancar: la lista saldría vacía sin más."""
        settings = settings_module.Settings(channel="bforartists")
        settings.save()
        self.assertEqual(settings_module.Settings.load().channel, "all")
        settings.enable_bforartists = True
        settings.channel = "bforartists"
        settings.save()
        self.assertEqual(settings_module.Settings.load().channel,
                         "bforartists")

    def test_la_carpeta_de_fabrica_recibe_los_forks(self):
        """En una instalación nueva la carpeta de siempre recibe todo."""
        settings = settings_module.Settings.load()
        self.assertIn(channels.TYPE_BFORARTISTS, settings.folders[0].types)
        self.assertIn(channels.TYPE_UPBGE, settings.folders[0].types)

    def test_defaults_fill_destination(self):
        """Sin fichero: una sola carpeta que se queda con todo.

        Es lo que hacía la app de siempre, y lo que hace que el modo simple de
        los ajustes se vea igual que antes.
        """
        loaded = settings_module.Settings.load()
        self.assertEqual(len(loaded.folders), 1)
        self.assertEqual(loaded.folders[0].path,
                         str(settings_module.default_destination()))
        self.assertEqual(loaded.folders[0].types, list(channels.BUILD_TYPES))
        self.assertTrue(loaded.folders[0].writable)
        self.assertEqual(loaded.layout_mode, "grid")
        self.assertTrue(loaded.auto_update)
        self.assertEqual(loaded.favorites, [])
        # Las opciones experimentales (Migración) vienen apagadas: así la
        # release es estable sin que nadie tenga que tocar nada.
        self.assertFalse(loaded.experimental_features)
        self.assertEqual(loaded.snapshot_keep, 5)

    def test_las_lts_pueden_ir_a_otra_carpeta(self):
        """El caso que motivó todo: las LTS al SSD, el resto al disco lento."""
        settings = settings_module.Settings(folders=[
            self._carpeta("/tmp/ssd", [channels.TYPE_LTS]),
            self._carpeta("/tmp/datos", [channels.TYPE_STABLE,
                                         channels.TYPE_DAILY,
                                         channels.TYPE_EXPERIMENTAL]),
        ])
        self.assertEqual(settings.destination_for(self._build("5.2.1", "v52")),
                         "/tmp/ssd")
        self.assertEqual(settings.destination_for(self._build("5.1.2", "v51")),
                         "/tmp/datos")
        self.assertEqual(settings.destination_for(
            self._build("5.3.0", "main", risk="alpha")), "/tmp/datos")
        self.assertEqual(settings.library_roots(), ["/tmp/ssd", "/tmp/datos"])

    def test_un_tipo_sin_carpeta_no_tiene_destino(self):
        """Nadie recibe las diarias: se dice, no se inventa un sitio."""
        settings = settings_module.Settings(folders=[
            self._carpeta("/tmp/ssd", [channels.TYPE_LTS]),
        ])
        self.assertEqual(settings.destination_for(
            self._build("5.3.0", "main", risk="alpha")), "")

    def test_una_carpeta_sin_tipos_se_escanea_pero_no_recibe(self):
        """Es la antigua 'carpeta extra': se mira, no se descarga ahí."""
        settings = settings_module.Settings(folders=[
            self._carpeta("/tmp/datos", channels.BUILD_TYPES),
            self._carpeta("/tmp/viejos", [], writable=False),
        ])
        self.assertEqual(settings.library_roots(), ["/tmp/datos", "/tmp/viejos"])
        self.assertEqual([f.path for f in settings.install_folders()],
                         ["/tmp/datos"])
        self.assertEqual(settings.destination_for(self._build()), "/tmp/datos")

    def test_carpeta_repetida_se_escanea_una_vez(self):
        settings = settings_module.Settings(folders=[
            self._carpeta("/tmp/datos", channels.BUILD_TYPES),
            self._carpeta("/tmp/datos", []),
        ])
        self.assertEqual(settings.library_roots(), ["/tmp/datos"])

    def test_folder_for_localiza_el_candado(self):
        settings = settings_module.Settings(folders=[
            self._carpeta("/tmp/viejos", [], writable=False),
        ])
        self.assertFalse(settings.folder_for("/tmp/viejos").writable)
        self.assertIsNone(settings.folder_for("/tmp/otra"))

    def test_clean_folders_aguanta_un_json_a_mano(self):
        """Un settings.json editado no puede tumbar la app ni crear ambigüedad."""
        limpio = settings_module.clean_folders([
            "no soy un dict",
            {"types": ["lts"]},                       # sin ruta
            {"path": "/a", "types": ["lts", "inventado"]},
            {"path": "/b", "types": ["lts", "daily"]},  # 'lts' ya tiene dueño
            {"path": "/A", "types": ["stable"]},        # repetida (según SO)
            {"path": "/c", "types": ["stable"], "writable": False},
        ])
        self.assertEqual([f.path for f in limpio][:2], ["/a", "/b"])
        self.assertEqual(limpio[0].types, [channels.TYPE_LTS])
        # El segundo pierde 'lts' porque ya lo tenía el primero.
        self.assertEqual(limpio[1].types, [channels.TYPE_DAILY])
        # Con el candado cerrado no se recibe nada, aunque el JSON lo pida.
        cerrada = [f for f in limpio if not f.writable][0]
        self.assertEqual(cerrada.types, [])

    def test_clean_folders_con_basura_no_revienta(self):
        self.assertEqual(settings_module.clean_folders("hola"), [])
        self.assertEqual(settings_module.clean_folders(None), [])

    def test_favoritos_se_marcan_y_se_guardan(self):
        settings = settings_module.Settings()
        self.assertTrue(settings.set_favorite("v45|4.5.13", True))
        # Repetirlo no cambia nada (y no ensucia el JSON con duplicados).
        self.assertFalse(settings.set_favorite("v45|4.5.13", True))
        self.assertTrue(settings.set_favorite("main|5.3.0", True))
        settings.save()
        self.assertEqual(settings_module.Settings.load().favorites,
                         ["v45|4.5.13", "main|5.3.0"])
        # Y se pueden quitar.
        self.assertTrue(settings.set_favorite("v45|4.5.13", False))
        self.assertFalse(settings.set_favorite("v45|4.5.13", False))
        self.assertEqual(settings.favorites, ["main|5.3.0"])
        # Una clave vacía se ignora.
        self.assertFalse(settings.set_favorite("", True))

    def test_las_builds_custom_se_marcan_por_ruta_y_se_guardan(self):
        settings = settings_module.Settings()
        self.assertTrue(settings.set_custom_build("/tmp/propia", True))
        # Repetirlo no cambia nada (ni duplica la ruta en el JSON).
        self.assertFalse(settings.set_custom_build("/tmp/propia", True))
        self.assertTrue(settings.is_custom_build("/tmp/propia"))
        self.assertFalse(settings.is_custom_build("/tmp/oficial"))
        settings.save()
        loaded = settings_module.Settings.load()
        self.assertTrue(loaded.is_custom_build("/tmp/propia"))
        self.assertTrue(loaded.set_custom_build("/tmp/propia", False))
        self.assertFalse(loaded.is_custom_build("/tmp/propia"))
        # Sin ruta no hay nada que marcar.
        self.assertFalse(loaded.set_custom_build("", True))
        self.assertFalse(loaded.is_custom_build(""))

    def test_recuerda_el_filtro_de_canal(self):
        settings = settings_module.Settings()
        self.assertEqual(settings.channel, "all")
        settings.channel = "favorites"
        settings.save()
        self.assertEqual(settings_module.Settings.load().channel, "favorites")

    def test_el_intervalo_de_actualizacion_se_guarda(self):
        settings = settings_module.Settings()
        # Por defecto, cada 30 minutos y el periódico encendido.
        self.assertEqual(settings.update_interval_min,
                         settings_module.DEFAULT_UPDATE_INTERVAL)
        self.assertTrue(settings.periodic_update)
        settings.update_interval_min = 60
        settings.periodic_update = False
        settings.save()
        loaded = settings_module.Settings.load()
        self.assertEqual(loaded.update_interval_min, 60)
        self.assertFalse(loaded.periodic_update)

    def test_se_recuerda_la_version_saltada(self):
        settings = settings_module.Settings()
        self.assertEqual(settings.skipped_version, "")
        self.assertEqual(settings.ignored_blender_series, [])
        settings.skipped_version = "v1.20.0"
        settings.ignored_blender_series = ["5.2", "4.5"]
        settings.save()
        loaded = settings_module.Settings.load()
        self.assertEqual(loaded.skipped_version, "v1.20.0")
        self.assertEqual(loaded.ignored_blender_series, ["5.2", "4.5"])

    def test_las_preferencias_de_bandeja_se_guardan(self):
        settings = settings_module.Settings()
        # Cerrar a la bandeja viene activado; minimizar, apagado (minimizar a la
        # barra de tareas es lo que espera la mayoria).
        self.assertTrue(settings.close_to_tray)
        self.assertFalse(settings.minimize_to_tray)
        self.assertFalse(settings.start_minimized)
        self.assertFalse(settings.tray_hint_shown)
        settings.close_to_tray = False
        settings.minimize_to_tray = True
        settings.start_minimized = True
        settings.tray_hint_shown = True
        settings.save()
        loaded = settings_module.Settings.load()
        self.assertFalse(loaded.close_to_tray)
        self.assertTrue(loaded.minimize_to_tray)
        self.assertTrue(loaded.start_minimized)
        self.assertTrue(loaded.tray_hint_shown)

    def test_el_tope_de_versiones_de_los_forks_se_guarda(self):
        settings = settings_module.Settings()
        # Por defecto se enseñan las 10 últimas de cada fork.
        self.assertEqual(settings.fork_version_limit, 10)
        settings.fork_version_limit = 0
        settings.save()
        self.assertEqual(settings_module.Settings.load().fork_version_limit, 0)

    def test_un_tope_de_forks_inventado_cae_al_por_defecto(self):
        (Path(self.tmp.name) / "settings.json").write_text(
            json.dumps({"fork_version_limit": 7}), encoding="utf-8")
        self.assertEqual(settings_module.Settings.load().fork_version_limit,
                         settings_module.DEFAULT_FORK_VERSION_LIMIT)
        (Path(self.tmp.name) / "settings.json").write_text(
            json.dumps({"fork_version_limit": "muchas"}), encoding="utf-8")
        self.assertEqual(settings_module.Settings.load().fork_version_limit,
                         settings_module.DEFAULT_FORK_VERSION_LIMIT)

    def test_limit_forks_recorta_solo_las_ultimas_de_cada_fork(self):
        from model.build import FORK_BFORARTISTS, Build

        def build(version, fork="", mtime=0):
            return Build(version=version, branch=fork or "main", risk="stable",
                         platform="linux", arch="x86_64", url="u",
                         filename="f", fork=fork, mtime=mtime)

        builds = [build("5.2"),
                  build("5.2.0", FORK_BFORARTISTS, 100),
                  build("5.1.0", FORK_BFORARTISTS, 90),
                  build("5.0.0", FORK_BFORARTISTS, 80)]
        settings = settings_module.Settings(fork_version_limit=2)
        kept = settings.limit_forks(builds)
        versiones = {b.version for b in kept if b.fork}
        # Se quedan las dos últimas del fork; la de Blender no se toca.
        self.assertEqual(versiones, {"5.2.0", "5.1.0"})
        self.assertTrue(any(not b.fork for b in kept))

    def test_limit_forks_con_todas_no_recorta(self):
        from model.build import FORK_UPBGE, Build

        builds = [Build(version="0.53", branch="upbge-weekly", risk="alpha",
                        platform="linux", arch="x86_64", url="u",
                        filename="f", fork=FORK_UPBGE)]
        settings = settings_module.Settings(fork_version_limit=0)
        self.assertEqual(len(settings.limit_forks(builds)), 1)

    def test_un_intervalo_inventado_cae_al_por_defecto(self):
        (Path(self.tmp.name) / "settings.json").write_text(
            json.dumps({"update_interval_min": -5}), encoding="utf-8")
        self.assertEqual(settings_module.Settings.load().update_interval_min,
                         settings_module.DEFAULT_UPDATE_INTERVAL)
        (Path(self.tmp.name) / "settings.json").write_text(
            json.dumps({"update_interval_min": "cada rato"}), encoding="utf-8")
        self.assertEqual(settings_module.Settings.load().update_interval_min,
                         settings_module.DEFAULT_UPDATE_INTERVAL)
        # El 0 tampoco vale: para no comprobar está el interruptor.
        (Path(self.tmp.name) / "settings.json").write_text(
            json.dumps({"update_interval_min": 0}), encoding="utf-8")
        self.assertEqual(settings_module.Settings.load().update_interval_min,
                         settings_module.DEFAULT_UPDATE_INTERVAL)

    def test_filtro_desconocido_cae_a_todas(self):
        # Un settings.json editado a mano (o de una version con otros filtros)
        # no puede dejar la barra sin ninguna pastilla marcada.
        (Path(self.tmp.name) / "settings.json").write_text(
            json.dumps({"channel": "inventado"}), encoding="utf-8")
        self.assertEqual(settings_module.Settings.load().channel, "all")

    def test_favoritos_con_basura_en_el_json(self):
        (Path(self.tmp.name) / "settings.json").write_text(
            json.dumps({"favorites": ["v45|4.5.13", 7, None, "", "v45|4.5.13"]}),
            encoding="utf-8")
        loaded = settings_module.Settings.load()
        self.assertEqual(loaded.favorites, ["v45|4.5.13"])


class SmokeTests(unittest.TestCase):
    """`--smoke` tiene que decir la verdad: si no hay red, fallar."""

    def _smoke(self, efecto):
        """Ejecuta smoke() con la descarga simulada, sin ensuciar la salida."""
        import contextlib
        import io

        import main

        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(main.api, "fetch_builds", **efecto):
            return main.smoke()

    def test_con_red_devuelve_cero(self):
        builds = [make_build("5.2.1", "stable", "v52", "b.tar.xz")]
        # ``fetch_builds`` devuelve ``(builds, etags)``: si ``smoke`` no lo
        # desempaqueta, revienta (pasó en el CI con el binario empaquetado).
        self.assertEqual(self._smoke({"return_value": (builds, {})}), 0)

    def test_sin_red_falla(self):
        # Antes caia al cache de disco y salía con 0: un binario sin HTTPS
        # "parecia" funcionar. Se descubrio en Arch, con el auto-update roto.
        self.assertEqual(
            self._smoke({"side_effect": OSError("sin red")}), 1)

    def test_listado_vacio_falla(self):
        self.assertEqual(self._smoke({"return_value": ([], {})}), 1)


class TlsTests(unittest.TestCase):
    """El binario empaquetado no encontraba las CAs fuera de Debian/Ubuntu."""

    def setUp(self):
        self._original = tls._ca_file
        tls._ca_file = None

    def tearDown(self):
        tls._ca_file = self._original

    def test_usa_el_primer_candidato_que_existe(self):
        # En esta maquina (como en la mayoria) hay al menos uno.
        self.assertTrue(tls.ca_file())
        self.assertTrue(any(tls.ca_file() == c for c in tls.CA_CANDIDATES))

    def test_el_contexto_trae_autoridades_de_verdad(self):
        # Lo que fallaba era justo esto: un contexto sin CAs, que rechaza
        # cualquier certificado con "unable to get local issuer certificate".
        contexto = tls.ssl_context()
        self.assertGreater(contexto.cert_store_stats()["x509_ca"], 0)

    def test_sin_candidatos_cae_al_contexto_por_defecto(self):
        # Si no hay ningún fichero conocido, no se inventa nada: contexto
        # normal, y como mucho fallara la petición (no se degrada la seguridad).
        with mock.patch.object(tls, "CA_CANDIDATES", ("/no/existe/ca.crt",)):
            tls._ca_file = None
            self.assertIsNone(tls.ca_file())
            self.assertIsNotNone(tls.ssl_context())


class DetectorTests(unittest.TestCase):
    def test_detect_returns_known_arch(self):
        info = detector.detect()
        self.assertIn(info.arch, ("x86_64", "amd64", "arm64", "x86", ""))

    def test_session_is_wayland(self):
        self.assertTrue(detector.session_is_wayland({"WAYLAND_DISPLAY": "wayland-0"}))
        self.assertTrue(detector.session_is_wayland({"XDG_SESSION_TYPE": "wayland"}))
        self.assertFalse(detector.session_is_wayland({"XDG_SESSION_TYPE": "x11"}))
        self.assertFalse(detector.session_is_wayland({}))

    def test_minimizar_a_la_bandeja_no_se_ofrece_en_wayland(self):
        # En Wayland el compositor no comunica el minimizado, ni con XWayland:
        # correr bajo X11 es lo que choca con los atajos globales del
        # compositor, así que la opción no se ofrece aunque haya DISPLAY.
        self.assertFalse(detector.minimize_to_tray_supported(
            {"XDG_SESSION_TYPE": "wayland"}))
        self.assertFalse(detector.minimize_to_tray_supported(
            {"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0"}))
        self.assertFalse(detector.minimize_to_tray_supported(
            {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}))
        # X11 de verdad, Windows o macOS: no hay problema.
        self.assertTrue(detector.minimize_to_tray_supported(
            {"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"}))
        self.assertTrue(detector.minimize_to_tray_supported({}))


class _FakeWinreg:
    """``winreg`` mínimo en memoria, para probar la rama de Windows en Linux.

    Solo cubre lo que usa ``services.autostart``: abrir una clave, leer, escribir
    y borrar un valor, con ``FileNotFoundError`` cuando no existe.
    """

    HKEY_CURRENT_USER = object()
    KEY_SET_VALUE = 2
    REG_SZ = 1

    def __init__(self, tables):
        self.tables = tables

    def OpenKey(self, root, path, reserved=0, access=0):
        if path not in self.tables:
            raise FileNotFoundError(path)
        return _FakeWinregKey(self.tables[path])

    def CreateKeyEx(self, root, path, reserved=0, access=0):
        return _FakeWinregKey(self.tables.setdefault(path, {}))

    def QueryValueEx(self, values, name):
        if name not in values:
            raise FileNotFoundError(name)
        return values[name], 1

    def SetValueEx(self, values, name, reserved, kind, value):
        values[name] = value

    def DeleteValue(self, values, name):
        if name not in values:
            raise FileNotFoundError(name)
        del values[name]


class _FakeWinregKey:
    def __init__(self, values):
        self.values = values

    def __enter__(self):
        return self.values

    def __exit__(self, *exc):
        return False


class AutostartTests(unittest.TestCase):
    """Autoarranque con la sesión (Linux: XDG autostart)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {
            "XDG_CONFIG_HOME": self.tmp.name,
            "HOME": self.tmp.name,
        })
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_activar_y_desactivar_en_linux(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("el fichero .desktop es solo de Linux")
        from services import autostart

        self.assertFalse(autostart.is_enabled())
        self.assertTrue(autostart.enable())
        self.assertTrue(autostart.is_enabled())
        path = Path(self.tmp.name) / "autostart" / autostart.DESKTOP_FILE
        self.assertTrue(path.is_file())
        # Volver a activarlo no falla (idempotente).
        self.assertTrue(autostart.enable())
        self.assertTrue(autostart.disable())
        self.assertFalse(autostart.is_enabled())
        self.assertFalse(path.exists())
        # Desactivar dos veces tampoco falla.
        self.assertTrue(autostart.disable())

    def test_el_desktop_entrecomilla_rutas_con_espacios(self):
        from services import autostart

        entry = autostart._desktop_entry(["/ruta/con espacios/BlendTrack"])
        self.assertIn('Exec="/ruta/con espacios/BlendTrack"', entry)
        self.assertIn("Type=Application", entry)
        self.assertIn("X-GNOME-Autostart-enabled=true", entry)

    def test_el_plist_de_macos_es_valido(self):
        import plistlib

        from services import autostart

        data = plistlib.loads(autostart._launch_agent_bytes(["/opt/BM"]))
        self.assertEqual(data["Label"], autostart.MACOS_LABEL)
        self.assertEqual(data["ProgramArguments"], ["/opt/BM"])
        self.assertTrue(data["RunAtLoad"])

    def test_macos_si_launchctl_falla_no_deja_el_plist(self):
        if not hasattr(os, "getuid"):
            self.skipTest("getuid es de Unix")
        from services import autostart

        agent = (Path(self.tmp.name) / "LaunchAgents"
                 / f"{autostart.MACOS_LABEL}.plist")
        common = (
            mock.patch.object(autostart, "_launch_agent_path",
                              return_value=agent),
            mock.patch.object(autostart, "_exec_command",
                              return_value=["/opt/BM"]),
            mock.patch.object(autostart.os, "getuid", return_value=1000),
        )
        with common[0], common[1], common[2], \
                mock.patch.object(autostart, "_run_launchctl",
                                  return_value=False):
            self.assertFalse(autostart._macos_apply(True))
        self.assertFalse(agent.exists())

        with common[0], common[1], common[2], \
                mock.patch.object(autostart, "_run_launchctl",
                                  return_value=True):
            self.assertTrue(autostart._macos_apply(True))
        self.assertTrue(agent.exists())

    def test_macos_al_activar_borra_el_agente_antiguo(self):
        if not hasattr(os, "getuid"):
            self.skipTest("getuid es de Unix")
        from services import autostart

        agent = (Path(self.tmp.name) / "LaunchAgents"
                 / f"{autostart.MACOS_LABEL}.plist")
        legacy = (Path(self.tmp.name) / "LaunchAgents"
                  / f"{autostart.LEGACY_MACOS_LABEL}.plist")
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text("viejo", encoding="utf-8")
        calls = []

        def fake_launchctl(args):
            calls.append(args)
            return True

        with mock.patch.object(autostart, "_launch_agent_path",
                               return_value=agent), \
                mock.patch.object(autostart, "_legacy_launch_agent_path",
                                  return_value=legacy), \
                mock.patch.object(autostart, "_exec_command",
                                  return_value=["/opt/BM"]), \
                mock.patch.object(autostart.os, "getuid", return_value=1000), \
                mock.patch.object(autostart, "_run_launchctl",
                                  side_effect=fake_launchctl):
            self.assertTrue(autostart._macos_apply(True))

        self.assertTrue(agent.is_file())
        self.assertFalse(legacy.exists())
        # Antes de borrar el plist hay que descargar el agente, o seguiría
        # cargado hasta cerrar la sesión.
        self.assertIn(["bootout", "gui/1000", str(legacy)], calls)

    def test_macos_remove_legacy_solo_borra_si_el_nuestro_existe(self):
        if not hasattr(os, "getuid"):
            self.skipTest("getuid es de Unix")
        from services import autostart

        agent = (Path(self.tmp.name) / "LaunchAgents"
                 / f"{autostart.MACOS_LABEL}.plist")
        legacy = (Path(self.tmp.name) / "LaunchAgents"
                  / f"{autostart.LEGACY_MACOS_LABEL}.plist")
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text("viejo", encoding="utf-8")

        with mock.patch.object(autostart, "sys",
                               mock.Mock(platform="darwin")), \
                mock.patch.object(autostart, "_launch_agent_path",
                                  return_value=agent), \
                mock.patch.object(autostart, "_legacy_launch_agent_path",
                                  return_value=legacy), \
                mock.patch.object(autostart.os, "getuid", return_value=1000), \
                mock.patch.object(autostart, "_run_launchctl",
                                  return_value=True):
            # Solo existe el agente antiguo: es de la otra aplicación.
            autostart.remove_legacy()
            self.assertTrue(legacy.exists())

            agent.write_text("nuevo", encoding="utf-8")
            autostart.remove_legacy()
            self.assertFalse(legacy.exists())
            self.assertTrue(agent.exists())

    def test_windows_limpia_el_valor_antiguo_si_el_nuestro_esta_activo(self):
        from services import autostart

        fake = _FakeWinreg({
            autostart.RUN_KEY: {
                autostart.WINDOWS_VALUE: "nuevo",
                autostart.LEGACY_WINDOWS_VALUE: "viejo",
            },
            autostart.STARTUP_APPROVED_KEY: {
                autostart.LEGACY_WINDOWS_VALUE: b"\x03",
            },
        })
        with mock.patch.dict(sys.modules, {"winreg": fake}), \
                mock.patch.object(autostart, "sys",
                                  mock.Mock(platform="win32")):
            autostart.remove_legacy()

        run = fake.tables[autostart.RUN_KEY]
        approved = fake.tables[autostart.STARTUP_APPROVED_KEY]
        self.assertNotIn(autostart.LEGACY_WINDOWS_VALUE, run)
        self.assertNotIn(autostart.LEGACY_WINDOWS_VALUE, approved)
        self.assertIn(autostart.WINDOWS_VALUE, run)

    def test_windows_no_limpia_si_el_nuestro_esta_desactivado(self):
        from services import autostart

        fake = _FakeWinreg({
            autostart.RUN_KEY: {
                autostart.WINDOWS_VALUE: "nuevo",
                autostart.LEGACY_WINDOWS_VALUE: "viejo",
            },
            autostart.STARTUP_APPROVED_KEY: {
                autostart.WINDOWS_VALUE: b"\x03",
            },
        })
        with mock.patch.dict(sys.modules, {"winreg": fake}), \
                mock.patch.object(autostart, "sys",
                                  mock.Mock(platform="win32")):
            autostart.remove_legacy()

        # El nuestro lo apagó el usuario desde el Administrador de tareas: no
        # hay doble arranque, así que no se toca el de la otra aplicación.
        self.assertIn(autostart.LEGACY_WINDOWS_VALUE,
                      fake.tables[autostart.RUN_KEY])

    def test_windows_al_activar_borra_el_valor_antiguo_y_su_marca(self):
        from services import autostart

        fake = _FakeWinreg({
            autostart.RUN_KEY: {autostart.LEGACY_WINDOWS_VALUE: "viejo"},
            autostart.STARTUP_APPROVED_KEY: {
                autostart.LEGACY_WINDOWS_VALUE: b"\x03",
            },
        })
        with mock.patch.dict(sys.modules, {"winreg": fake}), \
                mock.patch.object(autostart, "_exec_command",
                                  return_value=["C:\\BlendTrack.exe"]):
            self.assertTrue(autostart._windows_apply(True))

        run = fake.tables[autostart.RUN_KEY]
        approved = fake.tables[autostart.STARTUP_APPROVED_KEY]
        self.assertIn(autostart.WINDOWS_VALUE, run)
        self.assertNotIn(autostart.LEGACY_WINDOWS_VALUE, run)
        self.assertNotIn(autostart.LEGACY_WINDOWS_VALUE, approved)

    def test_windows_al_desactivar_no_toca_el_valor_antiguo(self):
        from services import autostart

        fake = _FakeWinreg({
            autostart.RUN_KEY: {
                autostart.WINDOWS_VALUE: "nuevo",
                autostart.LEGACY_WINDOWS_VALUE: "viejo",
            },
        })
        with mock.patch.dict(sys.modules, {"winreg": fake}):
            self.assertTrue(autostart._windows_apply(False))

        run = fake.tables[autostart.RUN_KEY]
        self.assertNotIn(autostart.WINDOWS_VALUE, run)
        self.assertIn(autostart.LEGACY_WINDOWS_VALUE, run)

    def test_windows_sin_la_clave_run(self):
        from services import autostart

        # Perfil nuevo: ``Run`` todavía no existe. ``enable`` debe crearla y
        # ``disable`` debe dar por hecho que no había nada que quitar.
        fake = _FakeWinreg({})
        with mock.patch.dict(sys.modules, {"winreg": fake}), \
                mock.patch.object(autostart, "_exec_command",
                                  return_value=["C:\\BlendTrack.exe"]):
            self.assertTrue(autostart._windows_apply(True))
            self.assertIn(autostart.WINDOWS_VALUE,
                          fake.tables[autostart.RUN_KEY])

        fake = _FakeWinreg({})
        with mock.patch.dict(sys.modules, {"winreg": fake}):
            self.assertTrue(autostart._windows_apply(False))

    def test_en_appimage_usa_la_variable_appimage(self):
        from services import autostart

        with mock.patch.object(autostart.sys, "frozen", True, create=True), \
                mock.patch.dict(os.environ, {"APPIMAGE": "/tmp/BM.AppImage"}):
            self.assertEqual(autostart._exec_command(), ["/tmp/BM.AppImage"])

    def test_en_modo_fuente_el_comando_es_python_mas_main(self):
        from services import autostart

        command = autostart._exec_command()
        self.assertEqual(command[0], sys.executable)
        self.assertTrue(command[1].endswith("main.py"))

    def test_el_autoarranque_antiguo_no_cuenta_como_el_nuestro(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("el fichero .desktop es solo de Linux")
        from services import autostart

        legacy = (Path(self.tmp.name) / "autostart"
                  / autostart.LEGACY_DESKTOP_FILE)
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text("viejo", encoding="utf-8")

        # Arrancará BlenderManager, no BlendTrack: el interruptor debe decir la
        # verdad. Y sin el nuestro activo no hay doble instancia, así que el
        # fichero ajeno no se toca.
        self.assertFalse(autostart.is_enabled())
        autostart.remove_legacy()
        self.assertTrue(legacy.exists())
        self.assertTrue(autostart.disable())
        self.assertTrue(legacy.exists())

    def test_limpia_el_autoarranque_antiguo_si_el_nuestro_esta_activo(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("el fichero .desktop es solo de Linux")
        from services import autostart

        legacy = (Path(self.tmp.name) / "autostart"
                  / autostart.LEGACY_DESKTOP_FILE)
        self.assertTrue(autostart.enable())
        legacy.write_text("viejo", encoding="utf-8")

        autostart.remove_legacy()

        self.assertFalse(legacy.exists())
        self.assertTrue(autostart.is_enabled())

    def test_activar_toma_el_relevo_del_autoarranque_antiguo(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("el fichero .desktop es solo de Linux")
        from services import autostart

        legacy = (Path(self.tmp.name) / "autostart"
                  / autostart.LEGACY_DESKTOP_FILE)
        new = (Path(self.tmp.name) / "autostart" / autostart.DESKTOP_FILE)
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text("viejo", encoding="utf-8")

        self.assertTrue(autostart.enable())

        self.assertFalse(legacy.exists())
        self.assertTrue(new.is_file())


class ElevateTests(unittest.TestCase):
    """Pedir permisos de administrador (Windows/UAC). Solo Windows los usa."""

    def test_solo_esta_disponible_en_windows(self):
        if not sys.platform.startswith("win"):
            self.assertFalse(elevate.available())
            # Sin Windows, pedir elevación no hace nada (ni revienta).
            self.assertFalse(elevate.relaunch_elevated(["--grant-access", "/tmp/x"]))

    def test_el_comando_relanza_esta_app(self):
        with mock.patch.object(elevate.sys, "frozen", True, create=True):
            self.assertEqual(
                elevate._command(["--grant-access", "C:\\x"]),
                [elevate.sys.executable, "--grant-access", "C:\\x"])
        # En modo fuente va también el main.py (con ruta absoluta).
        comando = elevate._command(["--grant-access", "C:\\x"])
        self.assertEqual(comando[0], elevate.sys.executable)
        self.assertTrue(Path(comando[1]).is_absolute())
        self.assertEqual(Path(comando[1]).name, "main.py")
        self.assertEqual(comando[2:], ["--grant-access", "C:\\x"])

    def test_grant_write_usa_icacls(self):
        with tempfile.TemporaryDirectory() as tmp:
            carpeta = Path(tmp) / "nueva"
            with mock.patch.object(elevate.subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
                self.assertTrue(elevate.grant_write(carpeta))
            self.assertTrue(carpeta.is_dir())
            comando = run.call_args.args[0]
            self.assertEqual(comando[0], "icacls")
            self.assertIn("/grant", comando)

    def test_grant_write_falla_si_icacls_falla(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(elevate.subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=1, stdout="", stderr="no")
                self.assertFalse(elevate.grant_write(Path(tmp) / "x"))


if __name__ == "__main__":
    unittest.main()


class ReleaseNotesUrlTests(unittest.TestCase):
    """La "i" de cada tarjeta abre las notas de esa serie de Blender."""

    def test_series_page(self):
        self.assertEqual(
            api.release_notes_url("4.2.1"),
            "https://developer.blender.org/docs/release_notes/4.2/")
        self.assertEqual(
            api.release_notes_url("5.2.0-alpha"),
            "https://developer.blender.org/docs/release_notes/5.2/")
        self.assertEqual(
            api.release_notes_url("2.93.18"),
            "https://developer.blender.org/docs/release_notes/2.93/")

    def test_falls_back_to_the_index(self):
        # Sin versión entendible o antes de que hubiera notas publicadas.
        for version in ("", None, "sin numero", "2.78c", "1.0"):
            self.assertEqual(
                api.release_notes_url(version),
                "https://developer.blender.org/docs/release_notes/")


class ApplyUpdateTests(unittest.TestCase):
    """El ayudante relanza ``BlendTrack.exe`` y no deja el nombre viejo al lado.

    El CI ya no publica assets con el nombre de BlenderManager, pero quien se
    actualizó con aquel puente puede tener todavía ``BlenderManager.exe`` en
    su carpeta: si se quedara, el usuario seguiría abriendo el de siempre.
    """

    def _aplicar(self, staging, target, *extra):
        """Ejecuta ``apply_update`` sobre carpetas de mentira; devuelve lo lanzado."""
        from services import updater

        lanzados = []
        with mock.patch.object(updater, "_wait_for_exit"), \
                mock.patch.object(updater.sys, "executable",
                                  str(Path(staging) / updater.EXE_NAME)), \
                mock.patch.object(updater.subprocess, "Popen",
                                  side_effect=lambda args, **kwargs:
                                  lanzados.append(Path(args[0]).name)):
            updater.apply_update(target, 0, *extra)
        return lanzados

    def _carpetas(self, tmp):
        from services import updater

        staging = Path(tmp) / "staging"
        staging.mkdir()
        target = Path(tmp) / "app"
        target.mkdir()
        (staging / updater.EXE_NAME).write_bytes(b"nuevo")
        return staging, target

    def test_el_exe_renombrado_es_el_que_se_actualiza(self):
        """Quien abre ``BlendTrack (1).exe`` tiene que ver la versión nueva.

        Antes se escribía un ``BlendTrack.exe`` al lado: el usuario seguía
        abriendo el suyo y "al reiniciar volvía a la versión anterior".
        """
        with tempfile.TemporaryDirectory() as tmp:
            staging, target = self._carpetas(tmp)
            (target / "BlendTrack (1).exe").write_bytes(b"viejo")

            self.assertEqual(self._aplicar(staging, target, "BlendTrack (1).exe"),
                             ["BlendTrack (1).exe"])
            self.assertEqual((target / "BlendTrack (1).exe").read_bytes(), b"nuevo")

    def test_un_nombre_con_carpetas_no_se_acepta(self):
        from services import updater

        with tempfile.TemporaryDirectory() as tmp:
            staging, target = self._carpetas(tmp)
            self.assertEqual(self._aplicar(staging, target, "..\\otro.exe"),
                             [updater.EXE_NAME])
            self.assertEqual(updater._installed_exe_name("../x.exe"),
                             updater.EXE_NAME)

    def test_el_exe_bloqueado_se_reintenta(self):
        """El bootloader del onefile tiene el .exe bloqueado un rato al salir."""
        from services import updater

        real = updater.shutil.copy2
        intentos = []

        def copia(src, dst, *args, **kwargs):
            intentos.append(dst)
            if len(intentos) < 3:
                raise PermissionError("archivo en uso")
            return real(src, dst, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            staging, target = self._carpetas(tmp)
            (target / updater.EXE_NAME).write_bytes(b"viejo")
            with mock.patch.object(updater.shutil, "copy2", side_effect=copia), \
                    mock.patch.object(updater, "COPY_RETRY_DELAY", 0):
                self._aplicar(staging, target)
            self.assertEqual((target / updater.EXE_NAME).read_bytes(), b"nuevo")
            self.assertEqual(len(intentos), 3)

    def test_si_no_se_libera_se_rinde_y_relanza(self):
        """Mejor la app vieja que ninguna: tras el tope se relanza igual."""
        from services import updater

        with tempfile.TemporaryDirectory() as tmp:
            staging, target = self._carpetas(tmp)
            (target / updater.EXE_NAME).write_bytes(b"viejo")
            with mock.patch.object(updater.shutil, "copy2",
                                   side_effect=PermissionError("en uso")), \
                    mock.patch.object(updater, "COPY_RETRY_TIMEOUT", 0):
                self.assertEqual(self._aplicar(staging, target),
                                 [updater.EXE_NAME])
            self.assertEqual((target / updater.EXE_NAME).read_bytes(), b"viejo")

    def test_la_instalacion_normal_relanza_el_nombre_nuevo(self):
        from services import updater

        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / "staging"
            staging.mkdir()
            target = Path(tmp) / "app"
            target.mkdir()
            (staging / updater.EXE_NAME).write_bytes(b"nuevo")
            (target / updater.EXE_NAME).write_bytes(b"viejo")

            self.assertEqual(self._aplicar(staging, target),
                             [updater.EXE_NAME])

    def test_el_binario_viejo_no_se_queda_al_lado_del_nuevo(self):
        """Dos ejecutables en la carpeta: el usuario abriría el de siempre."""
        from services import updater

        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / "staging"
            staging.mkdir()
            target = Path(tmp) / "app"
            target.mkdir()
            (staging / updater.EXE_NAME).write_bytes(b"nuevo")
            (target / updater.EXE_NAME).write_bytes(b"viejo")
            (target / updater.LEGACY_EXE_NAME).write_bytes(b"aun mas viejo")

            self.assertEqual(self._aplicar(staging, target),
                             [updater.EXE_NAME])
            self.assertFalse((target / updater.LEGACY_EXE_NAME).exists())


class AvailableUpdatesTests(unittest.TestCase):
    """Avisar de Blender más nuevos que los que ya tienes instalados."""

    def _entry(self, version, branch="v52", name=None):
        return installed.InstalledBuild(
            name=name or f"blender-{version}-linux-x64",
            path=Path("/tmp") / (name or f"blender-{version}"),
            version=version, branch=branch)

    def test_parche_y_salto_de_serie(self):
        builds = [
            make_build("5.2.1", "stable", "v52", "a.tar.xz"),
            make_build("5.2.2", "stable", "v52", "b.tar.xz"),
            make_build("5.3.0", "stable", "v53", "c.tar.xz"),
        ]
        result = installed.available_updates([self._entry("5.2.0")], builds)
        by_kind = {u.kind: u.build.version for u in result}
        self.assertEqual(by_kind, {"patch": "5.2.2", "series": "5.3.0"})

    def test_sin_novedades_no_hay_avisos(self):
        builds = [make_build("5.2.0", "stable", "v52", "a.tar.xz")]
        self.assertEqual(installed.available_updates([self._entry("5.2.0")], builds), [])

    def test_las_no_estables_no_cuentan(self):
        # Una alfa con el mismo número no es un parche, y una serie alfa no
        # debe ofrecerse como salto (todavía no es una versión de verdad).
        builds = [
            make_build("5.2.9", "alpha", "main", "a.tar.xz"),
            make_build("5.9.0", "alpha", "main", "b.tar.xz"),
        ]
        self.assertEqual(installed.available_updates([self._entry("5.2.0")], builds), [])

    def test_una_instalada_diaria_no_se_avisa(self):
        builds = [make_build("5.3.0", "stable", "v53", "a.tar.xz")]
        entry = self._entry("5.3.0-alpha", branch="main")
        self.assertEqual(installed.available_updates([entry], builds), [])

    def test_no_avisa_si_ya_bajaste_la_nueva_como_copia(self):
        # Tienes 5.2.0 y 5.2.2: la 5.2.0 ya no debe seguir pidiendo la 5.2.2.
        builds = [make_build("5.2.2", "stable", "v52", "b.tar.xz")]
        entries = [self._entry("5.2.0"), self._entry("5.2.2")]
        self.assertEqual(installed.available_updates(entries, builds), [])

    def test_avisa_solo_en_la_instalada_mas_nueva_de_la_serie(self):
        # Con 5.2.0 y 5.2.1 instaladas, el aviso va en la 5.2.1 (no en las dos).
        builds = [make_build("5.2.2", "stable", "v52", "b.tar.xz")]
        entries = [self._entry("5.2.0"), self._entry("5.2.1")]
        result = installed.available_updates(entries, builds)
        self.assertEqual([(u.entry.version, u.build.version) for u in result],
                         [("5.2.1", "5.2.2")])

    def test_el_salto_no_se_ofrece_si_la_serie_ya_esta_instalada(self):
        builds = [make_build("5.3.0", "stable", "v53", "c.tar.xz")]
        entries = [self._entry("5.2.0"), self._entry("5.3.0", branch="v53")]
        self.assertEqual(installed.available_updates(entries, builds), [])

    def test_el_salto_solo_sale_de_la_serie_mas_nueva(self):
        """Una 4.5 LTS guardada junto a la 5.2 no pide saltar a la 5.3.

        El diálogo del salto trae "Reemplazar": ofrecerlo sobre la LTS era
        ofrecer borrarla.
        """
        builds = [make_build("5.3.0", "stable", "v53", "c.tar.xz")]
        entries = [self._entry("4.5.13", branch="v45"), self._entry("5.2.0")]
        result = installed.available_updates(entries, builds)
        self.assertEqual(
            [(u.entry.version, u.build.version, u.kind) for u in result],
            [("5.2.0", "5.3.0", "series")])

    def test_el_salto_no_va_a_una_serie_que_ya_tienes(self):
        # Con 4.5 y 5.3.0 instaladas, la 5.3.1 es un parche de la 5.3, no un
        # salto de serie para la 4.5.
        builds = [make_build("5.3.1", "stable", "v53", "c.tar.xz")]
        entries = [self._entry("4.5.13", branch="v45"),
                   self._entry("5.3.0", branch="v53")]
        result = installed.available_updates(entries, builds)
        self.assertEqual(
            [(u.entry.version, u.build.version, u.kind) for u in result],
            [("5.3.0", "5.3.1", "patch")])

    def test_sin_parche_conocido_no_se_ofrece_parche(self):
        """Una ``5.2`` a secas puede ser ya la 5.2.3: no se le ofrece."""
        builds = [make_build("5.2.3", "stable", "v52", "b.tar.xz"),
                  make_build("5.3.0", "stable", "v53", "c.tar.xz")]
        entry = self._entry("5.2", name="Blender 5.2")
        result = installed.available_updates([entry], builds)
        self.assertEqual([(u.build.version, u.kind) for u in result],
                         [("5.3.0", "series")])

    def test_una_custom_no_recibe_avisos_de_actualizacion(self):
        """Reemplazar una build parcheada por la oficial es lo contrario de
        lo que quiere quien la marcó como custom."""
        builds = [
            make_build("5.2.2", "stable", "v52", "b.tar.xz"),
            make_build("5.3.0", "stable", "v53", "c.tar.xz"),
        ]
        entry = self._entry("5.2.0")
        entry.custom = True
        self.assertEqual(installed.available_updates([entry], builds), [])


class OpenerTests(unittest.TestCase):
    """Abrir cosas fuera del binario sin heredar el entorno de PyInstaller.

    En el AppImage, PyInstaller mete ``_internal`` en ``LD_LIBRARY_PATH`` y el
    navegador (o Blender) cargaba sus librerías en vez de las del sistema, así
    que no arrancaba. El entorno va saneado.
    """

    def test_clean_env_restaura_el_original(self):
        from services import opener

        with mock.patch.dict("os.environ", {
                "LD_LIBRARY_PATH": "/tmp/.mount/usr/bin/BlendTrack/_internal",
                "LD_LIBRARY_PATH_ORIG": "/usr/lib",
                "LD_PRELOAD": "/tmp/.mount/libfoo.so",
                "QT_PLUGIN_PATH": "/tmp/.mount/plugins",
                "PATH": "/usr/bin"}, clear=False):
            env = opener.clean_env()

        self.assertEqual(env["LD_LIBRARY_PATH"], "/usr/lib")
        self.assertNotIn("LD_PRELOAD", env)
        self.assertNotIn("QT_PLUGIN_PATH", env)
        self.assertEqual(env["PATH"], "/usr/bin")

    def test_clean_env_sin_original_borra_la_variable(self):
        from services import opener

        with mock.patch.dict("os.environ", {
                "LD_LIBRARY_PATH": "/tmp/.mount/_internal"}, clear=False):
            env = opener.clean_env()

        self.assertNotIn("LD_LIBRARY_PATH", env)

    @unittest.skipIf(__import__("sys").platform != "linux", "solo Linux")
    def test_open_url_lanza_xdg_open_con_entorno_limpio(self):
        from services import opener

        with mock.patch.dict("os.environ", {
                "LD_LIBRARY_PATH": "/tmp/.mount/_internal",
                "LD_PRELOAD": "/tmp/.mount/libfoo.so"}, clear=False), \
                mock.patch.object(opener.subprocess, "Popen") as popen:
            ok = opener.open_url("https://example.test/x")

        self.assertTrue(ok)
        command = popen.call_args.args[0]
        self.assertEqual(command, ["xdg-open", "https://example.test/x"])
        env = popen.call_args.kwargs["env"]
        self.assertNotIn("LD_LIBRARY_PATH", env)
        self.assertNotIn("LD_PRELOAD", env)


class MacosDmgTests(unittest.TestCase):
    """El .dmg de macOS se monta y se copia el Blender.app a la carpeta destino.

    No hace falta un Mac: se mockea ``_run`` (hdiutil/ditto) y se comprueba la
    lógica de montaje, nombre de carpeta y copia.
    """

    def _fake_run(self, calls):
        import plistlib
        import shutil

        def run(command, check=True):
            calls.append(command)
            if command[0].endswith("hdiutil") and "attach" in command:
                mount = Path(command[command.index("-mountpoint") + 1])
                app = mount / "Blender.app"
                (app / "Contents" / "MacOS").mkdir(parents=True)
                (app / "Contents" / "MacOS" / "Blender").write_text("bin")
                with (app / "Contents" / "Info.plist").open("wb") as handle:
                    plistlib.dump({"CFBundleShortVersionString": "9.9.9"}, handle)
            elif command[0].endswith("ditto") and Path(command[-2]).is_dir():
                shutil.copytree(command[-2], command[-1])
            return mock.Mock(returncode=0, stdout="", stderr="")

        return run

    def test_instala_el_app_en_el_destino(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dmg = base / "blender-9.9.9-macos-arm64.dmg"
            dmg.write_bytes(b"dmg")
            calls = []
            with mock.patch.object(macos_dmg, "_run",
                                   side_effect=self._fake_run(calls)):
                folder = macos_dmg.install(dmg, base / "Blenders", "9.9.9", "arm64")

            self.assertEqual(folder.name, "blender-9.9.9-macos-arm64")
            executable = folder / "Blender.app" / "Contents" / "MacOS" / "Blender"
            self.assertTrue(executable.is_file())
            # Se monta y SIEMPRE se desmonta (aunque la copia fallara).
            self.assertTrue(any("attach" in c for c in calls))
            self.assertTrue(any("detach" in c for c in calls))
            # Se copia con ditto y se quita la cuarentena (Gatekeeper).
            self.assertTrue(any(c[0].endswith("ditto") for c in calls))
            self.assertTrue(any(c[0].endswith("xattr") for c in calls))

    def test_extract_zip_usa_ditto_no_zipfile(self):
        """El .zip de la app se extrae con ditto: zipfile rompe el bundle.

        Python's zipfile pierde los bits de ejecución y los symlinks del .app,
        y el bundle extraído no arranca. Blender Launcher V2 usa ditto por esto.
        """
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            zip_path = base / "BlendTrack-macos.zip"
            zip_path.write_bytes(b"zip")
            calls = []
            with mock.patch.object(macos_dmg, "_run",
                                   side_effect=lambda c, check=True: calls.append(c)):
                macos_dmg.extract_zip(zip_path, base / "out")
        self.assertEqual(calls[0][0], "/usr/bin/ditto")
        self.assertIn("-x", calls[0])
        self.assertIn("-k", calls[0])

    def test_usa_la_version_del_plist(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dmg = base / "b.dmg"
            dmg.write_bytes(b"dmg")
            with mock.patch.object(macos_dmg, "_run",
                                   side_effect=self._fake_run([])):
                # El hint dice 1.0.0 pero el Info.plist dice 9.9.9: manda el plist.
                folder = macos_dmg.install(dmg, base, "1.0.0", "arm64")
            self.assertEqual(folder.name, "blender-9.9.9-macos-arm64")

    def test_dmg_sin_app_falla(self):
        import tempfile

        def run(command, check=True):
            return mock.Mock(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            dmg = Path(tmp) / "b.dmg"
            dmg.write_bytes(b"dmg")
            with mock.patch.object(macos_dmg, "_run", side_effect=run):
                with self.assertRaises(macos_dmg.DmgError):
                    macos_dmg.install(dmg, Path(tmp) / "out", "5.2.1", "arm64")

    def test_available_solo_en_macos(self):
        with mock.patch.object(macos_dmg.sys, "platform", "linux"):
            self.assertFalse(macos_dmg.available())
        with mock.patch.object(macos_dmg.sys, "platform", "darwin"):
            self.assertTrue(macos_dmg.available())


class DefaultDestinationTests(unittest.TestCase):
    """La carpeta propuesta la primera vez depende del sistema."""

    def test_usa_downloads_si_no_hay_descargas(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(settings_module.Path, "home",
                                   return_value=Path(tmp)):
                self.assertEqual(settings_module.default_destination(),
                                 Path(tmp) / "Downloads" / "Blenders")

    def test_respeta_la_descargas_localizada(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "Descargas").mkdir()
            with mock.patch.object(settings_module.Path, "home",
                                   return_value=Path(tmp)):
                self.assertEqual(settings_module.default_destination(),
                                 Path(tmp) / "Descargas" / "Blenders")

    def test_en_windows_no_propone_la_carpeta_descargas(self):
        """"Descargas" es para lo que el usuario baja y ordena, no para 40 GB
        de programas que se quedan ahí para siempre."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(settings_module.sys, "platform", "win32"), \
                    mock.patch.dict(os.environ, {"LOCALAPPDATA": tmp}):
                self.assertEqual(settings_module.default_destination(),
                                 Path(tmp) / "Programs" / "Blenders")

    def test_en_windows_sin_localappdata_usa_el_perfil(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            entorno = {k: v for k, v in os.environ.items()
                       if k != "LOCALAPPDATA"}
            with mock.patch.object(settings_module.sys, "platform", "win32"), \
                    mock.patch.dict(os.environ, entorno, clear=True), \
                    mock.patch.object(settings_module.Path, "home",
                                      return_value=Path(tmp)):
                self.assertEqual(
                    settings_module.default_destination(),
                    Path(tmp) / "AppData" / "Local" / "Programs" / "Blenders")


class WindowsDownloadsTests(unittest.TestCase):
    """En Windows la carpeta Descargas puede estar movida: manda el registro."""

    def _fake_winreg(self, value=None, raises=False):
        import contextlib
        import types

        module = types.ModuleType("winreg")
        module.HKEY_CURRENT_USER = object()
        if raises:
            def boom(*args, **kwargs):
                raise OSError("clave inexistente")
            module.OpenKey = boom
            module.QueryValueEx = boom
        else:
            module.OpenKey = lambda *a, **k: contextlib.nullcontext(object())
            module.QueryValueEx = lambda key, name: (value, 1)
        return module

    def test_usa_la_carpeta_conocida_del_registro(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            moved = Path(tmp) / "Descargas movidas"
            moved.mkdir()
            with mock.patch.object(settings_module.sys, "platform", "win32"), \
                    mock.patch.dict(sys.modules,
                                    {"winreg": self._fake_winreg(str(moved))}):
                self.assertEqual(settings_module._downloads_dir(), moved)

    def test_si_el_registro_falla_usa_downloads(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(settings_module.sys, "platform", "win32"), \
                    mock.patch.object(settings_module.Path, "home",
                                      return_value=Path(tmp)), \
                    mock.patch.dict(sys.modules,
                                    {"winreg": self._fake_winreg(raises=True)}):
                self.assertEqual(settings_module._downloads_dir(),
                                 Path(tmp) / "Downloads")


class DownloaderRetryTests(unittest.TestCase):
    """La conexión se reintenta: el handshake TLS de un CDN es intermitente.

    Caso real (Mac, 2026-09-18): "urlopen error _ssl.c:993: The handshake
    operation timed out" al bajar el zip de una release; el mismo asset había
    funcionado otras veces. Como el fallo es ANTES de descargar, reintentar sale
    gratis.
    """

    def setUp(self):
        from services import downloader

        self.downloader = downloader

    def test_reintenta_el_handshake_y_acaba_bien(self):
        import urllib.error

        d = self.downloader.Downloader()
        exito = object()
        with mock.patch.object(self.downloader.net, "urlopen",
                               side_effect=[urllib.error.URLError("handshake"),
                                            exito]) as abrir, \
                mock.patch.object(self.downloader, "RETRY_DELAY", 0):
            self.assertIs(d._connect("https://x/asset.zip"), exito)
        self.assertEqual(abrir.call_count, 2)

    def test_http_error_no_se_reintenta(self):
        import urllib.error

        d = self.downloader.Downloader()
        error = urllib.error.HTTPError("https://x", 404, "Not Found", {}, None)
        with mock.patch.object(self.downloader.net, "urlopen",
                               side_effect=error) as abrir:
            with self.assertRaises(urllib.error.HTTPError):
                d._connect("https://x")
        self.assertEqual(abrir.call_count, 1)

    def test_cancelar_corta_los_reintentos(self):
        import urllib.error

        d = self.downloader.Downloader()
        d.cancel()
        with mock.patch.object(self.downloader.net, "urlopen",
                               side_effect=urllib.error.URLError("x")) as abrir:
            with self.assertRaises(urllib.error.URLError):
                d._connect("https://x")
        self.assertEqual(abrir.call_count, 1)

    def test_reintenta_el_429(self):
        """Un 429 ("Too Many Requests") sí se reintenta: el servidor pide espera."""
        import urllib.error

        d = self.downloader.Downloader()
        error = urllib.error.HTTPError("https://x", 429, "Too Many Requests",
                                       {"Retry-After": "0"}, None)
        exito = object()
        with mock.patch.object(self.downloader.net, "urlopen",
                               side_effect=[error, exito]) as abrir:
            self.assertIs(d._connect("https://x/asset.zip"), exito)
        self.assertEqual(abrir.call_count, 2)

    def test_cancelar_durante_la_espera_no_aguanta_hasta_el_final(self):
        """Pulsar Cancelar entre dos intentos corta la espera en el acto."""
        import threading
        import time
        import urllib.error

        d = self.downloader.Downloader()
        threading.Timer(0.1, d.cancel).start()
        started = time.monotonic()
        with mock.patch.object(self.downloader.net, "urlopen",
                               side_effect=urllib.error.URLError("x")) as abrir, \
                mock.patch.object(self.downloader, "RETRY_DELAY", 30):
            with self.assertRaises(urllib.error.URLError):
                d._connect("https://x")
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(abrir.call_count, 1)

    def test_un_checksum_que_no_cuadra_no_deja_el_part(self):
        """El ``.part`` de una descarga corrupta no puede quedarse en disco:
        ocupa cientos de MB y nadie lo va a reanudar."""
        import io

        class _Respuesta(io.BytesIO):
            headers = {"Content-Length": "4"}

        d = self.downloader.Downloader()
        errores = []
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(d, "_connect",
                                  return_value=_Respuesta(b"data")):
            d._run("https://x/b.tar.xz", tmp, "b.tar.xz", "0" * 64,
                   None, None, errores.append)
            self.assertEqual(errores, ["checksum"])
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_retry_after_con_valor_raro_usa_el_respaldo(self):
        import urllib.error

        error = urllib.error.HTTPError("https://x", 429, "x",
                                       {"Retry-After": "pronto"}, None)
        self.assertEqual(self.downloader._retry_after(error),
                         float(self.downloader.RETRY_DELAY))

    def test_una_conexion_que_gotea_se_corta(self):
        """Unos bytes cada varios segundos no pueden colgar la barra horas.

        El timeout de socket solo cubre el hueco **total** entre lecturas, así
        que una conexión viva pero muerta de hambre lo esquiva: la barra avanza
        centésimas y no termina nunca. Se corta mirando lo que llega por
        minuto.
        """
        reloj = _RelojFalso()
        errores, hechos = [], []
        d = self.downloader.Downloader()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(d, "_connect",
                                  return_value=_RespuestaQueGotea(reloj)), \
                mock.patch.object(self.downloader, "time", reloj):
            d._run("https://x/a.zip", tmp, "a.zip", None,
                   None, hechos.append, errores.append)
            self.assertEqual(errores, [self.downloader.STALL])
            self.assertEqual(hechos, [])
            # El .part a medias tampoco se queda.
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_una_descarga_lenta_pero_viva_sigue(self):
        """El vigilante no corta una descarga lenta de verdad (~1 MiB/min)."""
        reloj = _RelojFalso()
        errores = []
        d = self.downloader.Downloader()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(d, "_connect",
                                  return_value=_RespuestaQueGotea(
                                      reloj, trozo=b"x" * (256 * 1024),
                                      lecturas=40)), \
                mock.patch.object(self.downloader, "time", reloj):
            d._run("https://x/a.zip", tmp, "a.zip", None,
                   None, lambda _p: None, errores.append)
            self.assertEqual(errores, [])
            self.assertEqual((Path(tmp) / "a.zip").stat().st_size,
                             256 * 1024 * 40)


class _RelojFalso:
    """Reloj de mentira: cada consulta avanza el tiempo."""

    def __init__(self, paso: float = 30.0):
        self.ahora = 0.0
        self.paso = paso

    def monotonic(self) -> float:
        valor = self.ahora
        self.ahora += self.paso
        return valor


class _RespuestaQueGotea:
    """Respuesta HTTP falsa que suelta ``trozo`` bytes por lectura."""

    def __init__(self, reloj, trozo: bytes = b"x" * 16, lecturas: int = 10 ** 6):
        self.headers = {"Content-Length": str(10 ** 9)}
        self.trozo = trozo
        self.lecturas = lecturas

    def read(self, size):
        if self.lecturas <= 0:
            return b""
        self.lecturas -= 1
        return self.trozo

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False
