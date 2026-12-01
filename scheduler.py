"""
scheduler.py — Ejecuta scraping + sync de forma periódica, sin iniciar el dashboard.

Dos modos:
  1. Modo daemon (recomendado para desarrollo/VPS sin cron):
       python scheduler.py

  2. Modo cron (recomendado para producción en Linux/macOS):
       Añade a crontab:  crontab -e
       # Cada doce horas, como el workflow de Actions (hora UTC)
       17 7,19 * * * /usr/bin/python3 /ruta/canarias_monitor/scheduler.py >> /ruta/logs/cron.log 2>&1

La cadencia de referencia son dos tiradas diarias, cada doce horas, desde el
2026-12-01. Entre septiembre y noviembre de 2026 eran cuatro sobre el papel
(R5), pero GitHub solo lanzaba entre dos y cuatro, y el equipo decidió fijarla
en dos para no cargar el pipeline ni Supabase. El grano de la permanencia en
portada es de doce horas: no se ven las piezas que entran y salen de portada
entre una tirada y la siguiente. Cambiar la cadencia cambia el
significado de la columna `observaciones`, así que no es un ajuste inocuo:
cualquier serie que use permanencia debe declarar cuántas tiradas diarias
había en el periodo analizado.

CRON CHEATSHEET para este proyecto:
  Cada doce horas:       17 7,19 * * *
  Cada hora:             0 * * * *
  Cada 2 horas:          0 */2 * * *
  Cada día a las 6am:    0 6 * * *
  Lunes a viernes 7am:   0 7 * * 1-5
"""

import argparse
import logging
import time

import schedule

from config import MEDIOS
from scraper import scrapear_todos
from supabase_loader import sincronizar, sincronizar_log, sincronizar_observaciones

log = logging.getLogger("scheduler")

# Las mismas cuatro horas que `.github/workflows/scraping.yml`. En UTC, como el
# cron de Actions.
# En hora UTC, como el cron de Actions. El modo daemon usa la hora local de la
# máquina, así que en una máquina que no esté en UTC hay que ajustarlas.
HORAS_DE_TIRADA = ("07:17", "19:17")


def configurar_logging() -> None:
    if logging.getLogger().handlers:
        return
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )


def medios_solicitados(valor: str | None) -> list[str] | None:
    """
    Traduce el parámetro `medio` a la lista que espera el scraper.

    Acepta vacío (todas las cabeceras), una sola o varias separadas por comas.
    Una cabecera inexistente es un error inmediato y no un aviso perdido en el
    log: si alguien relanza «rtcv» por una errata, más vale que lo sepa antes
    de esperar quince minutos a una tirada vacía.
    """
    if not valor or not valor.strip():
        return None
    pedidos = [parte.strip() for parte in valor.split(",") if parte.strip()]
    desconocidos = [m for m in pedidos if m not in MEDIOS]
    if desconocidos:
        raise ValueError(
            "Cabeceras desconocidas: " + ", ".join(desconocidos)
            + ". Las configuradas son: " + ", ".join(sorted(MEDIOS))
        )
    return pedidos or None


def job(medios: list[str] | None = None) -> None:
    configurar_logging()
    if medios:
        log.info("▶ Ejecutando scraping programado — solo %s", ", ".join(medios))
    else:
        log.info("▶ Ejecutando scraping programado…")
    try:
        resultados = scrapear_todos(dry_run=False, extraer_articulos=True, medios=medios)
        nuevas = sum(r.get("nuevas", 0) for r in resultados)
        log.info("✓ Scraping completado — %d noticias nuevas", nuevas)
    except Exception as e:
        log.error("✗ Error en scraping programado: %s", e, exc_info=True)
        return   # No intentar sync si el scraping falló

    # Sincronizar con Supabase tras cada scraping
    try:
        log.info("▶ Sincronizando con Supabase…")
        stats = sincronizar()
        sincronizar_log(resultados)
        log.info(
            "✓ Supabase — %d insertadas (%d sin tema) / %d errores",
            stats["insertadas"], stats.get("sin_tema", 0), stats["errores"],
        )
    except Exception as e:
        log.error("✗ Error en sincronización Supabase: %s", e, exc_info=True)

    # Las observaciones van aparte: miden permanencia en portada, no altas, y
    # se escriben aunque no haya entrado ninguna pieza nueva (R2).
    try:
        stats_obs = sincronizar_observaciones()
        log.info(
            "✓ Observaciones — %d insertadas de %d locales",
            stats_obs["insertadas"], stats_obs["locales"],
        )
    except Exception as e:
        log.error("✗ Error sincronizando observaciones: %s", e, exc_info=True)

    # Regenerar dashboard D3 con datos frescos.
    # `index.html` carga sus datos de Supabase desde el navegador, así que lo
    # habitual es que no haya nada que reescribir. Se registra el resultado real
    # para no dar por bueno un paso que no ha hecho nada.
    try:
        from generate_dashboard import main as generar_dashboard
        if generar_dashboard():
            log.info("✓ Dashboard D3 regenerado")
        else:
            log.info("• Dashboard D3 sin cambios (index.html se sirve desde Supabase)")
    except Exception as e:
        log.error("✗ Error regenerando dashboard D3: %s", e, exc_info=True)


if __name__ == "__main__":
    configurar_logging()
    parser = argparse.ArgumentParser(description="Scheduler del monitor de medios")
    parser.add_argument(
        "--run-now",
        action="store_true",
        help="Ejecuta scraping + sync inmediatamente y termina",
    )
    parser.add_argument(
        "--medio",
        default="",
        help="Cabecera concreta, o varias separadas por comas (vacío = todas). "
             "Sirve para relanzar una que falló sin repetir la tirada entera.",
    )
    args = parser.parse_args()

    try:
        seleccion = medios_solicitados(args.medio)
    except ValueError as e:
        parser.error(str(e))

    if args.run_now:
        log.info("Ejecución manual inmediata del scheduler")
        job(medios=seleccion)
        raise SystemExit(0)

    if seleccion:
        log.warning("--medio solo se aplica con --run-now; el modo daemon recorre todas")

    log.info("Scheduler iniciado en modo headless. No lanza el dashboard. Ctrl+C para detener.")

    # Dos tiradas diarias, cada doce horas, igual que el workflow de Actions.
    # El modo daemon y el cron tienen que coincidir: si no, la columna
    # `observaciones` mediría permanencias con granos distintos según quién
    # ejecutase el pipeline.
    for hora in HORAS_DE_TIRADA:
        schedule.every().day.at(hora).do(job)
    log.info("Ejecuciones programadas: %s", ", ".join(HORAS_DE_TIRADA))

    while True:
        schedule.run_pending()
        proxima = schedule.next_run()
        log.info("Próxima ejecución: %s", proxima)
        time.sleep(60)
