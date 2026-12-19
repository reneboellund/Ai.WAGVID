import { Container } from "@cloudflare/containers";
import { env } from "cloudflare:workers";
import releasePage from "../../release/dist/welcome.html";

const HOST = "ai-wagvid.gymnastik.app";
const REQUIRED = [
  "WAGVID_DATABASE_URL", "WAGVID_SECRET_KEY", "WAGVID_OBJECT_SIGNING_SECRET",
  "WAGVID_R2_ENDPOINT", "WAGVID_R2_BUCKET", "WAGVID_R2_ACCESS_KEY_ID", "WAGVID_R2_SECRET_ACCESS_KEY",
];

export class WagvidContainer extends Container {
  defaultPort = 8080;
  sleepAfter = "15m";
  enableInternet = true;
  envVars = {
    ...Object.fromEntries(REQUIRED.map((name) => [name, env[name]])),
    WAGVID_BOOTSTRAP_PASSWORD: env.WAGVID_BOOTSTRAP_PASSWORD || "",
    WAGVID_ALLOWED_HOSTS: HOST,
  };
}

function unavailable() {
  return new Response("Ai.WAGVID er midlertidigt utilgængelig.", {
    status: 503,
    headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store", "Retry-After": "30" },
  });
}

export default {
  async fetch(request, bindings) {
    const url = new URL(request.url);
    if (url.host !== HOST) return new Response("Unknown host", { status: 421 });
    if (url.protocol !== "https:") {
      url.protocol = "https:";
      return Response.redirect(url.href, 308);
    }
    const missing = REQUIRED.filter((name) => !bindings[name]);
    // Before first setup, publish only the release details. Never hide a partial
    // configuration, an unhealthy container or a failed readiness check.
    if (missing.length === REQUIRED.length && !bindings.WAGVID_BOOTSTRAP_PASSWORD
        && url.pathname === "/" && ["GET", "HEAD"].includes(request.method)) {
      return new Response(request.method === "HEAD" ? null : releasePage, {
        headers: {
          "Content-Type": "text/html; charset=utf-8",
          "Cache-Control": "no-store",
          "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'",
          "Referrer-Policy": "no-referrer",
          "X-Content-Type-Options": "nosniff",
          "X-Robots-Tag": "noindex",
        },
      });
    }
    if (missing.length) {
      console.error("Missing runtime settings", missing.join(", "));
      return unavailable();
    }
    const headers = new Headers(request.headers);
    for (const key of ["cf-container-target-port", "Forwarded", "X-Forwarded-SSL", "X-Forwarded-Protocol", "X-Forwarded-Port"]) {
      headers.delete(key);
    }
    headers.set("X-Forwarded-Proto", "https");
    headers.set("X-Forwarded-Host", HOST);
    try {
      const instance = bindings.APP.getByName("ai-wagvid-production");
      const response = await instance.fetch(new Request(request, { headers, redirect: "manual" }));
      if (response.status >= 500 && !response.headers.get("content-type")?.includes("application/json")) {
        return unavailable();
      }
      const output = new Response(response.body, response);
      if (!url.pathname.startsWith("/static/")) output.headers.set("Cache-Control", "private, no-store");
      return output;
    } catch {
      console.error("Ai.WAGVID container request failed");
      return unavailable();
    }
  },
};
