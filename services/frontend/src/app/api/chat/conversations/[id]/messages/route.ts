import { sendMessage } from "@/lib/agent";
import { body, proxy } from "@/lib/chat-proxy";
import { parseSoilState } from "@/lib/soil-state";

export async function POST(request: Request, ctx: RouteContext<"/api/chat/conversations/[id]/messages">) {
  const { id } = await ctx.params;
  const { text, soil_state } = await body(request);
  // A missing text goes to the agent as "", which answers 422 like any invalid message.
  const soil = parseSoilState(typeof soil_state === "string" ? soil_state : undefined);
  return proxy(request, (farmId) => sendMessage(farmId, id, typeof text === "string" ? text : "", soil));
}
