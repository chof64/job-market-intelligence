import { useCallback, useEffect, useRef, useState } from "react";
import { AlertCircle, RefreshCw, Trash2 } from "lucide-react";

import {
  fetchChatStatus,
  sendChatMessage,
  type ChatStatusResponse,
} from "@/api/chat";
import { API_BASE_URL, fetchHealth, type HealthResponse } from "@/api/health";
import { ChatComposer } from "@/components/ChatComposer";
import { ChatMessageList, type ChatTurn } from "@/components/ChatMessageList";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardAction,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";

type BackendState =
  | { kind: "loading" }
  | { kind: "connected"; health: HealthResponse; chatStatus: ChatStatusResponse }
  | { kind: "offline"; error: string };

export function App() {
  if (!API_BASE_URL) {
    return <UnconfiguredView />;
  }

  return <ChatWorkspace />;
}

function UnconfiguredView() {
  return (
    <main className="mx-auto flex min-h-dvh max-w-3xl flex-col justify-center gap-6 px-6 py-12">
      <header className="space-y-3">
        <Badge variant="secondary">v0.1 Test Release</Badge>
        <h1 className="text-3xl font-semibold tracking-tight sm:text-4xl">
          Job Market Intelligence
        </h1>
        <p className="text-base leading-relaxed text-muted-foreground">
          General chat agent for verifying the LangGraph workflow, OpenAI-compatible LLM
          provider, and temporary test tools.
        </p>
      </header>

      <Card>
        <CardHeader>
          <CardTitle>Backend API URL Not Configured</CardTitle>
          <CardDescription>
            Set <code>VITE_API_BASE_URL</code> to connect to the FastAPI backend
          </CardDescription>
          <CardAction>
            <Badge variant="outline">Not configured</Badge>
          </CardAction>
        </CardHeader>

        <CardContent className="space-y-2 text-sm">
          <p className="font-medium">No backend API URL configured.</p>
          <p className="text-xs text-muted-foreground">
            Set <code>VITE_API_BASE_URL</code> in <code>frontend/.env</code> (for example{" "}
            <code>http://127.0.0.1:8000</code>, <code>https://api.example.com</code>, or{" "}
            <code>https://example.com/api</code>).
          </p>
        </CardContent>
      </Card>
    </main>
  );
}

function ChatWorkspace() {
  const [backendState, setBackendState] = useState<BackendState>({ kind: "loading" });
  const [refreshCount, setRefreshCount] = useState(0);
  const [messages, setMessages] = useState<ChatTurn[]>([]);
  const [threadId, setThreadId] = useState<string | null>(null);
  const [isSending, setIsSending] = useState(false);
  const [chatError, setChatError] = useState<string | null>(null);
  const requestAbortRef = useRef<AbortController | null>(null);
  const nextTurnIdRef = useRef(0);

  useEffect(() => {
    const controller = new AbortController();

    Promise.all([fetchHealth(controller.signal), fetchChatStatus(controller.signal)])
      .then(([health, chatStatus]) => {
        if (!controller.signal.aborted) {
          setBackendState({ kind: "connected", health, chatStatus });
        }
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted) {
          return;
        }
        const message =
          err instanceof DOMException && err.name === "TimeoutError"
            ? "Request timed out after 5s"
            : err instanceof Error
              ? err.message
              : "Unable to reach the FastAPI backend.";
        setBackendState({ kind: "offline", error: message });
      });

    return () => {
      controller.abort();
    };
  }, [refreshCount]);

  useEffect(() => {
    return () => {
      requestAbortRef.current?.abort();
    };
  }, []);

  function handleRefreshStatus() {
    setBackendState({ kind: "loading" });
    setRefreshCount((count) => count + 1);
  }

  function handleClearChat() {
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

  const backendBadge =
    backendState.kind === "connected"
      ? backendState.health.status === "ok"
        ? {
            variant: "default" as const,
            label: "Backend connected",
            title: `${backendState.health.service} (${backendState.health.status}): ${backendState.health.message}`,
          }
        : {
            variant: "destructive" as const,
            label: `Backend ${backendState.health.status}`,
            title: `${backendState.health.service}: ${backendState.health.message}`,
          }
      : backendState.kind === "loading"
        ? {
            variant: "secondary" as const,
            label: "Checking backend",
            title: "Checking /health and /chat/status",
          }
        : {
            variant: "destructive" as const,
            label: "Backend offline",
            title: backendState.error,
          };

  const llmBadge =
    backendState.kind !== "connected"
      ? null
      : backendState.chatStatus.llm_configured
        ? {
            variant: "secondary" as const,
            label: `${backendState.chatStatus.model} (${backendState.chatStatus.base_url_host})`,
          }
        : {
            variant: "destructive" as const,
            label: "LLM_API_KEY not set",
          };

  const canClear = messages.length > 0 || threadId !== null || chatError !== null;

  return (
    <main className="mx-auto flex h-dvh max-w-3xl flex-col px-4 py-4 sm:px-6">
      <header className="flex flex-wrap items-center justify-between gap-3 border-b pb-3">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <h1 className="text-lg font-semibold tracking-tight sm:text-xl">
              Job Market Intelligence
            </h1>
            <Badge variant="outline">General Agent v0.1</Badge>
          </div>
          <div className="flex flex-wrap items-center gap-1.5">
            <Badge variant={backendBadge.variant} title={backendBadge.title}>
              {backendBadge.label}
            </Badge>
            {llmBadge && <Badge variant={llmBadge.variant}>{llmBadge.label}</Badge>}
            {threadId && (
              <Badge variant="outline" className="font-mono">
                thread:{threadId.slice(0, 8)}
              </Badge>
            )}
          </div>
        </div>

        <div className="flex items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={backendState.kind === "loading"}
            onClick={handleRefreshStatus}
          >
            <RefreshCw
              className={backendState.kind === "loading" ? "animate-spin" : undefined}
              data-icon="inline-start"
            />
            Refresh
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={!canClear}
            onClick={handleClearChat}
          >
            <Trash2 data-icon="inline-start" />
            Clear chat
          </Button>
        </div>
      </header>

      {backendState.kind === "offline" && (
        <div
          role="status"
          className="mt-3 flex items-start gap-2 rounded-xl border border-destructive/30 bg-destructive/10 px-3.5 py-2.5 text-xs text-destructive"
        >
          <AlertCircle className="mt-0.5 size-4 shrink-0" />
          <div className="space-y-0.5">
            <p className="font-medium">Backend unreachable ({backendState.error})</p>
            <p className="text-muted-foreground">
              Start FastAPI locally with <code>uv run uvicorn api.main:app --reload</code>{" "}
              inside <code>backend/</code>.
            </p>
          </div>
        </div>
      )}

      {backendState.kind === "connected" && !backendState.chatStatus.llm_configured && (
        <div
          role="status"
          className="mt-3 flex items-start gap-2 rounded-xl border border-destructive/30 bg-destructive/10 px-3.5 py-2.5 text-xs text-destructive"
        >
          <AlertCircle className="mt-0.5 size-4 shrink-0" />
          <div className="space-y-0.5">
            <p className="font-medium">LLM provider key is not configured.</p>
            <p className="text-muted-foreground">
              Set <code>LLM_API_KEY</code> (and optional <code>LLM_BASE_URL</code>,{" "}
              <code>LLM_MODEL</code>) in <code>backend/.env</code> and restart the API.
            </p>
          </div>
        </div>
      )}

      <ChatMessageList
        messages={messages}
        isSending={isSending}
        onSelectPrompt={(prompt) => {
          void handleSend(prompt);
        }}
      />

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
    </main>
  );
}

export default App;
