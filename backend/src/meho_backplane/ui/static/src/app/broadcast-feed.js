// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// Broadcast live-feed Alpine controller (Initiative #338; Task #867
// shipped the core; since #3762 it shows agent announcements only).
//
// Registered on ``alpine:init`` so the ``x-data="broadcastFeed(...)"``
// wrapper in ``broadcast/_feed.html`` and ``broadcast/_history.html``
// resolves to this component. Loaded via ``<script src=... defer>``
// before ``vendor/alpine.min.js`` (#1692). External src (zero inline JS).

document.addEventListener("alpine:init", () => {
  // The Live tab's search text and phase pill. A store lives outside the
  // feed element, so a Target or Principal change (which replaces the feed)
  // and a tab switch keep the toolbar and the rows in step.
  Alpine.store("broadcastFilters", { q: "", phase: "all" });

  Alpine.data("broadcastFeed", (opts) => ({
    events: [],
    connected: false,
    autoScroll: opts.autoScroll === true,
    // Only the Live tab reads the toolbar; the history and the wall show all rows.
    useFilters: opts.useFilters === true,
    cap: opts.cap,

    onSseError() {
      this.connected = false;
      var helper = window.mehoPageTenant;
      if (helper && typeof helper.probeTenantChanged === "function") {
        helper.probeTenantChanged();
      }
    },

    init() {
      this.seedFromAttribute();
    },

    // The server puts the preloaded rows in the ``data-events`` attribute of
    // the component element as JSON, newest first.
    seedFromAttribute() {
      const raw = this.$el && this.$el.dataset ? this.$el.dataset.events : "";
      if (!raw) {
        return;
      }
      try {
        const parsed = JSON.parse(raw);
        if (Array.isArray(parsed)) {
          this.events = [];
          for (const ev of parsed) {
            this.insertEvent(ev);
          }
        }
      } catch (e) {
        // A malformed attribute leaves events empty rather than throwing on init.
      }
    },

    get searchQuery() {
      return this.useFilters ? Alpine.store("broadcastFilters").q : "";
    },

    get phaseFilter() {
      return this.useFilters ? Alpine.store("broadcastFilters").phase : "all";
    },

    get totalAnnouncements() {
      return this.events.filter((ev) => this.isAnnouncement(ev)).length;
    },

    get visibleEvents() {
      const q = (this.searchQuery || "").trim().toLowerCase();
      const phase = this.phaseFilter || "all";
      return this.events.filter((ev) => {
        if (!this.isAnnouncement(ev)) {
          return false;
        }
        if (!this.matchesPhase(ev, phase)) {
          return false;
        }
        if (q && !this.matchesSearch(ev, q)) {
          return false;
        }
        return true;
      });
    },

    matchesPhase(ev, filter) {
      if (!filter || filter === "all") {
        return true;
      }
      const p = ((ev && ev.phase) || "update").toLowerCase();
      if (filter === "start") {
        return p === "start" || p === "intent";
      }
      if (filter === "update") {
        return p === "update" || p === "in_progress";
      }
      if (filter === "completed") {
        return p === "completed" || p === "completion";
      }
      return p === filter;
    },

    matchesSearch(ev, q) {
      if (!ev) {
        return false;
      }
      const haystack = [
        ev.activity || "",
        ev.owner_sub || "",
        ev.principal_sub || "",
        ev.phase || "",
        ev.work_ref || "",
        ev.planned_op_class || "",
        this.announcementTargets(ev),
      ]
        .join(" ")
        .toLowerCase();
      return haystack.indexOf(q) !== -1;
    },

    onSseMessage(evt) {
      evt.preventDefault();
      const raw = evt.detail && evt.detail.data;
      if (!raw) {
        return;
      }
      let parsed;
      try {
        parsed = JSON.parse(raw);
      } catch (e) {
        return;
      }
      const atTop = this.insertEvent(parsed) === 0;
      if (atTop && this.autoScroll && this.$refs.list) {
        this.$nextTick(() => {
          this.$refs.list.scrollTop = 0;
        });
      }
    },

    // Newest first: by ``ts``, then by row key, the same order the server
    // uses for the preload. A row that is already in the list is replaced by
    // the newer copy. Returns the index of the row, or -1 when it is cut off.
    insertEvent(ev) {
      if (!ev) {
        return -1;
      }
      const key = this.rowKey(ev);
      const existing = key ? this.events.findIndex((other) => this.rowKey(other) === key) : -1;
      if (existing !== -1) {
        this.events.splice(existing, 1);
      }
      let index = this.events.findIndex((other) => this.compareNewestFirst(ev, other) < 0);
      if (index === -1) {
        index = this.events.length;
      }
      this.events.splice(index, 0, ev);
      if (this.events.length > this.cap) {
        this.events.length = this.cap;
      }
      return index < this.events.length ? index : -1;
    },

    // Negative when ``a`` goes above ``b``. Compares the stored timestamp
    // text, which keeps all six digits of the seconds fraction (a ``Date``
    // keeps only three); the row key decides only for equal times.
    compareNewestFirst(a, b) {
      const ta = this.tsKey(a);
      const tb = this.tsKey(b);
      if (ta !== tb) {
        return ta > tb ? -1 : 1;
      }
      const ka = String(this.rowKey(a));
      const kb = String(this.rowKey(b));
      if (ka === kb) {
        return 0;
      }
      return ka > kb ? -1 : 1;
    },

    // The UTC timestamp text with the seconds fraction padded to six
    // digits, so two times compare in the right order as plain text.
    tsKey(ev) {
      const ts = String((ev && ev.ts) || "");
      const m = /^(.*T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(.*)$/.exec(ts);
      if (!m) {
        return ts;
      }
      return m[1] + "." + ((m[2] || "") + "000000").slice(0, 6) + m[3];
    },

    formatTs(ts) {
      const d = new Date(ts);
      return isNaN(d.getTime()) ? ts : d.toLocaleTimeString();
    },

    formatUtcTs(ts) {
      const d = new Date(ts);
      if (isNaN(d.getTime())) {
        return ts || "";
      }
      return d.toISOString().replace("T", " ").slice(0, 19) + " UTC";
    },

    isAnnouncement(ev) {
      const kind = ev && (ev.kind || ev.event_kind);
      return kind === "agent_announcement";
    },

    rowKey(ev) {
      if (!ev) {
        return "";
      }
      return (
        ev.event_id ||
        ev.cursor ||
        ev.id ||
        [ev.kind || "", ev.ts || "", ev.principal_sub || "", ev.activity || ""].join("|")
      );
    },

    rowAriaLabel(ev) {
      return "Agent announcement (" + ((ev && ev.phase) || "update") + ")";
    },

    phaseBadgeClass(phase) {
      switch ((phase || "update").toLowerCase()) {
        case "start":
        case "intent":
          return "badge-info";
        case "update":
        case "in_progress":
          return "badge-warning";
        case "completion":
        case "completed":
          return "badge-success";
        default:
          return "badge-ghost";
      }
    },

    phaseBorderClass(phase) {
      switch ((phase || "update").toLowerCase()) {
        case "start":
        case "intent":
          return "border-l-info";
        case "update":
        case "in_progress":
          return "border-l-warning";
        case "completion":
        case "completed":
          return "border-l-success";
        default:
          return "border-l-base-300";
      }
    },

    phaseLabel(phase) {
      return ((phase || "update") + "").replace(/_/g, " ");
    },

    announcementTargetList(ev) {
      const out = [];
      const seen = new Set();
      if (ev && ev.target && !seen.has(ev.target)) {
        seen.add(ev.target);
        out.push(ev.target);
      }
      if (ev && Array.isArray(ev.targets)) {
        for (const t of ev.targets) {
          if (t && !seen.has(t)) {
            seen.add(t);
            out.push(t);
          }
        }
      }
      return out;
    },

    announcementTargets(ev) {
      return this.announcementTargetList(ev).join(", ");
    },

    announcementMeta(ev) {
      const parts = [];
      if (ev && ev.planned_op_class) {
        parts.push("will " + ev.planned_op_class.replace(/_/g, " "));
      }
      if (ev && ev.ttl_minutes != null) {
        parts.push("TTL " + ev.ttl_minutes + "m");
      }
      if (ev && ev.work_ref) {
        parts.push(ev.work_ref);
      }
      return parts.join(" · ");
    },

    auditUrlForWorkRef(ref) {
      return "/ui/audit?work_ref=" + encodeURIComponent(ref || "");
    },

    auditUrlForTarget(target) {
      return "/ui/audit?target=" + encodeURIComponent(target || "");
    },

    // The agent that published: the owner when the row names one, else
    // the principal.
    publisherOf(ev) {
      return (ev && (ev.owner_sub || ev.principal_sub)) || "";
    },

    // The person the agent acts for, when that is someone else.
    actingForOf(ev) {
      const publisher = this.publisherOf(ev);
      const principal = (ev && ev.principal_sub) || "";
      return principal && principal !== publisher ? principal : "";
    },

    auditUrlForPrincipal(sub) {
      return "/ui/audit?principal=" + encodeURIComponent(sub || "");
    },

    // Resolves true only after the clipboard write succeeds.
    copyText(text) {
      if (!navigator.clipboard || typeof navigator.clipboard.writeText !== "function") {
        return Promise.resolve(false);
      }
      return navigator.clipboard.writeText(text || "").then(
        () => true,
        () => false,
      );
    },
  }));
});
