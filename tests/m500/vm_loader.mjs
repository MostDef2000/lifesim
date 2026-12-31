// R2 (#500) test-only Node ESM loader for the production web client.
//
// Loads backend/app/web/app.js and backend/app/web/dom.js as real ES modules
// inside a fresh vm context using vm.SourceTextModule. The entry module is
// linked to ./dom.js and to explicit local modules that resolve to existing
// files beside the entry (R4 #502: ./session-controller.js); any other entry
// import or any import from dom.js (including a back-import) is rejected. The harness EXPOSE instrumentation is
// appended to the in-memory entry source so it stays in entry lexical scope;
// the driver is appended as an async function in that same scope and starts
// synchronously in the entry evaluation turn (no async boundary between
// startup and driver). The driver reaches production bindings through a
// module-local __call dispatcher while the existing globalThis helpers remain
// unchanged.
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";

const FUNCTION_DECL = /^(?:async\s+)?function\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*\(/gm;

export function topLevelFunctionNames(source) {
  const names = [];
  const seen = new Set();
  let match;
  FUNCTION_DECL.lastIndex = 0;
  while ((match = FUNCTION_DECL.exec(source))) {
    if (!seen.has(match[1])) {
      seen.add(match[1]);
      names.push(match[1]);
    }
  }
  return names;
}

export async function runEntryModule({
  context,
  appPath,
  domPath,
  expose = "",
  driver = "",
}) {
  const appSource = fs.readFileSync(appPath, "utf-8");
  const domSourcePath = domPath || path.join(path.dirname(appPath), "dom.js");
  const domSource = fs.readFileSync(domSourcePath, "utf-8");

  const bindings = topLevelFunctionNames(appSource)
    .map((name) => `${JSON.stringify(name)}: ${name}`)
    .join(", ");
  const moduleCall =
    "\n;globalThis.__call = function (name, ...args) {" +
    ` const __bindings = { ${bindings} };` +
    " const __fn = __bindings[name];" +
    " if (typeof __fn !== \"function\") throw new Error(\"unknown module binding: \" + name);" +
    " return __fn(...args);" +
    " };\n";
  const entrySource =
    appSource + expose + moduleCall +
    "\n;globalThis.__driverPromise = (async () => { " + driver +
    " return globalThis.__result; })();\n";

  const baseDir = path.dirname(path.resolve(appPath));
  const domModule = new vm.SourceTextModule(domSource, {
    context,
    identifier: domSourcePath,
  });
  const entryModule = new vm.SourceTextModule(entrySource, {
    context,
    identifier: appPath,
  });
  // R4 (#502): explicit local-module resolution. A relative specifier that
  // resolves to an existing file inside the entry's directory is loaded as
  // an ES module and cached by absolute path, so shared imports link to the
  // same module. Anything else keeps the R2 rejection (unknown entry imports
  // and any import from the shared DOM helper).
  const localModules = new Map([[path.resolve(domSourcePath), domModule]]);
  const localModule = (specifier, referencingModule) => {
    const target = path.resolve(
      path.dirname(referencingModule.identifier), specifier,
    );
    const relative = path.relative(baseDir, target);
    if (relative.startsWith("..") || path.isAbsolute(relative)) {
      throw new Error(
        `unexpected local module import: ${JSON.stringify(specifier)}` +
        ` (from ${referencingModule.identifier})`,
      );
    }
    const existing = localModules.get(target);
    if (existing) return existing;
    if (!fs.existsSync(target) || !fs.statSync(target).isFile()) {
      throw new Error(
        `unexpected entry module import: ${JSON.stringify(specifier)}` +
        ` (no such local module)`,
      );
    }
    const loaded = new vm.SourceTextModule(fs.readFileSync(target, "utf-8"), {
      context,
      identifier: target,
    });
    localModules.set(target, loaded);
    return loaded;
  };
  const linker = (specifier, referencingModule) => {
    if (referencingModule === domModule) {
      throw new Error(
        `shared DOM helpers must not import: ${JSON.stringify(specifier)}` +
        ` (from ${referencingModule.identifier})`,
      );
    }
    if (specifier === "./dom.js") return domModule;
    if (specifier.startsWith("./") || specifier.startsWith("../")) {
      return localModule(specifier, referencingModule);
    }
    if (referencingModule === entryModule) {
      throw new Error(
        `unexpected entry module import: ${JSON.stringify(specifier)} (only ./dom.js is allowed)`,
      );
    }
    throw new Error(
      `unexpected local module import: ${JSON.stringify(specifier)}` +
      ` (from ${referencingModule.identifier})`,
    );
  };
  await entryModule.link(linker);
  await entryModule.evaluate();
  return vm.runInContext("globalThis.__driverPromise", context);
}
