"""Menus de la maison : petit serveur sans dépendance (bibliothèque standard Python).

Sert l'interface (index.html) derrière l'ingress de Home Assistant, garde les
données dans /data/store.json, lit les recettes avec Gemini et parle à la liste
de courses de Home Assistant via l'API du Supervisor.
"""
import datetime
import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DATA_DIR = os.environ.get("MENUS_DATA", "/data")
STORE = os.path.join(DATA_DIR, "store.json")
OPTIONS = os.path.join(DATA_DIR, "options.json")
HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("MENUS_PORT", "8099"))
HA_URL = os.environ.get("MENUS_HA_URL", "http://supervisor/core/api")
TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
ALLOWED = os.environ.get("MENUS_ALLOWED_IP", "172.30.32.2")  # proxy ingress de HA
MAX_BODY = 12 * 1024 * 1024

RAYONS = ["Fruits et légumes", "Boucherie", "Poissonnerie", "Charcuterie", "Crèmerie",
          "Boulangerie", "Épicerie", "Surgelés", "Boissons", "Placard (vérifier)"]
UNITS = ["", "g", "kg", "cl", "L", "c. à s.", "c. à c.", "sachet", "boîte", "botte", "tranche"]
SAISONS = ["Hiver", "Printemps", "Été", "Automne"]

_lock = threading.Lock()


