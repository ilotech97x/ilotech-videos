"""IloTech — programme la file Buffer (plan gratuit). Code commun au robot GitHub et au PC.

Le robot GitHub (.github/workflows/remplir-buffer.yml) le lance à 6 h 30 et 18 h 30 (heure de Martinique) : le PC peut
rester éteint. Le PC (studio/outils/buffer_auto.py) met les vidéos et images en ligne dans ce dépôt et les ajoute à
catalogue.json ; ce programme les programme dans Buffer, sans dépasser 10 posts en attente par compte.

    python outils/planif_buffer.py            programme les prochains contenus
    python outils/planif_buffer.py --essai    montre ce qui serait programmé, n'envoie rien

Fichiers : catalogue.json (contenus en ligne, dans l'ordre de passage), etat.json (ce qui est programmé dans Buffer,
partagé avec le PC), cloud.json (dernier passage du robot), journal.txt, reglages.json (heures, comptes, limites).
Clé : variable d'environnement BUFFER_API_KEY (secret du dépôt). Elle n'est jamais écrite dans un fichier.
"""
import datetime as dt
import collections
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request

ICI = pathlib.Path(__file__).resolve().parent.parent  # racine du dépôt
API = "https://api.buffer.com"
MQ = dt.timezone(dt.timedelta(hours=-4))  # Martinique, pas d'heure d'été


def lire(nom, defaut):
    p = ICI / nom
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else defaut


def ecrire(nom, data):
    (ICI / nom).write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


CONF = lire("reglages.json", {})


def _journal(msg):
    line = f"{dt.datetime.now(MQ):%Y-%m-%d %H:%M:%S}  {msg}"
    print(line)
    p = ICI / "journal.txt"
    old = p.read_text(encoding="utf-8").splitlines()[-999:] if p.exists() else []
    p.write_text("\n".join(old + [line]) + "\n", encoding="utf-8")


LOG = _journal  # le PC le remplace par son propre journal


def log(msg):
    LOG(msg)


VAR = "BUFFER_API_KEY"  # compte Buffer IloTech (par défaut)
# Un compte Buffer gratuit par marque (3 réseaux chacun) : les contenus d'une marque partent sur SES réseaux.
# Tant que la clé d'une marque manque, ses contenus attendent dans la réserve (jamais publiés chez IloTech).
# Chaque marque est une entreprise à part (même domaine ilo-tech.com seulement pour économiser) : JAMAIS de contenu
# d'une marque sur les comptes d'une autre. Une marque sans clé attend dans la réserve.
COMPTES = {"sousou": "BUFFER_API_KEY_SOUSOU", "woolib": "BUFFER_API_KEY_WOOLIB", "lakaynou": "BUFFER_API_KEY_LAKAYNOU"}
SUR = {}  # plus aucune marque publiée chez une autre (décision d'Erwan, 14/12/2026)


def lire_cle(nom=VAR):
    k = os.environ.get(nom)
    if not k and os.name == "nt":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as h:
                k = winreg.QueryValueEx(h, nom)[0]
        except OSError:
            pass
    return k


def key(nom=VAR):
    k = (lire_cle(nom) or "").replace("\ufeff", "").strip()  # PowerShell ajoute parfois un BOM invisible
    if not k:
        raise RuntimeError(f"clé Buffer absente (secret {nom})")
    return k


def propre(it):
    """Marque d'origine du contenu (avant SUR) : sert au plafond par jour."""
    return it.get("compte") or marque(it)


def marque(it):
    """Marque d'un contenu : champ « compte » (fiche de production), sinon un mot de l'identifiant (aa-sousou-tontine)."""
    c = it.get("compte")
    if c:
        return SUR.get(c, c)
    mots = it["id"].split("-")
    return next((m for m in COMPTES if m in mots), "ilotech")


def gql(query, variables=None, cle=VAR):
    req = urllib.request.Request(API, json.dumps({"query": query, "variables": variables or {}}).encode(),
                                 {"Content-Type": "application/json", "Authorization": f"Bearer {key(cle)}"})
    for attempt in range(4):  # Buffer coupe parfois la connexion : on réessaie
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                out = json.loads(r.read())
            break
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            if attempt == 3:
                raise
            time.sleep(5 * (attempt + 1))
    if out.get("errors"):
        raise RuntimeError(json.dumps(out["errors"], ensure_ascii=False)[:800])
    return out["data"]


