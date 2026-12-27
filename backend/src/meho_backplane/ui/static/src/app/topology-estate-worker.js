// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// Asks the vendored elkjs Web Worker for a layout. Only messages go to and
// from the worker, so the page itself never works on a layout.

const WORKER = "/ui/static/src/vendor/elk-worker.min.js";
const LIMIT_MS = 20000;

let worker = null;
let lastRequest = 0;
const waiting = new Map();

// Ends the worker and every layout it still owes. The next layout starts a
// new worker.
export function stopWorker(error) {
  if (worker) worker.terminate();
  worker = null;
  for (const { reject } of waiting.values()) reject(error);
  waiting.clear();
}

function startWorker() {
  worker = new Worker(WORKER);
  worker.onerror = () => stopWorker(new Error("the layout worker stopped"));
  worker.onmessage = ({ data }) => {
    const asked = waiting.get(data?.id);
    if (!asked) return;
    waiting.delete(data.id);
    if (data.error) asked.reject(new Error("the layout failed"));
    else asked.resolve(data.data);
  };
  worker.postMessage({ id: 0, cmd: "register", algorithms: ["layered"] });
}

export function askWorker(graph) {
  if (!worker) startWorker();
  const id = ++lastRequest;
  return new Promise((resolve, reject) => {
    // A layout that takes too long is stopped, never moved to this thread.
    const timer = setTimeout(
      () => stopWorker(new Error("the layout took too long")),
      LIMIT_MS,
    );
    const done = (then) => (value) => {
      clearTimeout(timer);
      then(value);
    };
    waiting.set(id, { resolve: done(resolve), reject: done(reject) });
    worker.postMessage({ id, cmd: "layout", graph, layoutOptions: {}, options: {} });
  });
}
