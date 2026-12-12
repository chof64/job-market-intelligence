import { useId, useState } from "react";
import { SendHorizontal } from "lucide-react";

import { Button } from "@/components/ui/button";

interface ChatComposerProps {
  disabled: boolean;
  isSending: boolean;
  onSend: (message: string) => void;
}

export function ChatComposer({
  disabled,
  isSending,
  onSend,
}: ChatComposerProps) {
  const inputId = useId();
  const [draft, setDraft] = useState("");

  function submitDraft() {
    const trimmed = draft.trim();
    if (!trimmed || disabled || isSending) {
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
    <form onSubmit={handleSubmit} className="space-y-2 border-t bg-background pt-3">
      <div className="flex items-end gap-2">
        <label htmlFor={inputId} className="sr-only">
          Message
        </label>
        <textarea
          id={inputId}
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={handleKeyDown}
          placeholder="Ask a question or test a tool (Enter to send, Shift+Enter for newline)..."
          disabled={disabled || isSending}
          rows={1}
          className="chat-textarea-autosize flex-1 resize-none rounded-xl border border-input bg-background px-3.5 py-2.5 text-sm leading-relaxed outline-none placeholder:text-muted-foreground focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50 disabled:cursor-not-allowed disabled:opacity-50"
        />
        <Button
          type="submit"
          size="lg"
          disabled={disabled || isSending || !draft.trim()}
          className="shrink-0"
        >
          <SendHorizontal data-icon="inline-start" />
          {isSending ? "Sending" : "Send"}
        </Button>
      </div>
    </form>
  );
}