def channels(cle=VAR):
    """Réseaux d'un compte Buffer ; chacun garde le NOM de la variable de sa clé (« cle »), jamais la clé elle-même."""
    orgs = gql("query { account { organizations { id name } } }", cle=cle)["account"]["organizations"]
    out = []
    for o in orgs:
        q = "query($o: OrganizationId!) { channels(input: {organizationId: $o}) { id name service } }"
        out += [dict(c, cle=cle) for c in gql(q, {"o": o["id"]}, cle)["channels"]]
    return out


def par_marque():
    """{marque: réseaux}. IloTech toujours ; une autre marque seulement si sa clé est posée
    ET si elle n'est pas « en réserve » (reglages.json « marques_en_reserve », décision d'Erwan du 18/12/2026 :
    Woolib et La Kay Nou attendent, même avec une clé, tant qu'Erwan n'a pas dit le contraire)."""
    out = {"ilotech": [c for c in channels() if c["service"] in CONF["services"]]}
    reserve = set(CONF.get("marques_en_reserve", []))
    for m, var in COMPTES.items():
        if m in reserve:
            continue
        if lire_cle(var):
            out[m] = [c for c in channels(var) if c["service"] in CONF["services"]]
    return out


COUPES = {}  # réseaux déconnectés de Buffer vus pendant ce passage : {id du réseau: nom}. On les saute, les autres continuent (27/12/2026)


def coupe(c, it, e):
    """Vrai si l'erreur dit que le réseau est déconnecté de Buffer (à reconnecter à la main) ; il est alors sauté jusqu'à la fin du passage."""
    if "disconnected" not in str(e).lower():
        return False
    COUPES[c["id"]] = f"{c['service']} {marque(it)}"
    log(f"RÉSEAU COUPÉ : {COUPES[c['id']]}, à reconnecter dans Buffer ; les autres réseaux continuent")
    return True


def youtube_plein(c, e):
    """Vrai pour tout refus de YouTube par Buffer : le contenu part quand même sur les autres réseaux (29/12/2026).
    31/12 : Buffer ne publie plus sur YouTube en formule gratuite ; le réseau est alors sauté jusqu'à la fin du passage
    (l'envoi direct du PC, journal-pc/youtube_marque.py, prend le relais une fois la chaîne reliée)."""
    if c["service"] != "youtube":
        return False
    if "free plan" in str(e).lower() and c["id"] not in COUPES:
        COUPES[c["id"]] = "youtube (plus dans la formule gratuite de Buffer)"
    log(f"YOUTUBE REFUSÉ par Buffer : {str(e)[:160]}")
    return True


def cibles(comptes, it):
    return [c for c in comptes.get(marque(it), []) if compatible(c, it) and c["id"] not in COUPES]


def liens(it):
    return [CONF["url_hebergement"].rstrip("/") + "/" + f for f in it["fichiers"]]


def slots(after):
    day = after.date()
    while True:
        for hhmm in CONF["heures"]:
            h, m = map(int, hhmm.split(":"))
            t = dt.datetime(day.year, day.month, day.day, h, m, tzinfo=MQ)
            if t > after:
                yield t
        day += dt.timedelta(days=1)


def text_for(service, it):
    return {"tiktok": it["tiktok"], "instagram": it["instagram"], "youtube": it["youtube"]}.get(service, it["facebook"])


def metadata(service, it):
    if it["kind"] == "images":
        # plusieurs images = carrousel automatiquement sur Instagram
        m = {"instagram": {"type": "post", "shouldShareToFeed": True}, "facebook": {"type": "post"},
             "tiktok": {"title": it["titre"]}}.get(service)
    else:
        m = {"instagram": {"type": "reel", "shouldShareToFeed": True},
             "facebook": {"type": "reel"},
             "youtube": {"title": it["yt_title"][:100], "privacy": "public", "categoryId": "28", "madeForKids": False,
                         "notifySubscribers": True},
             "tiktok": {}}.get(service)
    if m is not None and it.get("ia") and service in ("instagram", "tiktok", "youtube"):
        m = dict(m, isAiGenerated=True)  # obligatoire quand la vidéo contient des images générées par IA
    return {service: m} if m else None


