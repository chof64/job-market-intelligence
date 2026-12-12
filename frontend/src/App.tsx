import { useEffect, useState } from "react";
import { RefreshCw } from "lucide-react";

import { API_BASE_URL, fetchHealth, type HealthResponse } from "@/api/health";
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

type HealthState =
  | { kind: "unconfigured" }
  | { kind: "loading" }
  | { kind: "connected"; data: HealthResponse }
  | { kind: "offline"; error: string };

export function App() {
  const [state, setState] = useState<HealthState>(() =>
    API_BASE_URL ? { kind: "loading" } : { kind: "unconfigured" }
  );
  const [refreshCount, setRefreshCount] = useState(0);

  useEffect(() => {
    if (!API_BASE_URL) {
      return;
    }

    const controller = new AbortController();

    fetchHealth(controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) {
          setState({ kind: "connected", data });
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
        setState({ kind: "offline", error: message });
      });

    return () => {
      controller.abort();
    };
  }, [refreshCount]);

  function handleRefresh() {
    if (!API_BASE_URL) {
      return;
    }
    setState({ kind: "loading" });
    setRefreshCount((count) => count + 1);
  }

  const badgeConfig =
    state.kind === "connected"
      ? { variant: "default" as const, label: "Connected" }
      : state.kind === "loading"
        ? { variant: "secondary" as const, label: "Checking" }
        : state.kind === "unconfigured"
          ? { variant: "outline" as const, label: "Not configured" }
          : { variant: "destructive" as const, label: "Offline" };

  return (
    <main className="mx-auto flex min-h-screen max-w-3xl flex-col justify-center gap-6 px-6 py-12">
      <header className="space-y-3">
        <Badge variant="secondary">Boilerplate Ready</Badge>
        <h1 className="text-3xl font-semibold tracking-tight sm:text-4xl">
          Job Market Intelligence
        </h1>
        <p className="text-base leading-relaxed text-muted-foreground">
          Evidence-backed market intelligence powered by LangGraph and adaptive OpenUI
          interfaces—turning real job postings into clear demand, compensation, and skill
          benchmarks.
        </p>
      </header>

      <Card>
        <CardHeader>
          <CardTitle>Backend API Status</CardTitle>
          <CardDescription>
            {API_BASE_URL ? (
              <>
                Live health check against FastAPI at{" "}
                <code>{`${API_BASE_URL}/health`}</code>
              </>
            ) : (
              <>
                Set <code>VITE_API_BASE_URL</code> to connect to the FastAPI backend
              </>
            )}
          </CardDescription>
          <CardAction>
            <Badge variant={badgeConfig.variant}>{badgeConfig.label}</Badge>
          </CardAction>
        </CardHeader>

        <CardContent className="space-y-4">
          <div
            aria-live="polite"
            className="rounded-lg border bg-muted/40 p-4 text-sm"
          >
            {state.kind === "unconfigured" && (
              <div className="space-y-1">
                <p className="font-medium">No backend API URL configured.</p>
                <p className="text-xs text-muted-foreground">
                  Set <code>VITE_API_BASE_URL</code> to your backend base URL (for example{" "}
                  <code>http://127.0.0.1:8000</code>,{" "}
                  <code>https://api.example.com</code>, or{" "}
                  <code>https://example.com/api</code>).
                </p>
              </div>
            )}

            {state.kind === "loading" && (
              <p className="text-muted-foreground">Checking FastAPI backend...</p>
            )}

            {state.kind === "connected" && (
              <dl className="grid gap-2 sm:grid-cols-3">
                <div>
                  <dt className="text-xs text-muted-foreground">Message</dt>
                  <dd className="font-medium">{state.data.message}</dd>
                </div>
                <div>
                  <dt className="text-xs text-muted-foreground">Service</dt>
                  <dd className="font-mono text-xs">{state.data.service}</dd>
                </div>
                <div>
                  <dt className="text-xs text-muted-foreground">Status</dt>
                  <dd className="font-mono text-xs">{state.data.status}</dd>
                </div>
              </dl>
            )}

            {state.kind === "offline" && (
              <div className="space-y-1">
                <p className="font-medium text-destructive">
                  Backend unreachable ({state.error})
                </p>
                <p className="text-xs text-muted-foreground">
                  Start FastAPI locally with{" "}
                  <code>uv run uvicorn api.main:app --reload</code> inside{" "}
                  <code>backend/</code>.
                </p>
              </div>
            )}
          </div>

          {API_BASE_URL && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={state.kind === "loading"}
              onClick={handleRefresh}
            >
              <RefreshCw
                className={state.kind === "loading" ? "animate-spin" : undefined}
                data-icon="inline-start"
              />
              Refresh status
            </Button>
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Next Up</CardTitle>
          <CardDescription>
            Planned building blocks for the chat-first intelligence workspace
          </CardDescription>
        </CardHeader>
        <CardContent>
          <ul className="list-disc space-y-1.5 pl-5 text-sm text-muted-foreground">
            <li>PostgreSQL job-posting ingestion and normalization pipeline</li>
            <li>LangGraph market-intelligence and open-ended conversational workflows</li>
            <li>OpenUI visual market briefs, HITL clarification prompts, and prompt chips</li>
          </ul>
        </CardContent>
      </Card>
    </main>
  );
}

export default App;
