import { useCallback, useEffect, useRef, useState } from "react";
import { ThemeProvider, useSystemThemeMode } from "@openuidev/react-ui";
import { AlertCircle, Loader2, Menu, PanelLeftClose, PanelLeftOpen, Plus } from "lucide-react";

import {
  fetchThreadHistory,
  resolveThreads,
  streamChatMessage,
  ThreadNotFoundError,
  type ChatThreadHistory,
} from "@/api/chat";
import { ChatComposer } from "@/components/ChatComposer";
import { ChatMessageList, type ChatTurn } from "@/components/ChatMessageList";
import { ChatSidebar } from "@/components/ChatSidebar";
import { Button } from "@/components/ui/button";
import { parseThreadRoute, threadPath, type ThreadRoute } from "@/lib/threadRoute";
import { openuiDarkTheme, openuiLightTheme } from "@/lib/openui";
import {
  applyResolvedSessions,
  deriveSessionTitle,
  loadSessions,
  removeSession,
  saveSession,
  type ChatSession,
} from "@/store/sessions";
import { loadSidebarCollapsed, saveSidebarCollapsed } from "@/store/sidebar";

type HistoryStatus = "ready" | "loading" | "not-found" | "invalid" | "error";

function historyToTurns(history: ChatThreadHistory): ChatTurn[] {
  return history.messages.map((message) =>
    message.role === "user"
      ? { id: `history-${message.seq}`, role: "user", content: message.content }
      : {
          id: `history-${message.seq}`,
          role: "assistant",
          content: message.content,
          response: {
            thread_id: history.thread_id,
            workflow: "general",
            status: "completed",
            message: message.content,
            blocks: message.blocks,
            next_prompts: message.next_prompts,
            tools_used: message.tools_used,
          },
        },
  );
}

