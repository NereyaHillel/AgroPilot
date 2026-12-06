import { getConversation } from "@/lib/agent";
import { proxy } from "@/lib/chat-proxy";

export async function GET(request: Request, ctx: RouteContext<"/api/chat/conversations/[id]">) {
  const { id } = await ctx.params;
  return proxy(request, (farmId) => getConversation(farmId, id));
}