def assets(service, it, urls):
    if it["kind"] == "images":
        return [{"image": {"url": u, "metadata": {"altText": it["titre"]}}} for u in urls]
    v = {"url": urls[0]}
    if service in ("instagram", "tiktok"):  # pas de couverture séparée : image de la vidéo à 1,5 s (accroche)
        v["metadata"] = {"thumbnailOffset": CONF["image_couverture_ms"]}
    return [{"video": v}]


MUTATION = """mutation($input: CreatePostInput!) { createPost(input: $input) {
  ... on PostActionSuccess { post { id dueAt } } ... on MutationError { message } } }"""


def pick(rest, when):
    """Heures « vidéo » (reglages.json) = vidéo, les autres = carrousel ou image ; si un type est épuisé, on prend l'autre."""
    want = "video" if when.strftime("%H:%M") in CONF["heures_video"] else "images"
    for it in rest:
        if it["kind"] == want:
            return it
    return rest[0] if rest else None


def en_3d(cid):
    """Vidéo 3D d'après son identifiant : b3d-… (sketchs Blender), t3-… ou f12-t3-… (scènes 3D)."""
    return any(m in ("b3d", "t3") for m in cid.split("-")[:2])


def compatible(c, it):
    """YouTube (Shorts) ne prend que les vidéos ; les autres comptes prennent tout."""
    return c["service"] != "youtube" or it["kind"] == "video"


def post_one(c, it, due, urls):
    inp = {"channelId": c["id"], "text": text_for(c["service"], it), "schedulingType": "automatic",
           "mode": "customScheduled", "dueAt": due, "assets": assets(c["service"], it, urls)}
    md = metadata(c["service"], it)
    if md:
        inp["metadata"] = md
    r = gql(MUTATION, {"input": inp}, c.get("cle", VAR))["createPost"]
    if "message" in r:
        raise RuntimeError(f"{c['service']} : {r['message']}")
    return r["post"]["id"]


def stories_pour(c, it):
    """Story en plus du post (reglages.json « stories ») : par défaut les vidéos sur Instagram et Facebook.
    La musique est déjà dans la vidéo (les réseaux ne permettent pas d'ajouter leur musique par programme)."""
    st = CONF.get("stories", {"services": ["instagram", "facebook"], "types": ["video"]})
    if "(CC BY" in f"{it.get('instagram')}{it.get('facebook')}":
        return False  # musique à créditer dans la légende : une story n'en affiche pas
    return c["service"] in st.get("services", []) and it["kind"] in st.get("types", [])


def post_story(c, it, due, urls):
    """Story Instagram ou Facebook : la vidéo entière, ou la première image d'un carrousel."""
    if it["kind"] == "images":
        a = [{"image": {"url": urls[0], "metadata": {"altText": it["titre"]}}}]
    else:
        a = [{"video": {"url": urls[0]}}]
    inp = {"channelId": c["id"], "text": text_for(c["service"], it), "schedulingType": "automatic",
           "mode": "customScheduled", "dueAt": due, "assets": a, "metadata": {c["service"]: dict({"type": "story"}, **({"shouldShareToFeed": False} if c["service"] == "instagram" else {}))}}
    r = gql(MUTATION, {"input": inp}, c.get("cle", VAR))["createPost"]
    if "message" in r:
        raise RuntimeError(f"{c['service']} story : {r['message']}")
    return r["post"]["id"]


def supprimer(post_id, cle=VAR):
    gql('mutation($i: PostId!) { deletePost(input:{id:$i}) { __typename } }', {"i": post_id}, cle)


