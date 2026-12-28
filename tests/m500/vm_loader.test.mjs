import assert from "node:assert/strict";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import vm from "node:vm";

import { runEntryModule } from "./vm_loader.mjs";

async function load(t, entry, helper, options = {}) {
  const dir = await mkdtemp(path.join(os.tmpdir(), "m500-linker-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const appPath = path.join(dir, "app.js");
  const domPath = path.join(dir, "dom.js");
  await Promise.all([writeFile(appPath, entry), writeFile(domPath, helper)]);
  return runEntryModule({ appPath, domPath, context: vm.createContext({}), ...options });
}

test("entry and driver can use the linked helper and private entry bindings", async (t) => {
  const result = await load(t,
    'import { value } from "./dom.js"; const privateValue = value + 1;',
    "export const value = 40;", {
      expose: ";\nglobalThis.exposed = privateValue;",
      driver: "globalThis.__result = privateValue + (globalThis.exposed === 41 ? 1 : 0);",
    });
  assert.equal(result, 42);
});

test("rejects unknown entry imports", async (t) => {
  await assert.rejects(load(t, 'import "./unknown.js";', ""),
    /unexpected entry module import: "\.\/unknown\.js"/);
});

test("rejects a dom.js back-import", async (t) => {
  await assert.rejects(load(t, 'import "./dom.js";', 'import "./app.js";'),
    /shared DOM helpers must not import: "\.\/app\.js"/);
});
