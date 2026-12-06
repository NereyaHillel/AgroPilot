import "server-only";

import { ConfigError } from "./env";
import { ServiceError } from "./http";

/**
 * Run one agent call for a chat route handler. The browser sends its farm in x-farm-id;
 * the answer is the agent's JSON, or {detail, code} with the agent's status (503 when it
 * could not be reached, 500 when the app is not set up).
 */
export async function proxy(request: Request, call: (farmId: string) => Promise<unknown>): Promise<Response> {
  const farmId = request.headers.get("x-farm-id") ?? "";
  try {
    return Response.json(await call(farmId));
  } catch (error) {
    if (error instanceof ServiceError) {
      return Response.json({ detail: error.message, code: error.code }, { status: error.status ?? 503 });
    }
    if (error instanceof ConfigError) {
      return Response.json({ detail: error.message, code: "CONFIG" }, { status: 500 });
    }
    throw error;
  }
}

/** The request's JSON body, or an empty object when it has none. */
export async function body(request: Request): Promise<Record<string, unknown>> {
  try {
    const value = await request.json();
    return typeof value === "object" && value !== null ? value : {};
  } catch {
    return {};
  }
}
