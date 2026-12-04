import path from "node:path";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";

import { createServer } from "vite";

const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");

export default async function globalSetup() {
  const port = Number.parseInt(process.env.DRAMAFORGE_E2E_PORT ?? "4173", 10);
  // Browser fixtures intercept API requests. Only the isolated institution run
  // provides a real upstream, so a missing stub cannot reach a developer server.
  process.env.DRAMAFORGE_API_URL ??= process.env.DRAMAFORGE_E2E_API_URL ?? "http://127.0.0.1:9";
  const server = await createServer({
    root: frontendRoot,
    configFile: path.join(frontendRoot, "vite.config.ts"),
    plugins: [
      {
        name: "director-delivery-download-fixtures",
        configureServer(vite) {
          // Chromium's download requests go to the server outside page.route interception.
          vite.middlewares.use(async (req, res, next) => {
            const match =
              req.method === "GET" &&
              req.url?.match(
                /^\/api\/v1\/projects\/project-professional\/artifacts\/director-ia-download\.(mp4|srt)\/content\?workspace_id=workspace-professional$/,
              );
            if (!match) return next();
            try {
              if (match[1] === "mp4") {
                res.setHeader("Content-Type", "video/mp4");
                res.end(
                  await readFile(path.join(frontendRoot, "public/examples/lantern-scene.mp4")),
                );
              } else {
                res.setHeader("Content-Type", "application/x-subrip; charset=utf-8");
                res.end("1\n00:00:00,000 --> 00:00:03,000\n桥头灯廊，延续旧街的灯俗。\n");
              }
            } catch (error) {
              next(error);
            }
          });
        },
      },
    ],
    server: {
      host: "127.0.0.1",
      port,
      strictPort: true,
    },
  });

  await server.listen();

  return async () => {
    await server.close();
  };
}