def utc(when):
    return when.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def completer(etat, comptes, now, cat):
    """Un réseau ajouté après coup (sur le compte de la même marque) reçoit aussi les contenus déjà programmés à venir."""
    by_id = {it["id"]: it for it in cat}
    for cid, p in sorted(etat["posts"].items(), key=lambda kv: kv[1]["date"]):
        when = dt.datetime.fromisoformat(p["date"])
        it = by_id.get(cid)
        if when <= now + dt.timedelta(minutes=30) or not it:
            continue
        for c in cibles(comptes, it):
            if c["id"] in p["canaux"]:
                continue
            try:
                p["canaux"][c["id"]] = post_one(c, it, utc(when), liens(it))
                if c["service"] == "youtube":
                    p.pop("sans_youtube", None)
                ecrire("etat.json", etat)
                log(f"OK Buffer {cid} → {c['service']} le {when:%d/%m %H:%M} (complément)")
            except Exception as e:
                if youtube_plein(c, e) or coupe(c, it, e):  # YouTube : nouvel essai au prochain passage
                    continue
                log(f"ERREUR complément {cid} → {c['service']} : {e}")
                return [str(e)]
    return []


def remplir(essai=False, limite=None):
    """Programme les prochains contenus du catalogue. Renvoie (nombre programmé, erreurs)."""
    cat = lire("catalogue.json", {"contenus": []})["contenus"]
    etat = lire("etat.json", {"posts": {}})
    now = dt.datetime.now(MQ)
    comptes = par_marque()
    chans = [c for cs in comptes.values() for c in cs]
    cle_de = {c["id"]: c["cle"] for c in chans}
    if not comptes["ilotech"]:
        raise RuntimeError("aucun compte Buffer compatible trouvé")
    erreurs = [] if essai else completer(etat, comptes, now, cat)
    # en attente = programmé, pas encore passé, stories comprises (YouTube ne reçoit qu'un contenu sur trois : pas limitant)
    pending = {c["id"]: sum((c["id"] in p["canaux"]) + (c["id"] + ":story" in p["canaux"]) for p in etat["posts"].values()
                            if dt.datetime.fromisoformat(p["date"]) > now) for c in chans if c["service"] != "youtube"}
    # chaque compte a sa propre file gratuite : on continue tant qu'UN compte a de la place
    room = max(CONF["max_en_attente"] - n for n in pending.values()) if pending else CONF["max_en_attente"]
    tours = room * max(1, len(comptes))  # plusieurs comptes = plusieurs files
    if limite is not None:
        tours = min(tours, limite)
    rest = [it for it in cat if it["id"] not in etat["posts"]]
    sans = sorted({marque(it) for it in rest if not cibles(comptes, it)})
    if sans:
        log(f"En attente d'un compte Buffer : {', '.join(sans)} (clé {', '.join(COMPTES.get(m, '?') for m in sans)} absente"
            " ou aucun réseau compatible)")
    rest = [it for it in rest if cibles(comptes, it)]
    # plafond par jour et par marque (reglages.json « max_par_jour_marque ») : une petite réserve s'étale sur plusieurs jours
    cap = CONF.get("max_par_jour_marque", {})
    cat_id = {x["id"]: x for x in cat}
    par_jour = collections.Counter((propre(cat_id[i]), dt.datetime.fromisoformat(p["date"]).date())
                                   for i, p in etat["posts"].items() if i in cat_id)
    # YouTube (Buffer) refuse plus de 2 vidéos programmées par jour et par chaîne : au-delà, le contenu part sans YouTube
    yt_ids = {c["id"] for c in chans if c["service"] == "youtube"}
    yt_jour = collections.Counter((cid, dt.datetime.fromisoformat(p["date"]).date())
                                  for p in etat["posts"].values() for cid in p["canaux"] if cid in yt_ids)
    yt_max = CONF.get("youtube_par_jour", 2)

    def libre(x, when):
        """Sous le plafond du jour ; une marque plafonnée attend le bon type de créneau (vidéo aux heures « vidéo »)."""
        if propre(x) not in cap:
            return True
        video = when.strftime("%H:%M") in CONF["heures_video"]
        return par_jour[(propre(x), when.date())] < cap[propre(x)] and (x["kind"] == "video") == video

    agenda = {}  # {marque: [(date, 3D ou non)]} : sert à ne jamais enchaîner deux vidéos 3D (demande d'Erwan du 30/12)
    for i, p in etat["posts"].items():
        if i in cat_id:
            agenda.setdefault(propre(cat_id[i]), []).append((dt.datetime.fromisoformat(p["date"]), en_3d(i)))

    def avant_3d(x, when):
        """La publication précédente de la marque est-elle en 3D ?"""
        passe = [a for a in agenda.get(propre(x), []) if a[0] < when]
        return bool(passe) and max(passe)[1]

    def alterne(x, when):
        """Jamais deux 3D d'affilée. S'il ne reste QUE de la 3D, on attend qu'une 2D arrive ; à moins de 3 jours
        de la date, on la laisse passer avec un jour de pause, pour ne pas laisser le compte muet."""
        voisines = [a for a in agenda.get(propre(x), []) if a[1]]
        if not en_3d(x["id"]) or not voisines:
            return True
        if min(abs((a[0].date() - when.date()).days) for a in voisines) < 2:
            return False
        reste_2d = any(not en_3d(y["id"]) and propre(y) == propre(x) for y in rest)
        return not avant_3d(x, when) or (not reste_2d and when - now < dt.timedelta(days=3))

    def place(it):
        """Le post et sa story éventuelle tiennent-ils dans la file gratuite (10 par réseau) ?"""
        besoin = {c["id"]: 1 + stories_pour(c, it) for c in cibles(comptes, it) if c["id"] in pending}
        return besoin if all(pending[cid] + k <= CONF["max_en_attente"] for cid, k in besoin.items()) else None

    if room <= 0 or not rest:
        log(f"Buffer : file pleine ou plus rien à programmer ({len(rest)} contenus en ligne en réserve)")
        return 0, erreurs
    if len(rest) < 9:
        log(f"ATTENTION : plus que {len(rest)} contenus en ligne en réserve, il faut allumer le PC (fabrique + réserve)")
    # on repart de la dernière date de la marque la moins avancée parmi celles qui ont de la place (sinon une file longue
    # laissait des jours vides à l'autre, 28/12) ; le plafond par jour et par marque évite les doublons
    fin = {m: max([dt.datetime.fromisoformat(p["date"]) for i, p in etat["posts"].items() if i in cat_id and propre(cat_id[i]) == m]
                  + [now + dt.timedelta(hours=1)]) for m in {propre(x) for x in rest if place(x)}}
    if fin and all(m in cap for m in fin):
        last = min(fin.values())
    else:
        last = max([dt.datetime.fromisoformat(p["date"]) for p in etat["posts"].values()] + [now + dt.timedelta(hours=1)])
    gen = slots(last)
    n = essais = 0
    for _ in range(420):  # 60 jours de créneaux : un créneau sauté ne compte pas (sinon une marque qui attend bloquait l'autre)
        if essais >= tours:
            break
        when = next(gen)
        ok = [x for x in rest if place(x)]
        # à égalité, on préfère changer de genre par rapport à la publication précédente de la marque (3D, 2D, 3D…)
        it = pick(sorted((x for x in ok if libre(x, when) and alterne(x, when)),
                         key=lambda x: en_3d(x["id"]) == avant_3d(x, when)), when)
        if not it:
            if ok:  # seul le plafond du jour bloque : créneau suivant
                continue
            break
        targets = [c for c in cibles(comptes, it)
                   if c["service"] != "youtube" or yt_jour[(c["id"], when.date())] < yt_max]
        if not targets:
            continue
        essais += 1
        besoin = place(it)
        if essai:
            st = [c["service"] for c in targets if stories_pour(c, it)]
            print(f"[essai] {when:%a %d/%m %H:%M}  {it['kind']:<6} {it['id']}  → {', '.join(c['service'] for c in targets)}"
                  + (f"  + story : {', '.join(st)}" if st else ""))
            for cid, k in besoin.items():
                pending[cid] += k
            par_jour[(propre(it), when.date())] += 1
            agenda.setdefault(propre(it), []).append((when, en_3d(it["id"])))
            for c in targets:
                if c["id"] in yt_ids:
                    yt_jour[(c["id"], when.date())] += 1
            rest.remove(it)
            continue
        done, refus_yt = {}, False
        try:
            for c in targets:
                try:
                    done[c["id"]] = post_one(c, it, utc(when), liens(it))
                except RuntimeError as e:
                    if youtube_plein(c, e):
                        refus_yt = True
                        yt_jour[(c["id"], when.date())] = yt_max
                        log(f"{it['id']} ({when:%d/%m}) part sans YouTube, nouvel essai au prochain passage")
                        continue
                    if coupe(c, it, e):
                        continue
                    raise
                log(f"OK Buffer {it['id']} → {c['service']} le {when:%d/%m %H:%M}")
                if stories_pour(c, it):
                    quand = when + dt.timedelta(minutes=5)
                    try:  # une story refusée ne doit pas bloquer la publication principale
                        done[c["id"] + ":story"] = post_story(c, it, utc(quand), liens(it))
                        log(f"OK Buffer {it['id']} → {c['service']} story le {quand:%d/%m %H:%M}")
                    except Exception as e:
                        log(f"STORY IGNORÉE {it['id']} → {c['service']} : {e}")
            if not done:  # tous ses réseaux sont coupés : ce contenu attend, on passe au suivant
                if not refus_yt:
                    rest.remove(it)
                continue
            for cid, k in besoin.items():
                pending[cid] += k
            etat["posts"][it["id"]] = {"date": when.isoformat(), "canaux": done, **({"sans_youtube": True} if refus_yt else {})}
            par_jour[(propre(it), when.date())] += 1
            agenda.setdefault(propre(it), []).append((when, en_3d(it["id"])))
            for cid in done:
                if cid in yt_ids:
                    yt_jour[(cid, when.date())] += 1
            ecrire("etat.json", etat)
            rest.remove(it)
            n += 1
        except Exception as e:  # on note et on s'arrête : nouvel essai au prochain passage, sans trou dans le calendrier
            log(f"ERREUR Buffer {it['id']} : {e}")
            for k, pid in done.items():  # pas de publication à moitié faite (sinon doublon au prochain passage)
                supprimer(pid, cle_de.get(k.split(":")[0], VAR))
            erreurs.append(str(e))
            break
    return n, erreurs


