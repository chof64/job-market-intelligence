import { useCallback, useEffect, useRef, useState } from "react";
import { ThemeProvider, useSystemThemeMode } from "@openuidev/react-ui";
import { AlertCircle, Plus } from "lucide-react";

import { sendChatMessage } from "@/api/chat";
import { ChatComposer } from "@/components/ChatComposer";
import { ChatMessageList, type ChatTurn } from "@/components/ChatMessageList";
import { Button } from "@/components/ui/button";
import { openuiDarkTheme, openuiLightTheme } from "@/lib/openui";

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

  const themeMode = useSystemThemeMode();
  const canReset = messages.length > 0 || threadId !== null || chatError !== null;

  return (
    <ThemeProvider
      mode={themeMode}
      lightTheme={openuiLightTheme}
      darkTheme={openuiDarkTheme}
    >
      <div className="flex h-dvh flex-col bg-background text-foreground">
        <header className="flex shrink-0 items-center justify-between gap-3 px-4 py-3.5 sm:px-6">
          <h1 className="text-base font-semibold tracking-tight sm:text-lg">
            Job Market Intelligence
          </h1>

          {canReset && (
            <div className="jmi-enter jmi-enter-pop inline-flex">
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={handleNewChat}
                className="rounded-full text-muted-foreground hover:text-foreground"
              >
                <Plus data-icon="inline-start" aria-hidden="true" />
                New chat
              </Button>
            </div>
          )}
        </header>

        <main className="flex min-h-0 flex-1 flex-col">
          <ChatMessageList
            messages={messages}
            isSending={isSending}
            onSelectPrompt={(prompt) => {
              void handleSend(prompt);
            }}
          />

          <div className="mx-auto w-full max-w-3xl shrink-0 space-y-2.5 px-4 pt-2 pb-4 sm:px-6 sm:pb-6">
            {chatError && (
              <div
                role="alert"
                className="jmi-enter jmi-enter-alert flex items-start gap-2 rounded-2xl border border-transparent bg-destructive/10 px-4 py-2.5 text-xs text-destructive forced-colors:border-[CanvasText]"
              >
                <AlertCircle className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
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
        </main>
      </div>
    </ThemeProvider>
  );
}

export default App;
