// Loads the Catalogue Dashboard renderer as weaver.catalogue_dashboard composes
// it: every script in name order, inside one function.
"use strict";
const fs = require("node:fs");
const path = require("node:path");

const folder = path.join(__dirname, "../../src/weaver/fragments/dashboard/renderer");

function load(root = {}, document) {
  const body = fs.readdirSync(folder).filter((name) => name.endsWith(".js")).sort()
    .map((name) => fs.readFileSync(path.join(folder, name), "utf8")).join("\n");
  const module = { exports: {} };
  const ui = "\nmodule.exports.ui = { erWorkspace, entitiesPage, graphWorkspace, GraphView, performancePage };";
  new Function("root", "module", "document", '"use strict";\n' + body + ui)(root, module, document);
  return module.exports;
}

module.exports = { load };
