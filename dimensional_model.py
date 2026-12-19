#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dimensional_model.py — costruzione pure-Python del modello dimensionale (Fase 3
del layer analytics: BigQuery + star schema, in preparazione della Fase 4 Looker
Studio).

Nessuna dipendenza da google-cloud-bigquery, deliberatamente: separato da
carica_bigquery.py per lo stesso motivo per cui metriche_video.py/check_outliers.py
non dipendono da google-auth per la logica pura — la CI del repo pubblico gira senza
SDK Google, e la maggior parte del rischio reale (regola di dedup, filtro di scope,
mappa piattaforma->campo id) vive qui, testabile senza rete ne' credenziali.

SCOPE ONESTO (decisione piu' importante, verificata su dati reali in 6 giri di
revisione avversariale prima di scrivere questo file): le metriche di engagement
esistono SOLO per YouTube. fct_youtube_engagement_snapshot e fct_youtube_fixed_window
restano staging 1:1 dalle rispettive fonti locali (gia' scoped a upload YouTube
confermati da Fase 1/2, nessun filtro aggiuntivo qui). Solo fct_publish_event, che
legge da tre Registry grezzi, va filtrato esplicitamente ai contenuti presenti in
dim_content — foto/Stories Instagram fuori dal calendario video ne restano fuori,
con un conteggio esplicito di quante righe sono state escluse (mai un'esclusione
silenziosa).
"""
import math
import os
from datetime import date, timedelta

from metriche_video import categoria as _categoria, _app_data_categoria_map

ID_FIELD_BY_PLATFORM = {"youtube": "videoId", "instagram": "mediaId", "tiktok": "publishId"}

# Da dove viene ogni registro grezzo -> (piattaforma, canale). Dallo split dei canali (06/10/2026) YouTube ha due
# registri: "youtube" e' quello del canale ORIGINALE (oggi Gol Impossibili: nome file e chiave storici invariati),
# "youtube-calciovich" e' quello del canale del libro. Instagram e TikTok hanno un solo account ciascuno, del brand
# Calciovich: per loro `channel_key` indica l'account, non un canale YouTube.
SOURCES = {
    "youtube": ("youtube", "gol-impossibili"),
    "youtube-calciovich": ("youtube", "calciovich"),
    "instagram": ("instagram", "calciovich"),
    "tiktok": ("tiktok", "calciovich"),
}
LEGACY_CHANNEL = "gol-impossibili"
CHANNELS = [
    {"channel_key": "gol-impossibili", "channel_name": "Gol Impossibili",
     "role": "clip AI, percorso Programma Partner (canale originale)"},
    {"channel_key": "calciovich", "channel_name": "La Vera Storia di Calciovich",
     "role": "storia e libro (dal 06/10/2026)"},
]


def _content_key(file_path):
    """Stessa derivazione di _app_data_categoria_map(): basename senza l'ultima
    estensione. ATTENZIONE: molte key reali hanno un "falso" doppio suffisso
    (es. "...coast-to-coast-v2.tv.mp4" -> "...coast-to-coast-v2.tv", ".tv" e' parte
    del nome, non un'estensione) — splitext toglie solo l'ultima, esattamente il
    comportamento voluto perche' e' lo stesso usato ovunque nel resto della pipeline."""
    return os.path.splitext(os.path.basename(file_path))[0]


def build_dim_content(app_data):
    """Calendario video dichiarato (app/data.json), non un sottoprodotto di quali
    piattaforme hanno ricevuto l'upload — un content pubblicato su IG/TikTok con una
    key mai passata da YouTube produrrebbe un orfano silenzioso se dim_content fosse
    letto dal Registry invece che da qui (verificato con un caso reale in produzione,
    settimana2-day1, durante la revisione del piano).

    Filtro: solo stato == "Pronto" (equivalente esatto, verificato sui dati reali, a
    "file non nullo" — gli item "Da produrre" sono pianificati ma non ancora esistenti).

    Dedup: alcuni file fisici sono referenziati da piu' item con id diverso (un item
    di calendario vero + un backfill storico che punta allo stesso output). Vince
    l'item la cui fonte ha PREFISSO "output/ai-content-queue.json#" (match sul
    prefisso prima di "#", non una ricerca di sottostringa — un candidato perdente
    puo' contenere quella stringa nel proprio testo esplicativo, es.
    "...(nessun item corrispondente in ai-content-queue.json)", che una ricerca a
    sottostringa matcherebbe per errore esattamente sul caso che la regola deve
    risolvere).

    BUGFIX (dibattito di controllo, stesso giorno): la dedup deve chiavare su
    content_key (il grain vero di dim_content), non sul file path grezzo. Due file
    fisicamente diversi il cui basename-senza-ultima-estensione collide (es.
    ".../short01.mp4" e ".../altra-cartella/short01.mov") non venivano deduplicati
    affatto con una dedup per file: producevano due righe distinte con lo stesso
    content_key, dropped_dupes restava a 0 (nessuna segnalazione), e le LEFT JOIN
    del mart avrebbero fatto fan-out silenzioso. Zero collisioni nei dati reali di
    produzione oggi (verificato), ma non impossibile in futuro — non e' un
    controesempio ipotetico da ignorare solo perche' non si e' ancora manifestato.

    `titolo` (aggiunto per Fase 4 — dashboard Looker Studio): app/data.json ha un
    campo titolo umano leggibile per ogni item ("Il pallone che tornava da solo"),
    distinto da content_key (derivato dal filename, es. "short01-il-pallone-
    tornava-da-solo.vert"). Senza di lui un selettore/report esporrebbe solo
    filename grezzi — inutilizzabile per chi guarda il dashboard senza contesto
    tecnico. Fallback a content_key se titolo manca (non deve mai lasciare un
    campo vuoto in un report pubblico).

    Ritorna (righe, conteggio_duplicati_risolti)."""
    app_map = _app_data_categoria_map(app_data)

    candidates = []
    for w in app_data.get("weeks", []):
        for it in w.get("items", []):
            if it.get("stato") != "Pronto":
                continue
            f = it.get("file")
            if not f:
                continue
            titolo = it.get("titolo")
            if it.get("categoria") == "Gol-AI" and it.get("titolo_yt"):
                # Per i gol `titolo` e' il `pillar` della coda, spesso una nota di produzione ("Retry di gol52...");
                # nel report va il titolo pubblicato su YouTube (17/12/2026).
                titolo = it["titolo_yt"]
            candidates.append((_content_key(f), f, it.get("fonte") or "", titolo))

    by_key = {}
    dropped_dupes = 0
    for key, f, fonte, titolo in candidates:
        if key not in by_key:
            by_key[key] = (f, fonte, titolo)
            continue
        dropped_dupes += 1
        existing_f, existing_fonte, existing_titolo = by_key[key]
        existing_wins = existing_fonte.split("#", 1)[0] == "output/ai-content-queue.json"
        new_wins = fonte.split("#", 1)[0] == "output/ai-content-queue.json"
        if new_wins and not existing_wins:
            by_key[key] = (f, fonte, titolo)
        elif not existing_wins and not new_wins:
            print(f"⚠️  dim_content: duplicato su content_key {key!r} "
                  f"(file: {existing_f!r} vs {f!r}) senza una fonte "
                  f"ai-content-queue.json chiara — tenuto il primo visto.")
        elif existing_wins and new_wins:
            # Segnalato dal secondo giro di controllo: due candidati ENTRAMBI
            # sourced da ai-content-queue.json che collidono sullo stesso
            # content_key (due voci di calendario diverse, non un item + un
            # backfill) — la regola non ha un criterio per scegliere fra loro,
            # tiene il primo visto. Raro quanto la collisione stessa, ma non va
            # taciuto: e' un'ambiguita' vera nel calendario, non solo un artefatto
            # di backfill storico.
            print(f"⚠️  dim_content: duplicato su content_key {key!r} "
                  f"(file: {existing_f!r} vs {f!r}), ENTRAMBI da ai-content-queue.json "
                  f"— tenuto il primo visto.")

    rows = []
    for key, (f, fonte, titolo) in by_key.items():
        rows.append({
            "content_key": key,
            "file": f,
            "fonte": fonte,
            "categoria": _categoria(key, app_map),
            "titolo": titolo or key,
        })
    return rows, dropped_dupes


def build_dim_platform():
    return [{"platform": p} for p in ID_FIELD_BY_PLATFORM]


def build_dim_date(dates):
    """dates: iterable di date.date reali da coprire. Calendario standard da
    min(dates) a max(dates) inclusi. Lista vuota -> nessuna riga (nessun evento noto,
    nessun calendario da costruire)."""
    dates = list(dates)
    if not dates:
        return []
    start, end = min(dates), max(dates)
    rows = []
    d = start
    while d <= end:
        rows.append({
            "date": d.isoformat(),
            "year": d.year,
            "month": d.month,
            "day": d.day,
            "day_of_week": d.strftime("%A"),
            "iso_week": d.isocalendar()[1],
        })
        d += timedelta(days=1)
    return rows


def build_fct_youtube_engagement_snapshot(storico_records):
    """Staging 1:1 dai JSON sorgente (uno per canale: metriche-video-storico.json = canale ORIGINALE,
    metriche-video-storico-calciovich.json = canale del libro) — nessuna aggregazione a monte, nessun
    filtro di scope: e' gia' scoped a upload YouTube confermati da raccogli_metriche_video.py (Fase 1).
    Il grain e' (channel_key, video_id, snapshot_at). Le righe storiche scritte prima dello split non
    hanno `channel_key`: appartengono al canale originale (LEGACY_CHANNEL). Un valore sconosciuto e'
    un errore, non un default silenzioso. I cluster di snapshot ravvicinati osservati in sviluppo sono
    artefatti (riavvii del LaunchAgent), non un regime su cui decidere un'aggregazione: quella si fa
    a livello di vista SQL nel mart."""
    rows = []
    for r in storico_records:
        # FAIL-CLOSED sullo storico malformato: una riga senza video o senza istante non e' un caso da scartare
        # in silenzio (la tabella ha snapshot_at REQUIRED): e' un guasto del collector e va visto.
        if not r.get("video_id") or not r.get("snapshot_at"):
            raise ValueError(f"riga di storico malformata (video_id={r.get('video_id')!r}, "
                             f"snapshot_at={r.get('snapshot_at')!r})")
        channel = r.get("channel_key") or LEGACY_CHANNEL
        if channel not in {c["channel_key"] for c in CHANNELS}:
            raise ValueError(f"channel_key sconosciuto '{channel}' nello storico (video {r.get('video_id')})")
        rows.append({
            "video_id": r.get("video_id"),
            "content_key": r.get("key"),
            "snapshot_at": r.get("snapshot_at"),
            "views": r.get("views"),
            "likes": r.get("likes"),
            "comments": r.get("comments"),
            "channel_key": channel,
        })
    return rows


def engagement_key(row):
    """Chiave di idempotenza di una riga di engagement: (canale, video, snapshot_at). Le righe storiche senza
    canale sono del canale originale. snapshot_at e' la stringa ISO locale senza fuso, ovunque nel progetto."""
    return (row.get("channel_key") or LEGACY_CHANNEL, row.get("video_id"), row.get("snapshot_at"))


def filter_new_engagement_rows(engagement_rows, existing_keys):
    """Le righe la cui chiave (canale, video, snapshot_at) NON e' gia' su BigQuery.

    existing_keys: insieme di engagement_key() gia' remoti, oppure None (tabella non ancora popolata: tutto e' nuovo).

    PERCHE' LE CHIAVI E NON UN LIMITE (MAX(snapshot_at)): fct_youtube_engagement_snapshot e' WRITE_APPEND e ha due
    scrittori indipendenti (il Mac e GitHub Actions). Con un limite, uno snapshot del Mac delle 10:00 non ancora
    caricato veniva SCARTATO se nel frattempo il cloud aveva scritto quello delle 12:00 (il Mac vedeva MAX=12:00):
    righe valide perse in silenzio. Con le chiavi si carica tutto cio' che manca davvero. Resta la gara residua: due
    scrittori che partono insieme possono scrivere la stessa riga due volte; il progetto e' senza DML (livello
    gratuito: niente MERGE/UPDATE/DELETE), quindi i doppioni li elimina la VISTA v_engagement_canonico in lettura.
    Nel ritorno dall'ora legale (l'ora 02:xx si ripete) un confronto per chiave non scarta piu' una raccolta reale
    solo perche' la sua stringa oraria e' minore di un'altra (difetto del limite MAX). Resta una collisione
    TEORICA: due raccolte dello stesso video allo stesso secondo locale nelle due occorrenze dell'ora ripetuta
    avrebbero la stessa chiave e la seconda verrebbe vista come gia' presente. La convenzione storica (ora locale
    senza fuso) non si cambia retroattivamente; con una raccolta ogni 6 ore e' una probabilita' trascurabile.

    Il filtro NON valida: le righe malformate (senza video o senza istante) le rifiuta build_fct_youtube_engagement_snapshot."""
    if existing_keys is None:
        return list(engagement_rows)
    return [r for r in engagement_rows if engagement_key(r) not in existing_keys]


def build_fct_youtube_fixed_window(finestre_records, channel_key=LEGACY_CHANNEL):
    """Staging 1:1 da metriche-finestre-fisse*.json (Fase 2). finestre_records e' il dict {video_id: record}
    cosi' com'e' scritto da raccogli_finestre_fisse.py, UNO per canale (file e token Analytics separati):
    `channel_key` e' quello del canale che le ha prodotte, dichiarato dal chiamante, che concatena i due canali."""
    return [{
        "video_id": rec.get("video_id"),
        "content_key": rec.get("key"),
        "views_day1": rec.get("views_day1"),
        "views_day2": rec.get("views_day2"),
        "views_day7": rec.get("views_day7"),
        "channel_key": channel_key,
    } for rec in finestre_records.values()]


def build_fct_publish_event(registry_data_by_source, valid_content_keys):
    """registry_data_by_source: {"youtube": {key: record}, "youtube-calciovich": {...}, "instagram": {...},
    "tiktok": {...}} (chiavi = SOURCES) — gia' filtrato a CONFIRMED dal chiamante (vedi
    metriche_video.load_confirmed_uploads()/load_confirmed_youtube_uploads()).

    Un record la cui key non e' in valid_content_keys (dim_content) e' escluso
    esplicitamente — oggi questo esclude le foto standalone Instagram (fuori dal
    calendario video) e le eventuali Stories, mai in modo silenzioso: il conteggio
    delle righe escluse va sempre loggato dal chiamante.

    GRAIN: (content_key, platform, channel_key). Un contenuto ripubblicato sul canale nuovo ha DUE righe
    YouTube (una per canale): le viste che contano "su quali piattaforme e'" devono prima ridurre a una riga
    per (contenuto, piattaforma) — vedi sql/mart/views.sql.

    CONFIRMED non significa "visibile pubblicamente ora", significa "la piattaforma
    ha accettato l'upload" — privacy resta grezzo (mai un booleano is_public
    derivato), riflette lo stato al momento del confirm(), non lo stato live.
    `confirmed_at` e' spesso NULL nei record storici; `scheduled_publish_at` e' il publishAt dell'upload
    programmato (NULL se pubblicato subito).

    Ritorna (righe, conteggio_escluse)."""
    rows = []
    excluded = 0
    for source, records in registry_data_by_source.items():
        if source not in SOURCES:
            raise ValueError(f"registro sconosciuto '{source}': aggiungilo a SOURCES prima di caricarlo")
        platform, channel_key = SOURCES[source]
        id_field = ID_FIELD_BY_PLATFORM[platform]
        for key, record in records.items():
            if key not in valid_content_keys:
                excluded += 1
                continue
            rows.append({
                "content_key": key,
                "platform": platform,
                "channel_key": channel_key,
                "external_id": record.get(id_field) or record.get("external_id"),
                "privacy": record.get("privacy"),
                "confirmed_at": record.get("confirmedAt"),
                "scheduled_publish_at": record.get("publishAt"),
            })
    return rows, excluded


def build_dim_channel(youtube_channel_ids=None):
    """youtube_channel_ids: {channel_key: id}, fornito dal chiamante (non scritto qui: gli ID dei canali stanno
    in un solo posto del progetto)."""
    ids = youtube_channel_ids or {}
    return [{**c, "youtube_channel_id": ids.get(c["channel_key"])} for c in CHANNELS]


def build_dim_content_lineage(new_channel_records, original_channel_records, valid_content_keys):
    """Per ogni contenuto ripubblicato sul canale nuovo: video originale -> copia. E' cio' che permette di
    confrontare lo STESSO contenuto davanti a due pubblici (clip AI vs libro) senza sommarlo due volte.

    new_channel_records: record CONFERMATI del registro del canale nuovo; original_channel_records: del canale
    originale. Una ripubblicazione ha `republish_of` = chiave del contenuto originale. Un record senza
    originale trovato produce comunque la riga (original_video_id NULL): meglio un buco visibile che sparire."""
    rows = []
    for key, rec in new_channel_records.items():
        origin = rec.get("republish_of")
        if not origin or key not in valid_content_keys:
            continue
        orig = original_channel_records.get(origin) or {}
        rows.append({
            "content_key": key,
            "original_video_id": orig.get("videoId") or orig.get("external_id"),
            "copy_video_id": rec.get("videoId") or rec.get("external_id"),
            "scheduled_publish_at": rec.get("publishAt"),
            "copy_confirmed_at": rec.get("confirmedAt"),
            "reason": rec.get("republish_motivo"),
        })
    return rows


# Data dello split dei canali: prima il canale originale si chiamava "Calciovich" e conteneva anche la storia, dal
# 06/10/2026 e' "Gol Impossibili" (rebranding, video 69 -> 60). Una serie che attraversa questa data non e'
# omogenea: `era` la marca e le viste non calcolano variazioni fra un'era e l'altra.
SPLIT_DATE = "2026-10-06"


def _count_or_none(value):
    """Un contatore valido e' un intero finito >= 0 (o un float intero come 47.0). Ritorna (valido, numero|None):
    assente/None -> (True, None); qualunque altra cosa (47.9, -1, NaN, inf, stringa, bool) -> (False, None).
    Niente troncamenti silenziosi e nessun OverflowError che fermi l'intero loader."""
    if value is None:
        return True, None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False, None
    if isinstance(value, float):
        if not math.isfinite(value) or value != int(value):
            return False, None
        value = int(value)
    return (value >= 0), (value if value >= 0 else None)


def build_fct_channel_snapshot(stats_by_channel):
    """Una riga per (canale, giorno) dagli storici di canale (`history` di app/youtube-stats*.json).

    stats_by_channel: {channel_key: contenuto del file JSON}. Ritorna (righe, escluse): i punti con data
    malformata, non-oggetto o con un contatore non valido NON entrano e vengono contati (mai un'esclusione
    silenziosa).

    FAIL-CLOSED (audit Codex del 14/10/2026): la tabella e' scritta con WRITE_TRUNCATE, quindi un file mancante,
    vuoto o nel posto sbagliato non deve poter produrre "zero righe" da scrivere. ValueError se, per un canale: il
    file non e' un oggetto; `channel` top-level manca o non coincide con la chiave attesa; `history` e' vuota o
    manca; nessun punto e' valido. Il chiamante decide di NON toccare la tabella.
    Un punto senza `views` e `videos` e' escluso (e contato): solo `subs` e `ig_followers` possono mancare.

    Regole (contestazione Codex del 14/10/2026):
    - `channel_key` e' quello del FILE (chiave del dizionario e campo top-level), mai della singola riga: lo
      storico del canale originale prima dello split ha il titolo "Calciovich" e righe senza `channel`.
    - una riga per giorno: se il giorno compare piu' volte vince l'ULTIMA nell'array.
    - `subscribers` assente/None (nascosto) -> NULL, mai 0 (0 iscritti e' un dato; "nascosto" no).
    - `snapshot_date` e' il giorno civile di Europe/Rome (lo scrive il collector del Mac, in Italia); non si
      inventa un'ora: non esiste nello storico.
    """
    known = {c["channel_key"] for c in CHANNELS}
    rows, excluded = [], 0
    for channel_key, data in stats_by_channel.items():
        if channel_key not in known:
            raise ValueError(f"canale sconosciuto nello storico: {channel_key!r}")
        if not isinstance(data, dict):
            raise ValueError(f"storico di {channel_key!r}: il file non e' un oggetto JSON")
        if data.get("channel") != channel_key:
            raise ValueError(f"storico di {channel_key!r}: `channel` top-level e' {data.get('channel')!r}, "
                             f"deve essere {channel_key!r}")
        history = data.get("history")
        if not isinstance(history, list) or not history:
            raise ValueError(f"storico di {channel_key!r}: `history` vuota o mancante")
        by_day = {}
        for point in history:
            try:
                day = date.fromisoformat(str(point["date"]))
            except (KeyError, TypeError, ValueError):
                excluded += 1
                continue
            counters = {f: _count_or_none(point.get(f)) for f in ("subs", "views", "videos", "ig_followers")}
            if not all(ok for ok, _ in counters.values()):
                excluded += 1
                continue
            if counters["views"][1] is None or counters["videos"][1] is None:   # una riga senza view e video non e' una rilevazione
                excluded += 1
                continue
            by_day[day.isoformat()] = {f: v for f, (_, v) in counters.items()}       # l'ultima del giorno vince
        if not by_day:
            raise ValueError(f"storico di {channel_key!r}: nessun punto valido su {len(history)}")
        for day in sorted(by_day):
            point = by_day[day]
            rows.append({
                "channel_key": channel_key,
                "snapshot_date": day,
                "subscribers": point["subs"],
                "total_views": point["views"],
                "video_count": point["videos"],
                "ig_followers": point["ig_followers"],
                "era": "pre_split" if day < SPLIT_DATE else "post_split",
            })
    return rows, excluded
