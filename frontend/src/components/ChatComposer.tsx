import { useId, useState } from "react";
import { ArrowUp, Loader2 } from "lucide-react";

import { Button } from "@/components/ui/button";

interface ChatComposerProps {
  isSending: boolean;
  disabled?: boolean;
  onSend: (message: string) => void;
}

export function ChatComposer({ isSending, disabled = false, onSend }: ChatComposerProps) {
  const inputId = useId();
  const [draft, setDraft] = useState("");
  const locked = isSending || disabled;

  function submitDraft() {
    const trimmed = draft.trim();
    if (!trimmed || locked) {
      return;
    }
    setDraft("");
    onSend(trimmed);
  }

  function handleSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    submitDraft();
  }

  function handleKeyDown(event: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      if (event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) {
        return;
      }
      event.currentTarget.form?.requestSubmit();
    }
  }

  return (
    <form onSubmit={handleSubmit}>
      <div className="flex items-end gap-2">
        <label htmlFor={inputId} className="sr-only">
          Message
        </label>
        <textarea
          id={inputId}
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={handleKeyDown}
          placeholder="Ask about roles, salaries, or skills..."
          disabled={locked}
          rows={1}
          maxLength={8000}
          className="chat-textarea-autosize min-w-0 flex-1 resize-none rounded-3xl border border-border/60 bg-muted/80 px-4 py-[9px] text-base leading-6 text-foreground outline-none transition-[background-color,border-color] duration-150 placeholder:text-muted-foreground hover:bg-muted focus-visible:border-border focus-visible:bg-muted focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-foreground/50 disabled:cursor-not-allowed disabled:opacity-50 sm:text-sm forced-colors:border-[CanvasText]"
        />
        <Button
          type="submit"
          size="icon"
          disabled={locked || !draft.trim()}
          aria-label={isSending ? "Sending message" : "Send message"}
          className="size-11 shrink-0 rounded-full [--btn-press-scale:0.95] disabled:bg-muted disabled:text-muted-foreground disabled:opacity-70"
        >
          {isSending ? (
            <Loader2 className="size-4 motion-safe:animate-spin" aria-hidden="true" />
          ) : (
            <ArrowUp className="size-4" aria-hidden="true" />
          )}
        </Button>
      </div>
    </form>
  );
}
