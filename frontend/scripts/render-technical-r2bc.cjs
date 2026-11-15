// Isolated SSR fixture. Playwright's component JSX transform is not React SSR.
/* eslint-disable @typescript-eslint/no-require-imports */
const fs = require("node:fs");
const path = require("node:path");
const Module = require("node:module");
const ts = require("typescript");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");

const root = path.resolve(__dirname, "..");
const resolve = Module._resolveFilename;
Module._resolveFilename = function (request, ...args) {
  return resolve.call(this, request.startsWith("@/") ? path.join(root, "src", request.slice(2)) : request, ...args);
};
for (const extension of [".ts", ".tsx"]) {
  require.extensions[extension] = (module, filename) => {
    const compiled = ts.transpileModule(fs.readFileSync(filename, "utf8"), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX,
        target: ts.ScriptTarget.ES2020, esModuleInterop: true }, fileName: filename,
    });
    module._compile(compiled.outputText, filename);
  };
}
const Chart = require(path.join(root, "src/components/StockKLineChart.tsx")).default;
const { I18nProvider } = require(path.join(root, "src/i18n/I18nProvider.tsx"));
const props = JSON.parse(fs.readFileSync(0, "utf8"));
process.stdout.write(renderToStaticMarkup(React.createElement(I18nProvider, null, React.createElement(Chart, props))));
