#!/usr/bin/env python3
"""Encola decisiones de revision (de Tito) para que el agente de la Mac mini las aplique solo.

Uso (desde la carpeta del repo, en el box):
  python3 tools/encolar_decisiones.py --issue 185 --pr 291 --sha 179adb8 \
      --decision "primera decision" --decision "segunda decision"

Decisiones mecanicas (las ejecuta el pipeline sin modelo, no van a Aider):
  --decision "borrar: <ruta>"          borra el archivo con git rm
  --decision "ejecutable: <ruta>"      deja el archivo ejecutable en git (git update-index --chmod=+x)
  --decision "cuerpo-pr: <markdown>"   reemplaza el cuerpo entero del PR (gh pr edit --body-file)
Tambien se reconocen frases libres como "Borrar <ruta> ..." o "... update-index --chmod=+x <ruta>".
El resto de las decisiones es texto libre y se le pasa a Aider.

Lee las credenciales de secrets/upstash.env (UPSTASH_REDIS_REST_URL y UPSTASH_REDIS_REST_TOKEN).
Nunca imprime el token. Solo usa la biblioteca estandar.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.request

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ARCHIVO_SECRETOS = os.path.join(RAIZ, "secrets", "upstash.env")


def leer_secretos(path: str) -> dict[str, str]:
    """Lee un archivo KEY=VALUE sin imprimir valores."""
    valores: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as f:
            for linea in f:
                linea = linea.strip()
                if not linea or linea.startswith("#") or "=" not in linea:
                    continue
                k, v = linea.split("=", 1)
                valores[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    # Las variables de entorno, si existen, tienen prioridad (util para probar).
    for k in ("UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN"):
        if os.environ.get(k):
            valores[k] = os.environ[k].strip()
    return valores


def comando(url: str, token: str, *args) -> object:
    req = urllib.request.Request(
        url.rstrip("/"), data=json.dumps([str(a) for a in args]).encode("utf-8"), method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            cuerpo = json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        raise SystemExit(f"error: Upstash respondio HTTP {e.code}")
    except (urllib.error.URLError, OSError) as e:
        raise SystemExit(f"error: no pude conectar con Upstash ({getattr(e, 'reason', e)})")
    if isinstance(cuerpo, dict) and cuerpo.get("error"):
        raise SystemExit(f"error: Upstash devolvio: {cuerpo['error']}")
    return cuerpo.get("result")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Encola decisiones de Tito para el agente de Guachiman9.", epilog=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--issue", type=int, required=True, help="numero del issue que resolvio el agente")
    ap.add_argument("--pr", type=int, required=True, help="numero del PR revisado")
    ap.add_argument("--sha", required=True, help="commit (SHA) del PR que reviso Tito")
    ap.add_argument("--decision", action="append", default=[], help="decision (repetible)")
    ap.add_argument("--autor", default="tito")
    ap.add_argument("--secretos", default=ARCHIVO_SECRETOS, help="archivo con las credenciales de Upstash")
    ap.add_argument("--ver", action="store_true", help="solo muestra la cola pendiente y las rondas, sin encolar")
    args = ap.parse_args(argv)

    cred = leer_secretos(args.secretos)
    url, token = cred.get("UPSTASH_REDIS_REST_URL", ""), cred.get("UPSTASH_REDIS_REST_TOKEN", "")
    if not url or not token:
        print(f"error: faltan credenciales de Upstash en {args.secretos}", file=sys.stderr)
        return 2

    clave = f"g9:decisiones:{args.issue}"
    if args.ver:
        pendientes = comando(url, token, "LRANGE", clave, "0", "-1") or []
        rondas = comando(url, token, "GET", f"g9:rondas:{args.pr}") or 0
        print(f"issue #{args.issue}: {len(pendientes)} entrada(s) pendiente(s); PR #{args.pr}: {rondas} ronda(s) automatica(s)")
        for p in pendientes:
            try:
                d = json.loads(p)
                print(f"  - PR #{d.get('pr')} @ {d.get('sha_revisado')} creado {d.get('creado')}: {len(d.get('decisiones') or [])} decision(es)")
            except ValueError:
                print("  - (entrada ilegible)")
        return 0

    decisiones = [d.strip() for d in args.decision if d.strip()]
    if not decisiones:
        print("error: hace falta al menos una --decision no vacia", file=sys.stderr)
        return 2
    sha = args.sha.strip().lower()
    if len(sha) < 7 or any(c not in "0123456789abcdef" for c in sha):
        print("error: --sha tiene que ser un SHA hexadecimal de al menos 7 caracteres", file=sys.stderr)
        return 2

    entrada = {
        "issue": args.issue,
        "pr": args.pr,
        "sha_revisado": sha,
        "decisiones": decisiones,
        "autor": args.autor,
        "creado": dt.datetime.now(dt.timezone(dt.timedelta(hours=-3))).isoformat(timespec="seconds"),
    }
    comando(url, token, "RPUSH", clave, json.dumps(entrada, ensure_ascii=False))
    comando(url, token, "SADD", "g9:decisiones:indice", str(args.issue))
    pendientes = comando(url, token, "LLEN", clave)
    rondas = comando(url, token, "GET", f"g9:rondas:{args.pr}") or 0
    print(f"OK: encole {len(decisiones)} decision(es) de {args.autor} para el issue #{args.issue} "
          f"(PR #{args.pr} @ {sha[:7]}). Pendientes para ese issue: {pendientes}. "
          f"Rondas automaticas ya corridas en el PR: {rondas}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
