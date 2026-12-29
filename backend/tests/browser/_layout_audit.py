# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Deterministic visual layout and data-hygiene checks for MEHO console pages.

DOM assertions alone (``expect(locator).to_contain_text(...)``) do not catch
clipped action buttons, text bursting outside a card border, an unbounded side
drawer stretching the page into empty whitespace, a DaisyUI ``.card-body``
splitting an inline sentence across flex-column lines, raw microsecond ISO
timestamps, or raw Python ``None``/``True``/``False`` table cells.

Any browser test or ``./scripts/ui-visual-check.sh`` can run
:func:`audit_page_layout` at laptop (``1280x800``) and desktop (``1440x900``)
viewports in both dark and light themes and call :func:`capture_snapshot` to
save PNG screenshots for visual inspection.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from playwright.sync_api import Page

#: Standard viewports every UI change must hold without clipping or overflow.
VIEWPORTS: Final[dict[str, tuple[int, int]]] = {
    "laptop": (1280, 800),
    "desktop": (1440, 900),
}

#: Environment variable naming the output directory for PNG snapshots.
SNAPSHOT_DIR_ENV: Final[str] = "MEHO_UI_SNAPSHOT_DIR"


@dataclass(frozen=True)
class VisualDefect:
    """One deterministic layout or visible-data defect found on a rendered page."""

    code: str
    selector: str
    message: str

    def __str__(self) -> str:
        return f"[{self.code}] {self.selector}: {self.message}"


def snapshot_dir_from_env() -> Path | None:
    """Return the snapshot directory when ``MEHO_UI_SNAPSHOT_DIR`` is set."""
    raw = os.environ.get(SNAPSHOT_DIR_ENV, "").strip()
    if not raw:
        return None
    out = Path(raw)
    out.mkdir(parents=True, exist_ok=True)
    return out


def capture_snapshot(
    page: Page,
    name: str,
    *,
    out_dir: Path | None = None,
    full_page: bool = False,
) -> Path | None:
    """Save a PNG screenshot for multimodal visual review when snapshots are enabled."""
    target_dir = out_dir if out_dir is not None else snapshot_dir_from_env()
    if target_dir is None:
        return None
    target_dir.mkdir(parents=True, exist_ok=True)
    safe = "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in name)
    path = target_dir / f"{safe}.png"
    page.evaluate("document.fonts.ready")
    page.screenshot(path=str(path), full_page=full_page, animations="disabled")
    return path


def audit_page_layout(
    page: Page,
    *,
    root: str | None = None,
    allow_raw_iso: bool = False,
    max_drawer_height_ratio: float = 1.25,
) -> list[VisualDefect]:
    """Run deterministic geometry and visible-data hygiene checks on *page*.

    When *root* is given (e.g. ``"dialog[open]"``), checks are scoped to that
    element and its descendants rather than the full document.
    """
    page.evaluate("document.fonts.ready")
    raw_items: list[dict[str, str]] = page.evaluate(
        _AUDIT_SCRIPT,
        {
            "root": root,
            "allowRawIso": allow_raw_iso,
            "maxDrawerHeightRatio": max_drawer_height_ratio,
        },
    )
    return [
        VisualDefect(
            code=str(item["code"]),
            selector=str(item["selector"]),
            message=str(item["message"]),
        )
        for item in raw_items
    ]


def assert_layout_clean(
    page: Page,
    *,
    surface: str,
    root: str | None = None,
    allow_raw_iso: bool = False,
    max_drawer_height_ratio: float = 1.25,
) -> None:
    """Raise ``AssertionError`` listing every visual defect found on *page*."""
    defects = audit_page_layout(
        page,
        root=root,
        allow_raw_iso=allow_raw_iso,
        max_drawer_height_ratio=max_drawer_height_ratio,
    )
    if defects:
        joined = "\n  - ".join(str(d) for d in defects)
        raise AssertionError(f"Visual layout/hygiene defects on {surface}:\n  - {joined}")


