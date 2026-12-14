import { useCallback, useEffect, useRef, useState } from "react";
import { ThemeProvider, useSystemThemeMode } from "@openuidev/react-ui";
import { AlertCircle, Plus } from "lucide-react";

import { streamChatMessage } from "@/api/chat";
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
      const assistantTurnId = `turn-${++nextTurnIdRef.current}`;
      const streamingTurn: ChatTurn = {
        id: assistantTurnId,
        role: "assistant",
        content: "",
        streaming: true,
        streamText: "",
        streamMsg: 0,
        status: null,
      };

      setChatError(null);
      setIsSending(true);
      setMessages((prev) => [...prev, userTurn, streamingTurn]);

      try {
        const response = await streamChatMessage(
          { message: text, thread_id: threadId },
          {
            onToken: ({ text: delta, msg }) => {
              if (controller.signal.aborted) {
                return;
              }
              setMessages((prev) =>
                prev.map((turn) => {
                  if (turn.id !== assistantTurnId) {
                    return turn;
                  }
                  // A new message index replaces earlier streamed text (for
                  // example a tool-call preamble giving way to the answer).
                  if (msg !== (turn.streamMsg ?? 0)) {
                    return { ...turn, streamText: delta, streamMsg: msg };
                  }
                  return { ...turn, streamText: (turn.streamText ?? "") + delta };
                }),
              );
            },
            onStatus: (status) => {
              if (controller.signal.aborted) {
                return;
              }
              setMessages((prev) =>
                prev.map((turn) =>
                  turn.id === assistantTurnId ? { ...turn, status: status.message } : turn,
                ),
              );
            },
          },
          controller.signal,
        );
        if (controller.signal.aborted) {
          return;
        }
        setThreadId(response.thread_id);
        const assistantTurn: ChatTurn = {
          id: assistantTurnId,
          role: "assistant",
          content: response.message,
          response,
        };
        setMessages((prev) => prev.map((turn) => (turn.id === assistantTurnId ? assistantTurn : turn)));
      } catch (err: unknown) {
        if (controller.signal.aborted) {
          return;
        }
        setMessages((prev) => prev.filter((turn) => turn.id !== assistantTurnId));
        // Safe to display: streamChatMessage only throws generic, user-safe
        // messages; server detail never reaches this point verbatim.
        const message =
          err instanceof Error ? err.message : "Failed to get a response from the chat agent.";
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
