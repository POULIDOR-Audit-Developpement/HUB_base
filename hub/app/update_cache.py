# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Cache mémoire TTL asynchrone pour les réponses du moteur de mise à jour.

Factorise le patron codebase des caches mémoire maison (tags.py —
TTL ``time.monotonic``, instance globale module-level, invalidateur
explicite) pour les caches de mise à jour du Hub : statut du parc
(``_STATUS_CACHE``, 300 s) et checks par app (``_CHECKS_CACHE``,
900 s).

Contrats :
- une valeur fraîche est rendue en COPIE PROFONDE : l'appelant ne peut
  pas corrompre le cache en mutant sa réponse (les corps JSON passent
  d'une requête à l'autre sans référence partagée) ;
- single-flight par clé : sous un stampede à froid (badge navbar + hub
  cockpit + centre ouverts quasi simultanément), UNE SEULE exécution de
  la factory — les appelants concurrents attendent le verrou de la clé
  puis relisent la valeur fraîchement stockée ;
- une factory qui lève ne stocke RIEN : les erreurs moteur restent
  verbalisées en direct (jamais servies depuis le cache) et l'appel
  suivant re-exécute la factory ;
- pas d'éviction : le stockage est un dict borné par le nombre de clés
  (une clé = le statut du parc ou le slug d'une app, ~dizaines
  d'entrées au plus sur le parc) — le TTL et les invalidateurs
  explicites suffisent ; un redémarrage du processus purge tout.
"""

import asyncio
import time
from copy import deepcopy
from typing import Any, Awaitable, Callable


class TTLCache:
    """Cache TTL mémoire : ``{clé: (expire_at monotonic, valeur)}``.

    ``ttl`` en secondes ; ``clock`` injectable (``time.monotonic`` par
    défaut) pour piloter l'expiration en test. La valeur est copiée en
    profondeur au stockage ET à la lecture : aucune référence partagée
    ne traverse les requêtes. Les verrous sont par clé — une factory
    lente sur un slug ne bloque pas les autres clés.
    """

    def __init__(self, ttl: float,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl
        self._clock = clock
        self._store: dict[str, tuple[float, Any]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def get_or_set(self, key: str,
                         factory: Callable[[], Awaitable[Any]]) -> Any:
        """Rend la valeur fraîche (copie profonde) sans exécuter
        ``factory`` ; sinon exécute ``factory`` UNE seule fois même sous
        concurrence (single-flight : les appelants concurrents de la
        clé attendent le verrou puis relisent la valeur stockée).

        Une exception de ``factory`` est propagée telle quelle — RIEN
        n'est stocké : l'appel suivant re-exécute (les erreurs moteur
        ne sont jamais servies depuis le cache).
        """
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        async with lock:
            entry = self._store.get(key)
            if entry is not None and self._clock() < entry[0]:
                return deepcopy(entry[1])
            value = await factory()
            self._store[key] = (self._clock() + self._ttl, deepcopy(value))
            return deepcopy(value)

    def get(self, key: str) -> tuple[bool, Any]:
        """``(True, copie)`` si l'entrée existe et n'est pas expirée,
        sinon ``(False, None)`` — jamais de valeur périmée."""
        entry = self._store.get(key)
        if entry is None or self._clock() >= entry[0]:
            return False, None
        return True, deepcopy(entry[1])

    def invalidate(self, key: str) -> None:
        """Purge une clé (bypass explicite : ``?refresh=1``, fiche
        recréée…)."""
        self._store.pop(key, None)

    def invalidate_all(self) -> None:
        """Purge tout le cache (les verrous par clé restent réutilisés)."""
        self._store.clear()
