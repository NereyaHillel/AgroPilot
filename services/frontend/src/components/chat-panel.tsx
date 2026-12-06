"use client";

import { SendHorizontal, X } from "lucide-react";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import type { SoilState } from "@/lib/soil-state";

type ChatMessage = { role: "grower" | "agent"; text: string };
type PendingCall = { name: string; input: Record<string, unknown> };
type Conversation = { id: string; messages: ChatMessage[]; pending_approval: PendingCall[] | null };

const storageKey = (farmId: string) => `agropilot.chat.${farmId}`;

/** Thrown for a non-OK answer from our own /api/chat routes, carrying their detail. */
class ChatError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

async function call<T>(farmId: string, path: string, body?: unknown): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`/api/chat/conversations${path}`, {
      method: body === undefined && path !== "" ? "GET" : "POST",
      headers: { "x-farm-id": farmId, ...(body === undefined ? {} : { "content-type": "application/json" }) },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ChatError(0, "The app could not be reached. Check your connection.");
  }
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ChatError(response.status, data?.detail ?? `The assistant answered with status ${response.status}`);
  }
  return data as T;
}

function describe(callToConfirm: PendingCall, plotNames: Record<string, string>): string {
  const { plot_id, percent, emitter_id } = callToConfirm.input;
  const plot = (typeof plot_id === "string" && plotNames[plot_id]) || "a plot";
  if (callToConfirm.name === "adjust_plan" && typeof percent === "number") {
    if (percent === 0) return `Remove the chat adjustment of ${plot}`;
    return `Water ${plot} ${Math.abs(percent)}% ${percent > 0 ? "more" : "less"} than the plan, from now on`;
  }
  if (callToConfirm.name === "change_emitter") {
    return `Change the emitter of ${plot} to ${String(emitter_id)}`;
  }
  return `${callToConfirm.name} ${JSON.stringify(callToConfirm.input)}`;
}

/**
 * The farm's conversation with the assistant, behind a tag pinned to the corner of the page.
 * Tapping the tag opens it: a sheet from the bottom on a phone, a panel docked bottom-right
 * on wider screens, where the plan stays usable beside it. Its id lives in localStorage per farm; the
 * conversation itself lives in agent-service, so a reload or a restart picks it up again,
 * including a question waiting for Yes or No.
 */
