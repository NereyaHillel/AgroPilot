import "server-only";

import { sendJson } from "./http";
import type { SoilState } from "./soil-state";

/** A Bedrock answer can take several model calls; a plain lookup gets far less. */
const CHAT_TIMEOUT_MS = 60000;
const ADJUSTMENT_TIMEOUT_MS = 3000;

export type ChatMessage = { role: "grower" | "agent"; text: string };
export type PendingCall = { name: string; input: Record<string, unknown> };
export type Conversation = {
  id: string;
  messages: ChatMessage[];
  pending_approval: PendingCall[] | null;
};

const farm = (farmId: string) => ({ "x-farm-id": farmId });
const conversationPath = (id: string) => `/v1/conversations/${encodeURIComponent(id)}`;

export function createConversation(farmId: string): Promise<{ id: string }> {
  return sendJson("agent", "POST", "/v1/conversations", CHAT_TIMEOUT_MS, { headers: farm(farmId) });
}

export function getConversation(farmId: string, id: string): Promise<Conversation> {
  return sendJson("agent", "GET", conversationPath(id), CHAT_TIMEOUT_MS, { headers: farm(farmId) });
}

export function sendMessage(
  farmId: string,
  id: string,
  text: string,
  soilState: SoilState | null,
): Promise<Conversation> {
  return sendJson("agent", "POST", `${conversationPath(id)}/messages`, CHAT_TIMEOUT_MS, {
    headers: farm(farmId),
    body: { text, soil_state: soilState },
  });
}

export function answerApproval(farmId: string, id: string, answer: "yes" | "no"): Promise<Conversation> {
  return sendJson("agent", "POST", `${conversationPath(id)}/approval`, CHAT_TIMEOUT_MS, {
    headers: farm(farmId),
    body: { answer },
  });
}

/** The percent saved in chat for this plot, 0 when there is none. */
export async function getAdjustment(farmId: string, plotId: string): Promise<number> {
  const adjustment = await sendJson<{ percent: number }>(
    "agent",
    "GET",
    `/v1/plots/${encodeURIComponent(plotId)}/adjustment`,
    ADJUSTMENT_TIMEOUT_MS,
    { headers: farm(farmId) },
  );
  return adjustment.percent;
}
