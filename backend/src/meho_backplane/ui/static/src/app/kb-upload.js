// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// The file chooser of the upload page (kb/upload.html). A person drops files or
// picks them; the page then shows the form for one file or for many. The files
// stay in the hidden file input #kb-file-input, because htmx sends that input
// with the form. Loads before Alpine, which reads the component when it starts.

(function () {
  "use strict";

  const isMarkdown = (file) => /\.md$/i.test(file.name);

  function slugOf(name) {
    return name
      .replace(/\.md$/i, "")
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-|-$/g, "");
  }

  document.addEventListener("alpine:init", () => {
    window.Alpine.data("kbUpload", () => ({
      files: [],
      skipped: 0,
      dragOver: false,
      slugOverride: "",

      // Empty while no file is chosen: Alpine reads it also for a hidden line.
      get firstName() {
        return this.files[0] ? this.files[0].name : "";
      },
      get skippedText() {
        const what = this.skipped === 1 ? "1 file is" : `${this.skipped} files are`;
        return `(${what} not a .md file and will not be uploaded)`;
      },

      take(chosen) {
        const all = Array.from(chosen);
        this.files = all.filter(isMarkdown);
        this.skipped = all.length - this.files.length;
        this.slugOverride = this.files.length === 1 ? slugOf(this.files[0].name) : "";
        const kept = new DataTransfer();
        this.files.forEach((file) => kept.items.add(file));
        document.getElementById("kb-file-input").files = kept.files;
      },
      clearFiles() {
        this.take([]);
      },
      handleDrop(event) {
        this.dragOver = false;
        this.take(event.dataTransfer.files);
      },
      openBrowse() {
        document.getElementById("kb-file-input").click();
      },
      handleBrowse(event) {
        this.take(event.target.files);
      },
    }));
  });
})();
