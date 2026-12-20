/** 按需懒加载代码高亮器，避免把 react-syntax-highlighter 打入各页面首屏包。 */
"use client";

import dynamic from "next/dynamic";
import type { SyntaxHighlighterProps } from "react-syntax-highlighter";

const DynamicPrism = dynamic(() => import("react-syntax-highlighter").then((module) => module.Prism), {
  ssr: false,
  loading: () => <pre className="m-0 overflow-x-auto rounded-md bg-muted p-3 font-mono text-xs text-muted-foreground">…</pre>,
});

export function LazySyntaxHighlighter(props: SyntaxHighlighterProps) {
  return <DynamicPrism {...props} />;
}
