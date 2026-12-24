/** 本路由渲染侧边栏「存储空间」设置页面。 */
"use client";

import useAuthorized from "@/app/(dashboard)/hooks/useAuthorized";
import { AccountPoolStorageSettings } from "@/features/account-pool/components/storage/AccountPoolStorageSettings";

export default function StorageSettingsPage() {
  const { accessToken, userRole, isViewOnly } = useAuthorized();
  return <AccountPoolStorageSettings accessToken={accessToken} userRole={userRole} isViewOnly={isViewOnly} />;
}
