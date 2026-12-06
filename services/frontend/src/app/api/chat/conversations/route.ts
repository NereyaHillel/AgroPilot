import { createConversation } from "@/lib/agent";
import { proxy } from "@/lib/chat-proxy";

export async function POST(request: Request) {
  return proxy(request, (farmId) => createConversation(farmId));
}
