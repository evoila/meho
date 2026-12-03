# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The value page of the web console and the one fresh sign-in check for secret values."""

from __future__ import annotations

from meho_backplane.ui.routes.secret_values.routes import (
    build_secret_values_router,
    secret_value_page_path,
)

__all__ = ["build_secret_values_router", "secret_value_page_path"]
