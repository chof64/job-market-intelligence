import { useEffect, useRef } from "react";
import { Loader2, Wrench } from "lucide-react";

import type { ChatResponse } from "@/api/chat";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";

export interface ChatTurn {
  id: string;
  role: "user" | "assistant";
  content: string;
  response?: ChatResponse;
}

interface ChatMessageListProps {
  messages: ChatTurn[];
  isSending: boolean;
  onSelectPrompt: (prompt: string) => void;
}

const STARTER_PROMPTS = [
  "What tools do you have available?",
  "What is the current UTC time?",
  "Convert $65/hour to annual and monthly salary",
];

export function ChatMessageList({
  messages,
  isSending,
  onSelectPrompt,
}: ChatMessageListProps) {
  const bottomRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const prefersReducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    bottomRef.current?.scrollIntoView({
      behavior: prefersReducedMotion ? "auto" : "smooth",
      block: "end",
    });
  }, [messages.length, isSending]);

  if (messages.length === 0 && !isSending) {
    return (
      <div className="flex flex-1 flex-col items-center justify-center px-4 py-8 text-center sm:px-6">
        <div className="w-full max-w-lg space-y-5">
          <div className="space-y-1.5">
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
                className="h-auto rounded-full px-3.5 py-2 text-xs font-normal whitespace-normal text-secondary-foreground/85 hover:text-secondary-foreground"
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
    <div className="flex-1 overflow-y-auto px-4 sm:px-6">
      <div className="mx-auto flex w-full max-w-3xl flex-col gap-6 pt-4 pb-8">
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

          const response = turn.response;
          return (
            <div key={turn.id} className="flex flex-col items-start gap-3">
              <div className="w-full space-y-3 text-[15px] text-foreground">
                {response && response.tools_used.length > 0 && (
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="inline-flex items-center gap-1 text-xs text-muted-foreground">
                      <Wrench className="size-3" aria-hidden="true" />
                      Tools:
                    </span>
                    {response.tools_used.map((toolName) => (
                      <Badge key={toolName} variant="secondary">
                        {toolName}
                      </Badge>
                    ))}
                  </div>
                )}

                <div className="leading-relaxed whitespace-pre-wrap break-words">
                  {turn.content}
                </div>

                {response && response.ui_blocks.length > 0 && (
                  <div className="space-y-3 pt-1">
                    {response.ui_blocks.map((block, blockIndex) => (
                      <Card
                        key={`${turn.id}-block-${blockIndex}`}
                        size="sm"
                        className="rounded-2xl border border-transparent bg-secondary/70 ring-0 forced-colors:border-[CanvasText]"
                      >
                        {block.title && (
                          <CardHeader>
                            <CardTitle>{block.title}</CardTitle>
                          </CardHeader>
                        )}
                        <CardContent>
                          <dl className="grid gap-2.5 sm:grid-cols-2">
                            {block.items.map((item, itemIndex) => (
                              <div
                                key={`${turn.id}-item-${blockIndex}-${itemIndex}`}
                                className="rounded-xl bg-background/80 px-3.5 py-2.5"
                              >
                                <dt className="text-xs text-muted-foreground">
                                  {item.label}
                                </dt>
                                <dd className="mt-0.5 text-sm font-medium text-foreground">
                                  {item.value}
                                </dd>
                              </div>
                            ))}
                          </dl>
                        </CardContent>
                      </Card>
                    ))}
                  </div>
                )}

                {response && (
                  <details className="pt-0.5 text-xs text-muted-foreground">
                    <summary className="cursor-pointer rounded-sm select-none transition-colors hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-foreground/50">
                      Inspect JSON
                    </summary>
                    <pre className="mt-2 max-h-60 overflow-x-auto rounded-xl bg-muted/60 p-3 font-mono text-[11px] leading-relaxed text-foreground">
                      {JSON.stringify(response, null, 2)}
                    </pre>
                  </details>
                )}
              </div>

              {isLatestAssistant && response && response.next_prompts.length > 0 && (
                <div className="flex flex-wrap gap-2 pt-0.5">
                  {response.next_prompts.map((prompt) => (
                    <Button
                      key={prompt}
                      type="button"
                      variant="secondary"
                      size="sm"
                      disabled={isSending}
                      onClick={() => onSelectPrompt(prompt)}
                      className="h-auto rounded-full px-3.5 py-1.5 text-xs font-normal whitespace-normal text-left text-secondary-foreground/85 hover:text-secondary-foreground"
                    >
                      {prompt}
                    </Button>
                  ))}
                </div>
              )}
            </div>
          );
        })}

        {isSending && (
          <div
            role="status"
            aria-live="polite"
            className="flex items-center gap-2 py-1 text-sm text-muted-foreground"
          >
            <Loader2 className="size-4 animate-spin" aria-hidden="true" />
            <span>Thinking…</span>
          </div>
        )}

        <div ref={bottomRef} />
      </div>
    </div>
  );
}
