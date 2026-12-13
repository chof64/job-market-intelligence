import { useCallback, useMemo } from "react";
import { Renderer, type ActionEvent } from "@openuidev/react-lang";
import { safeOpenUrl, TextContentWrapper } from "@openuidev/react-ui";

import type { ResponseBlock } from "@/api/chat";
import { canRenderOpenUI, openuiLibrary } from "@/lib/openui";

interface AssistantBlocksProps {
  blocks: ResponseBlock[];
  fallbackMessage: string;
  onSelectPrompt: (prompt: string) => void;
}

interface OpenUIBlockViewProps {
  code: string;
  showFallback: boolean;
  onSelectPrompt: (prompt: string) => void;
}

function OpenUIBlockView({ code, showFallback, onSelectPrompt }: OpenUIBlockViewProps) {
  const isValid = useMemo(() => canRenderOpenUI(code), [code]);

  const handleAction = useCallback(
    (event: ActionEvent) => {
      if (event.type === "continue_conversation") {
        const prompt = event.humanFriendlyMessage?.trim();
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
    [onSelectPrompt],
  );

  if (!isValid) {
    if (!showFallback) {
      return null;
    }
    return (
      <pre className="overflow-x-auto rounded-xl bg-muted/60 p-3 font-mono text-xs text-foreground">
        {code}
      </pre>
    );
  }

  return (
    <div className="w-full min-w-0">
      <Renderer
        library={openuiLibrary}
        response={code}
        isStreaming={false}
        onAction={handleAction}
      />
    </div>
  );
}

export function AssistantBlocks({
  blocks,
  fallbackMessage,
  onSelectPrompt,
}: AssistantBlocksProps) {
  const effectiveBlocks =
    blocks.length > 0 ? blocks : [{ type: "markdown" as const, content: fallbackMessage }];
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
            showFallback={!hasMarkdownBlock}
            onSelectPrompt={onSelectPrompt}
          />
        );
      })}
    </div>
  );
}
