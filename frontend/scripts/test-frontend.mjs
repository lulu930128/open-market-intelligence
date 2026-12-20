// Build and serve a private checkout of the public frontend inputs. Next owns only
// the preview's .next. Never copy .env, the running server's build or link to its dependencies.
import { constants, cpSync, lstatSync, mkdirSync } from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";
import workspace from "./test-workspace.cjs";

export function preparePreview(suite) {
  const { preview } = workspace.playwrightPaths(suite);
  mkdirSync(path.dirname(preview), { recursive: true });
  mkdirSync(preview); // refuse to merge with a previous or incomplete build
  const inputs = ["src", "public", "scripts", "package.json", "package-lock.json",
    "tsconfig.json", "next.config.ts", "postcss.config.mjs", "eslint.config.mjs", "node_modules"];
  for (const name of inputs) {
    cpSync(path.join(workspace.frontend, name), path.join(preview, name), {
      recursive: true, mode: constants.COPYFILE_FICLONE,
      filter(source) {
        const name = path.basename(source);
        if ([".cache", ".git", ".next", ".env"].includes(name) || name.startsWith(".env.")) return false;
        if (lstatSync(source).isSymbolicLink()) throw new Error("Preview input cannot be a link: " + source);
        return true;
      },
    });
  }
  console.log("Isolated frontend:", preview);
  return preview;
}

async function main([mode, ...args]) {
  if (!["build", "dev", "order-desk"].includes(mode)) throw new Error("Expected build, dev or order-desk");
  const suite = mode === "order-desk" ? "order-desk" : "smoke";
  workspace.configureTestApi(suite);
  const preview = preparePreview(suite);
  const cli = path.join(preview, "node_modules", "next", "dist", "bin", "next");
  process.chdir(preview);
  process.env.NEXT_TELEMETRY_DISABLED = "1";
  process.argv = [process.execPath, cli, mode === "dev" ? "dev" : "build", ...args];
  await import(pathToFileURL(cli).href);
}

if (import.meta.url === pathToFileURL(process.argv[1]).href) await main(process.argv.slice(2));
