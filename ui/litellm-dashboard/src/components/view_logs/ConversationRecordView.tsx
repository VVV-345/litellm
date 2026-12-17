import { useState } from "react";
import { Check, Copy, Download, Paperclip, Sparkles, User, Wrench } from "lucide-react";
import { Button } from "@/components/ui/button";
import { toast } from "@/lib/toast";
import type { FullLogRecord } from "./fullLogsApi";
import {
  conversationInput,
  conversationOutput,
  currentConversationInput,
  type ConversationBlock,
  type ConversationMessage,
} from "./logConversation";
import { blockLabel, downloadConversation, roleLabel } from "./conversationExport";

const isUnavailableReasoning = (block: ConversationBlock): boolean =>
  block.kind === "other" &&
  typeof block.data === "object" &&
  block.data !== null &&
  "type" in block.data &&
  (block.data as { type?: unknown }).type === "unavailable_reasoning";

function formatPlainConversation(inputs: ConversationMessage[], outputs: ConversationMessage[]): string {
  const formatMessage = (message: ConversationMessage): string => {
    const role = roleLabel(
      message.blocks.length > 0 && message.blocks.every((block) => block.kind === "tool_result")
        ? "tool"
        : message.role,
    );
    const body = message.blocks
      .filter((block) => !isUnavailableReasoning(block))
      .map((block) => (block.kind === "text" ? block.text : `[${blockLabel(block)}]\n${block.text}`))
      .filter(Boolean)
      .join("\n\n");
    return body ? `${role}：\n${body}` : "";
  };
  return [...inputs, ...outputs].map(formatMessage).filter(Boolean).join("\n\n");
}

function BlockItem({ block }: { block: ConversationBlock }) {
  if (block.kind === "text") {
    return <div className="whitespace-pre-wrap break-words text-[15px] leading-[1.75] text-foreground">{block.text}</div>;
  }
  if (block.kind === "attachment") {
    return (
      <div className="inline-flex max-w-full items-center gap-2 rounded-full border border-border/70 bg-background/80 px-3 py-1 text-xs text-muted-foreground">
        <Paperclip className="size-3.5 shrink-0" />
        <span className="truncate">{block.text}</span>
      </div>
    );
  }
  if (isUnavailableReasoning(block)) {
    return <p className="text-xs text-muted-foreground">上游未返回可读思考过程</p>;
  }
  const isTool = block.kind === "tool_call" || block.kind === "tool_result";
  return (
    <details className="group min-w-0 rounded-2xl border border-border/60 bg-muted/30 px-4 py-2.5">
      <summary className="flex cursor-pointer list-none items-center gap-2 text-xs font-medium text-muted-foreground select-none hover:text-foreground">
        {isTool && <Wrench className="size-3.5 shrink-0" />}
        <span>{blockLabel(block)}</span>
        {block.id && <span className="truncate font-mono text-[11px] opacity-70">{block.id}</span>}
      </summary>
      <pre className="mt-2.5 max-h-80 overflow-auto whitespace-pre-wrap break-words rounded-xl bg-background/80 p-3 font-mono text-xs leading-6 text-foreground/90">
        {block.text}
      </pre>
    </details>
  );
}

function UserBubble({ message }: { message: ConversationMessage }) {
  const visibleBlocks = message.blocks.filter((block) => !isUnavailableReasoning(block));
  if (visibleBlocks.length === 0) return null;
  return (
    <div className="flex flex-col items-end">
      <div className="mb-1.5 flex items-center gap-1.5 pr-1 text-xs text-muted-foreground">
        <span>用户</span>
        <span className="flex size-5 items-center justify-center rounded-full bg-muted text-muted-foreground">
          <User className="size-3" />
        </span>
      </div>
      <article className="max-w-[92%] min-w-0 rounded-3xl rounded-tr-md bg-[#f0f4f9] px-5 py-3.5 text-foreground dark:bg-muted/70 sm:max-w-[85%]">
        <div className="space-y-3">
          {visibleBlocks.map((block, index) => (
            <BlockItem key={index} block={block} />
          ))}
        </div>
      </article>
    </div>
  );
}

function AssistantAnswer({ message, model }: { message: ConversationMessage; model: string }) {
  const hasReadableContent = message.blocks.some((block) => !isUnavailableReasoning(block));
  const visibleBlocks = hasReadableContent
    ? message.blocks.filter((block) => !isUnavailableReasoning(block))
    : message.blocks;
  return (
    <article className="min-w-0">
      <div className="mb-2 flex items-center gap-2">
        <span className="flex size-7 shrink-0 items-center justify-center rounded-full bg-blue-500/10 text-blue-600 dark:bg-blue-400/15 dark:text-blue-400">
          <Sparkles className="size-3.5" />
        </span>
        <span className="text-sm font-medium text-foreground">模型回答</span>
        <span className="rounded-full bg-muted px-2.5 py-0.5 text-xs text-muted-foreground">{model}</span>
      </div>
      <div className="space-y-3 pl-9">
        {visibleBlocks.map((block, index) => (
          <BlockItem key={index} block={block} />
        ))}
      </div>
    </article>
  );
}

