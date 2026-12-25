// Every spec imports `test` from here, not from @playwright/test (ME-873).
// Only oracle_local_server.py, which runs on a temp database, answers with the throwaway header.
// On any other site, the live one included, the browser can read but never write.
import { test as base, type APIRequestContext } from "@playwright/test";
export { expect, type Page } from "@playwright/test";

const READS = ["GET", "HEAD", "OPTIONS"];

async function isThrowaway(request: APIRequestContext): Promise<boolean> {
  try {
    return (await request.get("/ask")).headers()["x-observatory-throwaway"] === "1";
  } catch {
    return false; // no answer: treat it as a real site
  }
}

/** For specs that write: fail before the first click unless the server is the throwaway one. */
export async function requireThrowaway(request: APIRequestContext): Promise<void> {
  if (!(await isThrowaway(request))) throw new Error("This spec writes data: run it against oracle_local_server.py only");
}

export const test = base.extend({
  context: async ({ context, request }, use) => {
    if (!(await isThrowaway(request))) {
      await context.route("**/*", route =>
        READS.includes(route.request().method()) ? route.continue() : route.abort());
    }
    await use(context);
  },
});
