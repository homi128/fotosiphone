"""
pasar_fotos.py — Copia todas las fotos y videos del iPhone al PC, uno por uno,
por lotes, sin conversiones y pudiendo retomar si se corta.

Qué hace:
- Copia los ORIGINALES (HEIC, JPG, PNG, MOV, MP4, AAE...) tal cual, por el
  protocolo directo de Apple (AFC), no por el Explorador/MTP de Windows, que
  es el que se cuelga con miles de archivos.
- Mantiene las carpetas del iPhone (DCIM/100APPLE, 101APPLE, ...).
- Escribe a "archivo.part" y solo lo renombra si el tamaño coincide.
- Si ya existe con el mismo tamaño, lo salta: puedes cerrar y seguir después.

Lotes automáticos (lo que no se pega):
- No hay una cifra máxima universal: depende del cable, el iPhone y el PC.
  Por eso el programa la busca solo:
    * Empieza con lotes de 100 archivos o 2 GB (lo que llegue primero).
    * Si un lote termina sin errores, el siguiente es un 50% más grande
      (hasta 1000 archivos / 10 GB).
    * Si hay un error o el iPhone deja de responder, el lote se reduce a la
      mitad (mínimo 10 archivos) y se reintenta.
    * El tamaño seguro encontrado se guarda en "lote_seguro.txt" en la carpeta
      de destino, y la próxima vez parte desde ahí.
- Detector de cuelgue: si el iPhone no entrega datos en 30 s, corta, reconecta
  y reintenta ese archivo (en vez de quedarse pegado para siempre).
- Entre lotes cierra la conexión, descansa y reconecta.

Requisitos (Windows):
  1. Python 3.9+  (https://www.python.org — marcar "Add to PATH")
  2. App "Apple Devices" de Microsoft Store (o iTunes) para los drivers USB
  3. pip install pymobiledevice3

Uso:
  python pasar_fotos.py
  python pasar_fotos.py --destino "D:\\Fotos iPhone"
  python pasar_fotos.py --lote 50 --fijo        (lote fijo, sin ajuste automático)
  python pasar_fotos.py --uno                   (de 1 en 1)
"""

import argparse
import asyncio
import inspect
import os
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.afc import AfcService
except ImportError:
    print("Falta pymobiledevice3. Instálalo con:\n  python -m pip install pymobiledevice3")
    sys.exit(1)

RAIZ_IPHONE = "/DCIM"
CHUNK = 4 * 1024 * 1024          # 4 MB: máximo que AFC entrega por lectura

LOTE_INICIAL = 100               # archivos
LOTE_MIN = 1
LOTE_MAX = 1000                  # Windows Fotos también limita a 1000 por selección
GB = 1024 ** 3
BYTES_LOTE_INICIAL = 2 * GB
BYTES_LOTE_MAX = 10 * GB
CRECIMIENTO = 1.5

TIMEOUT_LECTURA = 30             # s sin recibir datos = iPhone colgado
TIMEOUT_OPERACION = 20           # s para abrir/listar/stat


class Colgado(Exception):
    pass


async def aw(x, timeout=None):
    """Funciona con versiones síncronas y asíncronas de pymobiledevice3,
    y corta si la operación se queda pegada."""
    if not inspect.isawaitable(x):
        return x
    if timeout is None:
        return await x
    try:
        return await asyncio.wait_for(x, timeout)
    except asyncio.TimeoutError:
        raise Colgado(f"el iPhone no respondió en {timeout}s")


# ---------------------------------------------------------------- conexión
class Conexion:
    def __init__(self):
        self.lockdown = None
        self.afc = None

    async def abrir(self, intentos=12):
        for i in range(1, intentos + 1):
            try:
                self.lockdown = await aw(create_using_usbmux(), TIMEOUT_OPERACION)
                self.afc = AfcService(self.lockdown)
                return
            except Exception as e:
                print(f"\n  No se pudo conectar al iPhone ({type(e).__name__}: {e})")
                print("  -> Conéctalo por cable, desbloquéalo y toca 'Confiar'. "
                      f"Reintentando ({i}/{intentos})...")
                await asyncio.sleep(5)
        print("No se pudo conectar al iPhone. Revisa el cable y que esté instalada "
              "la app 'Apple Devices' o iTunes.")
        sys.exit(1)

    async def cerrar(self):
        for obj in (self.afc, self.lockdown):
            try:
                if obj is not None:
                    cierre = getattr(obj, "aclose", None) or obj.close
                    await aw(cierre(), 5)
            except Exception:
                pass
        self.afc = None
        self.lockdown = None

    async def reconectar(self, espera=3):
        await self.cerrar()
        await asyncio.sleep(espera)
        await self.abrir()