# ---------- Fiche Google (Google Business Profile) ----------
# Compte Buffer à part (compte Google ilotech.contact, gratuit) : clé BUFFER_API_KEY_GOOGLE.
# Étape séparée : une photo à la fois (couverture de la vidéo ou 1re image du carrousel), rythme lent,
# seulement les contenus IloTech (La Kay Nou comprise). Une erreur ici n'arrête jamais les autres réseaux.
CLE_GOOGLE = "BUFFER_API_KEY_GOOGLE"
LIEN_GOOGLE = {}  # fiche Google IloTech : contenus IloTech seulement


def texte_google(it):
    """Google refuse les mots-dièse inutiles et les numéros de téléphone : on garde le texte simple (1 500 car. max)."""
    lignes = [l for l in it["facebook"].splitlines()
              if not l.strip().startswith("#") and "Voix de synthèse" not in l]  # photo fixe : pas de mention de voix
    t = "\n".join(lignes)
    # aucun lien dans le texte : tous les posts avec un lien WhatsApp ont été refusés (14 au 23/12) ; le bouton « En savoir plus » mène au site
    t = re.sub(r"[^.!?\n]*(?:lien en bio|wa\.me/)[^\s]*[.!]?", " Touchez « En savoir plus » pour nous écrire.", t)
    t = re.sub(r"https?://\S+", "", t)
    t = re.sub(r"(?<!\w)#\w+", "", t)
    t = re.sub(r"[ \t]+\n", "\n", t)
    t = re.sub(r"\n{3,}", "\n\n", t).strip()
    return t[:1450]


