import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Renderer, type ActionEvent, type OpenUIError } from "@openuidev/react-lang";
import { safeOpenUrl, TextContentWrapper } from "@openuidev/react-ui";

import type { ResponseBlock } from "@/api/chat";
import {
  canRenderOpenUI,
  extractStreamableOpenUI,
  formatOpenUIActionPrompt,
  normalizeOpenUICode,
  openuiChatLibrary,
  shouldHoldStreamingRender,
  stripNextPromptsFence,
} from "@/lib/openui";

interface AssistantBlocksProps {
  blocks: ResponseBlock[];
  fallbackMessage: string;
  disabled?: boolean;
  onSelectPrompt: (prompt: string) => void;
}

interface OpenUIBlockViewProps {
  code: string;
  fallbackMessage: string;
  showFallback: boolean;
  disabled?: boolean;
  onSelectPrompt: (prompt: string) => void;
}

const RAW_OPENUI_ROOT_RE = /^\s*root\s*=\s*(?:Card|Stack)\s*\(/m;

function OpenUIBlockView({
  code,
  fallbackMessage,
  showFallback,
  disabled = false,
  onSelectPrompt,
}: OpenUIBlockViewProps) {
  const normalizedCode = useMemo(() => normalizeOpenUICode(code), [code]);
  const isValid = useMemo(() => canRenderOpenUI(normalizedCode), [normalizedCode]);

  const handleAction = useCallback(
    (event: ActionEvent) => {
      if (event.type === "continue_conversation") {
        // Backstop: the Renderer already disables buttons/inputs/cards while
        // isStreaming, but never let a stray tap hit the dropped-send branch.
        if (disabled) {
          return;
        }
        const prompt = formatOpenUIActionPrompt(event);
        if (prompt) {
          onSelectPrompt(prompt);
        }
        return;
      }

      if (event.type === "open_url") {
        const url = event.params?.url;
        if (typeof url === "string" && url.trim()) {
          safeOpenUrl(url);
        }
      }
    },
    [disabled, onSelectPrompt],
  );

  const handleError = useCallback((errors: OpenUIError[]) => {
    if (import.meta.env.DEV && errors.length > 0) {
      console.warn("[OpenUI]", errors);
    }
  }, []);

  if (!isValid) {
    if (showFallback) {
      const trimmedFallback = fallbackMessage.trim();
      if (trimmedFallback && !RAW_OPENUI_ROOT_RE.test(trimmedFallback)) {
        return (
          <div className="w-full min-w-0">
            <TextContentWrapper textMarkdown={trimmedFallback} variant="clear" />
          </div>
        );
      }
    }

    return (
      <p className="text-sm text-muted-foreground">
        Unable to display the visual layout for this response. Please try asking again.
      </p>
    );
  }

  return (
    <div className="w-full min-w-0">
      <Renderer
        library={openuiChatLibrary}
        response={normalizedCode}
        // Reuse the library's streaming lock for in-flight turns: while true,
        // buttons render disabled and card/form interactions are ignored, so a
        // tap can never silently hit App's dropped-send branch.
        isStreaming={disabled}
        onAction={handleAction}
        onError={handleError}
      />
    </div>
  );
}

/** Max progressive re-render rate while streaming so components rebuild ~3x/sec, not per token. */
const STREAM_RENDER_THROTTLE_MS = 300;

function useThrottledValue(value: string): string {
  const [throttled, setThrottled] = useState(value);
  const latestRef = useRef(value);

  useEffect(() => {
    latestRef.current = value;
  }, [value]);

  useEffect(() => {
    const timer = setInterval(() => {
      const latest = latestRef.current;
      setThrottled((prev) => (prev === latest ? prev : latest));
    }, STREAM_RENDER_THROTTLE_MS);
    return () => clearInterval(timer);
  }, []);

  return throttled;
}

function StreamingSkeleton() {
  return (
    <div role="status" aria-label="Generating visual layout" className="w-full min-w-0">
      <div aria-hidden="true" className="min-h-56 w-full space-y-3 motion-safe:animate-pulse">
        <div className="h-5 w-2/5 rounded-md bg-muted" />
        <div className="h-4 w-full rounded-md bg-muted" />
        <div className="h-4 w-11/12 rounded-md bg-muted" />
        <div className="grid grid-cols-2 gap-3 pt-2">
          <div className="h-20 rounded-xl bg-muted" />
          <div className="h-20 rounded-xl bg-muted" />
        </div>
      </div>
    </div>
  );
}

export function StreamingAssistantView({ text }: { text: string }) {
  // Throttle progressive re-parses: components rebuild a few times per
  // second instead of on every token. The completed turn always renders the
  // final program, so nothing lags permanently.
  const throttledText = useThrottledValue(text);
  const openuiCode = useMemo(() => extractStreamableOpenUI(throttledText), [throttledText]);
  const markdown = useMemo(() => stripNextPromptsFence(throttledText).trim(), [throttledText]);

  // Freeze the last stable partial render so holding structural components
  // never flips already-shown content away mid-stream. Seed from the mount
  // frame: without this the first shown layout is never saved, so the first
  // hold would still flash it away.
  const [frozenCode, setFrozenCode] = useState<string | null>(() =>
    openuiCode !== null && openuiCode.trim() !== "" && !shouldHoldStreamingRender(openuiCode)
      ? openuiCode
      : null,
  );
  const [prevCode, setPrevCode] = useState(openuiCode);
  if (openuiCode !== prevCode) {
    setPrevCode(openuiCode);
    if (openuiCode !== null && openuiCode.trim() !== "" && !shouldHoldStreamingRender(openuiCode)) {
      setFrozenCode(openuiCode);
    }
  }

  // OpenUI output streams as raw program code: feed the partial program to
  // the Renderer (built for progressive parsing) instead of the validity
  // gate, which only accepts complete programs.
  if (openuiCode !== null) {
    if (!openuiCode.trim()) {
      return null;
    }
    // Tabs, grids, and tables reshape on every partial parse (unresolved
    // references are dropped), so hold them as a skeleton until the turn
    // completes instead of showing the dance. The frozen frame is a static
    // string, so it cannot dance.
    if (shouldHoldStreamingRender(openuiCode)) {
      return (
        <div className="w-full min-w-0 space-y-4">
          {frozenCode !== null && (
            <div className="w-full min-w-0">
              <Renderer
                library={openuiChatLibrary}
                response={normalizeOpenUICode(frozenCode)}
                isStreaming
              />
            </div>
          )}
          <StreamingSkeleton />
        </div>
      );
    }
    return (
      <div className="w-full min-w-0">
        <Renderer
          library={openuiChatLibrary}
          response={normalizeOpenUICode(openuiCode)}
          isStreaming
        />
      </div>
    );
  }

  if (!markdown) {
    return null;
  }
  return (
    <div className="w-full min-w-0">
      <TextContentWrapper textMarkdown={markdown} variant="clear" />
    </div>
  );
}

export function AssistantBlocks({
  blocks,
  fallbackMessage,
  disabled = false,
  onSelectPrompt,
}: AssistantBlocksProps) {
  const effectiveBlocks =
    blocks.length > 0
      ? blocks
      : [{ type: "markdown" as const, content: fallbackMessage || "Unable to display this response." }];
  const hasMarkdownBlock = effectiveBlocks.some((block) => block.type === "markdown");

  return (
    <div className="w-full min-w-0 space-y-4">
      {effectiveBlocks.map((block, index) => {
        if (block.type === "markdown") {
          return (
            <div key={`md-${index}`} className="w-full min-w-0">
              <TextContentWrapper textMarkdown={block.content} variant="clear" />
            </div>
          );
        }

        return (
          <OpenUIBlockView
            key={`openui-${index}`}
            code={block.content}
            fallbackMessage={fallbackMessage}
            showFallback={!hasMarkdownBlock}
            disabled={disabled}
            onSelectPrompt={onSelectPrompt}
          />
        );
      })}
    </div>
  );
}
