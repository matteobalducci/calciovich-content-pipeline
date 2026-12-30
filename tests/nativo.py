# -*- coding: utf-8 -*-
"""nativo.py — lancia gli strumenti di Apple dai test come li lancia launchd: nell'architettura del Mac.

PERCHE' (30/12/2026): il Python di Anaconda e' Intel e gira sotto Rosetta; i programmi che avvia ereditano l'architettura Intel e da macOS 27
`/usr/bin/python3` li' non parte («unable to load libxcrun»). Gli script veri non c'entrano: launchd li avvia in modo nativo e funzionano.
Su un Mac Intel, con un Python nativo o fuori da macOS il comando resta com'e'.
"""
import functools
import subprocess
import sys


@functools.lru_cache(maxsize=None)
def _sotto_rosetta():
    if sys.platform != "darwin":
        return False
    r = subprocess.run(["/usr/sbin/sysctl", "-n", "sysctl.proc_translated"], capture_output=True, text=True)
    return r.stdout.strip() == "1"          # la voce non esiste sui Mac Intel: uscita vuota


def nativo(cmd):
    """`cmd` (lista) nell'architettura del Mac. Solo per programmi di Apple: il Python Intel dei test non parte in arm64."""
    return ["/usr/bin/arch", "-arm64", *cmd] if _sotto_rosetta() else list(cmd)