def options():
    try:
        with open(OPTIONS, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def empty_store():
    return {"recettes": {}, "plans": {}, "habituels": [], "lieux": {}}


WEEK_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def legacy_week():
    """Semaine à laquelle rattacher l'ancien menu unique (avant 0.3.0) :
    le lundi de la semaine en cours, ou le suivant si on est le week-end."""
    d = datetime.date.today()
    wd = d.weekday()
    return (d - datetime.timedelta(days=wd) + datetime.timedelta(days=7 if wd >= 5 else 0)).isoformat()


def migrate_plans(data, old_plan):
    if isinstance(old_plan, dict) and any(old_plan.get("days") or []) and not data["plans"]:
        data["plans"][legacy_week()] = old_plan


def prune_plans(plans):
    """Garde les menus des 12 dernières semaines et tous ceux à venir."""
    limit = (datetime.date.today() - datetime.timedelta(weeks=12)).isoformat()
    return {k: v for k, v in plans.items() if WEEK_RE.match(k) and k >= limit}


def load():
    try:
        with open(STORE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    base = empty_store()
    base.update({k: v for k, v in data.items() if k in base})
    if not isinstance(base["plans"], dict):
        base["plans"] = {}
    migrate_plans(base, data.get("plan"))
    return base


def save(data):
    tmp = STORE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STORE)


# ---------------------------------------------------------------- Home Assistant
def ha(method, path, body=None):
    req = urllib.request.Request(HA_URL + path, method=method,
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + TOKEN,
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


def ha_list():
    entity = options().get("liste_courses") or "todo.liste_dachats"
    res = ha("POST", "/services/todo/get_items?return_response",
             {"entity_id": entity, "status": "needs_action"})
    items = (res or {}).get("service_response", {}).get(entity, {}).get("items", [])
    return entity, items


def ha_add(labels):
    entity, items = ha_list()
    have = {str(i.get("summary", "")).lower() for i in items}
    names = {s.split(" · ")[0] for s in have}
    added = skipped = 0
    for label in labels:
        low = label.lower()
        if low in have or low.split(" · ")[0] in names:
            skipped += 1
            continue
        ha("POST", "/services/todo/add_item", {"entity_id": entity, "item": label})
        have.add(low)
        names.add(low.split(" · ")[0])
        added += 1
    return {"added": added, "skipped": skipped}


def ha_complete(uids):
    entity = options().get("liste_courses") or "todo.liste_dachats"
    done = 0
    for uid in uids:
        ha("POST", "/services/todo/update_item",
           {"entity_id": entity, "item": uid, "status": "completed"})
        done += 1
    return {"done": done}


# ---------------------------------------------------------------- import de recette
def fetch_page(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36",
        "Accept-Language": "fr-FR,fr;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            return r.read(3_000_000).decode("utf-8", "ignore")
    except Exception as e:  # noqa: BLE001
        log("lecture du site impossible : %r" % e)
        return None


def json_ld_recipe(page):
    for block in re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', page, re.S | re.I):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            it = stack.pop()
            if isinstance(it, dict):
                t = it.get("@type")
                if t == "Recipe" or (isinstance(t, list) and "Recipe" in t):
                    return it
                stack.extend(v for v in it.values() if isinstance(v, (list, dict)))
            elif isinstance(it, list):
                stack.extend(it)
    return None


def page_text(page):
    page = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", page, flags=re.S | re.I)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page))).strip()[:15000]


def first_image(img):
    if isinstance(img, list) and img:
        img = img[0]
    if isinstance(img, dict):
        img = img.get("url")
    return img if isinstance(img, str) and img.startswith("https://") else ""


PROMPT = """Tu prépares une fiche recette pour un foyer de 3 personnes (2 adultes, 1 enfant), en France.
Source :
\"\"\"{source}\"\"\"
Si la source n'est qu'un nom de plat, propose la version familiale la plus classique.
Ramène toutes les quantités à 3 personnes.
Pour chaque ingrédient, choisis le rayon exactement dans : {rayons}.
Sel, poivre, huile, épices courantes, vinaigre : "Placard (vérifier)".
Unité exactement dans : {units}, ou "" pour une pièce. qty est un nombre ou null.
Saisons où ce plat se mange habituellement en France, parmi : Hiver | Printemps | Été | Automne
(les 4 si toute l'année ; ex. soupe et endives : Automne, Hiver ; salade de tomates : Été).
Réponds uniquement en JSON : {{"name": "...", "time": "45 min", "saisons": ["Automne", "Hiver"],
"ingredients": [{{"name": "...", "qty": 300, "unit": "g", "rayon": "..."}}]}}"""


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def parse_json_text(text):
    text = text.strip()
    m = re.search(r"\{.*\}", text, re.S)
    return json.loads(m.group(0) if m else text)


GEMINI = "https://generativelanguage.googleapis.com/v1beta/"
_model_auto = {}  # modèle demandé -> modèle de remplacement trouvé


def pick_model(key):
    """Choisit le meilleur modèle « flash » stable que la clé peut utiliser."""
    req = urllib.request.Request(GEMINI + "models?pageSize=200", headers={"x-goog-api-key": key})
    with urllib.request.urlopen(req, timeout=15) as r:
        models = json.loads(r.read()).get("models") or []
    names = [m["name"].split("/", 1)[-1] for m in models
             if "generateContent" in (m.get("supportedGenerationMethods") or [])]
    log("modèles Gemini disponibles : %s" % ", ".join(names))

    def score(n):
        bad = any(w in n for w in ("lite", "image", "tts", "live", "audio", "embedding", "thinking", "exp"))
        ver = [int(x) for x in re.findall(r"gemini-(\d+)(?:\.(\d+))?", n)[0] if x] if n.startswith("gemini-") else [0]
        return ("flash" in n, not bad, "preview" not in n, ver, -len(n))
    best = max(names, key=score, default=None)
    if not best or "flash" not in best:
        raise ValueError("Aucun modèle Gemini utilisable avec cette clé.")
    return best


def gemini(prompt, image=None, url=None, _retry=True):
    opts = options()
    key = opts.get("gemini_api_key") or ""
    if not key:
        raise ValueError("Ajoutez la clé Gemini dans les réglages du module (onglet Configuration).")
    wanted = opts.get("gemini_model") or "gemini-2.5-flash"
    model = _model_auto.get(wanted, wanted)
    parts = [{"text": prompt}]
    if image:
        parts.append({"inline_data": {"mime_type": image["mime"], "data": image["data"]}})
    gen = {"temperature": 0.2}
    if model.startswith("gemini-2.5-flash"):
        gen["thinkingConfig"] = {"thinkingBudget": 0}  # plus rapide, suffisant ici
    body = {"contents": [{"parts": parts}], "generationConfig": gen}
    if url:
        # le site a refusé notre lecture : Gemini va lire la page lui-même
        body["tools"] = [{"url_context": {}}]
    else:
        gen["responseMimeType"] = "application/json"
    req = urllib.request.Request(
        GEMINI + "models/%s:generateContent" % urllib.parse.quote(model),
        data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "x-goog-api-key": key})
    try:
        with urllib.request.urlopen(req, timeout=50) as r:
            res = json.loads(r.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "ignore")[:300]
        log("Gemini %s (%s) : %s" % (e.code, model, detail))
        if e.code == 404 and _retry:
            new = pick_model(key)
            log("modèle « %s » introuvable, remplacé par « %s »" % (model, new))
            _model_auto[wanted] = new
            return gemini(prompt, image, url, _retry=False)
        if e.code == 404:
            raise ValueError("Modèle Gemini « %s » introuvable : changez gemini_model dans les réglages." % model)
        raise ValueError("Gemini a refusé la demande (%s). %s" % (e.code, detail))
    except (TimeoutError, urllib.error.URLError) as e:
        log("Gemini injoignable : %r" % e)
        raise ValueError("Gemini n'a pas répondu à temps. Réessayez dans un instant.")
    try:
        text = "".join(p.get("text", "") for p in res["candidates"][0]["content"]["parts"])
        return parse_json_text(text)
    except (KeyError, IndexError, ValueError):
        log("réponse Gemini illisible : %s" % json.dumps(res)[:500])
        raise ValueError("La recette n'a pas pu être lue. Essayez de coller le texte de la recette.")


def clean_recipe(r):
    ings = []
    for x in r.get("ingredients") or []:
        if not isinstance(x, dict) or not str(x.get("name", "")).strip():
            continue
        qty = x.get("qty")
        try:
            qty = None if qty in (None, "") else float(str(qty).replace(",", "."))
        except ValueError:
            qty = None
        if qty is not None and qty == int(qty):
            qty = int(qty)
        ings.append({"name": str(x["name"]).strip()[:80], "qty": qty,
                     "unit": x.get("unit") if x.get("unit") in UNITS else "",
                     "rayon": x.get("rayon") if x.get("rayon") in RAYONS else "Épicerie"})
    return {"name": str(r.get("name") or "Recette").strip()[:120], "time": str(r.get("time") or "")[:40],
            "saisons": [s for s in (r.get("saisons") or []) if s in SAISONS], "ingredients": ings}


def import_recipe(payload):
    text = (payload.get("text") or "").strip()
    image = payload.get("image")
    source_url, photo, page = "", "", ""
    if re.match(r"^https?://\S+$", text):
        source_url = text
        page = fetch_page(text)
        ld = json_ld_recipe(page) if page else None
        if page is None:
            source = "Lis la recette à cette adresse : " + text
        elif ld:
            photo = first_image(ld.get("image"))
            source = json.dumps({"nom": ld.get("name"), "pour": ld.get("recipeYield"),
                                 "temps": ld.get("totalTime"), "ingredients": ld.get("recipeIngredient")},
                                ensure_ascii=False)
        else:
            source = page_text(page)
    else:
        source = text or "(voir la photo jointe)"
    draft = clean_recipe(gemini(PROMPT.format(source=source, rayons=" | ".join(RAYONS),
                                              units=" | ".join(u for u in UNITS if u)), image,
                                url=source_url if page is None else None))
    draft["source"] = source_url or ("Photo" if image else "")
    draft["photo"] = photo
    return draft


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "Menus/0.1"

    def log_message(self, fmt, *args):
        pass

    def _allowed(self):
        if ALLOWED and self.client_address[0] not in (ALLOWED, "127.0.0.1"):
            self.send_error(403)
            return False
        return True

    def _send(self, code, obj=None, ctype="application/json; charset=utf-8", raw=None):
        body = raw if raw is not None else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("Fichier trop lourd.")
        return json.loads(self.rfile.read(n) or b"{}")

    def _route(self):
        return urllib.parse.urlparse(self.path).path.rstrip("/").split("/api/", 1)

    def do_GET(self):
        if not self._allowed():
            return
        parts = self._route()
        if len(parts) == 1:
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                return self._send(200, raw=f.read(), ctype="text/html; charset=utf-8")
        api = parts[1]
        try:
            if api == "state":
                with _lock:
                    data = load()
                return self._send(200, data)
            if api == "ha/list":
                entity, items = ha_list()
                return self._send(200, {"entity": entity, "items": items})
            if api == "export":
                with _lock:
                    data = load()
                return self._send(200, data)
        except Exception as e:  # noqa: BLE001
            log("erreur %s : %r" % (api, e))
            return self._send(500, {"error": str(e) or e.__class__.__name__})
        self._send(404, {"error": "inconnu"})

    def do_PUT(self):
        if not self._allowed():
            return
        parts = self._route()
        api = parts[1] if len(parts) > 1 else ""
        try:
            body = self._body()
            with _lock:
                data = load()
                if api.startswith("recettes/"):
                    rid = re.sub(r"[^a-z0-9-]", "", api.split("/", 1)[1])[:60]
                    rec = clean_recipe(body)
                    rec["source"] = str(body.get("source") or "")[:500]
                    rec["photo"] = body.get("photo") if str(body.get("photo") or "").startswith("https://") else ""
                    data["recettes"][rid] = rec
                elif api == "plan":
                    week = str(body.get("week") or "")
                    if not WEEK_RE.match(week):
                        return self._send(400, {"error": "semaine invalide"})
                    days = (body.get("days") or [])[:14]
                    locked = [bool(x) for x in (body.get("locked") or [])][:14]
                    pers = [min(20, max(1, int(x))) if str(x).isdigit() else 3 for x in (body.get("pers") or [])][:14]
                    midi = [bool(x) for x in (body.get("midiOn") or [False] * 5 + [True] * 2)][:7]
                    data["plans"][week] = {"days": [d if d in data["recettes"] else None for d in days] + [None] * (14 - len(days)),
                                           "locked": locked + [False] * (14 - len(locked)),
                                           "midiOn": midi + [False] * (7 - len(midi)),
                                           "pers": pers + [3] * (14 - len(pers))}
                    data["plans"] = prune_plans(data["plans"])
                elif api == "lieux":
                    data["lieux"] = {str(k)[:80]: str(v)[:40] for k, v in (body.get("map") or {}).items()}
                elif api == "habituels":
                    data["habituels"] = [{"name": str(i.get("name"))[:80], "rayon": i.get("rayon") if i.get("rayon") in RAYONS else "Épicerie"}
                                         for i in (body.get("items") or []) if i.get("name")]
                elif api == "restore":
                    new = empty_store()
                    for rid, r in (body.get("recettes") or {}).items():
                        rec = clean_recipe(r)
                        rec["source"] = str(r.get("source") or "")[:500]
                        rec["photo"] = r.get("photo") if str(r.get("photo") or "").startswith("https://") else ""
                        new["recettes"][re.sub(r"[^a-z0-9-]", "", rid)[:60]] = rec
                    new["habituels"] = body.get("habituels") or []
                    new["lieux"] = body.get("lieux") or {}
                    if isinstance(body.get("plans"), dict):
                        new["plans"] = prune_plans({str(k): v for k, v in body["plans"].items() if isinstance(v, dict)})
                    migrate_plans(new, body.get("plan"))
                    data = new
                else:
                    return self._send(404, {"error": "inconnu"})
                save(data)
            return self._send(200, {"ok": True})
        except Exception as e:  # noqa: BLE001
            return self._send(400, {"error": str(e)})

    def do_DELETE(self):
        if not self._allowed():
            return
        parts = self._route()
        api = parts[1] if len(parts) > 1 else ""
        if api.startswith("recettes/"):
            rid = api.split("/", 1)[1]
            with _lock:
                data = load()
                data["recettes"].pop(rid, None)
                for pl in data["plans"].values():
                    pl["days"] = [None if d == rid else d for d in pl.get("days") or []]
                save(data)
            return self._send(200, {"ok": True})
        self._send(404, {"error": "inconnu"})

    def do_POST(self):
        if not self._allowed():
            return
        parts = self._route()
        api = parts[1] if len(parts) > 1 else ""
        try:
            body = self._body()
            if api == "import":
                t0 = time.time()
                draft = import_recipe(body)
                log("import ok en %.0f s" % (time.time() - t0))
                return self._send(200, draft)
            if api == "ha/add":
                return self._send(200, ha_add([str(x)[:120] for x in body.get("items") or []]))
            if api == "ha/complete":
                return self._send(200, ha_complete([str(x) for x in body.get("items") or []]))
        except Exception as e:  # noqa: BLE001
            log("erreur %s : %r" % (api, e))
            return self._send(500, {"error": str(e) or e.__class__.__name__})
        self._send(404, {"error": "inconnu"})


if __name__ == "__main__":
    os.makedirs(DATA_DIR, exist_ok=True)
    print("Menus de la maison sur le port", PORT, flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