export function ChatPanel({
  farmId,
  soil,
  plotNames,
}: {
  farmId: string;
  soil: SoilState | null;
  plotNames: Record<string, string>;
}) {
  const router = useRouter();
  const [conversation, setConversation] = useState<Conversation | null>(null);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const endRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const tagRef = useRef<HTMLButtonElement>(null);
  const wasOpen = useRef(false);

  const pending = conversation?.pending_approval ?? null;
  const locked = busy || !conversation || pending !== null;

  // The cursor goes to the message box whenever it can take it: on opening, or once the
  // conversation has loaded, an answer has come or a Yes/No is answered.
  useEffect(() => {
    if (open && !locked) inputRef.current?.focus({ preventScroll: true });
  }, [open, locked]);

  // Closing gives focus back to the tag.
  // On a phone the sheet covers the page, so the page behind it must not scroll.
  useEffect(() => {
    const closing = !open && wasOpen.current;
    wasOpen.current = open;
    if (closing) tagRef.current?.focus();
    if (!open) return;
    if (!window.matchMedia("(max-width: 639px)").matches) return;
    const before = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      document.body.style.overflow = before;
    };
  }, [open]);

  // Escape closes, wherever focus is: after Yes or No the buttons are gone and focus with them.
  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [open]);

  const create = useCallback(() => call<{ id: string }>(farmId, ""), [farmId]);

  const show = useCallback(
    (id: string) => {
      localStorage.setItem(storageKey(farmId), id);
      setConversation({ id, messages: [], pending_approval: null });
    },
    [farmId],
  );

  async function start() {
    show((await create()).id);
  }

  // Load the stored conversation, or start one. An unknown id (wiped database) starts a new one.
  useEffect(() => {
    let cancelled = false;
    (async () => {
      const id = localStorage.getItem(storageKey(farmId));
      try {
        if (id) {
          try {
            const loaded = await call<Conversation>(farmId, `/${encodeURIComponent(id)}`);
            if (!cancelled) setConversation(loaded);
            return;
          } catch (e) {
            if (!(e instanceof ChatError && e.status === 404)) throw e;
          }
        }
        const { id: created } = await create();
        if (!cancelled) show(created); // a superseded run (React dev runs effects twice) keeps nothing
      } catch (e) {
        if (!cancelled) setError(e instanceof Error ? e.message : "The assistant is not available.");
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [farmId, create, show]);

  useEffect(() => {
    endRef.current?.scrollIntoView({ block: "nearest" });
  }, [conversation, busy, open]);

  /** Run an action. After any failure, show what the server really has: the turn may have
   * got further than the error says (saved after a yes, paused after a timeout). */
  async function run(action: () => Promise<void>, afterFailure?: (current: Conversation) => void) {
    setBusy(true);
    setError(null);
    try {
      await action();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Something went wrong.");
      if (conversation) {
        try {
          const current = await call<Conversation>(farmId, `/${encodeURIComponent(conversation.id)}`);
          setConversation(current);
          afterFailure?.(current);
        } catch {
          // Still unreachable: keep what is on screen and the error.
        }
      }
    } finally {
      setBusy(false);
    }
  }

  function send(event: React.FormEvent) {
    event.preventDefault();
    const message = text.trim();
    if (!conversation || !message) return;
    run(async () => {
      const answer = await call<Conversation>(farmId, `/${encodeURIComponent(conversation.id)}/messages`, {
        text: message,
        soil_state: soil,
      });
      setConversation(answer);
      setText(""); // cleared only once sent, so a failure keeps what the grower typed
    }, (current) => {
      // The server keeps a message even when the answer failed; don't invite sending it twice.
      const last = current.messages.filter((m) => m.role === "grower").at(-1);
      if (last?.text === message) setText("");
    });
  }

  function answer(reply: "yes" | "no") {
    if (!conversation) return;
    run(async () => {
      const updated = await call<Conversation>(farmId, `/${encodeURIComponent(conversation.id)}/approval`, {
        answer: reply,
      });
      setConversation(updated);
    }).finally(() => {
      // A yes may have changed the plan (adjustment or emitter), even if the answer then failed.
      if (reply === "yes") router.refresh();
    });
  }

  return (
    <>
      {!open && (
        <button
          ref={tagRef}
          type="button"
          onClick={() => setOpen(true)}
          aria-label={pending ? "Open the chat: a change is waiting for your Yes or No" : "Open the chat with the assistant"}
          className="fixed right-4 bottom-5 z-40 flex min-h-16 -rotate-3 items-center gap-2.5 rounded-l-sm rounded-r-2xl border-2 border-soil bg-card px-3.5 py-2.5 text-left text-soil shadow-[4px_4px_0_0_var(--soil)] transition-transform hover:rotate-0 focus-visible:rotate-0 focus-visible:outline-3 focus-visible:outline-offset-2 focus-visible:outline-water sm:right-6 sm:bottom-6"
        >
          <span aria-hidden className="size-3 flex-none rounded-full border-2 border-soil bg-background" />
          <span className="flex flex-col gap-0.5">
            <span className="font-heading text-xl leading-none font-bold whitespace-nowrap">Ask the assistant</span>
            {pending ? (
              <span className="w-fit rounded-sm bg-marigold px-1.5 text-sm font-bold text-soil">Waiting for your Yes</span>
            ) : (
              <span className="text-sm text-muted-foreground">Tap to chat</span>
            )}
          </span>
        </button>
      )}

      {open && (
        <>
          {/* Phone: the sheet covers the page, so a tap outside closes it. Wider: the page stays usable. */}
          <div aria-hidden className="fixed inset-0 z-40 bg-soil/45 sm:hidden" onClick={() => setOpen(false)} />
          <section
            role="dialog"
            aria-labelledby="chat"
            className="fixed inset-x-0 bottom-0 z-50 flex h-[92dvh] flex-col rounded-t-2xl border-t-2 border-soil bg-card text-soil shadow-[0_-4px_0_0_var(--soil)] sm:inset-x-auto sm:right-6 sm:bottom-6 sm:h-[min(640px,calc(100dvh-6rem))] sm:w-[400px] sm:rounded-lg sm:border-2 sm:shadow-[6px_6px_0_0_var(--soil)]"
          >
            <div aria-hidden className="mx-auto mt-2 h-1.5 w-11 rounded-full bg-border sm:hidden" />
            <div className="flex items-center justify-between gap-2 border-b border-dashed border-border py-2 pr-2 pl-4">
              <div className="min-w-0">
                <h2 id="chat" className="font-heading text-2xl font-semibold text-field">
                  Ask the assistant
                </h2>
                <p className="text-sm text-muted-foreground">Any plot on this farm</p>
              </div>
              <div className="flex items-center">
                <Button variant="link" className="h-11 font-bold" disabled={busy} onClick={() => run(start)}>
                  New
                </Button>
                <button
                  type="button"
                  aria-label="Close the chat"
                  onClick={() => setOpen(false)}
                  className="flex size-11 items-center justify-center rounded-lg hover:bg-muted focus-visible:outline-3 focus-visible:outline-water"
                >
                  <X aria-hidden className="size-6" />
                </button>
              </div>
            </div>

            <div className="flex flex-1 flex-col gap-2.5 overflow-y-auto p-4" aria-live="polite">
              {conversation?.messages.length === 0 && (
                <p className="text-muted-foreground">
                  Ask about any plot on this farm, for example &ldquo;How long do I water today?&rdquo;
                </p>
              )}
              {conversation?.messages.map((message, index) => (
                <p
                  key={index}
                  className={
                    message.role === "grower"
                      ? "ml-auto w-fit max-w-[85%] rounded-xl rounded-br-sm bg-primary px-3 py-2.5 whitespace-pre-line text-primary-foreground"
                      : "w-fit max-w-[85%] rounded-xl rounded-bl-sm bg-muted px-3 py-2.5 whitespace-pre-line"
                  }
                >
                  <span className="sr-only">{message.role === "grower" ? "You: " : "Assistant: "}</span>
                  {message.text}
                </p>
              ))}
              {busy && <p className="text-muted-foreground">Thinking&hellip;</p>}
              {pending && (
                <div
                  className="space-y-2.5 border-2 border-soil bg-background p-3 shadow-[3px_3px_0_0_var(--soil)]"
                  role="group"
                  aria-labelledby="confirm"
                >
                  <p id="confirm" className="font-bold">
                    Confirm before I change anything:
                  </p>
                  <ul className="list-disc space-y-1 pl-5">
                    {pending.map((p, index) => (
                      <li key={index}>{describe(p, plotNames)}</li>
                    ))}
                  </ul>
                  <div className="grid grid-cols-2 gap-2">
                    <Button className="h-12 text-base font-bold" disabled={busy} onClick={() => answer("yes")}>
                      Yes
                    </Button>
                    <Button
                      variant="outline"
                      className="h-12 text-base font-bold"
                      disabled={busy}
                      onClick={() => answer("no")}
                    >
                      No
                    </Button>
                  </div>
                </div>
              )}
              {error && (
                <p role="alert" className="text-sm text-destructive">
                  {error}
                </p>
              )}
              <div ref={endRef} />
            </div>

            <form
              onSubmit={send}
              className="flex gap-2 border-t border-border px-4 pt-3 pb-[max(1rem,env(safe-area-inset-bottom))]"
            >
              <label htmlFor="chat-text" className="sr-only">
                Message
              </label>
              {/* 16px text: a smaller font makes phones zoom in when the box gets focus. */}
              <input
                ref={inputRef}
                id="chat-text"
                value={text}
                onChange={(event) => setText(event.target.value)}
                maxLength={2000}
                disabled={locked}
                placeholder={pending ? "Answer Yes or No first" : "Type a message"}
                className="h-12 min-w-0 flex-1 rounded-lg border border-input bg-background px-3 text-base disabled:opacity-50"
              />
              <Button
                type="submit"
                aria-label="Send"
                className="size-12 flex-none"
                disabled={locked || text.trim() === ""}
              >
                <SendHorizontal aria-hidden className="size-5" />
              </Button>
            </form>
          </section>
        </>
      )}
    </>
  );
}
