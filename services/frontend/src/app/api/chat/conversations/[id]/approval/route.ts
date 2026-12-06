import { answerApproval } from "@/lib/agent";
import { body, proxy } from "@/lib/chat-proxy";

export async function POST(request: Request, ctx: RouteContext<"/api/chat/conversations/[id]/approval">) {
  const { id } = await ctx.params;
  const { answer } = await body(request);
  // Anything but "yes" is a no: an approval is never given by accident.
  return proxy(request, (farmId) => answerApproval(farmId, id, answer === "yes" ? "yes" : "no"));
}
