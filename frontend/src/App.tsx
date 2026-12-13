import { useCallback, useEffect, useRef, useState } from "react";
import { AlertCircle, Plus } from "lucide-react";

import { sendChatMessage } from "@/api/chat";
import { ChatComposer } from "@/components/ChatComposer";
import { ChatMessageList, type ChatTurn } from "@/components/ChatMessageList";
import { Button } from "@/components/ui/button";

export function App() {
  const [messages, setMessages] = useState<ChatTurn[]>([]);
  const [threadId, setThreadId] = useState<string | null>(null);
  const [isSending, setIsSending] = useState(false);
  const [chatError, setChatError] = useState<string | null>(null);
  const requestAbortRef = useRef<AbortController | null>(null);
  const nextTurnIdRef = useRef(0);

  useEffect(() => {
    return () => {
      requestAbortRef.current?.abort();
    };
  }, []);

  function handleNewChat() {
    requestAbortRef.current?.abort();
    requestAbortRef.current = null;
    setMessages([]);
    setThreadId(null);
    setChatError(null);
    setIsSending(false);
  }

  const handleSend = useCallback(
    async (text: string) => {
      if (requestAbortRef.current !== null) {
        return;
      }

      const controller = new AbortController();
      requestAbortRef.current = controller;

      const userTurn: ChatTurn = {
        id: `turn-${++nextTurnIdRef.current}`,
        role: "user",
        content: text,
      };

      setChatError(null);
      setIsSending(true);
      setMessages((prev) => [...prev, userTurn]);

      try {
        const response = await sendChatMessage(
          { message: text, thread_id: threadId },
          controller.signal,
        );
        if (controller.signal.aborted) {
          return;
        }
        setThreadId(response.thread_id);
        const assistantTurn: ChatTurn = {
          id: `turn-${++nextTurnIdRef.current}`,
          role: "assistant",
          content: response.message,
          response,
        };
        setMessages((prev) => [...prev, assistantTurn]);
      } catch (err: unknown) {
        if (controller.signal.aborted) {
          return;
        }
        const message =
          err instanceof DOMException && err.name === "TimeoutError"
            ? "Chat request timed out after 60s."
            : err instanceof Error
              ? err.message
              : "Failed to get a response from the chat agent.";
        setChatError(message);
      } finally {
        if (requestAbortRef.current === controller) {
          requestAbortRef.current = null;
          setIsSending(false);
        }
      }
    },
    [threadId],
  );

  const canReset = messages.length > 0 || threadId !== null || chatError !== null;

  return (
    <main className="flex h-dvh flex-col">
      <header className="shrink-0 pt-4">
        <div className="mx-auto w-full max-w-3xl px-4 sm:px-6">
          <div className="flex items-center justify-between gap-3 border-b pb-3">
            <h1 className="text-lg font-semibold tracking-tight sm:text-xl">
              Job Market Intelligence
            </h1>

            {canReset && (
              <Button type="button" variant="outline" size="sm" onClick={handleNewChat}>
                <Plus data-icon="inline-start" />
                New chat
              </Button>
            )}
          </div>
        </div>
      </header>

      <ChatMessageList
        messages={messages}
        isSending={isSending}
        onSelectPrompt={(prompt) => {
          void handleSend(prompt);
        }}
      />

      <div className="shrink-0 pb-4">
        <div className="mx-auto w-full max-w-3xl px-4 sm:px-6">
          {chatError && (
            <div
              role="alert"
              className="mb-3 flex items-start gap-2 rounded-xl border border-destructive/30 bg-destructive/10 px-3.5 py-2.5 text-xs text-destructive"
            >
              <AlertCircle className="mt-0.5 size-4 shrink-0" />
              <span className="break-words">{chatError}</span>
            </div>
          )}

          <ChatComposer
            isSending={isSending}
            onSend={(message) => {
              void handleSend(message);
            }}
          />
        </div>
      </div>
    </main>
  );
}

export default App;
