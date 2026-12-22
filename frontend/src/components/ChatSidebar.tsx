import { MessageSquareText, Plus, X } from "lucide-react";

import type { ChatSession } from "@/store/sessions";
import { Button } from "@/components/ui/button";

interface ChatSidebarProps {
  sessions: ChatSession[];
  activeThreadId: string | null;
  onSelect: (threadId: string) => void;
  onNewChat: () => void;
  onRemove: (threadId: string) => void;
  open: boolean;
  onClose: () => void;
  collapsed: boolean;
  onExpandRequest: () => void;
}

function formatRelativeTime(iso: string): string {
  const elapsed = Date.now() - Date.parse(iso);
  if (Number.isNaN(elapsed) || elapsed < 0) {
    return "just now";
  }
  const minutes = Math.floor(elapsed / 60_000);
  if (minutes < 1) {
    return "just now";
  }
  if (minutes < 60) {
    return `${minutes}m ago`;
  }
  const hours = Math.floor(minutes / 60);
  if (hours < 24) {
    return `${hours}h ago`;
  }
  const days = Math.floor(hours / 24);
  if (days < 7) {
    return `${days}d ago`;
  }
  return new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

function SidebarContent({
  sessions,
  activeThreadId,
  onSelect,
  onNewChat,
  onRemove,
}: Omit<ChatSidebarProps, "open" | "onClose" | "collapsed" | "onExpandRequest">) {
  return (
    <div className="flex h-full flex-col gap-1 p-3">
      <Button
        type="button"
        variant="outline"
        size="sm"
        onClick={onNewChat}
        className="w-full justify-start gap-2 rounded-xl"
      >
        <Plus className="size-4" aria-hidden="true" />
        New chat
      </Button>

      <p className="px-2 pt-3 pb-1 text-[11px] font-medium tracking-wide text-muted-foreground uppercase">
        Recent on this device
      </p>

      <nav aria-label="Recent chats" className="min-h-0 flex-1 overflow-y-auto">
        {sessions.length === 0 ? (
          <p className="px-2 py-3 text-xs text-muted-foreground">
            No chats yet. Your recent chats will appear here.
          </p>
        ) : (
          <ul className="flex flex-col gap-0.5">
            {sessions.map((session) => {
              const isActive =
                activeThreadId !== null &&
                session.thread_id.toLowerCase() === activeThreadId.toLowerCase();
              return (
                <li key={session.thread_id} className="group relative">
                  <button
                    type="button"
                    onClick={() => onSelect(session.thread_id)}
                    aria-current={isActive ? "true" : undefined}
                    className={`flex w-full items-center gap-2 rounded-xl px-2.5 py-2 text-left text-sm transition-colors ${
                      isActive
                        ? "bg-secondary text-secondary-foreground"
                        : "text-muted-foreground hover:bg-secondary/60 hover:text-foreground"
                    }`}
                  >
                    <MessageSquareText
                      className="size-4 shrink-0 opacity-70"
                      aria-hidden="true"
                    />
                    <span className="min-w-0 flex-1 pr-8 md:pr-0 md:group-hover:pr-8 md:group-focus-within:pr-8">
                      <span className="block truncate font-normal">{session.title}</span>
                      <span className="block text-[11px] opacity-70">
                        {formatRelativeTime(session.last_visited_at)}
                      </span>
                    </span>
                  </button>
                  <button
                    type="button"
                    onClick={() => onRemove(session.thread_id)}
                    aria-label={`Remove "${session.title}" from this device`}
                    title="Remove from this device"
                    className="absolute top-1/2 right-1.5 flex size-7 -translate-y-1/2 items-center justify-center rounded-lg text-muted-foreground hover:bg-background hover:text-foreground md:hidden md:group-hover:flex md:group-focus-within:flex"
                  >
                    <X className="size-3.5" aria-hidden="true" />
                  </button>
                </li>
              );
            })}
          </ul>
        )}
      </nav>

      <p className="px-2 pt-2 text-[11px] leading-relaxed text-muted-foreground">
        Anyone with a chat link can open it. Chats expire after 7 days without activity.
      </p>
    </div>
  );
}

export function ChatSidebar(props: ChatSidebarProps) {
  const { open, onClose, collapsed, onExpandRequest, ...contentProps } = props;
  return (
    <>
      {/* Desktop sidebar, or a hover strip at the left edge while collapsed. */}
      {collapsed ? (
        <div
          aria-hidden="true"
          title="Show sidebar"
          onMouseEnter={onExpandRequest}
          className="fixed inset-y-0 left-0 z-30 hidden w-3 md:block"
        />
      ) : (
        <aside className="hidden w-64 shrink-0 border-r border-border/60 md:block">
          <SidebarContent {...contentProps} />
        </aside>
      )}

      {/* Mobile drawer */}
      {open && (
        <div className="fixed inset-0 z-40 md:hidden" role="dialog" aria-modal="true" aria-label="Recent chats">
          <div
            className="absolute inset-0 bg-background/60 backdrop-blur-[2px]"
            onClick={onClose}
            aria-hidden="true"
          />
          <aside className="absolute inset-y-0 left-0 w-72 border-r border-border/60 bg-background shadow-xl">
            <SidebarContent {...contentProps} />
          </aside>
        </div>
      )}
    </>
  );
}
