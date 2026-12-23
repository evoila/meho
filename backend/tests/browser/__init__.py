# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests that open the console in a real browser (Playwright, Chromium).

No file here starts with ``test_``, so the normal test jobs collect none of
them: they need the ``browser`` dependency group and a browser download.
``scripts/browser-tests.sh`` runs them, on a developer's computer and in the
``topology-browser`` workflow. See "Browser tests" in
``docs/codebase/ui.md``.
"""
