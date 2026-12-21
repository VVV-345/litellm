/** 本路由渲染侧边栏「版本与追踪」页面，展示锁定版本与每日上游检查结果。 */
"use client";

import useAuthorized from "@/app/(dashboard)/hooks/useAuthorized";
import { TrackedProjectsView } from "@/features/tracked-projects/components/TrackedProjectsPage";

export default function TrackedProjectsPage() {
  const { accessToken } = useAuthorized();
  return <TrackedProjectsView accessToken={accessToken} />;
}