function SecondaryMessage({ message }: { message: ConversationMessage }) {
  const label = roleLabel(
    message.blocks.length > 0 && message.blocks.every((block) => block.kind === "tool_result")
      ? "tool"
      : message.role,
  );
  return (
    <article className="min-w-0 rounded-2xl border border-border/60 bg-muted/20 px-4 py-3">
      <p className="mb-2 text-xs font-medium text-muted-foreground">{label}</p>
      <div className="space-y-2.5">
        {message.blocks.map((block, index) => (
          <BlockItem key={index} block={block} />
        ))}
      </div>
    </article>
  );
}

function MessageTurn({ message, model }: { message: ConversationMessage; model: string }) {
  const isToolOnly = message.blocks.length > 0 && message.blocks.every((block) => block.kind === "tool_result");
  if (message.role === "user" && !isToolOnly) return <UserBubble message={message} />;
  if (message.role === "assistant") return <AssistantAnswer message={message} model={model} />;
  return <SecondaryMessage message={message} />;
}

export function ConversationRecordView({ log }: { log: FullLogRecord }) {
  const [fullContext, setFullContext] = useState(false);
  const [copied, setCopied] = useState(false);
  const inputs = conversationInput(log.request);
  const currentInputs = currentConversationInput(inputs);
  const visibleInputs = fullContext ? inputs : currentInputs;
  const outputs = conversationOutput(log.response);
  const systemMessages = inputs.filter((message) => ["system", "developer"].includes(message.role));
  const hasExtraContext = inputs.length > currentInputs.length;
  const isIncomplete = log.incomplete || log.result.http_status >= 400;

  const copyDialogue = async () => {
    try {
      await navigator.clipboard.writeText(formatPlainConversation(visibleInputs, outputs));
      setCopied(true);
      toast.success("已复制问答内容");
      setTimeout(() => setCopied(false), 1800);
    } catch {
      toast.error("复制失败，请重试");
    }
  };

  return (
    <div className="mx-auto max-w-3xl min-w-0 space-y-6">
      <div className="space-y-5">
        {visibleInputs.map((message, index) => (
          <MessageTurn key={`in-${index}`} message={message} model={log.model} />
        ))}
        {outputs.length > 0 ? (
          outputs.map((message, index) => <MessageTurn key={`out-${index}`} message={message} model={log.model} />)
        ) : (
          <div className="rounded-2xl border border-dashed border-border/80 bg-muted/20 px-5 py-4 text-sm text-muted-foreground">
            未收到可读模型回答，可在下方技术详情中查看原始返回或错误信息
          </div>
        )}
      </div>

      {(isIncomplete || log.truncated) && (
        <p role="status" className="pl-9 text-xs text-amber-700 dark:text-amber-400">
          {isIncomplete ? `回复未完成（HTTP ${log.result.http_status}）` : ""}
          {isIncomplete && log.truncated ? " · " : ""}
          {log.truncated ? "部分超长内容已截断" : ""}
        </p>
      )}

      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border/60 pt-3 text-xs text-muted-foreground">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <span>HTTP {log.result.http_status}</span>
          <span>
            Token：{log.result.input_tokens ?? "未知"} / {log.result.output_tokens ?? "未知"}
          </span>
          <span>{log.result.cost_usd == null ? "计价未知" : `$${log.result.cost_usd.toFixed(6)}`}</span>
        </div>
        <div className="flex flex-wrap items-center gap-1">
          {hasExtraContext && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-7 rounded-full px-2.5 text-xs"
              onClick={() => setFullContext((current) => !current)}
            >
              {fullContext ? "仅看本轮" : `完整上下文（${inputs.length} 条）`}
            </Button>
          )}
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-7 rounded-full px-2.5 text-xs"
            onClick={() => void copyDialogue()}
          >
            {copied ? <Check className="size-3.5" /> : <Copy className="size-3.5" />}
            {copied ? "已复制" : "复制问答"}
          </Button>
        </div>
      </div>

      <details className="min-w-0 rounded-2xl border border-border/60 bg-muted/15 px-4 py-3">
        <summary className="cursor-pointer text-xs font-medium text-muted-foreground select-none hover:text-foreground">
          技术详情与原始记录
        </summary>
        <div className="mt-3 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
            <p className="break-all">
              会话：{log.session_id ?? "单次请求"} · 请求：{log.request_id} · 第 {log.attempt} 次尝试
            </p>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-7 rounded-full px-2.5 text-xs"
              onClick={() => downloadConversation([log], "markdown")}
            >
              <Download className="size-3.5" />
              保存 Markdown
            </Button>
          </div>
          {!fullContext && systemMessages.length > 0 && (
            <div className="space-y-2">
              <p className="text-xs font-medium text-muted-foreground">系统提示词</p>
              {systemMessages.map((message, index) => (
                <SecondaryMessage key={index} message={message} />
              ))}
            </div>
          )}
          <pre className="max-h-96 overflow-auto whitespace-pre-wrap break-all rounded-xl bg-background/80 p-3 font-mono text-xs leading-5">
            {JSON.stringify(log, null, 2)}
          </pre>
        </div>
      </details>
    </div>
  );
}
