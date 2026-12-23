// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

// The guides and the examples tell a person to run `mcp-remote@<version>` by
// hand. That version must be the one this plugin installs from its lock
// file, because it is the one we test.

import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { dirname, join, relative } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const PLUGIN = join(dirname(fileURLToPath(import.meta.url)), "..");
const REPO = join(PLUGIN, "..", "..");

// Every `mcp-remote@<version>` in a text. A tag such as `@latest` counts
// too: it is not the tested version either.
const versionsIn = (text) =>
  [...text.matchAll(/mcp-remote@([\w.-]*\w)/g)].map((match) => match[1]);

const namedIn = (folder) =>
  readdirSync(join(REPO, folder), { recursive: true, withFileTypes: true })
    .filter((entry) => entry.isFile())
    .map((entry) => join(entry.parentPath, entry.name))
    .flatMap((file) =>
      versionsIn(readFileSync(file, "utf8")).map((version) => ({
        file: relative(REPO, file),
        version,
      })),
    );

test("the docs and the examples name the mcp-remote version of the plugin's lock file", () => {
  const lock = JSON.parse(readFileSync(join(PLUGIN, "package-lock.json"), "utf8"));
  const pinned = lock.packages["node_modules/mcp-remote"].version;
  assert.match(pinned, /^\d+\.\d+\.\d+$/);
  for (const folder of ["docs-site", "examples"]) {
    const named = namedIn(folder);
    // No match at all means the search is broken, not that all is well.
    assert.notEqual(named.length, 0, `no mcp-remote@<version> found in ${folder}`);
    assert.deepEqual(
      named.filter(({ version }) => version !== pinned),
      [],
      `these files do not name mcp-remote@${pinned}`,
    );
  }
});

test("the search reads a pinned version, a tag, and the end of a sentence", () => {
  assert.deepEqual(versionsIn('"mcp-remote@0.1.38", mcp-remote@latest and mcp-remote@0.1.39.'), [
    "0.1.38",
    "latest",
    "0.1.39",
  ]);
  assert.deepEqual(versionsIn("mcp-remote without a version"), []);
});
