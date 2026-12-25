/** 本文件验证版本选取、编辑确认及倒计时结束仍需明确点击的交互。 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import i18n from "@/i18n";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AccountPoolReleaseConfirmation } from "./AccountPoolReleaseConfirmation";
import { AccountPoolReleasesPanel } from "./AccountPoolReleasesPanel";
import {
  checkAutoUpdate,
  executeRelease,
  getAutoUpdate,
  listReleases,
  prepareRelease,
  releaseCommands,
  saveAutoUpdate,
  scanReleaseImages,
  type ReleaseView,
  type ReleaseJob,
  type ReleaseConfirmation,
} from "../../api/AccountPoolReleasesApi";

vi.mock("../../api/AccountPoolReleasesApi", () => ({
  checkAutoUpdate: vi.fn(),
  executeRelease: vi.fn(),
  getAutoUpdate: vi.fn(),
  listReleases: vi.fn(),
  prepareRelease: vi.fn(),
  releaseCommands: vi.fn(),
  saveAutoUpdate: vi.fn(),
  scanReleaseImages: vi.fn(),
}));

const pair = (char: string): NonNullable<ReleaseView["current"]> => ({
  id: char.repeat(24),
  commit: char.repeat(40),
  images: [
    {
      service: "litellm",
      image_id: `sha256:${char.repeat(64)}`,
      revision: char.repeat(40),
      repository: "litellm",
      size: 500,
      digests: [],
    },
    {
      service: "account-pool",
      image_id: `sha256:${char.repeat(64)}`,
      revision: char.repeat(40),
      repository: "manager",
      size: 500,
      digests: [],
    },
  ],
});
const current = pair("b");
const old = pair("a");
const actionDefaults = { text: "", force: false, force_acknowledgement: "", version_ids: [] };
const report: NonNullable<ReleaseConfirmation["rollback"]> = {
  current_commit: current.commit,
  target_commit: old.commit,
  status: "compatible",
  force_allowed: false,
  checks: [{ key: "database", title: "数据库结构", status: "compatible", detail: "两版结构一致" }],
  impacts: ["回退时会短暂中断请求"],
  alternatives: [],
  alternatives_checked: 0,
  alternatives_total: 0,
  scope: "静态检查，不执行数据库恢复",
};
const view: ReleaseView = {
  database_backups_enabled: false,
  current,
  versions: [
    {
      pair: current,
      current: true,
      note: "稳定版本",
      available: true,
      backup: {
        pair: current,
        created_at: 1700000000,
        archive_bytes: 1000,
        archive_sha256: "hash",
        compose_sha256: "hash",
        schema_fingerprint: "same",
        configuration_source: "running",
      },
    },
    {
      pair: old,
      current: false,
      note: "旧版本备注",
      available: true,
      backup: {
        pair: old,
        created_at: 1600000000,
        archive_bytes: 2000,
        archive_sha256: "hash",
        compose_sha256: "hash",
        schema_fingerprint: "same",
        configuration_source: "imported_current",
      },
    },
  ],
  guide: "原来的回退说明",
  default_guide: "默认说明",
  revision: 3,
  location: "/opt/litellm-releases/backups",
  free_bytes: 1024 ** 3,
  problems: [],
};

describe("project releases", () => {
  it("requires the exact snapshot phrase before submitting a database restore", async () => {
    const onConfirm = vi.fn();
    const snapshot = {
      id: "d".repeat(32),
      created_at: 1700000000,
      version_id: old.id,
      files: [
        {
          service: "db" as const,
          database: "litellm",
          major: 16,
          filename: "database.dump",
          sha256: "e".repeat(64),
          size: 100,
        },
        {
          service: "account-pool-db" as const,
          database: "account_pool",
          major: 16,
          filename: "pool.dump",
          sha256: "f".repeat(64),
          size: 100,
        },
      ] as [
        NonNullable<ReleaseConfirmation["database_snapshot"]>["files"][0],
        NonNullable<ReleaseConfirmation["database_snapshot"]>["files"][1],
      ],
    };
    render(
      <AccountPoolReleaseConfirmation
        confirmation={{
          compatibility_bypassed: false,
          token: "a".repeat(64),
          action: {
            ...actionDefaults,
            action: "restore_data",
            version_id: old.id,
            snapshot_id: snapshot.id,
            revision: 3,
          },
          current_commit: current.commit,
          delay_seconds: 0,
          expires_in_seconds: 300,
          database_snapshot: snapshot,
        }}
        title="恢复程序与数据库快照"
        description="恢复旧数据"
        busy={false}
        onConfirm={onConfirm}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent("之后的新增与修改不会保留在运行库");
    expect(screen.getByRole("button", { name: "暂不可回退" })).toBeDisabled();
    fireEvent.change(screen.getByRole("textbox", { name: /输入 RESTORE/ }), { target: { value: "CONFIRM" } });
    expect(screen.getByRole("button", { name: "暂不可回退" })).toBeDisabled();
    fireEvent.change(screen.getByRole("textbox", { name: /输入 RESTORE/ }), {
      target: { value: `RESTORE ${snapshot.id}` },
    });
    await userEvent.setup().click(screen.getByRole("button", { name: "确认执行" }));
    expect(onConfirm).toHaveBeenCalledWith(`RESTORE ${snapshot.id}`);
  });

  beforeEach(() => {
    vi.resetAllMocks();
    const disabledAutoUpdate = {
      authorized_by: "admin",
      check_requested: false,
      enabled: false,
      interval_minutes: 5,
      revision: 1,
      status: "disabled" as const,
      message: "自动更新已关闭",
      last_checked_at: null,
      next_check_at: null,
      candidate_commit: null,
      current_commit: current.commit,
      last_job_id: null,
      branch: "CLIProxyAPI分支" as const,
      database_backups_enabled: true,
    };
    vi.mocked(getAutoUpdate).mockResolvedValue(disabledAutoUpdate);
    vi.mocked(saveAutoUpdate).mockResolvedValue(disabledAutoUpdate);
    vi.mocked(checkAutoUpdate).mockResolvedValue(disabledAutoUpdate);
    vi.mocked(listReleases).mockResolvedValue(view);
    vi.mocked(scanReleaseImages).mockResolvedValue({
      revision: 3,
      versions: [
        { pair: current, current: true, backed_up: true, image_users: ["running"] },
        { pair: old, current: false, backed_up: true, image_users: [] },
      ],
    });
    vi.mocked(releaseCommands).mockResolvedValue({
      branch: "git switch -c codex/fix-version " + old.commit,
      revert: "git revert --no-commit " + old.commit + "..HEAD",
    });
    vi.mocked(prepareRelease).mockImplementation(async (_, action) => ({
      compatibility_bypassed: false,
      token: "c".repeat(64),
      action: { ...actionDefaults, ...action },
      delay_seconds: 0,
      expires_in_seconds: 300,
      current_commit: current.commit,
      rollback: action.action === "apply" ? report : null,
    }));
    const queuedJob: ReleaseJob = {
      automatic: false,
      retryable: false,
      id: "job",
      action: { ...actionDefaults, action: "apply", revision: 3, version_id: old.id },
      status: "queued",
      phase: "等待执行",
      message: "",
      created_at: 1000,
      updated_at: 1000,
    };
    vi.mocked(executeRelease).mockResolvedValue(queuedJob);
  });
  afterEach(() => vi.useRealTimers());
  const mount = () =>
    render(
      <QueryClientProvider
        client={new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })}
      >
        <AccountPoolReleasesPanel accessToken="admin" />
      </QueryClientProvider>,
    );

  it("shows release and image controls in English", async () => {
    await i18n.changeLanguage("en");
    mount();
    expect(await screen.findByRole("button", { name: "Scan local images" })).toBeVisible();
    expect(screen.getByText("Server backup directory")).toBeVisible();
  });

  it("scans without backing up and sends only selected versions for backup or image deletion", async () => {
    const user = userEvent.setup();
    mount();
    await user.click(await screen.findByRole("button", { name: "扫描本机镜像" }));
    expect(await screen.findByRole("checkbox", { name: "选择本机镜像 aaaaaaaaaa" })).toBeInTheDocument();
    expect(prepareRelease).not.toHaveBeenCalled();
    await user.click(screen.getByRole("checkbox", { name: "选择本机镜像 aaaaaaaaaa" }));
    await user.click(screen.getByRole("button", { name: "备份所选镜像" }));
    expect(prepareRelease).toHaveBeenCalledWith(
      "admin",
      expect.objectContaining({ action: "backup_selected", version_ids: [old.id] }),
    );
    await user.click(await screen.findByRole("button", { name: "取消" }));
    await user.click(screen.getByRole("button", { name: "删除所选本机镜像" }));
    expect(prepareRelease).toHaveBeenLastCalledWith(
      "admin",
      expect.objectContaining({ action: "delete_images", version_ids: [old.id] }),
    );
    expect(await screen.findByText(/保留镜像归档/)).toBeInTheDocument();
  });

  it("keeps current backups protected and separates batch backup deletion from Docker images", async () => {
    const user = userEvent.setup();
    mount();
    const protectedBackup = await screen.findByRole("checkbox", { name: "选择备份 bbbbbbbbbb" });
    expect(protectedBackup).toHaveAttribute("aria-disabled", "true");
    await user.click(protectedBackup);
    expect(protectedBackup).not.toBeChecked();
    await user.click(screen.getByRole("checkbox", { name: "选择备份 aaaaaaaaaa" }));
    await user.click(screen.getByRole("button", { name: "删除所选备份" }));
    expect(prepareRelease).toHaveBeenCalledWith(
      "admin",
      expect.objectContaining({ action: "delete_backups", version_ids: [old.id] }),
    );
  });

  it("protects the current version and applies the selected archive with explicit confirmation", async () => {
    const user = userEvent.setup();
    mount();
    expect(await screen.findByRole("button", { name: "检查并回退" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "删除" })).toBeDisabled();
    await user.click(screen.getByRole("combobox", { name: "选择备份版本" }));
    await user.click(await screen.findByRole("option", { name: /旧版本备注/ }));
    await user.click(screen.getByRole("button", { name: "检查并回退" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText(/切换到 aaaaaaaaaa/)).toBeInTheDocument();
    expect(prepareRelease).toHaveBeenCalledWith("admin", { action: "apply", version_id: old.id, revision: 3 });
    expect(executeRelease).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole("button", { name: "确认执行" }));
    expect(executeRelease).toHaveBeenCalledWith("admin", "c".repeat(64));
  });

  it("previews notes before saving and omits the removed rollback explanation", async () => {
    const user = userEvent.setup();
    mount();
    await user.click(await screen.findByRole("button", { name: "编辑备注" }));
    fireEvent.change(screen.getByRole("textbox", { name: "版本备注" }), { target: { value: "验证通过的版本" } });
    await user.click(screen.getByRole("button", { name: "保存备注" }));
    const noteDialog = await screen.findByRole("dialog");
    expect(within(noteDialog).getByText("稳定版本")).toBeInTheDocument();
    expect(within(noteDialog).getByText("验证通过的版本")).toBeInTheDocument();
    const expectedNote = { action: "note", version_id: current.id, text: "验证通过的版本", revision: 3 };
    expect(prepareRelease).toHaveBeenLastCalledWith("admin", expectedNote);
    await user.click(within(noteDialog).getByRole("button", { name: "取消" }));
    expect(screen.queryByText("代码回退说明")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "编辑说明" })).not.toBeInTheDocument();
    expect(executeRelease).not.toHaveBeenCalled();
  });

  it.each([5, 10])("requires a manual click after the %s-second countdown and expires", (delay) => {
    vi.useFakeTimers();
    const confirm = vi.fn();
    render(
      <AccountPoolReleaseConfirmation
        confirmation={{
          token: "token",
          compatibility_bypassed: false,
          action: { ...actionDefaults, action: delay === 10 ? "delete" : "apply", revision: 0 },
          delay_seconds: delay,
          expires_in_seconds: 300,
          current_commit: current.commit,
          rollback: report,
        }}
        title="确认操作"
        description="请核对目标"
        busy={false}
        onClose={vi.fn()}
        onConfirm={confirm}
      />,
    );
    expect(screen.getByRole("button", { name: `确认（${delay} 秒）` })).toBeDisabled();
    act(() => vi.advanceTimersByTime((delay - 1) * 1000));
    expect(screen.getByRole("button", { name: "确认（1 秒）" })).toBeDisabled();
    act(() => vi.advanceTimersByTime(1000));
    expect(confirm).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "确认执行" }));
    expect(confirm).toHaveBeenCalledTimes(1);
    act(() => vi.advanceTimersByTime(300000));
    expect(screen.getByRole("button", { name: "确认执行" })).toBeDisabled();
  });

  it.each(["blocked", "unverified"] as const)("shows %s findings without allowing execution", (status) => {
    render(
      <AccountPoolReleaseConfirmation
        confirmation={{
          token: "",
          compatibility_bypassed: false,
          action: { ...actionDefaults, action: "apply", revision: 3 },
          expires_in_seconds: 300,
          delay_seconds: 0,
          current_commit: current.commit,
          rollback: {
            ...report,
            status,
            checks: [{ key: "logs", title: "日志与费用记录", status, detail: "旧版日志读写差异尚未验证" }],
            impacts: ["完整日志查询可能不可用"],
          },
        }}
        title="回退检查与确认"
        description="请核对检查结果"
        busy={false}
        onClose={vi.fn()}
        onConfirm={vi.fn()}
      />,
    );
    expect(screen.getByText("旧版日志读写差异尚未验证")).toBeInTheDocument();
    expect(screen.getByText("完整日志查询可能不可用")).toBeInTheDocument();
    expect(screen.getByText("保留当前业务数据")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "暂不可回退" })).toBeDisabled();
  });

  it("rechecks an alternative version before issuing a new confirmation", async () => {
    vi.mocked(prepareRelease).mockImplementation(async (_, action) => ({
      token: "",
      compatibility_bypassed: false,
      expires_in_seconds: 300,
      action: { ...actionDefaults, ...action },
      delay_seconds: 0,
      current_commit: current.commit,
      rollback: {
        ...report,
        status: "unverified",
        alternatives: [{ version_id: "d".repeat(24), commit: "d".repeat(40), note: "已检查的备份" }],
      },
    }));
    const user = userEvent.setup();
    mount();
    await user.click(await screen.findByRole("combobox", { name: "选择备份版本" }));
    await user.click(await screen.findByRole("option", { name: /旧版本备注/ }));
    await user.click(screen.getByRole("button", { name: "检查并回退" }));
    await user.click(await screen.findByRole("button", { name: "选择并复查" }));
    expect(prepareRelease).toHaveBeenLastCalledWith("admin", {
      action: "apply",
      version_id: "d".repeat(24),
      revision: 3,
    });
    expect(executeRelease).not.toHaveBeenCalled();
  });

  it("requires the selected version before preparing force and a second click before execution", async () => {
    vi.mocked(prepareRelease).mockImplementation(async (_, action) => ({
      token: action.force ? "f".repeat(64) : "",
      compatibility_bypassed: false,
      action: { ...actionDefaults, ...action },
      expires_in_seconds: 300,
      delay_seconds: 0,
      current_commit: current.commit,
      rollback: { ...report, status: "unverified", force_allowed: true },
    }));
    const user = userEvent.setup();
    mount();
    await user.click(await screen.findByRole("combobox", { name: "选择备份版本" }));
    await user.click(await screen.findByRole("option", { name: /旧版本备注/ }));
    await user.click(screen.getByRole("button", { name: "检查并回退" }));
    expect(await screen.findByRole("button", { name: "进入强制回退确认" })).toBeDisabled();
    fireEvent.change(screen.getByLabelText(/输入目标版本/), { target: { value: old.commit.slice(0, 10) } });
    await user.click(screen.getByRole("button", { name: "进入强制回退确认" }));
    expect(prepareRelease).toHaveBeenLastCalledWith("admin", {
      action: "apply",
      version_id: old.id,
      revision: 3,
      force: true,
      force_acknowledgement: old.commit,
    });
    expect(executeRelease).not.toHaveBeenCalled();
    await user.click(await screen.findByRole("button", { name: "确认强制回退" }));
    expect(executeRelease).toHaveBeenCalledWith("admin", "f".repeat(64));
  });
});