# ---------------------------------------------------------------- lotes
class Lotes:
    """Ajusta el tamaño del lote según cómo le va a la conexión."""

    def __init__(self, archivo, inicial, fijo):
        self.archivo = archivo
        self.fijo = fijo
        self.n = inicial
        self.bytes = BYTES_LOTE_INICIAL
        if not fijo and archivo.exists():
            try:
                n, b = archivo.read_text().split()
                self.n, self.bytes = int(n), int(b)
            except Exception:
                pass

    def lleno(self, archivos, bytes_):
        return archivos >= self.n or bytes_ >= self.bytes

    def exito(self):
        if self.fijo:
            return
        self.n = min(LOTE_MAX, int(self.n * CRECIMIENTO))
        self.bytes = min(BYTES_LOTE_MAX, int(self.bytes * CRECIMIENTO))
        self.guardar()

    def fallo(self):
        if self.fijo:
            return
        self.n = max(LOTE_MIN, self.n // 2)
        self.bytes = max(256 * 1024 ** 2, self.bytes // 2)
        self.guardar()

    def guardar(self):
        try:
            self.archivo.write_text(f"{self.n} {self.bytes}")
        except Exception:
            pass

    def __str__(self):
        return f"{self.n} archivos / {tam_legible(self.bytes)}"


# ---------------------------------------------------------------- utilidades
def es_carpeta(info):
    return info.get("st_ifmt") == "S_IFDIR"


def a_timestamp(valor):
    if isinstance(valor, datetime):
        return valor.timestamp()
    try:
        v = float(valor)
        return v / 1e9 if v > 1e11 else v
    except Exception:
        return None


def tam_legible(n):
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} TB"


async def escanear(con):
    """Recorre /DCIM y devuelve lista de (ruta_iphone, ruta_relativa, tamaño, mtime)."""
    archivos = []
    pendientes = [RAIZ_IPHONE]
    while pendientes:
        carpeta = pendientes.pop()
        nombres = None
        for intento in range(3):
            try:
                nombres = await aw(con.afc.listdir(carpeta), TIMEOUT_OPERACION)
                break
            except Exception as e:
                print(f"\n  No se pudo leer {carpeta} ({e}), reconectando...")
                await con.reconectar()
        if nombres is None:
            continue
        for nombre in sorted(nombres):
            if nombre in (".", "..", ""):
                continue
            ruta = f"{carpeta}/{nombre}"
            info = None
            for intento in range(3):
                try:
                    info = await aw(con.afc.stat(ruta), TIMEOUT_OPERACION)
                    break
                except Colgado:
                    await con.reconectar()
                except Exception:
                    break
            if info is None:
                continue
            if es_carpeta(info):
                pendientes.append(ruta)
            else:
                rel = ruta[len(RAIZ_IPHONE) + 1:]
                archivos.append((ruta, rel, int(info.get("st_size", 0)),
                                 a_timestamp(info.get("st_mtime"))))
        print(f"\r  Archivos encontrados: {len(archivos)}", end="", flush=True)
    print()
    archivos.sort(key=lambda a: a[1])
    return archivos


async def copiar_uno(con, ruta_iphone, destino, tam_esperado, mtime):
    destino.parent.mkdir(parents=True, exist_ok=True)
    temporal = destino.with_name(destino.name + ".part")
    copiado = 0
    h = await aw(con.afc.fopen(ruta_iphone, "r"), TIMEOUT_OPERACION)
    try:
        with open(temporal, "wb") as f:
            while copiado < tam_esperado:
                datos = await aw(con.afc.fread(h, CHUNK), TIMEOUT_LECTURA)
                if not datos:
                    break
                f.write(datos)
                copiado += len(datos)
            f.flush()
            os.fsync(f.fileno())
    finally:
        try:
            await aw(con.afc.fclose(h), 5)
        except Exception:
            pass

    if copiado != tam_esperado or temporal.stat().st_size != tam_esperado:
        temporal.unlink(missing_ok=True)
        raise IOError(f"tamaño incorrecto ({copiado} de {tam_esperado} bytes)")

    os.replace(temporal, destino)
    if mtime:
        try:
            os.utime(destino, (mtime, mtime))
        except Exception:
            pass
    return copiado


# ---------------------------------------------------------------- principal
async def main():
    p = argparse.ArgumentParser(description="Pasar fotos y videos del iPhone al PC")
    p.add_argument("--destino", default=str(Path.home() / "Pictures" / "iPhone"),
                   help="Carpeta donde guardar (por defecto: Imágenes\\iPhone)")
    p.add_argument("--lote", type=int, default=LOTE_INICIAL,
                   help=f"Archivos por lote al empezar (def. {LOTE_INICIAL})")
    p.add_argument("--fijo", action="store_true",
                   help="No ajustar el lote automáticamente")
    p.add_argument("--uno", action="store_true",
                   help="Modo 1 en 1: reconecta después de CADA archivo (más lento)")
    p.add_argument("--pausa", type=float, default=None,
                   help="Segundos de descanso entre lotes (def. 3; 0.5 en modo --uno)")
    p.add_argument("--reintentos", type=int, default=5,
                   help="Reintentos por archivo antes de saltarlo (def. 5)")
    args = p.parse_args()
    if args.uno:
        args.lote, args.fijo = 1, True
    if args.pausa is None:
        args.pausa = 0.5 if args.uno else 3

    destino_raiz = Path(args.destino)
    destino_raiz.mkdir(parents=True, exist_ok=True)
    log_errores = destino_raiz / "errores.txt"
    lotes = Lotes(destino_raiz / "lote_seguro.txt", args.lote, args.fijo)

    print(f"Destino: {destino_raiz}")
    print("Consejo: pon el iPhone en Ajustes > Pantalla > Bloqueo automático > Nunca "
          "mientras copia.\n")
    con = Conexion()
    await con.abrir()

    print("Buscando fotos y videos en el iPhone...")
    archivos = await escanear(con)
    total = len(archivos)
    total_bytes = sum(a[2] for a in archivos)
    print(f"Total: {total} archivos ({tam_legible(total_bytes)})")
    print(f"Lote inicial: {lotes}{' (fijo)' if args.fijo else ' (se ajusta solo)'}\n")

    for part in destino_raiz.rglob("*.part"):
        part.unlink(missing_ok=True)

    copiados = saltados = fallidos = 0
    bytes_copiados = 0
    lote_archivos = lote_bytes = 0
    lote_con_error = False
    inicio = time.time()

    try:
        for i, (ruta, rel, tam, mtime) in enumerate(archivos, 1):
            destino = destino_raiz / Path(rel)
            if destino.exists() and destino.stat().st_size == tam:
                saltados += 1
                continue

            ok = False
            for intento in range(1, args.reintentos + 1):
                try:
                    bytes_copiados += await copiar_uno(con, ruta, destino, tam, mtime)
                    ok = True
                    break
                except (KeyboardInterrupt, asyncio.CancelledError):
                    raise
                except Exception as e:
                    print(f"\n  Error en {rel} (intento {intento}/{args.reintentos}): {e}")
                    if not lote_con_error and not args.fijo:
                        lotes.fallo()
                        lote_con_error = True
                        print(f"  Bajando el lote a {lotes}")
                    # cada reintento espera un poco más
                    await con.reconectar(espera=min(3 * intento, 15))
                    lote_archivos = lote_bytes = 0

            if ok:
                copiados += 1
                lote_archivos += 1
                lote_bytes += tam
                vel = bytes_copiados / max(time.time() - inicio, 0.1)
                print(f"\r[{i}/{total}] {rel}  {tam_legible(tam)}  "
                      f"({tam_legible(vel)}/s)          ", end="", flush=True)
            else:
                fallidos += 1
                with open(log_errores, "a", encoding="utf-8") as f:
                    f.write(f"{datetime.now():%Y-%m-%d %H:%M}  {rel}\n")

            if lotes.lleno(lote_archivos, lote_bytes):
                if not lote_con_error:
                    lotes.exito()
                if not args.uno:
                    print(f"\n  Lote OK ({lote_archivos} archivos, {tam_legible(lote_bytes)}). "
                          f"Descansando {args.pausa:g}s. Próximo lote: {lotes}")
                await con.cerrar()
                await asyncio.sleep(args.pausa)
                await con.abrir()
                lote_archivos = lote_bytes = 0
                lote_con_error = False

    except (KeyboardInterrupt, asyncio.CancelledError):
        print("\n\nDetenido por el usuario. Vuelve a ejecutarlo para continuar donde quedó.")
    finally:
        await con.cerrar()

    mins = (time.time() - inicio) / 60
    print("\n\n===== Resumen =====")
    print(f"Copiados:   {copiados} ({tam_legible(bytes_copiados)})")
    print(f"Ya estaban: {saltados}")
    print(f"Fallidos:   {fallidos}" + (f"  (ver {log_errores})" if fallidos else ""))
    print(f"Tiempo:     {mins:.1f} min")
    print(f"Lote seguro para tu iPhone: {lotes}")
    if fallidos:
        print("Vuelve a ejecutar el programa para reintentar solo los que fallaron.")


def menu():
    """Si se abre con doble clic (sin argumentos), pregunta el modo."""
    if len(sys.argv) > 1:
        return
    print("=== Pasar fotos del iPhone al PC ===\n")
    print("  1) Automático (recomendado): ajusta el tamaño de los lotes solo")
    print("  2) De 1 en 1: reconecta después de cada archivo (más lento)\n")
    op = input("Elige 1 o 2 y presiona Enter [1]: ").strip()
    if op == "2":
        sys.argv.append("--uno")
    dest = input("Carpeta destino (Enter = Imágenes\\iPhone): ").strip().strip('"')
    if dest:
        sys.argv += ["--destino", dest]
    print()


if __name__ == "__main__":
    try:
        menu()
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nDetenido. Vuelve a ejecutarlo para continuar donde quedó.")
    except SystemExit:
        pass
    if getattr(sys, "frozen", False):
        input("\nPresiona Enter para cerrar...")