export function App() {
  const [messages, setMessages] = useState<ChatTurn[]>([]);
  const [route, setRoute] = useState<ThreadRoute>(() => parseThreadRoute(window.location.pathname));
  const [historyStatus, setHistoryStatus] = useState<HistoryStatus>("ready");
  const [sessions, setSessions] = useState<ChatSession[]>([]);
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(loadSidebarCollapsed);
  const [isSending, setIsSending] = useState(false);
  const [chatError, setChatError] = useState<string | null>(null);
  const requestAbortRef = useRef<AbortController | null>(null);
  const lastCollapseAtRef = useRef(0);
  const loadedThreadIdRef = useRef<string | null>(null);
  const nextTurnIdRef = useRef(0);
  const messagesLengthRef = useRef(0);
  messagesLengthRef.current = messages.length;

  const navigate = useCallback((path: string, options?: { replace?: boolean }) => {
    if (options?.replace) {
      window.history.replaceState(null, "", path);
    } else if (window.location.pathname !== path) {
      window.history.pushState(null, "", path);
    }
    setRoute(parseThreadRoute(path));
  }, []);

  const abortInFlight = useCallback(() => {
    requestAbortRef.current?.abort();
    requestAbortRef.current = null;
    setIsSending(false);
  }, []);

  // Back/forward buttons re-resolve the URL into route state.
  useEffect(() => {
    const onPopState = () => {
      abortInFlight();
      setRoute(parseThreadRoute(window.location.pathname));
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, [abortInFlight]);

  // Hydrate sidebar titles from the server once; prune expired entries.
  // Only a 200 response prunes: failures keep the local list untouched.
  useEffect(() => {
    const local = loadSessions();
    setSessions(local);
    if (local.length === 0) {
      return;
    }
    const controller = new AbortController();
    const ids = local.map((session) => session.thread_id);
    resolveThreads(ids, controller.signal)
      .then((summaries) => {
        if (summaries === null) {
          return;
        }
        setSessions(applyResolvedSessions(ids, summaries));
      })
      .catch(() => {
        // Aborted or unreachable: local titles stay.
      });
    return () => controller.abort();
  }, []);

  // Load server history whenever the route points at a thread we don't show yet.
  useEffect(() => {
    if (route.kind === "invalid") {
      loadedThreadIdRef.current = null;
      setMessages([]);
      setChatError(null);
      setHistoryStatus("invalid");
      return;
    }
    if (route.kind === "new") {
      // A first send moves the URL to /chat/<id> via onStarted, so landing on
      // "new" always means an empty composer.
      if (loadedThreadIdRef.current !== null || messagesLengthRef.current > 0) {
        loadedThreadIdRef.current = null;
        setMessages([]);
        setChatError(null);
      }
      setHistoryStatus("ready");
      return;
    }
    if (route.threadId === loadedThreadIdRef.current) {
      return;
    }
    const controller = new AbortController();
    const threadId = route.threadId;
    loadedThreadIdRef.current = threadId;
    setMessages([]);
    setChatError(null);
    setHistoryStatus("loading");
    fetchThreadHistory(threadId, controller.signal)
      .then((history) => {
        if (loadedThreadIdRef.current !== threadId) {
          return;
        }
        setMessages(historyToTurns(history));
        setSessions(saveSession(history.thread_id, history.title));
        setHistoryStatus("ready");
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted) {
          return;
        }
        if (err instanceof ThreadNotFoundError) {
          setHistoryStatus("not-found");
          return;
        }
        loadedThreadIdRef.current = null;
        setHistoryStatus("error");
      });
    return () => controller.abort();
  }, [route]);

  useEffect(() => {
    return () => {
      requestAbortRef.current?.abort();
    };
  }, []);

  function handleNewChat() {
    abortInFlight();
    setSidebarOpen(false);
    navigate("/");
  }

  function handleSelectSession(threadId: string) {
    setSidebarOpen(false);
    if (
      route.kind === "thread" &&
      route.threadId.toLowerCase() === threadId.toLowerCase()
    ) {
      return;
    }
    abortInFlight();
    navigate(threadPath(threadId));
  }

  function handleRemoveSession(threadId: string) {
    setSessions(removeSession(threadId));
  }

  function handleToggleSidebar() {
    const next = !sidebarCollapsed;
    if (next) {
      lastCollapseAtRef.current = Date.now();
    }
    saveSidebarCollapsed(next);
    setSidebarCollapsed(next);
  }

  function handleSidebarEdgeEnter() {
    if (!sidebarCollapsed) {
      return;
    }
    // Ignore the edge strip briefly after a manual collapse so a pointer
    // already near the left edge doesn't instantly undo the toggle.
    if (Date.now() - lastCollapseAtRef.current < 400) {
      return;
    }
    saveSidebarCollapsed(false);
    setSidebarCollapsed(false);
  }

  function handleRetryHistory() {
    // Force the route effect to refetch by forgetting the loaded thread.
    loadedThreadIdRef.current = null;
    setRoute(parseThreadRoute(window.location.pathname));
  }

  const handleSend = useCallback(
    async (text: string) => {
      if (requestAbortRef.current !== null) {
        return;
      }

      const controller = new AbortController();
      requestAbortRef.current = controller;
      // Reuse the URL thread id when present (including a not-found one, which
      // the server recreates); otherwise the server mints a fresh UUIDv4.
      const sendThreadId = route.kind === "thread" ? route.threadId : null;
      const isFirstVisibleTurn = messagesLengthRef.current === 0;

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
      setHistoryStatus("ready");
      setMessages((prev) => [...prev, userTurn, streamingTurn]);

      try {
        const response = await streamChatMessage(
          { message: text, thread_id: sendThreadId },
          {
            onStarted: ({ thread_id }) => {
              if (controller.signal.aborted) {
                return;
              }
              loadedThreadIdRef.current = thread_id;
              // First turn moves / (or an invalid link) to the thread URL.
              if (route.kind !== "thread") {
                navigate(threadPath(thread_id), { replace: route.kind === "invalid" });
              }
              const existingTitle = sessions.find(
                (session) => session.thread_id.toLowerCase() === thread_id.toLowerCase(),
              )?.title;
              setSessions(
                saveSession(
                  thread_id,
                  isFirstVisibleTurn ? deriveSessionTitle(text) : (existingTitle ?? deriveSessionTitle(text)),
                ),
              );
            },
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
    [route, navigate, sessions],
  );

  const themeMode = useSystemThemeMode();
  const activeThreadId = route.kind === "thread" ? route.threadId : null;
  const canReset =
    messages.length > 0 || activeThreadId !== null || chatError !== null;

  return (
    <ThemeProvider
      mode={themeMode}
      lightTheme={openuiLightTheme}
      darkTheme={openuiDarkTheme}
    >
      <div className="flex h-dvh bg-background text-foreground">
        <ChatSidebar
          sessions={sessions}
          activeThreadId={activeThreadId}
          onSelect={handleSelectSession}
          onNewChat={handleNewChat}
          onRemove={handleRemoveSession}
          open={sidebarOpen}
          onClose={() => setSidebarOpen(false)}
          collapsed={sidebarCollapsed}
          onExpandRequest={handleSidebarEdgeEnter}
        />

        <div className="flex min-w-0 flex-1 flex-col">
          <header className="flex shrink-0 items-center justify-between gap-3 px-4 py-3.5 sm:px-6">
            <div className="flex min-w-0 items-center gap-2">
              <Button
                type="button"
                variant="ghost"
                size="icon"
                onClick={() => setSidebarOpen(true)}
                aria-label="Open recent chats"
                className="rounded-full text-muted-foreground hover:text-foreground md:hidden"
              >
                <Menu className="size-5" aria-hidden="true" />
              </Button>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                onClick={handleToggleSidebar}
                aria-label={sidebarCollapsed ? "Show sidebar" : "Hide sidebar"}
                aria-expanded={!sidebarCollapsed}
                title={sidebarCollapsed ? "Show sidebar" : "Hide sidebar"}
                className="hidden rounded-full text-muted-foreground hover:text-foreground md:inline-flex"
              >
                {sidebarCollapsed ? (
                  <PanelLeftOpen className="size-5" aria-hidden="true" />
                ) : (
                  <PanelLeftClose className="size-5" aria-hidden="true" />
                )}
              </Button>
              <h1 className="truncate text-base font-semibold tracking-tight sm:text-lg">
                Job Market Intelligence
              </h1>
            </div>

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
            {historyStatus === "loading" ? (
              <div
                role="status"
                aria-live="polite"
                className="flex min-h-0 flex-1 flex-col items-center justify-center gap-3 text-sm text-muted-foreground"
              >
                <Loader2 className="size-5 motion-safe:animate-spin" aria-hidden="true" />
                <span>Loading chat…</span>
              </div>
            ) : historyStatus === "not-found" ? (
              <div className="flex min-h-0 flex-1 flex-col items-center overflow-y-auto px-4 py-8 text-center sm:px-6">
                <div className="my-auto w-full max-w-md space-y-4">
                  <div className="space-y-1.5">
                    <h2 className="text-xl font-medium tracking-tight">
                      This chat couldn&apos;t be found
                    </h2>
                    <p className="text-sm text-muted-foreground">
                      The link may be wrong, or the chat expired after 7 days without
                      activity. Sending a message below restarts this thread fresh.
                    </p>
                  </div>
                  <Button type="button" variant="secondary" onClick={handleNewChat}>
                    <Plus data-icon="inline-start" aria-hidden="true" />
                    Start new chat
                  </Button>
                </div>
              </div>
            ) : historyStatus === "invalid" ? (
              <div className="flex min-h-0 flex-1 flex-col items-center overflow-y-auto px-4 py-8 text-center sm:px-6">
                <div className="my-auto w-full max-w-md space-y-4">
                  <div className="space-y-1.5">
                    <h2 className="text-xl font-medium tracking-tight">
                      That link isn&apos;t a valid chat
                    </h2>
                    <p className="text-sm text-muted-foreground">
                      Chat links look like /chat/&lt;id&gt;. Start a new chat to get a
                      shareable link.
                    </p>
                  </div>
                  <Button type="button" variant="secondary" onClick={handleNewChat}>
                    <Plus data-icon="inline-start" aria-hidden="true" />
                    Start new chat
                  </Button>
                </div>
              </div>
            ) : historyStatus === "error" ? (
              <div className="flex min-h-0 flex-1 flex-col items-center overflow-y-auto px-4 py-8 text-center sm:px-6">
                <div className="my-auto w-full max-w-md space-y-4">
                  <div className="space-y-1.5">
                    <h2 className="text-xl font-medium tracking-tight">
                      Couldn&apos;t load this chat
                    </h2>
                    <p className="text-sm text-muted-foreground">
                      Check your connection and try again.
                    </p>
                  </div>
                  <Button type="button" variant="secondary" onClick={handleRetryHistory}>
                    Try again
                  </Button>
                </div>
              </div>
            ) : (
              <ChatMessageList
                messages={messages}
                isSending={isSending}
                onSelectPrompt={(prompt) => {
                  void handleSend(prompt);
                }}
              />
            )}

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
                disabled={historyStatus === "loading"}
                onSend={(message) => {
                  void handleSend(message);
                }}
              />
            </div>
          </main>
        </div>
      </div>
    </ThemeProvider>
  );
}

export default App;
