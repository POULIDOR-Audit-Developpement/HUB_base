# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Visibilité des 401 SSE : compteur mémoire (fin du trou noir).

Audit 08/11/2026 : les 401 SSE sont exclus d'uvicorn.access ET d'error_logs
(bruit legacy ~14k/jour) — un storm d'échecs d'auth réel devenait invisible.
Le compteur les compte (fenêtre glissante 1 h) ; l'alerting sur seuils
(alert_checker) le lit directement — il n'y a plus de push SSE de stats.
"""
import time

from app.routes import events


def setup_function(_):
    events._sse_auth_failures.clear()


def teardown_function(_):
    events._sse_auth_failures.clear()


def test_counts_recent_failures():
    now = time.time()
    events._sse_auth_failures.extend([now - 10, now - 20, now - 30])
    assert events.sse_auth_failures_last_hour() == 3


def test_ignores_failures_older_than_one_hour():
    now = time.time()
    events._sse_auth_failures.extend([now - 3601, now - 7200, now - 10])
    assert events.sse_auth_failures_last_hour() == 1


def test_record_appends_timestamp():
    events.record_sse_auth_failure()
    events.record_sse_auth_failure()
    assert len(events._sse_auth_failures) == 2
    assert events.sse_auth_failures_last_hour() == 2
