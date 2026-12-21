#!/usr/bin/env python3
"""
Daily content updater: asks Claude for new facts for one century, geotags
them, appends them to flashcards/content.json, and commits + pushes.

New facts always go to main (the live site), whatever branch the local
checkout is on: the script reads content.json from origin/main, builds the
commit on top of it with git plumbing (no checkout switch), pushes it to main,
then brings the local branch up to date (see sync_local_branch).

Usage:
  update_content.py            # normal run (writes, commits, pushes to main)
  update_content.py --dry-run  # generate and print only; no writes, no git

Model is set by CENTURY_MODEL (default claude-sonnet-5-5). On any failure the
script texts an alert via iMessage so a broken run can't go unnoticed.

launchd runs it several times a day (see the plist). The Mac is usually asleep
at the first slot, so launchd fires it during a brief maintenance wake, often
before Wi-Fi is back. So the script holds the Mac awake while it runs, waits
for the network, skips the run if today's update already happened, and texts
an alert for a network failure only once updates have been failing for
ALERT_AFTER_DAYS days (other failures alert immediately).
"""
import json, os, socket, subprocess, random, sys, tempfile, time
from datetime import date, datetime, timedelta

import anthropic

REPO_DIR     = os.path.dirname(os.path.abspath(__file__))
CONTENT_FILE = 'flashcards/content.json'
TARGET       = 'main'   # branch new facts are pushed to
API_KEY_PATH = os.path.expanduser('~/.anthropic_api_key')
LOG_PATH     = os.path.join(REPO_DIR, 'update.log')
MODEL        = os.environ.get('CENTURY_MODEL', 'claude-sonnet-5-5')
EFFORT       = os.environ.get('CENTURY_EFFORT', 'medium')
FACTS_TO_ADD = 5
DRY_RUN      = '--dry-run' in sys.argv
API_HOST     = 'api.anthropic.com'
NETWORK_WAIT = 600   # seconds to wait for DNS to come back after a wake
ALERT_AFTER_DAYS = 2
DONE_MARKERS = ('Pushed to GitHub successfully', 'No new facts added')

ZOOM_TO_DELTA = {2: 60, 3: 35, 4: 22, 5: 12, 6: 6, 7: 3, 8: 1.5}

