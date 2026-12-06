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
  Alpine.data("broadcastFeed", (opts) => ({
    events: [],
    connected: false,
    searchQuery: "",
    phaseFilter: "all",
    autoScroll: opts.autoScroll === true,
    cap: opts.cap,

    onSseError() {
      this.connected = false;
      var helper = window.mehoPageTenant;
      if (helper && typeof helper.probeTenantChanged === "function") {
        helper.probeTenantChanged();
      }
    },

    init() {
      this.seedFromIsland();
      window.addEventListener("broadcast-search", (e) => {
        this.searchQuery = (e.detail && typeof e.detail.query === "string") ? e.detail.query : "";
      });
      window.addEventListener("broadcast-phase", (e) => {
        this.phaseFilter = (e.detail && typeof e.detail.phase === "string") ? e.detail.phase : "all";
      });
    },

    seedFromIsland() {
      if (!opts.seedFrom) {
        return;
      }
      const el = document.getElementById(opts.seedFrom);
      if (!el) {
        return;
      }
      try {
        const parsed = JSON.parse(el.textContent || "[]");
        if (Array.isArray(parsed)) {
          this.events = parsed;
        }
      } catch (e) {
        // Malformed island leaves events empty rather than throwing on init.
      }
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
      const key = this.rowKey(parsed);
      if (key && this.events.some((existing) => this.rowKey(existing) === key)) {
        return;
      }
      this.events.unshift(parsed);
      if (this.events.length > this.cap) {
        this.events.length = this.cap;
      }
      if (this.autoScroll && this.$refs.list) {
        this.$nextTick(() => {
          this.$refs.list.scrollTop = 0;
        });
      }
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

    formatRelativeTs(ts) {
      const d = new Date(ts);
      if (isNaN(d.getTime())) {
        return ts || "";
      }
      const diffSec = Math.floor((Date.now() - d.getTime()) / 1000);
      if (diffSec < 0) {
        return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
      }
      if (diffSec < 60) {
        return "just now";
      }
      if (diffSec < 3600) {
        return Math.floor(diffSec / 60) + "m ago";
      }
      if (diffSec < 86400) {
        return Math.floor(diffSec / 3600) + "h ago";
      }
      return Math.floor(diffSec / 86400) + "d ago";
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

    auditUrlForPrincipal(sub) {
      return "/ui/audit?principal=" + encodeURIComponent(sub || "");
    },

    copyText(text) {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        navigator.clipboard.writeText(text || "").catch(() => {});
      }
    },
  }));
});