def image_google(it):
    """Chemin (dans le dépôt) de la photo à publier, ou None si le contenu n'en a pas encore."""
    if it["kind"] == "images":
        return it["fichiers"][0]
    return it.get("couverture")


def google_business(etat, cat, now, essai=False):
    """Programme les prochains posts de la fiche Google. Renvoie la liste des erreurs."""
    if not lire_cle(CLE_GOOGLE):
        return []
    g = etat.setdefault("google", {"posts": {}})
    try:
        fiches = [c for c in channels(CLE_GOOGLE) if c["service"] == "googlebusiness"]
    except Exception as e:
        log(f"ERREUR fiche Google (lecture du compte) : {e}")
        return [f"google : {e}"]
    if not fiches:
        log("Fiche Google : aucun Google Business Profile dans le compte Buffer de la clé BUFFER_API_KEY_GOOGLE")
        return []
    ecart = dt.timedelta(days=CONF.get("google_tous_les_jours", 3))
    heure = CONF.get("google_heure", "12:00")
    dates = [dt.datetime.fromisoformat(p["date"]) for p in g["posts"].values()]
    a_venir = sum(d > now for d in dates)
    prochain = max(dates) + ecart if dates else now + dt.timedelta(hours=2)
    cand = [it for it in cat if it["id"] not in g["posts"] and marque(it) == "ilotech" and image_google(it)]
    erreurs = []
    while a_venir < CONF.get("google_en_attente", 3) and cand:
        h, m = map(int, heure.split(":"))
        quand = max(prochain, now + dt.timedelta(hours=2)).replace(hour=h, minute=m, second=0, microsecond=0)
        if quand < now + dt.timedelta(hours=1):
            quand += dt.timedelta(days=1)
        it = cand.pop(0)
        url = CONF["url_hebergement"].rstrip("/") + "/" + image_google(it)
        if essai:
            print(f"[essai] {quand:%a %d/%m %H:%M}  google {it['id']}  ({image_google(it)})")
        else:
            inp = {"channelId": fiches[0]["id"], "text": texte_google(it), "schedulingType": "automatic",
                   "mode": "customScheduled", "dueAt": utc(quand),
                   "assets": [{"image": {"url": url, "metadata": {"altText": it["titre"]}}}],
                   "metadata": {"google": {"type": "whats_new", "detailsWhatsNew": {
                       "button": "learn_more", "link": LIEN_GOOGLE.get(propre(it), "https://ilo-tech.com/")}}}}
            try:
                r = gql(MUTATION, {"input": inp}, CLE_GOOGLE)["createPost"]
                if "message" in r:
                    raise RuntimeError(r["message"])
            except Exception as e:
                log(f"ERREUR fiche Google {it['id']} : {e}")
                erreurs.append(f"google : {e}")
                break
            g["posts"][it["id"]] = {"date": quand.isoformat(), "post": r["post"]["id"]}
            ecrire("etat.json", etat)
            log(f"OK Buffer {it['id']} → fiche Google le {quand:%d/%m %H:%M}")
        a_venir += 1
        prochain = quand + ecart
    return erreurs


