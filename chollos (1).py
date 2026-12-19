#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Vigilante de chollos de Chollometro.

Lee los feeds RSS publicos, filtra segun tus reglas (config.json), hace varias
comprobaciones y te manda una notificacion al movil con ntfy (https://ntfy.sh).
Solo usa la libreria estandar de Python 3.8+. No hace falta instalar nada.

Uso rapido:
  python chollos.py --test                 # notificacion de prueba
  python chollos.py --inspect              # ver como se leen los feeds (diagnostico)
  python chollos.py                        # una pasada normal
  python chollos.py --loop 60              # repetir cada 60 s (para PC / Raspberry / VPS)
  python chollos.py --dry-run --from-file feed.xml   # probar sin red ni notificaciones
"""
import argparse
import html
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

UA = "Mozilla/5.0 (X11; Linux x86_64) chollos-monitor/1.0"
HERE = os.path.dirname(os.path.abspath(__file__))

NUM = r"(\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?)"
EUR_RE = re.compile(NUM + r"\s?€")
PREV_RE = re.compile(
    r"(?:pvp|antes|precio anterior|precio habitual|precio normal|precio original|rrp|normalmente)"
    r"\D{0,20}" + NUM + r"\s?€?",
    re.I,
)
EXT_SELLER = ["vendido por", "vendedor externo", "marketplace", "terceros", "fulfilled by"]


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", s.lower()).strip()


def parse_price(s):
    """'1.199,95 €' -> 1199.95 ; '49,99' -> 49.99 ; '13.9' -> 13.9"""
    if s is None:
        return None
    m = re.search(NUM, str(s))
    if not m:
        return None
    v = m.group(1)
    if "." in v and "," in v:
        v = v.replace(".", "").replace(",", ".")
    elif "," in v:
        v = v.replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", v):
        v = v.replace(".", "")
    try:
        return float(v)
    except ValueError:
        return None


def to_int(s):
    try:
        return int(re.search(r"-?\d+", str(s)).group(0))
    except Exception:
        return None


# ----------------------------------------------------------------- red / feeds
def http_get(url, timeout=20):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": UA, "Accept": "application/rss+xml, application/xml, text/xml, */*"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def local(tag):
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def parse_item(it):
    d = {"title": "", "link": "", "desc": "", "guid": "", "pub": "", "merchant": "",
         "mprice": None, "temp": None, "_el": it}
    for el in it.iter():
        if el is it:
            continue
        n = local(el.tag)
        text = (el.text or "").strip()
        if n == "title" and not d["title"]:
            d["title"] = html.unescape(text)
        elif n == "link" and not d["link"]:
            d["link"] = el.attrib.get("href") or text
        elif n in ("description", "summary", "content") and not d["desc"]:
            d["desc"] = html.unescape(text)
        elif n in ("guid", "id") and not d["guid"]:
            d["guid"] = text
        elif n in ("pubdate", "published", "updated") and not d["pub"]:
            d["pub"] = text
        elif n == "merchant":
            d["merchant"] = html.unescape(el.attrib.get("name") or text)
            p = el.attrib.get("price")
            if p:
                d["mprice"] = parse_price(p)
        elif n in ("temperature", "degrees", "heat", "temp"):
            d["temp"] = to_int(text or el.attrib.get("value") or "")
    plain = re.sub(r"<[^>]+>", " ", d["desc"])
    d["plain"] = html.unescape(plain)
    # En el feed 'hot' la temperatura viene al principio del titulo: "192° - Producto..."
    m = re.match(r"^\s*(-?\d+)\s?°\s?-\s?(.*)$", d["title"], re.S)
    if m:
        d["temp"] = int(m.group(1))
        d["title"] = m.group(2).strip()
    m = re.search(r"-(\d{5,})(?:[/?#]|$)", d["link"])
    d["id"] = m.group(1) if m else (d["guid"] or d["link"] or d["title"])
    # precio actual: el de la tienda en el feed, o el primero con euro del titulo
    price = d["mprice"]
    if price is None:
        m = EUR_RE.search(d["title"])
        price = parse_price(m.group(1)) if m else None
    d["price"] = price
    # precio anterior (si se puede leer)
    prev = None
    m = PREV_RE.search(d["title"] + " " + d["plain"])
    if m:
        prev = parse_price(m.group(1))
    if prev is not None and (price is None or prev <= price):
        prev = None
    d["prev"] = prev
    m = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})", d["link"] + " " + d["desc"])
    d["asin"] = m.group(1) if m else None
    return d


def parse_feed(xml_bytes):
    root = ET.fromstring(xml_bytes)
    return [parse_item(e) for e in root.iter() if local(e.tag) in ("item", "entry")]


def fetch_feed(cfg, kind):
    last = None
    for path in cfg["feeds"][kind]:
        url = path if path.startswith("http") else cfg["base_url"].rstrip("/") + path
        try:
            items = parse_feed(http_get(url))
            if items:
                log("Feed OK (%s): %s -> %d chollos" % (kind, url, len(items)))
                return items, url
            last = "feed vacio: " + url
        except Exception as e:  # noqa: BLE001
            last = "%s: %s" % (url, e)
            log("Feed fallo (%s): %s" % (kind, last))
    raise RuntimeError("No se pudo leer el feed '%s'. Ultimo error: %s" % (kind, last))


# ------------------------------------------------------------------- filtros
def rule_matches(rule, text):
    t = norm(text)
    for group in rule["must"]:
        if not any(norm(w) in t for w in group):
            return False
    return not any(norm(w) in t for w in rule.get("exclude", []))


def evaluate(d, rule, cfg):
    """Devuelve un dict con el resultado o None si el chollo no pasa los filtros."""
    price = d["price"]
    if price is None:
        return None
    if price > rule["max_price"] or price < rule.get("min_price", 0):
        return None
    text = d["title"] + " " + d["plain"]
    if any(norm(w) in norm(text) for w in cfg.get("exclude_words", [])):
        return None

    oks, warns = [], []
    oks.append("Precio %.2f€ dentro de tu limite (%s€)" % (price, rule["max_price"]))

    # tienda
    m = norm(d["merchant"])
    if not m:
        warns.append("Tienda no indicada en el feed: comprueba quien vende")
    elif any(norm(t) in m for t in cfg["trusted_merchants"]):
        oks.append("Tienda fiable: " + d["merchant"])
        nt = norm(text)
        if any(w in nt for w in EXT_SELLER) and "vendido y enviado por" not in nt:
            warns.append("Puede vender un tercero (marketplace): mira vendedor y devolucion")
    else:
        if cfg.get("skip_untrusted_merchants", True):
            return None
        warns.append("Tienda no incluida en tu lista de confianza: " + d["merchant"])

    # descuento y margen
    # El feed casi nunca trae el precio anterior, asi que se usa tu precio de
    # referencia (ref_price en config.json) para estimar descuento y margen.
    pct = margin = sale = None
    ref = d["prev"] or rule.get("ref_price")
    if ref:
        if price >= ref:
            return None
        pct = (ref - price) / ref * 100
        if pct < cfg["min_discount_pct"]:
            return None
        sale = ref * cfg["resale_factor"]
        margin = sale - price
        if margin < cfg["min_margin_eur"]:
            return None
        if d["prev"]:
            oks.append("Descuento %.0f%% frente a %.2f€ (precio anterior del feed)" % (pct, ref))
        else:
            warns.append("Descuento %.0f%% segun TU precio de referencia (%.0f€): verifica en Idealo/Keepa" % (pct, ref))
    else:
        warns.append("Sin precio anterior ni de referencia: compara en Idealo/Keepa antes de comprar")

    if d["temp"] is not None:
        oks.append("Temperatura %d°" % d["temp"])
    else:
        warns.append("Aun sin votos de la comunidad")

    return {"rule": rule, "price": price, "pct": pct, "margin": margin, "sale": sale,
            "oks": oks, "warns": warns}


# ---------------------------------------------------------------- notificar
def ntfy(cfg, topic, title, message, click=None, actions=None, priority=3, tags=None, dry=False):
    body = {"topic": topic, "title": title, "message": message, "priority": priority}
    if tags:
        body["tags"] = tags
    if click:
        body["click"] = click
    if actions:
        body["actions"] = actions[:3]
    if dry:
        print(json.dumps(body, ensure_ascii=False, indent=2))
        return
    headers = {"Content-Type": "application/json", "User-Agent": UA}
    token = os.environ.get("NTFY_TOKEN")
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(cfg["ntfy_server"].rstrip("/"),
                                 data=json.dumps(body).encode("utf-8"),
                                 headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        r.read()


def build_notification(d, res, confirmed):
    rule = res["rule"]
    q = urllib.parse.quote(rule.get("search") or d["title"][:60])
    actions = [
        {"action": "view", "label": "Wallapop", "url": "https://es.wallapop.com/app/search?keywords=" + q},
        {"action": "view", "label": "Idealo", "url": "https://www.idealo.es/resultados.html?q=" + q},
    ]
    if d["asin"]:
        actions.append({"action": "view", "label": "Keepa", "url": "https://keepa.com/#!product/9-" + d["asin"]})
    head = ("🔥 CONFIRMADO · " if confirmed else "💰 ") + "%s · %.2f€" % (rule["name"], res["price"])
    if res["pct"] is not None:
        head += " (-%.0f%%)" % res["pct"]
    lines = [d["title"]]
    if d["merchant"]:
        lines.append("Tienda: " + d["merchant"])
    if res["margin"] is not None:
        lines.append("Margen estimado: ~%.0f€ (vendiendo a ~%.0f€)" % (res["margin"], res["sale"]))
    lines += ["✅ " + o for o in res["oks"]] + ["⚠️ " + w for w in res["warns"]]
    return head, "\n".join(lines), d["link"], actions


# --------------------------------------------------------------------- estado
def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f), False
    except (OSError, ValueError):
        return {"items": {}}, True


def save_state(path, state):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f)


def run_once(cfg, args):
    topic = os.environ.get("NTFY_TOPIC") or cfg.get("ntfy_topic") or ""
    if not topic and not args.dry_run:
        sys.exit("Falta el tema de ntfy: define la variable NTFY_TOPIC.")

    items = {}
    if args.from_file:
        with open(args.from_file, "rb") as f:
            for d in parse_feed(f.read()):
                items[d["id"]] = d
    else:
        ok = 0
        errors = []
        for kind in ("new", "hot"):
            try:
                feed, _ = fetch_feed(cfg, kind)
                ok += 1
                for d in feed:
                    old = items.get(d["id"])
                    if old is None:
                        items[d["id"]] = d
                    elif d["temp"] is not None:
                        old["temp"] = d["temp"]
            except Exception as e:  # noqa: BLE001
                errors.append(str(e))
        if ok == 0:
            sys.exit("ERROR: no se pudo leer ningun feed.\n" + "\n".join(errors))

    state, first_run = load_state(args.state)
    now = int(time.time())
    conf_t = cfg["confirm_temperature"]
    sent = 0

    if first_run and not args.notify_existing:
        for iid, d in items.items():
            state["items"][iid] = {"t": now, "c": bool(d["temp"] and d["temp"] >= conf_t)}
        save_state(args.state, state)
        log("Primera ejecucion: %d chollos actuales marcados como vistos (no se notifican)." % len(items))
        return

    for iid, d in items.items():
        res = None
        for rule in cfg["watch"]:
            if rule_matches(rule, d["title"] + " " + d["plain"]):
                res = evaluate(d, rule, cfg)
                if res:
                    break
        if not res:
            continue
        rec = state["items"].get(iid)
        confirmed = bool(d["temp"] is not None and d["temp"] >= conf_t)
        if rec is None or (confirmed and not rec.get("c")):
            if sent >= cfg["max_notifications_per_run"]:
                continue  # se intentara en la siguiente pasada
            head, msg, click, actions = build_notification(d, res, confirmed)
            try:
                ntfy(cfg, topic, head, msg, click, actions,
                     priority=5 if (confirmed and not res["warns"]) else 4,
                     tags=["moneybag"], dry=args.dry_run)
            except Exception as e:  # noqa: BLE001
                log("No se pudo enviar la notificacion:", e)
                continue
            sent += 1
            state["items"][iid] = {"t": now, "c": confirmed}
            log("Notificado: " + head)

    cutoff = now - 14 * 86400
    state["items"] = {k: v for k, v in state["items"].items() if v.get("t", now) >= cutoff}
    save_state(args.state, state)
    log("Pasada terminada: %d chollos leidos, %d notificaciones." % (len(items), sent))


def inspect(cfg):
    for kind in ("new", "hot"):
        try:
            items, url = fetch_feed(cfg, kind)
        except Exception as e:  # noqa: BLE001
            log("FALLO %s: %s" % (kind, e))
            continue
        print("\n=== feed '%s' (%s): %d chollos ===" % (kind, url, len(items)))
        print("--- XML del primer item (recortado) ---")
        print(ET.tostring(items[0]["_el"], encoding="unicode")[:1800])
        print("--- como los he leido (5 primeros) ---")
        for d in items[:5]:
            print(json.dumps({k: d[k] for k in ("id", "title", "merchant", "price", "prev", "temp", "asin")},
                             ensure_ascii=False))


def main():
    ap = argparse.ArgumentParser(description="Vigilante de chollos de Chollometro")
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--state", default=os.path.join(HERE, "state", "seen.json"))
    ap.add_argument("--test", action="store_true", help="enviar notificacion de prueba")
    ap.add_argument("--inspect", action="store_true", help="mostrar como se leen los feeds")
    ap.add_argument("--dry-run", action="store_true", help="no enviar notificaciones, solo imprimirlas")
    ap.add_argument("--from-file", help="leer un feed RSS de un archivo local (pruebas)")
    ap.add_argument("--notify-existing", action="store_true", help="notificar tambien los chollos ya publicados en la primera ejecucion")
    ap.add_argument("--loop", type=int, default=0, help="repetir cada N segundos")
    args = ap.parse_args()

    with open(args.config, encoding="utf-8") as f:
        cfg = json.load(f)

    if args.inspect:
        return inspect(cfg)
    if args.test:
        topic = os.environ.get("NTFY_TOPIC") or cfg.get("ntfy_topic") or ""
        if not topic and not args.dry_run:
            sys.exit("Falta NTFY_TOPIC.")
        ntfy(cfg, topic, "✅ Vigilante de chollos activo",
             "Si ves esto en el movil, las notificaciones funcionan.",
             priority=3, tags=["white_check_mark"], dry=args.dry_run)
        return log("Notificacion de prueba enviada.")

    while True:
        try:
            run_once(cfg, args)
        except SystemExit as e:
            if not args.loop:
                raise
            log(e)
        except Exception as e:  # noqa: BLE001
            if not args.loop:
                raise
            log("Error en la pasada:", e)
        if not args.loop:
            break
        time.sleep(args.loop)


if __name__ == "__main__":
    main()
