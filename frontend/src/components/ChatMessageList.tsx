import { useCallback, useEffect, useRef } from "react";

import type { ChatResponse } from "@/api/chat";
import { AssistantBlocks, StreamingAssistantView } from "@/components/AssistantBlocks";
import { Button } from "@/components/ui/button";
import {
  extractStreamableOpenUI,
  isStreamViewEmpty,
  shouldHoldStreamingRender,
} from "@/lib/openui";

export interface ChatTurn {
  id: string;
  role: "user" | "assistant";
  content: string;
  response?: ChatResponse;
  streaming?: boolean;
  streamText?: string;
  streamMsg?: number;
  status?: string | null;
}

interface ChatMessageListProps {
  messages: ChatTurn[];
  isSending: boolean;
  onSelectPrompt: (prompt: string) => void;
}

const STARTER_PROMPTS = [
  "What job market questions can you answer?",
  "Convert $65/hour to annual and monthly salary",
  "How do I compare two salary offers?",
];

/** Distance from the bottom (px) within which autoscroll stays pinned. */
const SCROLL_STICK_THRESHOLD_PX = 48;

export function ChatMessageList({
  messages,
  isSending,
  onSelectPrompt,
}: ChatMessageListProps) {
  const scrollerRef = useRef<HTMLDivElement>(null);
  const bottomRef = useRef<HTMLDivElement>(null);
  // True while the user sits at the bottom; scrolling up pauses autoscroll so
  // token-by-token growth never yanks the viewport.
  const stickToBottomRef = useRef(true);
  const prevLengthRef = useRef(messages.length);
  const isStreaming = messages.some((turn) => turn.streaming);
  const streamedLength = messages.reduce((total, turn) => total + (turn.streamText?.length ?? 0), 0);

  const handleScrollerScroll = useCallback(() => {
    const scroller = scrollerRef.current;
    if (!scroller) {
      return;
    }
    stickToBottomRef.current =
      scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight <
      SCROLL_STICK_THRESHOLD_PX;
  }, []);

  useEffect(() => {
    // New turns always scroll into view; streaming growth only pins when the
    // user is already at the bottom. requestAnimationFrame coalesces the
    // per-token effect runs into one scroll per frame.
    const lengthChanged = prevLengthRef.current !== messages.length;
    prevLengthRef.current = messages.length;
    if (!lengthChanged && !stickToBottomRef.current) {
      return;
    }
    const frame = requestAnimationFrame(() => {
      const prefersReducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      bottomRef.current?.scrollIntoView({
        // Token-by-token growth scrolls instantly; queued smooth scrolls lag the stream.
        behavior: prefersReducedMotion || isStreaming ? "auto" : "smooth",
        block: "end",
      });
    });
    return () => cancelAnimationFrame(frame);
  }, [messages.length, isSending, isStreaming, streamedLength]);

  if (messages.length === 0 && !isSending) {
    return (
      <div className="chat-scroller flex min-h-0 flex-1 flex-col items-center overflow-y-auto px-4 py-8 text-center sm:px-6">
        <div className="my-auto w-full max-w-lg space-y-5">
          <div className="jmi-welcome-lead space-y-1.5">
            <h2 className="text-2xl font-medium tracking-tight">Hi! How can I help?</h2>
            <p className="text-sm text-muted-foreground">
              Ask about job openings, salaries, or career questions to get started.
            </p>
          </div>
          <div className="flex flex-wrap justify-center gap-2">
            {STARTER_PROMPTS.map((prompt) => (
              <Button
                key={prompt}
                type="button"
                variant="secondary"
                size="sm"
                disabled={isSending}
                onClick={() => onSelectPrompt(prompt)}
                className="jmi-welcome-chip h-auto rounded-full px-3.5 py-2 text-xs font-normal whitespace-normal text-secondary-foreground/85 hover:text-secondary-foreground"
              >
                {prompt}
              </Button>
            ))}
          </div>
        </div>
      </div>
    );
  }

  return (
    <div
      ref={scrollerRef}
      onScroll={handleScrollerScroll}
      className="chat-scroller min-h-0 flex-1 overflow-y-auto"
    >
      <div className="mx-auto flex w-full max-w-3xl flex-col gap-6 px-4 pt-4 pb-8 sm:px-6">
        {messages.map((turn, index) => {
          const isLatestAssistant =
            turn.role === "assistant" && index === messages.length - 1 && !isSending;

          if (turn.role === "user") {
            return (
              <div key={turn.id} className="flex justify-end">
                <div className="max-w-[80%] rounded-3xl border border-transparent bg-secondary px-4 py-2.5 text-[15px] leading-relaxed whitespace-pre-wrap break-words text-secondary-foreground sm:max-w-[75%] forced-colors:border-[CanvasText]">
                  {turn.content}
                </div>
              </div>
            );
          }

          if (turn.streaming) {
            // The view can lag the raw text (a bare `root =` prefix or an
            // unopened fence renders nothing yet); keep the status line until
            // something actually shows.
            const hasStreamedText = !isStreamViewEmpty(turn.streamText ?? "");
            const streamOpenUI = extractStreamableOpenUI(turn.streamText ?? "");
            // Structural components render as a skeleton until the turn
            // completes, so keep "Generating…" under it.
            const heldForStructure =
              streamOpenUI !== null &&
              streamOpenUI.trim() !== "" &&
              shouldHoldStreamingRender(streamOpenUI);
            const statusLine =
              turn.status?.trim() || (!hasStreamedText || heldForStructure ? "Generating…" : null);
            return (
              <div key={turn.id} className="flex flex-col items-start gap-3">
                {hasStreamedText && (
                  <div className="w-full min-w-0 text-[15px] text-foreground">
                    <StreamingAssistantView
                      key={turn.streamMsg ?? 0}
                      text={turn.streamText ?? ""}
                    />
                  </div>
                )}
                {statusLine && (
                  <div
                    role="status"
                    aria-live="polite"
                    className="jmi-enter flex items-center gap-2 py-1 text-sm text-muted-foreground"
                  >
                    <span
                      aria-hidden="true"
                      className="inline-flex items-center gap-1 motion-safe:animate-pulse"
                    >
                      <span className="size-1.5 rounded-full bg-current" />
                      <span className="size-1.5 rounded-full bg-current" />
                      <span className="size-1.5 rounded-full bg-current" />
                    </span>
                    <span>{statusLine}</span>
                  </div>
                )}
              </div>
            );
          }

          const response = turn.response;
          return (
            <div key={turn.id} className="flex flex-col items-start gap-3">
              <div className="jmi-enter jmi-enter-assistant w-full min-w-0 text-[15px] text-foreground">
                <AssistantBlocks
                  blocks={response?.blocks ?? []}
                  fallbackMessage={turn.content}
                  disabled={isSending}
                  onSelectPrompt={onSelectPrompt}
                />
              </div>

              {isLatestAssistant && response && response.next_prompts.length > 0 && (
                <div className="jmi-enter jmi-enter-prompts flex flex-wrap gap-2.5 pt-3">
                  {response.next_prompts.map((prompt) => (
                    <Button
                      key={prompt}
                      type="button"
                      variant="secondary"
                      size="default"
                      disabled={isSending}
                      onClick={() => onSelectPrompt(prompt)}
                      className="h-auto rounded-full px-4 py-2 text-sm font-normal whitespace-normal text-left text-secondary-foreground/85 hover:text-secondary-foreground"
                    >
                      {prompt}
                    </Button>
                  ))}
                </div>
              )}
            </div>
          );
        })}

        <div ref={bottomRef} />
      </div>
    </div>
  );
}