def main():
    """Passage du robot GitHub : programme, puis note l'heure du passage dans cloud.json (le PC la lit)."""
    essai = "--essai" in sys.argv
    lim = next((int(x.split("=")[1]) for x in sys.argv if x.startswith("--limite=")), None)
    if not os.environ.get("BUFFER_API_KEY"):
        msg = "clé Buffer absente : ajoute le secret BUFFER_API_KEY dans GitHub (voir LISEZMOI.md)"
        log(msg)
        if not essai:
            ecrire("cloud.json", {"dernier_passage": dt.datetime.now(MQ).isoformat(timespec="seconds"), "ok": False, "message": msg})
        return 0  # pas d'alerte e-mail tant que le secret n'est pas posé
    try:
        n, erreurs = remplir(essai, lim)
    except Exception as e:
        n, erreurs = 0, [str(e)]
        log(f"ERREUR : {e}")
    try:  # fiche Google : étape à part, après les autres réseaux
        erreurs += google_business(lire("etat.json", {"posts": {}}), lire("catalogue.json", {"contenus": []})["contenus"],
                                   dt.datetime.now(MQ), essai)
    except Exception as e:
        erreurs.append(f"google : {e}")
        log(f"ERREUR fiche Google : {e}")
    if not essai:
        ecrire("cloud.json", {"dernier_passage": dt.datetime.now(MQ).isoformat(timespec="seconds"), "ok": not erreurs,
                              "programmes": n, "message": "; ".join(erreurs)[:500] or "ok",
                              "reseaux_coupes": sorted(COUPES.values())})
    return 1 if erreurs else 0  # échec → GitHub envoie un e-mail d'alerte


if __name__ == "__main__":
    sys.exit(main())
