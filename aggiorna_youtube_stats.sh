#!/bin/bash
# aggiorna_youtube_stats.sh — wrapper per com.calciovich.youtubestats.plist.
# Lanciato da launchd invocando /bin/bash (non python3 direttamente): stesso
# schema di auto-upload.sh, che ha accesso a Desktop mentre python3 invocato
# come ProgramArguments[0] no (bug macOS TCC scoperto il 21/08 — il symlink
# di Xcode CLT non è nemmeno selezionabile in Full Disk Access). Bypassa il
# problema invece di dipendere da un permesso che il Finder non fa concedere.
#
# Ogni step si autoprotegge (uno che fallisce NON ferma gli altri: e' voluto), ma l'exit code finale NON deve
# mentire: se un solo step e' fallito (es. un canale non raccolto) il wrapper esce con errore.
export PATH="/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:$PATH"
cd "$(dirname "$0")" || exit 1
rc=0
# Tempo massimo per passo (26/11/2026): il 13/11 carica_bigquery.py e' rimasto appeso 13 giorni su un socket HTTPS
# senza timeout (probabile sospensione del Mac) e, finche' il job era vivo, launchd non ne avviava un altro: si sono
# fermati statistiche, metriche e finestre fisse. macOS non ha `timeout`: alarm di perl (in /usr/bin) termina il passo.
step() {
  local limite="${STATS_LIMITE_PASSO:-$1}"; shift   # STATS_LIMITE_PASSO: solo per i test
  /usr/bin/perl -e 'alarm shift @ARGV; exec @ARGV or die "exec: $!"' "$limite" /usr/bin/python3 "$@"
  local esito=$?
  if [ "$esito" -eq 142 ]; then
    echo "$(date '+%F %T') passo interrotto: oltre ${limite}s: $*" >&2; rc=1
  elif [ "$esito" -ne 0 ]; then
    echo "$(date '+%F %T') passo fallito (codice $esito): $*" >&2; rc=1
  fi
}
step 600  aggiorna_youtube_stats.py
step 900  raccogli_metriche_video.py
step 900  raccogli_finestre_fisse.py
step 1800 carica_bigquery.py
exit $rc
