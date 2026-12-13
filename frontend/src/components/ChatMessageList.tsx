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
    bottomRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [messages.length, isSending]);

  if (messages.length === 0 && !isSending) {
    return (
      <div className="chat-scroller flex min-h-0 flex-1 flex-col items-center overflow-y-auto px-4 py-8 text-center sm:px-6">
        <div className="my-auto max-w-lg space-y-4">
          <div className="space-y-1.5">
            <h2 className="text-xl font-medium">Hi! How can I help?</h2>
            <p className="text-sm text-muted-foreground">
              Ask about job openings, salaries, or career questions to get started.
            </p>
          </div>
          <div className="flex flex-wrap justify-center gap-2">
            {STARTER_PROMPTS.map((prompt) => (
              <Button
                key={prompt}
                type="button"
                variant="outline"
                size="sm"
                disabled={isSending}
                onClick={() => onSelectPrompt(prompt)}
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
    <div className="chat-scroller min-h-0 flex-1 overflow-y-auto">
      <div className="mx-auto w-full max-w-3xl space-y-4 px-4 py-4 sm:px-6">
        {messages.map((turn, index) => {
          const isLatestAssistant =
            turn.role === "assistant" && index === messages.length - 1 && !isSending;

          if (turn.role === "user") {
            return (
              <div key={turn.id} className="flex justify-end">
                <div className="max-w-[85%] rounded-2xl bg-primary px-4 py-2.5 text-sm whitespace-pre-wrap break-words text-primary-foreground">
                  {turn.content}
                </div>
              </div>
            );
          }

          const response = turn.response;
          return (
            <div key={turn.id} className="flex flex-col items-start gap-2.5">
              <div className="w-full max-w-[92%] space-y-3 rounded-2xl border bg-card px-4 py-3 text-sm text-card-foreground shadow-xs">
                {response && response.tools_used.length > 0 && (
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="inline-flex items-center gap-1 text-xs text-muted-foreground">
                      <Wrench className="size-3" />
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
                  <div className="space-y-2 pt-1">
                    {response.ui_blocks.map((block, blockIndex) => (
                      <Card key={`${turn.id}-block-${blockIndex}`} size="sm">
                        {block.title && (
                          <CardHeader>
                            <CardTitle>{block.title}</CardTitle>
                          </CardHeader>
                        )}
                        <CardContent>
                          <dl className="grid gap-2 sm:grid-cols-2">
                            {block.items.map((item, itemIndex) => (
                              <div
                                key={`${turn.id}-item-${blockIndex}-${itemIndex}`}
                                className="rounded-lg bg-muted/50 px-3 py-2"
                              >
                                <dt className="text-xs text-muted-foreground">
                                  {item.label}
                                </dt>
                                <dd className="font-medium">{item.value}</dd>
                              </div>
                            ))}
                          </dl>
                        </CardContent>
                      </Card>
                    ))}
                  </div>
                )}

                {response && (
                  <details className="pt-1 text-xs text-muted-foreground">
                    <summary className="cursor-pointer select-none hover:text-foreground">
                      Inspect JSON
                    </summary>
                    <pre className="mt-2 max-h-60 overflow-x-auto rounded-lg bg-muted/60 p-2.5 font-mono text-[11px] leading-relaxed text-foreground">
                      {JSON.stringify(response, null, 2)}
                    </pre>
                  </details>
                )}
              </div>

              {isLatestAssistant && response && response.next_prompts.length > 0 && (
                <div className="flex flex-wrap gap-1.5 pl-1">
                  {response.next_prompts.map((prompt) => (
                    <Button
                      key={prompt}
                      type="button"
                      variant="outline"
                      size="xs"
                      disabled={isSending}
                      onClick={() => onSelectPrompt(prompt)}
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
          <div role="status" aria-live="polite" className="flex justify-start">
            <div className="inline-flex items-center gap-2 rounded-2xl border bg-muted/40 px-4 py-2.5 text-sm text-muted-foreground">
              <Loader2 className="size-4 animate-spin" />
              <span>Thinking...</span>
            </div>
          </div>
        )}

        <div ref={bottomRef} />
      </div>
    </div>
  );
}