FACTS_SCHEMA = {
    "type": "object",
    "properties": {
        "facts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "fact":  {"type": "string"},
                    "place": {"type": "string"},
                    "lat":   {"type": "number"},
                    "lng":   {"type": "number"},
                    "zoom":  {"type": "integer", "enum": [3, 4, 5, 6, 7, 8]},
                },
                "required": ["fact", "place", "lat", "lng", "zoom"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["facts"],
    "additionalProperties": False,
}


class UpdateError(Exception):
    pass


class NetworkError(UpdateError):
    """The API couldn't be reached: usually the Mac asleep or offline."""


def log(msg):
    ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    line = f"[{ts}] {msg}"
    print(line)
    if not DRY_RUN:
        with open(LOG_PATH, 'a') as f:
            f.write(line + '\n')


def alert(msg):
    """Text a failure alert using the flashcard script's iMessage sender."""
    if DRY_RUN:
        return
    try:
        from daily_flashcards_imessage import send_imessage
        send_imessage(f"⚠️ Century Histories updater failed ({datetime.now():%b %d}):\n{msg}")
    except (Exception, SystemExit) as e:
        log(f"(could not send alert: {e})")


def keep_awake():
    """Hold an assertion against idle sleep until this process exits."""
    try:
        subprocess.Popen(['caffeinate', '-i', '-s', '-w', str(os.getpid())],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        pass  # not macOS


def wait_for_network():
    deadline = time.monotonic() + NETWORK_WAIT
    waited = False
    while True:
        try:
            socket.getaddrinfo(API_HOST, 443)
            if waited:
                log("Network is back")
            return
        except OSError:
            if time.monotonic() > deadline:
                raise NetworkError(f"No network: couldn't resolve {API_HOST} for {NETWORK_WAIT // 60} minutes")
            if not waited:
                log(f"Waiting for the network (up to {NETWORK_WAIT // 60} min)...")
                waited = True
            time.sleep(15)


def log_dates_with(markers):
    """Dates (YYYY-MM-DD) of log lines containing any of the markers."""
    try:
        with open(LOG_PATH) as f:
            return {line[1:11] for line in f if any(m in line for m in markers)}
    except FileNotFoundError:
        return set()


def make_client():
    # ~/.anthropic_api_key wins if present; otherwise the SDK resolves
    # ANTHROPIC_API_KEY or an `ant auth login` profile on its own.
    if os.path.exists(API_KEY_PATH):
        with open(API_KEY_PATH) as f:
            return anthropic.Anthropic(api_key=f.read().strip(), timeout=120, max_retries=4)
    # A normal call takes ~10 s; a short timeout plus retries recovers from a
    # connection that stalled because the Mac slept mid-request.
    return anthropic.Anthropic(timeout=120, max_retries=4)


def pick_century(data):
    """Favour thinner centuries: random pick among the 5 with fewest facts."""
    ranked = sorted(data['centuries'], key=lambda c: len(c['facts']))
    return random.choice(ranked[:5])


def generate_facts(client, century):
    existing = '\n'.join(f'- {f["fact"]}' for f in century['facts'])
    prompt = f"""You are a historian writing flashcard facts for an educational history app.

Century: {century['label']}
Era: {century['era']}
Summary: {century['summary']}

The app draws on these sources and their themes:
- "Misquoting Jesus" by Bart Ehrman (early Christianity, textual criticism, Biblical history)
- "The Rest is History" podcast by Tom Holland and Dominic Sandbrook (world history)
- "Dominion" by Tom Holland (how Christianity shaped Western civilization)

Every fact already in the app for this century:
{existing}

Write {FACTS_TO_ADD} new facts for this century that cover events, people or ideas
not already listed above. Each fact is 1-3 sentences, specific (names, dates,
places) and accurate; include approximate dates with BCE/CE as the existing facts do.

For each fact also give the single place it is most about: a short human-readable
label (e.g. "Constantinople (modern Istanbul)"), its latitude and longitude, and a
map zoom from 3 (continent) to 8 (city)."""

    response = client.beta.messages.create(
        model=MODEL,
        max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={
            "effort": EFFORT,
            "format": {"type": "json_schema", "schema": FACTS_SCHEMA},
        },
        messages=[{"role": "user", "content": prompt}],
    )
    if response.stop_reason == "refusal":
        cat = response.stop_details.category if response.stop_details else None
        raise UpdateError(f"Claude declined the request (category: {cat}), request {response._request_id}")
    if response.stop_reason == "max_tokens":
        raise UpdateError(f"Response hit max_tokens, request {response._request_id}")
    text = next(b.text for b in response.content if b.type == "text")
    log(f"Model: {response.model}, tokens in/out: {response.usage.input_tokens}/{response.usage.output_tokens}")
    return json.loads(text)["facts"]


def map_for(item):
    """Build map fields from the model's coordinates, falling back to keywords."""
    lat, lng, z = item.get("lat"), item.get("lng"), item.get("zoom", 5)
    if not (isinstance(lat, (int, float)) and isinstance(lng, (int, float))
            and -90 <= lat <= 90 and -180 <= lng <= 180):
        return get_region(item["fact"])
    d = ZOOM_TO_DELTA.get(z, 12)
    bbox = f"{lng-d},{lat-d},{lng+d},{lat+d}"
    return {
        "map_label": item.get("place") or "Map",
        "map_url": f"https://staticmap.openstreetmap.de/staticmap.php?center={lat},{lng}&zoom={z}&size=280x180&markers={lat},{lng},red-pushpin",
        "map_iframe": f"https://www.openstreetmap.org/export/embed.html?bbox={bbox}&layer=mapnik&marker={lat},{lng}",
    }


def get_region(fact_text):
    lower = fact_text.lower()
    REGIONS = [
        {"k":["large language model","artificial intelligence","chatgpt","machine learning","neural network"], "lat":20.0,"lng":0.0,"z":2,"l":"The Modern World"},
        {"k":["gettysburg"],                    "lat":39.8,  "lng":-77.2, "z":9, "l":"Gettysburg, Pennsylvania"},
        {"k":["pearl harbor"],                  "lat":21.4,  "lng":-157.9,"z":9, "l":"Pearl Harbor, Hawaii"},
        {"k":["hiroshima"],                     "lat":34.4,  "lng":132.5, "z":9, "l":"Hiroshima, Japan"},
        {"k":["nagasaki"],                      "lat":32.7,  "lng":129.9, "z":9, "l":"Nagasaki, Japan"},
        {"k":["normandy","d-day"],              "lat":49.3,  "lng":-0.7,  "z":8, "l":"Normandy, France"},
        {"k":["stalingrad"],                    "lat":48.7,  "lng":44.5,  "z":8, "l":"Stalingrad (Volgograd), Russia"},
        {"k":["auschwitz"],                     "lat":50.0,  "lng":19.2,  "z":9, "l":"Auschwitz, Poland"},
        {"k":["battle of waterloo"],            "lat":50.7,  "lng":4.4,   "z":9, "l":"Waterloo, Belgium"},
        {"k":["battle of hastings","1066"],     "lat":50.9,  "lng":0.6,   "z":9, "l":"Hastings, England"},
        {"k":["milvian bridge"],                "lat":41.9,  "lng":12.5,  "z":8, "l":"Milvian Bridge, Rome"},
        {"k":["salt march"],                    "lat":21.1,  "lng":72.6,  "z":7, "l":"Dandi, Gujarat, India"},
        {"k":["berlin wall"],                   "lat":52.5,  "lng":13.4,  "z":9, "l":"Berlin Wall, Germany"},
        {"k":["cuban missile crisis"],          "lat":23.0,  "lng":-80.0, "z":6, "l":"Cuba"},
        {"k":["moon landing","apollo 11","neil armstrong"], "lat":28.6,"lng":-80.6,"z":7,"l":"Kennedy Space Center, Florida"},
        {"k":["september 11","9/11","twin towers","world trade center"], "lat":40.7,"lng":-74.0,"z":10,"l":"New York City"},
        {"k":["korean war","38th parallel"],    "lat":37.5,  "lng":127.0, "z":6, "l":"Korean Peninsula"},
        {"k":["vietnam war","north vietnam","south vietnam"], "lat":16.0,"lng":107.0,"z":5,"l":"Vietnam"},
        {"k":["transcontinental railroad"],     "lat":41.0,  "lng":-112.0,"z":5, "l":"American West"},
        {"k":["martin luther king","march on washington"], "lat":38.9,"lng":-77.0,"z":9,"l":"Washington D.C."},
        {"k":["declaration of independence","continental congress"], "lat":39.9,"lng":-75.2,"z":8,"l":"Philadelphia, Pennsylvania"},
        {"k":["pompeii","mount vesuvius","herculaneum"], "lat":40.7,"lng":14.4,"z":9,"l":"Bay of Naples, Italy"},
        {"k":["dead sea scrolls","qumran"],     "lat":31.7,  "lng":35.5,  "z":9, "l":"Qumran, Dead Sea"},
        {"k":["hagia sophia"],                  "lat":41.0,  "lng":28.9,  "z":9, "l":"Hagia Sophia, Istanbul"},
        {"k":["dome of the rock"],              "lat":31.8,  "lng":35.2,  "z":9, "l":"Dome of the Rock, Jerusalem"},
        {"k":["house of wisdom"],               "lat":33.3,  "lng":44.4,  "z":8, "l":"Baghdad, Iraq"},
        {"k":["council of nicaea"],             "lat":40.4,  "lng":29.7,  "z":8, "l":"Nicaea (Iznik), Turkey"},
        {"k":["council of trent"],              "lat":46.1,  "lng":11.1,  "z":8, "l":"Trent, Italy"},
        {"k":["peace of westphalia"],           "lat":51.9,  "lng":7.6,   "z":8, "l":"Westphalia, Germany"},
        {"k":["treaty of versailles"],          "lat":48.8,  "lng":2.1,   "z":8, "l":"Versailles, France"},
        {"k":["justinian code","corpus juris civilis","justinian's"], "lat":41.0,"lng":28.9,"z":7,"l":"Constantinople (Istanbul), Turkey"},
        {"k":["john locke","locke argued"],     "lat":51.5,  "lng":-0.1,  "z":7, "l":"England (John Locke)"},
        {"k":["adam smith","wealth of nations","david hume"], "lat":55.9,"lng":-3.2,"z":7,"l":"Edinburgh, Scotland"},
        {"k":["wittenberg","95 theses"],        "lat":51.9,  "lng":12.6,  "z":9, "l":"Wittenberg, Germany"},
        {"k":["irenaeus of lyon"],              "lat":45.7,  "lng":4.8,   "z":8, "l":"Lyon, France"},
        {"k":["augustine of hippo","bishop of hippo"], "lat":36.9,"lng":7.8,"z":8,"l":"Hippo Regius (Annaba), Algeria"},
        {"k":["athanasius of alexandria","origen of alexandria","hypatia"], "lat":31.2,"lng":29.9,"z":8,"l":"Alexandria, Egypt"},
        {"k":["constantinople","istanbul"],     "lat":41.0,  "lng":28.9,  "z":8, "l":"Constantinople (Istanbul), Turkey"},
        {"k":["baghdad"],                       "lat":33.3,  "lng":44.4,  "z":8, "l":"Baghdad, Iraq"},
        {"k":["mecca"],                         "lat":21.4,  "lng":39.8,  "z":8, "l":"Mecca, Saudi Arabia"},
        {"k":["medina"],                        "lat":24.5,  "lng":39.6,  "z":8, "l":"Medina, Saudi Arabia"},
        {"k":["jerusalem"],                     "lat":31.8,  "lng":35.2,  "z":9, "l":"Jerusalem"},
        {"k":["library of alexandria","serapeum"], "lat":31.2,"lng":29.9, "z":8, "l":"Alexandria, Egypt"},
        {"k":["carthage"],                      "lat":36.9,  "lng":10.3,  "z":8, "l":"Carthage (near Tunis), Tunisia"},
        {"k":["florence"],                      "lat":43.8,  "lng":11.2,  "z":8, "l":"Florence, Italy"},
        {"k":["venice"],                        "lat":45.4,  "lng":12.3,  "z":8, "l":"Venice, Italy"},
        {"k":["vienna"],                        "lat":48.2,  "lng":16.4,  "z":8, "l":"Vienna, Austria"},
        {"k":["moscow"],                        "lat":55.8,  "lng":37.6,  "z":8, "l":"Moscow, Russia"},
        {"k":["athens"],                        "lat":37.9,  "lng":23.7,  "z":8, "l":"Athens, Greece"},
        {"k":["babylon"],                       "lat":32.5,  "lng":44.4,  "z":8, "l":"Babylon (near Hillah), Iraq"},
        {"k":["timbuktu"],                      "lat":16.8,  "lng":-3.0,  "z":8, "l":"Timbuktu, Mali"},
        {"k":["tenochtitlan"],                  "lat":19.4,  "lng":-99.1, "z":8, "l":"Tenochtitlan (Mexico City), Mexico"},
        {"k":["delhi"],                         "lat":28.6,  "lng":77.2,  "z":8, "l":"Delhi, India"},
        {"k":["antioch"],                       "lat":36.2,  "lng":36.2,  "z":8, "l":"Antioch (Antakya), Turkey"},
        {"k":["nazareth"],                      "lat":32.7,  "lng":35.3,  "z":9, "l":"Nazareth, Israel"},
        {"k":["new york city","new york,","manhattan","wall street"], "lat":40.7,"lng":-74.0,"z":9,"l":"New York City"},
        {"k":["washington, d.c.","white house","capitol hill"], "lat":38.9,"lng":-77.0,"z":9,"l":"Washington D.C."},
        {"k":["mesopotamia","sumer","sumerian","gilgamesh","cuneiform","akkad"], "lat":33.0,"lng":44.0,"z":5,"l":"Mesopotamia (modern Iraq)"},
        {"k":["egypt","egyptian","nile","pharaoh","ptolemy","osiris"], "lat":26.8,"lng":30.8,"z":5,"l":"Egypt"},
        {"k":["persia","persian empire","sassanid","achaemenid","zoroastrian","cyrus the great"], "lat":32.4,"lng":53.7,"z":5,"l":"Persia (modern Iran)"},
        {"k":["arabian peninsula","hijra","islam spread","arab conquest","umayyad","abbasid caliphate"], "lat":24.0,"lng":45.0,"z":5,"l":"Arabian Peninsula"},
        {"k":["ottoman empire","ottoman sultan","suleiman","mehmed ii"], "lat":39.0,"lng":35.0,"z":5,"l":"Ottoman Empire (modern Turkey)"},
        {"k":["byzantine empire","byzantine emperor","byzantine forces"], "lat":41.0,"lng":29.0,"z":5,"l":"Byzantine Empire"},
        {"k":["roman empire","pax romana","roman roads","roman province"], "lat":41.9,"lng":12.5,"z":4,"l":"The Roman Empire"},
        {"k":["rome,","in rome","of rome","sacked rome","emperor nero","emperor augustus","imperial rome"], "lat":41.9,"lng":12.5,"z":7,"l":"Rome, Italy"},
        {"k":["judea","judah","israel","hebrew bible","jewish revolt","jewish war","maccab","hasmonean","zealot","pharisee","essene"], "lat":31.8,"lng":35.2,"z":6,"l":"Judea / Israel"},
        {"k":["greece","greek philosophy","helleni","macedon","alexander the great","neoplatonism"], "lat":38.0,"lng":23.7,"z":6,"l":"Greece"},
        {"k":["syria","palmyra","zenobia","damascus"], "lat":35.0,"lng":38.0,"z":6,"l":"Syria"},
        {"k":["charlemagne","carolingian","frankish kingdom","merovingian","clovis"], "lat":46.6,"lng":2.2,"z":5,"l":"Frankish Kingdom (modern France)"},
        {"k":["france","french revolution","paris,","napoleon,","bourbon"], "lat":46.2,"lng":2.2,"z":5,"l":"France"},
        {"k":["england","britain","british empire","london,","anglo-saxon","tudor","plantagenet"], "lat":52.0,"lng":-1.5,"z":6,"l":"England / Britain"},
        {"k":["germany","holy roman empire","prussia","bismarck","german unification"], "lat":51.2,"lng":10.5,"z":5,"l":"Germany"},
        {"k":["spain","iberian","reconquista","al-andalus","castile","spanish inquisition"], "lat":40.4,"lng":-3.7,"z":5,"l":"Spain"},
        {"k":["italy","italian city","papal states","the papacy","renaissance italy"], "lat":42.5,"lng":12.5,"z":5,"l":"Italy"},
        {"k":["scandinavia","viking age","norse","norway","sweden","denmark","iceland","leif eriksson"], "lat":62.0,"lng":15.0,"z":4,"l":"Scandinavia"},
        {"k":["ireland","irish monk","irish monastery","saint patrick"], "lat":53.4,"lng":-8.2,"z":6,"l":"Ireland"},
        {"k":["russia","soviet union","ussr","bolshevik","tsar nicholas","russian revolution"], "lat":55.8,"lng":37.6,"z":4,"l":"Russia"},
        {"k":["china","chinese empire","ming dynasty","qing dynasty","tang dynasty","song dynasty"], "lat":35.9,"lng":104.2,"z":4,"l":"China"},
        {"k":["japan","japanese empire","meiji restoration","tokugawa","samurai"], "lat":36.2,"lng":138.3,"z":5,"l":"Japan"},
        {"k":["india","mughal empire","british raj","indian subcontinent"], "lat":20.6,"lng":79.0,"z":4,"l":"India"},
        {"k":["africa","west africa","mali empire","songhai empire","rwanda","south africa","apartheid"], "lat":8.0,"lng":21.0,"z":4,"l":"Africa"},
        {"k":["mongol empire","mongol conquest","genghis khan","kublai khan"], "lat":47.9,"lng":106.9,"z":4,"l":"Mongolia"},
        {"k":["united states","american civil war","american revolution","american independence"], "lat":38.9,"lng":-95.7,"z":4,"l":"United States"},
        {"k":["mexico","aztec empire","maya","spanish conquest of"], "lat":19.4,"lng":-99.1,"z":5,"l":"Mexico"},
        {"k":["caribbean","cuba,","haiti,","saint-domingue"], "lat":19.0,"lng":-72.0,"z":5,"l":"Caribbean"},
        {"k":["portugal","portuguese empire","vasco da gama"], "lat":39.4,"lng":-8.2,"z":6,"l":"Portugal"},
        {"k":["age of exploration","circumnavigation","columbus","magellan"], "lat":10.0,"lng":-30.0,"z":3,"l":"Age of Exploration"},
        {"k":["early christian","christian community","new testament","old testament","the gospels","gospel of","bart ehrman","misquoting jesus","textual criticism","biblical manuscript"], "lat":35.0,"lng":25.0,"z":4,"l":"The Early Christian World"},
        {"k":["world war ii","second world war","nazi germany","the holocaust","third reich"], "lat":50.0,"lng":14.0,"z":4,"l":"World War II Europe"},
        {"k":["world war i","first world war","western front","assassination of archduke"], "lat":49.0,"lng":3.0,"z":5,"l":"World War I — Western Front"},
        {"k":["cold war","iron curtain","nato alliance","warsaw pact"], "lat":52.0,"lng":20.0,"z":3,"l":"Cold War Europe"},
        {"k":["industrial revolution","steam engine","factory system","spinning jenny"], "lat":52.5,"lng":-1.9,"z":6,"l":"Industrial Revolution — England"},
        {"k":["french revolution","reign of terror","robespierre","storming of the bastille"], "lat":48.9,"lng":2.3,"z":7,"l":"Paris, France"},
        {"k":["internet","world wide web","social media","covid-19","climate change","global pandemic"], "lat":20.0,"lng":0.0,"z":2,"l":"The Modern World"},
    ]
    for r in REGIONS:
        for k in r["k"]:
            if k in lower:
                d = {2:60,3:35,4:22,5:12,6:6,7:3,8:1.5,9:0.7,10:0.35}.get(r["z"], 8)
                bbox = f"{r['lng']-d},{r['lat']-d},{r['lng']+d},{r['lat']+d}"
                return {
                    "map_label": r["l"],
                    "map_iframe": f"https://www.openstreetmap.org/export/embed.html?bbox={bbox}&layer=mapnik&marker={r['lat']},{r['lng']}"
                }
    return {
        "map_label": "The Mediterranean & Ancient World",
        "map_iframe": "https://www.openstreetmap.org/export/embed.html?bbox=-15,25,55,55&layer=mapnik"
    }


def git(*args, env=None, stdin=None):
    return subprocess.run(['git', '-C', REPO_DIR, *args], check=True, capture_output=True,
                          encoding='utf-8', env=env, input=stdin).stdout.strip()


def fetch_target():
    """Fetch main; return (commit sha, parsed content.json at that commit)."""
    git('fetch', '-q', 'origin', TARGET)
    base = git('rev-parse', f'origin/{TARGET}')
    return base, json.loads(git('show', f'{base}:{CONTENT_FILE}'))


def commit_and_push(base, new_json, message):
    """Commit new_json as content.json on top of base and push it to main,
    using a throwaway index so the working tree and current branch are untouched."""
    blob = git('hash-object', '-w', '--stdin', stdin=new_json)
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, 'GIT_INDEX_FILE': os.path.join(tmp, 'index')}
        git('read-tree', base, env=env)
        git('update-index', '--cacheinfo', f'100644,{blob},{CONTENT_FILE}', env=env)
        tree = git('write-tree', env=env)
    commit = git('commit-tree', tree, '-p', base, '-m', message)
    git('push', '-q', 'origin', f'{commit}:refs/heads/{TARGET}')
    return commit


def sync_local_branch(commit):
    """Bring the local checkout up to the new main commit, so the daily texter
    (which reads the local file) sees the new facts. Fast-forward when the
    branch has nothing of its own, and push it so dev's /dev/ preview stays
    current; otherwise merge locally only, so unmerged work never gets pushed."""
    branch = git('rev-parse', '--abbrev-ref', 'HEAD')
    try:
        if subprocess.run(['git', '-C', REPO_DIR, 'merge-base', '--is-ancestor', 'HEAD', commit]).returncode == 0:
            git('merge', '-q', '--ff-only', commit)
            if branch not in ('HEAD', TARGET):
                git('push', '-q', 'origin', f'HEAD:refs/heads/{branch}')
            log(f"Local {branch} fast-forwarded to {TARGET}")
        else:
            git('merge', '-q', '--no-edit', '-m', f'Merge new facts from {TARGET}', commit)
            log(f"Merged new facts into local {branch} (it has unmerged work; not pushed)")
    except subprocess.CalledProcessError as e:
        subprocess.run(['git', '-C', REPO_DIR, 'merge', '--abort'], capture_output=True)
        log(f"WARNING: facts are on {TARGET}, but local {branch} wasn't updated: {(e.stderr or '').strip()[:200]}")


def norm(s):
    return ' '.join(s.lower().split())


def run():
    log(f"=== Content update starting{' (dry run)' if DRY_RUN else ''} ===")
    wait_for_network()

    try:
        base, data = fetch_target()
    except subprocess.CalledProcessError as e:
        raise NetworkError(f"git fetch of {TARGET} failed: {(e.stderr or '').strip()[:300]}")

    century = pick_century(data)
    log(f"Updating: {century['label']} (currently {len(century['facts'])} facts)")

    try:
        items = generate_facts(make_client(), century)
    except anthropic.AuthenticationError as e:
        raise UpdateError(f"API key rejected (401): {e.message}")
    except anthropic.NotFoundError as e:
        raise UpdateError(f"Model '{MODEL}' not found, it may be retired. Set CENTURY_MODEL or edit update_content.py. API said: {e.message}")
    except anthropic.RateLimitError as e:
        raise UpdateError(f"Rate limited after retries: {e.message}")
    except anthropic.APIStatusError as e:
        raise UpdateError(f"API error {e.status_code}: {e.message}")
    except anthropic.APIConnectionError as e:
        raise NetworkError(f"Could not reach the API: {e}")
    log(f"Generated {len(items)} new facts")

    seen = {norm(f['fact']) for f in century['facts']}
    added = 0
    for item in items:
        text = (item.get("fact") or "").strip()
        if not text or norm(text) in seen:
            continue
        seen.add(norm(text))
        century['facts'].append({"fact": text, **map_for(item)})
        added += 1
        log(f"  + [{century['facts'][-1]['map_label']}] {text[:70]}...")

    if added == 0:
        log("No new facts added — all duplicates or empty")
        return

    if DRY_RUN:
        log("Dry run: nothing written or pushed")
        return

    new_json = json.dumps(data, ensure_ascii=False, indent=2) + '\n'
    total = sum(len(c['facts']) for c in data['centuries'])
    try:
        commit = commit_and_push(base, new_json, f"Auto: +{added} facts for {century['label']} [{datetime.now():%Y-%m-%d}]")
    except subprocess.CalledProcessError as e:
        raise UpdateError(f"Generated facts but git {e.cmd[3]} failed, nothing pushed: {(e.stderr or '').strip()[:300]}")
    log(f"Pushed to GitHub successfully: {TARGET} @ {commit[:7]}, total facts {total}")
    sync_local_branch(commit)


def main():
    if not DRY_RUN and date.today().isoformat() in log_dates_with(DONE_MARKERS):
        return  # a run earlier today already succeeded; say nothing
    keep_awake()
    try:
        run()
    except NetworkError as e:
        log(f"ERROR: {e}")
        successes = sorted(log_dates_with(DONE_MARKERS))
        last_ok = date.fromisoformat(successes[-1]) if successes else date.min
        if date.today() - last_ok >= timedelta(days=ALERT_AFTER_DAYS):
            alert(f"{e}\nNo successful update since {last_ok:%b %d}.")
        else:
            log("Network failure; will retry at the next scheduled run (no alert yet)")
        sys.exit(1)
    except UpdateError as e:
        log(f"ERROR: {e}")
        alert(str(e))
        sys.exit(1)
    except Exception as e:
        log(f"ERROR (unexpected): {e!r}")
        alert(f"Unexpected error: {e!r}")
        raise
    log("=== Done ===")


if __name__ == '__main__':
    main()
