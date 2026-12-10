# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests unitaires du TTLCache async (app/update_cache.py).

La classe factorise le patron codebase des caches mémoire maison
(tags.py — TTL ``time.monotonic``, instance globale module-level,
invalidateur explicite) pour les caches de mise à jour du Hub
(statut du parc 300 s, checks par app 900 s). Contrats épinglés :

- miss/expiration → factory exécutée, valeur stockée ; hit frais →
  copie profonde rendue SANS rappeler la factory ;
- single-flight : sous un stampede à froid (badge navbar + hub cockpit
  + centre quasi simultanés), ``asyncio.gather`` sur la même clé ne
  paie qu'UNE exécution de factory ;
- exception factory → propagée telle quelle et RIEN stocké (les erreurs
  moteur ne sont jamais servies depuis le cache ; l'appel suivant
  re-exécute) ;
- copie profonde : muter la valeur rendue ne corrompt pas le cache ;
- invalidate (une clé) / invalidate_all (tout).
"""

import asyncio

import pytest

from app.update_cache import TTLCache


async def test_get_or_set_miss_then_hit():
    """Miss → factory exécutée et valeur stockée ; hit → même valeur
    rendue, factory NON rappelée."""
    calls = {"n": 0}

    async def factory():
        calls["n"] += 1
        return {"service": "ok"}

    cache = TTLCache(300)
    assert await cache.get_or_set("park", factory) == {"service": "ok"}
    assert await cache.get_or_set("park", factory) == {"service": "ok"}
    assert calls["n"] == 1


async def test_get_returns_fresh_entry_only():
    """get() → (False, None) avant tout set ; (True, copie) sur une
    entrée fraîche."""
    async def factory():
        return {"a": 1}

    cache = TTLCache(300)
    assert cache.get("park") == (False, None)
    await cache.get_or_set("park", factory)
    found, value = cache.get("park")
    assert found is True
    assert value == {"a": 1}


async def test_expiration_with_fake_clock():
    """Entrée expirée (clock injecté) → re-exécution de la factory : le
    TTL monotonic décide, pas le nombre d'appels."""
    fake = {"now": 1000.0}
    calls = {"n": 0}

    async def factory():
        calls["n"] += 1
        return {"n": calls["n"]}

    cache = TTLCache(300, clock=lambda: fake["now"])
    assert await cache.get_or_set("park", factory) == {"n": 1}
    fake["now"] += 301  # > TTL 300 : expiré
    assert await cache.get_or_set("park", factory) == {"n": 2}
    assert calls["n"] == 2


async def test_single_flight_concurrent_calls_one_factory():
    """Stampede à froid : des get_or_set concurrents sur la même clé ne
    paient qu'UNE exécution de factory et reçoivent le même résultat."""
    calls = {"n": 0}

    async def factory():
        calls["n"] += 1
        await asyncio.sleep(0.01)  # laisse les concurrents affluer
        return {"cold": True}

    cache = TTLCache(300)
    results = await asyncio.gather(
        cache.get_or_set("park", factory),
        cache.get_or_set("park", factory),
        cache.get_or_set("park", factory),
    )
    assert calls["n"] == 1
    assert results[0] == results[1] == results[2] == {"cold": True}


async def test_factory_exception_propagates_and_nothing_stored():
    """Erreur moteur : l'exception est propagée telle quelle (jamais
    cachée), rien n'est stocké et l'appel suivant RE-EXÉCUTE la
    factory — jamais de hit après une erreur."""
    calls = {"n": 0}

    async def failing():
        calls["n"] += 1
        raise RuntimeError("moteur down")

    cache = TTLCache(300)
    with pytest.raises(RuntimeError):
        await cache.get_or_set("park", failing)
    assert cache.get("park") == (False, None)  # RIEN stocké
    with pytest.raises(RuntimeError):
        await cache.get_or_set("park", failing)
    assert calls["n"] == 2  # re-exécutée


async def test_deep_copy_isolation():
    """La valeur rendue est une copie profonde : muter le dict retourné
    ne corrompt ni le cache ni l'original de la factory (les corps JSON
    circulent entre requêtes sans référence partagée)."""
    payload = {"meta": {"version": "1.0.0"}}

    async def factory():
        return payload

    cache = TTLCache(300)
    first = await cache.get_or_set("park", factory)
    first["meta"]["version"] = "PIRATE"
    second = await cache.get_or_set("park", factory)
    assert second == {"meta": {"version": "1.0.0"}}
    assert payload == {"meta": {"version": "1.0.0"}}


async def test_invalidate_and_invalidate_all():
    """invalidate(key) retire UNE clé (les autres survivent) ;
    invalidate_all() vide tout le cache."""
    async def factory():
        return {"v": 1}

    cache = TTLCache(300)
    await cache.get_or_set("a", factory)
    await cache.get_or_set("b", factory)

    cache.invalidate("a")
    assert cache.get("a") == (False, None)
    assert cache.get("b")[0] is True

    cache.invalidate_all()
    assert cache.get("b") == (False, None)