_AUDIT_SCRIPT: Final[str] = r"""(opts) => {
  const defects = [];
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const scope = opts.root ? document.querySelector(opts.root) : document.body;
  if (!scope) {
    return [{
      code: "missing_root",
      selector: String(opts.root),
      message: `scoped audit root ${JSON.stringify(opts.root)} not found`,
    }];
  }
  const queryAll = (sel) => {
    const found = [...scope.querySelectorAll(sel)];
    if (opts.root && scope.matches && scope.matches(sel)) found.unshift(scope);
    return found;
  };

  const isVis = (el) => {
    if (!el || el.nodeType !== 1) return false;
    if (el.closest("[hidden], template, script, style")) return false;
    if (el.checkVisibility) {
      return el.checkVisibility({ opacityProperty: true, visibilityProperty: true });
    }
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };

  const describe = (el) => {
    if (!el || !el.tagName) return "document";
    const tag = el.tagName.toLowerCase();
    const id = el.id ? "#" + el.id : "";
    const cls = typeof el.className === "string"
      ? el.className.trim().split(/\s+/).filter(Boolean).slice(0, 2).map(c => "." + c).join("")
      : "";
    return `${tag}${id}${cls}`;
  };

  const isScrollClip = (style, axis) => {
    const val = axis === "x" ? style.overflowX : style.overflowY;
    return val === "auto" || val === "scroll" || val === "hidden" || val === "clip";
  };

  // 1. Page-level horizontal overflow (full-document audits only).
  if (!opts.root) {
    const docEl = document.documentElement;
    if (docEl.scrollWidth > docEl.clientWidth + 2) {
      defects.push({
        code: "page_horizontal_overflow",
        selector: "html",
        message: `scrollWidth (${docEl.scrollWidth}px) exceeds viewport (${docEl.clientWidth}px)`,
      });
    }
  }

  // 2. Container border overflow: visible children bursting past card/drawer/modal borders.
  const containers = queryAll(
    ".card, .rounded-box, aside#node-drawer, dialog[open], [role='dialog'], .modal-box"
  );
  for (const box of containers) {
    if (!isVis(box)) continue;
    if (box.closest(".estate-canvas")) continue;
    const boxRect = box.getBoundingClientRect();
    if (boxRect.width < 20 || boxRect.height < 20) continue;
    const boxStyle = getComputedStyle(box);
    const boxClipsX = isScrollClip(boxStyle, "x");
    const forceNoScrollX = box.matches(
      "aside#node-drawer, dialog[open], [role='dialog'], .modal-box"
    );
    if ((forceNoScrollX || !boxClipsX) && box.scrollWidth > box.clientWidth + 4) {
      defects.push({
        code: "container_border_overflow",
        selector: describe(box),
        message:
          `content overflows right border ` +
          `(scrollWidth=${box.scrollWidth}px > clientWidth=${box.clientWidth}px)`,
      });
      continue;
    }
    // Check visible leaf descendants not inside a deliberate inner horizontal scroller.
    const kids = box.querySelectorAll("a, button, span, code, time, p, li, td, th, dd, div");
    for (const kid of kids) {
      if (!isVis(kid)) continue;
      if (kid.closest("pre, svg, .estate-canvas")) continue;
      // Skip if an inner ancestor (strictly inside box) handles horizontal scroll/clip.
      let guarded = false;
      for (let p = kid.parentElement; p && p !== box; p = p.parentElement) {
        if (isScrollClip(getComputedStyle(p), "x")) {
          guarded = true;
          break;
        }
      }
      if (guarded) continue;
      const kr = kid.getBoundingClientRect();
      if (kr.width < 1 || kr.height < 1) continue;
      if (kr.right > boxRect.right + 4) {
        const snippet = (kid.textContent || "").trim().replace(/\s+/g, " ").slice(0, 50);
        defects.push({
          code: "container_border_overflow",
          selector: `${describe(box)} > ${describe(kid)}`,
          message:
            `element extends ${Math.round(kr.right - boxRect.right)}px ` +
            `past container right edge (${JSON.stringify(snippet)})`,
        });
        break;
      }
    }
  }

  // 3. Clipped primary actions (buttons / .btn links cut off by scroll box or viewport).
  const actions = queryAll([
    "table button",
    "table a.btn",
    "aside#node-drawer button",
    "aside#node-drawer a.btn",
    "dialog[open] button",
    "[role='dialog'] button",
    ".modal-box button",
  ].join(", "));
  for (const btn of actions) {
    if (!isVis(btn)) continue;
    if (btn.closest(".estate-canvas")) continue;
    const r = btn.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) continue;
    const rawLabel = btn.textContent || btn.getAttribute("aria-label") || "";
    const label = rawLabel.trim().replace(/\s+/g, " ").slice(0, 40);
    if (r.right > vw + 2 || r.left < -2) {
      defects.push({
        code: "clipped_primary_action",
        selector: describe(btn),
        message:
          `action ${JSON.stringify(label)} extends outside viewport ` +
          `(right=${Math.round(r.right)}px, viewport=${vw}px)`,
      });
      continue;
    }
    for (let p = btn.parentElement; p && p !== document.body; p = p.parentElement) {
      const ps = getComputedStyle(p);
      if (isScrollClip(ps, "x")) {
        const pr = p.getBoundingClientRect();
        if (r.right > pr.right + 2 || r.left < pr.left - 2) {
          defects.push({
            code: "clipped_primary_action",
            selector: `${describe(p)} > ${describe(btn)}`,
            message:
              `action ${JSON.stringify(label)} clipped by ${describe(p)} ` +
              `(button right=${Math.round(r.right)}px > box right=${Math.round(pr.right)}px)`,
          });
          break;
        }
      }
    }
  }

  // 4. Unbounded side drawer stretching the page instead of capping height and scrolling.
  const drawer = queryAll("aside#node-drawer")[0] || null;
  if (drawer && isVis(drawer)) {
    const dr = drawer.getBoundingClientRect();
    if (dr.height > vh * opts.maxDrawerHeightRatio) {
      const limit = Math.round(vh * opts.maxDrawerHeightRatio);
      defects.push({
        code: "unbounded_drawer",
        selector: describe(drawer),
        message: `drawer height (${Math.round(dr.height)}px) exceeds ${limit}px cap`,
      });
    }
  }

  // 5. DaisyUI .card-body flex-column splitting inline prose across lines.
  for (const body of queryAll(".card-body")) {
    if (!isVis(body)) continue;
    const bs = getComputedStyle(body);
    if (bs.display === "flex" && bs.flexDirection === "column") {
      let hasTextNode = false;
      let hasInlineEl = false;
      for (const node of body.childNodes) {
        if (node.nodeType === 3 && node.textContent && node.textContent.trim().length > 0) {
          hasTextNode = true;
        } else if (node.nodeType === 1 && /^(STRONG|EM|B|I|CODE|A|SPAN)$/.test(node.tagName)) {
          hasInlineEl = true;
        }
      }
      if (hasTextNode && hasInlineEl) {
        defects.push({
          code: "flex_column_inline_split",
          selector: describe(body),
          message: "inline text sits directly inside flex-column .card-body; wrap in <p>",
        });
      }
    }
  }

  // 6. Raw microsecond ISO timestamps leaked in visible UI text (T or space, with or without TZ).
  if (!opts.allowRawIso) {
    const isoRe = /\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}\.\d+(?:Z|[+-]\d{2}:\d{2})?\b/;
    const walker = document.createTreeWalker(scope, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
      const txt = (walker.currentNode.textContent || "").trim();
      if (!txt || !isoRe.test(txt)) continue;
      const el = walker.currentNode.parentElement;
      if (!el || !isVis(el)) continue;
      if (el.closest("pre, code, script, style, textarea")) continue;
      const det = el.closest("details");
      if (det && !det.open) continue;
      defects.push({
        code: "raw_microsecond_iso",
        selector: describe(el),
        message: `raw microsecond ISO timestamp shown: ${JSON.stringify(txt.slice(0, 60))}`,
      });
      break;
    }
  }

  // 7. Raw Python None / True / False literals in visible table or description cells.
  for (const cell of queryAll("td, dd")) {
    if (!isVis(cell)) continue;
    if (cell.closest("pre, code")) continue;
    const det = cell.closest("details");
    if (det && !det.open) continue;
    const val = (cell.textContent || "").trim();
    if (val === "None" || val === "True" || val === "False") {
      defects.push({
        code: "raw_python_literal_cell",
        selector: describe(cell),
        message: `raw Python literal ${JSON.stringify(val)} rendered in cell`,
      });
      break;
    }
  }

  return defects;
}"""
