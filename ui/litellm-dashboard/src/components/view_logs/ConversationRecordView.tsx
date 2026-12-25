import { useMemo, useState } from "react";
import { Check, Copy, Download, Paperclip, Sparkles, User, Wrench } from "lucide-react";
import { Button } from "@/components/ui/button";
import { toast } from "@/lib/toast";
import type { FullLogRecord } from "./fullLogsApi";
import {
  conversationInput,
  conversationOutput,
  currentConversationInput,
  filterCleanBlocks,
  summarizeHiddenTools,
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

function UserBubble({
  message,
  cleanMode = false,
}: {
  message: ConversationMessage;
  cleanMode?: boolean;
}) {
  const visibleBlocks = cleanMode
    ? filterCleanBlocks(message.blocks, false)
    : message.blocks.filter((block) => !isUnavailableReasoning(block));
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

function AssistantAnswer({
  message,
  model,
  cleanMode = false,
  showThinking = false,
}: {
  message: ConversationMessage;
  model: string;
  cleanMode?: boolean;
  showThinking?: boolean;
}) {
  const visibleBlocks = (() => {
    if (cleanMode) return filterCleanBlocks(message.blocks, showThinking);
    const hasReadableContent = message.blocks.some((block) => !isUnavailableReasoning(block));
    return hasReadableContent
      ? message.blocks.filter((block) => !isUnavailableReasoning(block))
      : message.blocks;
  })();
  if (visibleBlocks.length === 0) return null;
  return (
    <article className="min-w-0">
      <div className="mb-2 flex items-center gap-2">
        <span className="flex size-7 shrink-0 items-center justify-center rounded-full bg-blue-500/10 text-blue-600 dark:bg-blue-400/15 dark:text-blue-400">
          <Sparkles className="size-3.5" />
        </span>
        <span className="text-sm font-medium text-foreground">模型输出</span>
        <span className="min-w-0 truncate text-xs text-muted-foreground">{model}</span>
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

function MessageTurn({
  message,
  model,
  cleanMode = false,
  showThinking = false,
}: {
  message: ConversationMessage;
  model: string;
  cleanMode?: boolean;
  showThinking?: boolean;
}) {
  const isToolOnly = message.blocks.length > 0 && message.blocks.every((block) => block.kind === "tool_result");
  if (message.role === "user" && !isToolOnly) return <UserBubble message={message} cleanMode={cleanMode} />;
  if (message.role === "assistant") {
    return <AssistantAnswer message={message} model={model} cleanMode={cleanMode} showThinking={showThinking} />;
  }
  if (cleanMode) return null;
  return <SecondaryMessage message={message} />;
}

function downloadTextMarkdown(content: string) {
  const blob = new Blob([content], { type: "text/markdown;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = `conversation-${new Date().toISOString().replace(/[:.]/g, "-")}.md`;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function ConversationRecordView({
  log,
  mode = "clean",
  showThinking = false,
  deduplicateUserPrompt = false,
  onOpenRequestLog,
}: {
  log: FullLogRecord;
  mode?: "clean" | "detailed";
  showThinking?: boolean;
  deduplicateUserPrompt?: boolean;
  onOpenRequestLog?: (requestId: string) => void;
}) {
  const [fullContext, setFullContext] = useState(false);
  const [copied, setCopied] = useState(false);
  const [showRaw, setShowRaw] = useState(false);
  const [expandedTurn, setExpandedTurn] = useState(false);
  const effectiveClean = mode === "clean" && !expandedTurn;
  const inputs = useMemo(() => conversationInput(log.request), [log.request]);
  const currentInputs = currentConversationInput(inputs);
  const outputs = useMemo(() => conversationOutput(log.response), [log.response]);
  const isIncomplete = log.incomplete || log.result.http_status >= 400;
  const hiddenTools = useMemo(() => summarizeHiddenTools(outputs), [outputs]);

  const visibleInputs = useMemo(() => {
    if (!effectiveClean) return currentInputs;
    return currentInputs.filter((message) => {
      if (message.role !== "user") return false;
      if (deduplicateUserPrompt) return false;
      return filterCleanBlocks(message.blocks, false).length > 0;
    });
  }, [currentInputs, deduplicateUserPrompt, effectiveClean]);

  const visibleOutputs = useMemo(() => {
    if (!effectiveClean) return outputs;
    return outputs.filter(
      (message) => message.role === "assistant" && filterCleanBlocks(message.blocks, showThinking).length > 0,
    );
  }, [outputs, effectiveClean, showThinking]);

  const isToolOnlyCollapsedTurn =
    effectiveClean && !isIncomplete && visibleInputs.length === 0 && visibleOutputs.length === 0 && hiddenTools.count > 0;

  const copyDialogue = async () => {
    const text = effectiveClean
      ? formatPlainConversation(
          visibleInputs.map((message) => ({ ...message, blocks: filterCleanBlocks(message.blocks, false) })),
          visibleOutputs.map((message) => ({ ...message, blocks: filterCleanBlocks(message.blocks, showThinking) })),
        )
      : formatPlainConversation(currentInputs, outputs);
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      toast.success("已复制问答内容");
      setTimeout(() => setCopied(false), 1800);
    } catch {
      toast.error("复制失败，请重试");
    }
  };

  const handleSaveMarkdown = () => {
    if (!effectiveClean) {
      downloadConversation([log], "markdown");
      return;
    }
    const cleanText = formatPlainConversation(
      visibleInputs.map((message) => ({ ...message, blocks: filterCleanBlocks(message.blocks, false) })),
      visibleOutputs.map((message) => ({ ...message, blocks: filterCleanBlocks(message.blocks, showThinking) })),
    );
    downloadTextMarkdown(cleanText || "");
  };

  if (isToolOnlyCollapsedTurn) {
    const toolSummary = hiddenTools.names.length > 0 ? `（${hiddenTools.names.join("、")}）` : "";
    return (
      <div className="mx-auto flex max-w-3xl flex-wrap items-center justify-between gap-2 rounded-lg border border-dashed border-border/70 bg-muted/20 px-3.5 py-2 text-xs text-muted-foreground">
        <span className="inline-flex items-center gap-1.5">
          <Wrench className="size-3.5 shrink-0" />
          <span>已省略 {hiddenTools.count} 次工具调用{toolSummary}</span>
        </span>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="h-6 px-2 text-xs"
          onClick={() => setExpandedTurn(true)}
        >
          展开此轮详情
        </Button>
      </div>
    );
  }

  const showNoAnswerNotice =
    visibleOutputs.length === 0 && (!effectiveClean || isIncomplete || hiddenTools.count === 0);

  return (
    <div className="mx-auto max-w-3xl min-w-0 space-y-5">
      <div className="space-y-5">
        {visibleInputs.map((message, index) => (
          <MessageTurn key={`in-${index}`} message={message} model={log.model} cleanMode={effectiveClean} />
        ))}
        {visibleOutputs.map((message, index) => (
          <MessageTurn
            key={`out-${index}`}
            message={message}
            model={log.model}
            cleanMode={effectiveClean}
            showThinking={showThinking}
          />
        ))}
        {effectiveClean && hiddenTools.count > 0 && (
          <div className="flex flex-wrap items-center gap-2 pl-9 text-xs text-muted-foreground">
            <span>
              已省略 {hiddenTools.count} 次工具调用
              {hiddenTools.names.length > 0 ? `（${hiddenTools.names.join("、")}）` : ""}
            </span>
            <Button
              type="button"
              variant="link"
              size="sm"
              className="h-auto p-0 text-xs"
              onClick={() => setExpandedTurn(true)}
            >
              展开此轮详情
            </Button>
          </div>
        )}
        {showNoAnswerNotice && (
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

      <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <span>HTTP {log.result.http_status}</span>
          <span>
            Token：{log.result.input_tokens ?? "未知"} / {log.result.output_tokens ?? "未知"}
          </span>
          <span>{log.result.cost_usd == null ? "计价未知" : `$${log.result.cost_usd.toFixed(6)}`}</span>
        </div>
        <div className="flex flex-wrap items-center gap-1">
          {expandedTurn && mode === "clean" && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-7 rounded-full px-2.5 text-xs"
              onClick={() => setExpandedTurn(false)}
            >
              恢复纯净视图
            </Button>
          )}
          {onOpenRequestLog && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-7 rounded-full px-2.5 text-xs"
              onClick={() => onOpenRequestLog(log.request_id)}
            >
              查看请求日志
            </Button>
          )}
          {inputs.length > 0 && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-7 rounded-full px-2.5 text-xs"
              aria-expanded={fullContext}
              onClick={() => setFullContext((current) => !current)}
            >
              {fullContext ? "收起模型输入" : `模型输入（${inputs.length} 条）`}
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

      {fullContext && (
        <section aria-label="模型输入" className="max-h-96 space-y-2 overflow-auto rounded-xl bg-muted/30 p-3">
          <h4 className="text-xs font-medium text-muted-foreground">模型输入 · 已保存的上下文</h4>
          {inputs.map((message, index) => <SecondaryMessage key={index} message={message} />)}
        </section>
      )}

      <details className="min-w-0" onToggle={(event) => setShowRaw(event.currentTarget.open)}>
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
              onClick={handleSaveMarkdown}
            >
              <Download className="size-3.5" />
              保存 Markdown
            </Button>
          </div>
          {showRaw && (
            <pre className="max-h-96 overflow-auto whitespace-pre-wrap break-all rounded-xl bg-muted/40 p-3 font-mono text-xs leading-5">
              {JSON.stringify(log, null, 2)}
            </pre>
          )}
        </div>
      </details>
    </div>
  );
}
