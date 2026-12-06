import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import i18n from "@/i18n";
import { apiClient } from "@/components/networking";
import { RuntimePolicyDialog } from "./RuntimePolicyDialog";
import type { AccountPolicy, PolicyView } from "@/features/account-pool/api/AccountPoolManagementApi";
import type { AccountPoolEnvironment } from "@/features/account-pool/utils/AccountPoolTypes";
import { accountPoolQueryKeys } from "@/features/account-pool/hooks/accountPoolQueryKeys";

const getPolicy = vi.fn();
const savePolicy = vi.fn();
const getSettings = vi.fn();

vi.mock("@/features/account-pool/api/AccountPoolManagementApi", async (importOriginal) => {
  const original = await importOriginal<typeof import("@/features/account-pool/api/AccountPoolManagementApi")>();
  return {
    ...original,
    getAccountPolicy: (...args: unknown[]) => getPolicy(...args),
    getAccountPoolSettings: (...args: unknown[]) => getSettings(...args),
    saveAccountPolicy: (...args: unknown[]) => savePolicy(...args),
  };
});

const environment = {
  id: "00000000-0000-4000-8000-000000000001",
  version: 1,
  name: "Codex 主账号",
  provider: "openai",
  channel: "cliproxyapi",
  supplier: "openai_codex",
  authorization_flow: "browser_oauth",
  status: "ready",
  configuration_pending: false,
  desired_configuration_version: 1,
  observed_configuration_version: 1,
  enabled: true,
  manual_cooldown: false,
  concurrency_limit: 2,
  proxy_mode: "profile",
  proxy_profile_id: "clash-gateway-7891",
  available_models: ["gpt-5"],
  enabled_models: ["gpt-5"],
  auth_file_bound: true,
  quota: {
    observed_at: "2026-09-15T13:00:00Z",
    refresh_attempted_at: "2026-09-15T13:05:00Z",
    source: "cliproxyapi_cache",
    plan_type: "plus",
    refresh_status: "failed",
    refresh_error: "provider quota endpoint rejected the request",
    windows: [
      {
        name: "5 hour",
        used_percent: 69,
        remaining_percent: 31,
        window_minutes: 300,
        resets_at: "2090-09-15T18:00:00Z",
      },
    ],
    balances: [],
  },
  model_quotas: [],
  cooldown_until: null,
  automatic_cooldown: false,
  last_error: null,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
} as AccountPoolEnvironment;

const policyView = {
  card_id: environment.id,
  version: 3,
  policy: {
    group: "",
    tags: [],
    excluded_models: [],
    model_aliases: [],
    routing: { strategy: "plan" },
    transport: { websocket: "enabled", debug_log_enabled: true },
  },
  runtime_status: "failed",
  runtime_error: "runtime sync failed",
  capabilities: [],
  metadata_status: "saved",
} as unknown as PolicyView;

const renderDialog = (environments: AccountPoolEnvironment[] = [environment]) =>
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <RuntimePolicyDialog
        accessToken="token"
        environment={environments[0]}
        environments={environments}
        policies={[]}
        onOpenRuntimeConfig={vi.fn()}
        onClose={vi.fn()}
      />
    </QueryClientProvider>,
  );

describe("RuntimePolicyDialog", () => {
  it("saves only policy fields for the card supplier", async () => {
    const codex = {
      allow_valid_access_after_refresh_failure: false,
      identity_fingerprint_mode: "managed",
      cli_only: false,
      allow_app_server: false,
      allow_app_server_clients: [],
      responses_compact_enabled: false,
      identity_confuse: false,
      disable_codex_cloaking: false,
    };
    const mixedPolicy = {
      ...policyView,
      policy: {
        ...policyView.policy,
        codex,
        compatible_identity: {
          stable_client_identity: true,
          protect_user_identifiers: true,
          custom_metadata_verified: false,
        },
        xai: { inject_x_search: true },
        claude: { fingerprint_profile: "claude-code-cli" },
      },
    };
    getPolicy.mockResolvedValue(mixedPolicy);
    renderDialog();
    fireEvent.click(await screen.findByRole("button", { name: "保存配置" }));
    await waitFor(() => expect(savePolicy).toHaveBeenCalledOnce());
    const saved = savePolicy.mock.calls[0][3] as AccountPolicy;
    expect(saved.codex).toEqual(codex);
    expect(saved).not.toHaveProperty("compatible_identity");
    expect(screen.queryByRole("switch", { name: "使用网关应用标识" })).not.toBeInTheDocument();
    expect(saved).not.toHaveProperty("claude");
    expect(saved).not.toHaveProperty("xai");
    expect(saved.routing?.strategy).toBe("plan");
  });

  it("isolates compatible-card identity drafts and sends independent switches to the selected card", async () => {
    const cards = ["glm", "opencode", "openai_compatible"].map((family, index) => ({
      ...environment,
      id: `00000000-0000-4000-8000-00000000000${index + 1}`,
      channel: "openai_compatible" as const,
      supplier: "openai_compatible" as const,
      provider_family: family,
    }));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const views = cards.map((card, index) => ({
      ...policyView,
      card_id: card.id,
      capabilities: [{ name: "identity", status: "gateway" }] satisfies PolicyView["capabilities"],
      policy:
        index === 2 && policyView.policy
          ? {
              ...policyView.policy,
              compatible_identity: {
                stable_client_identity: true,
                protect_user_identifiers: true,
                custom_metadata_verified: true,
              },
            }
          : policyView.policy,
    }));
    getPolicy.mockImplementation((_token, id) => Promise.resolve(views.find((view) => view.card_id === id)));
    const api = await vi.importActual<typeof import("@/features/account-pool/api/AccountPoolManagementApi")>(
      "@/features/account-pool/api/AccountPoolManagementApi",
    );
    savePolicy.mockImplementation(api.saveAccountPolicy);
    const put = vi.spyOn(apiClient, "put").mockResolvedValue(views[2]);
    const dialog = (index: number) => (
      <QueryClientProvider client={client}>
        <RuntimePolicyDialog
          accessToken="token"
          environment={cards[index]}
          environments={cards}
          policies={views}
          onOpenRuntimeConfig={vi.fn()}
          onClose={vi.fn()}
        />
      </QueryClientProvider>
    );
    try {
      const { rerender } = render(dialog(0));
      const stable = () => screen.getByRole("switch", { name: "使用网关应用标识" });
      const protect = () => screen.getByRole("switch", { name: "保护网关私有元数据" });
      const verified = () => screen.getByRole("checkbox", { name: "已验证此卡支持自定义元数据，发送按卡化名" });
      expect(stable()).not.toBeChecked();
      expect(protect()).not.toBeChecked();
      expect(screen.queryByRole("checkbox", { name: /发送按卡化名/ })).not.toBeInTheDocument();
      fireEvent.click(stable());
      expect(stable()).toBeChecked();
      expect(protect()).not.toBeChecked();
      rerender(dialog(1));
      expect(stable()).not.toBeChecked();
      fireEvent.click(protect());
      expect(protect()).toBeChecked();
      expect(verified()).not.toBeChecked();
      rerender(dialog(2));
      expect(stable()).toBeChecked();
      expect(verified()).toBeChecked();
      fireEvent.click(protect());
      expect(screen.queryByRole("checkbox", { name: /发送按卡化名/ })).not.toBeInTheDocument();
      fireEvent.click(stable());
      fireEvent.click(protect());
      expect(verified()).not.toBeChecked();
      fireEvent.click(verified());
      fireEvent.click(screen.getByRole("button", { name: "保存配置" }));
      await waitFor(() =>
        expect(put).toHaveBeenCalledWith(`/account_pool/environments/${cards[2].id}/policy`, {
          accessToken: "token",
          body: {
            version: 3,
            policy: expect.objectContaining({
              compatible_identity: {
                stable_client_identity: false,
                protect_user_identifiers: true,
                custom_metadata_verified: true,
              },
            }),
          },
        }),
      );
      expect(put).toHaveBeenCalledTimes(1);
    } finally {
      put.mockRestore();
      client.clear();
    }
  });

  it("does not expose or write identity settings without the Manager gateway capability", async () => {
    getPolicy.mockResolvedValue({
      ...policyView,
      policy: {
        ...policyView.policy,
        compatible_identity: {
          stable_client_identity: true,
          protect_user_identifiers: true,
          custom_metadata_verified: true,
        },
      },
    });
    renderDialog([{ ...environment, supplier: "openai_compatible", channel: "openai_compatible" }]);
    const save = await screen.findByRole("button", { name: "保存配置" });
    expect(screen.queryByRole("switch", { name: "保护网关私有元数据" })).not.toBeInTheDocument();
    fireEvent.click(save);
    await waitFor(() => expect(savePolicy).toHaveBeenCalledOnce());
    expect(savePolicy.mock.calls[0][3]).not.toHaveProperty("compatible_identity");
  });

  it("resets dirty state when compatible identity toggles are turned on and back off", async () => {
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(true);
    const onClose = vi.fn();
    const compatCard = { ...environment, supplier: "openai_compatible" as const, channel: "openai_compatible" as const };
    const compatView = {
      ...policyView,
      capabilities: [{ name: "identity", status: "gateway" }] satisfies PolicyView["capabilities"],
    };
    getPolicy.mockResolvedValue(compatView);
    try {
      render(
        <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
          <RuntimePolicyDialog
            accessToken="token"
            environment={compatCard}
            environments={[compatCard]}
            policies={[compatView]}
            onOpenRuntimeConfig={vi.fn()}
            onClose={onClose}
          />
        </QueryClientProvider>,
      );
      const stable = await screen.findByRole("switch", { name: "使用网关应用标识" });
      fireEvent.click(stable);
      expect(stable).toBeChecked();
      fireEvent.click(stable);
      expect(stable).not.toBeChecked();
      fireEvent.keyDown(document.body, { key: "Escape" });
      expect(confirmSpy).not.toHaveBeenCalled();
    } finally {
      confirmSpy.mockRestore();
    }
  });

  it("jumps to policy sections, keeps drafts and validates the whole card before saving", async () => {
    const user = userEvent.setup();
    renderDialog();

    const navigation = within(await screen.findByRole("navigation", { name: "配置分区" }));
    const quota = navigation.getByRole("button", { name: "额度与模型" });
    await user.click(quota);
    expect(screen.getByRole("heading", { name: "额度与模型" })).toHaveFocus();
    const reserve = screen.getByRole("spinbutton", { name: "5 小时额度保留比例 (%)" });
    fireEvent.change(reserve, { target: { value: "101" } });

    await user.click(navigation.getByRole("button", { name: "传输策略" }));
    expect(screen.getByRole("heading", { name: "传输策略" })).toHaveFocus();
    fireEvent.change(screen.getByRole("spinbutton", { name: /读取空闲超时/ }), { target: { value: "60" } });
    const save = screen.getByRole("button", { name: "保存配置" });
    await user.click(save);
    expect(savePolicy).not.toHaveBeenCalled();

    await user.click(quota);
    expect(reserve).toHaveValue(101);
    fireEvent.change(reserve, { target: { value: "19" } });
    await user.click(save);
    await waitFor(() => expect(savePolicy).toHaveBeenCalledOnce());
    expect(savePolicy).toHaveBeenCalledWith(
      "token",
      environment.id,
      3,
      expect.objectContaining({
        routing: expect.objectContaining({ quota_reserve_5h_percent: 19 }),
        transport: expect.objectContaining({ read_timeout_seconds: 60 }),
      }),
    );
  });

  it("adopts a refreshed policy when there are no unsaved changes", async () => {
    const pending = Promise.withResolvers<PolicyView>();
    getPolicy.mockReturnValue(pending.promise);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { unmount } = render(
      <QueryClientProvider client={client}>
        <RuntimePolicyDialog
          accessToken="token"
          environment={environment}
          environments={[environment]}
          policies={[policyView]}
          onOpenRuntimeConfig={vi.fn()}
          onClose={vi.fn()}
        />
      </QueryClientProvider>,
    );
    await act(async () => {
      pending.resolve({
        ...policyView,
        version: 4,
        policy: { ...policyView.policy!, routing: { ...policyView.policy!.routing!, quota_reserve_5h_percent: 42 } },
      });
    });
    await waitFor(() => expect(screen.getByRole("spinbutton", { name: "5 小时额度保留比例 (%)" })).toHaveValue(42));
    fireEvent.click(screen.getByRole("button", { name: /保存配置|Save configuration/i }));
    await waitFor(() => expect(savePolicy).toHaveBeenCalledOnce());
    expect(savePolicy.mock.calls[0][2]).toBe(4);
    unmount();
    client.clear();
  });

  it("shows list-cached policy immediately and preserves edited fields and their version after refresh", async () => {
    const pending = Promise.withResolvers<PolicyView>();
    getPolicy.mockReturnValue(pending.promise);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <RuntimePolicyDialog
          accessToken="token"
          environment={environment}
          environments={[environment]}
          policies={[policyView]}
          onOpenRuntimeConfig={vi.fn()}
          onClose={vi.fn()}
        />
      </QueryClientProvider>,
    );
    const field = screen.getByRole("spinbutton", { name: "5 小时额度保留比例 (%)" });
    fireEvent.change(field, { target: { value: "17" } });
    await act(async () =>
      pending.resolve({
        ...policyView,
        version: 4,
        policy: { ...policyView.policy!, routing: { ...policyView.policy!.routing!, quota_reserve_5h_percent: 42 } },
      }),
    );
    await waitFor(() =>
      expect(client.getQueryData<PolicyView>(accountPoolQueryKeys.policy("token", environment.id))?.version).toBe(4),
    );
    expect(screen.getByRole("spinbutton", { name: "5 小时额度保留比例 (%)" })).toHaveValue(17);
    fireEvent.click(screen.getByRole("button", { name: /保存配置|Save configuration/i }));
    await waitFor(() => expect(savePolicy).toHaveBeenCalledTimes(1));
    expect(savePolicy.mock.calls[0][2]).toBe(3);
    expect(savePolicy.mock.calls[0][3].routing.quota_reserve_5h_percent).toBe(17);
    client.clear();
  });

  it("keeps saved fields and version when an older background refresh finishes later", async () => {
    const pending = Promise.withResolvers<PolicyView>();
    getPolicy.mockReturnValue(pending.promise);
    savePolicy.mockResolvedValue({
      ...policyView,
      version: 4,
      policy: { ...policyView.policy!, routing: { ...policyView.policy!.routing!, quota_reserve_5h_percent: 17 } },
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { unmount } = render(
      <QueryClientProvider client={client}>
        <RuntimePolicyDialog
          accessToken="token"
          environment={environment}
          environments={[environment]}
          policies={[policyView]}
          onOpenRuntimeConfig={vi.fn()}
          onClose={vi.fn()}
        />
      </QueryClientProvider>,
    );
    fireEvent.change(screen.getByRole("spinbutton", { name: "5 小时额度保留比例 (%)" }), { target: { value: "17" } });
    fireEvent.click(screen.getByRole("button", { name: /保存配置|Save configuration/i }));
    await waitFor(() => expect(screen.getByRole("button", { name: /保存配置|Save configuration/i })).toBeEnabled());
    await act(async () => pending.resolve(policyView));
    expect(screen.getByRole("spinbutton", { name: "5 小时额度保留比例 (%)" })).toHaveValue(17);
    expect(client.getQueryData<PolicyView>(accountPoolQueryKeys.policy("token", environment.id))?.version).toBe(4);
    fireEvent.click(screen.getByRole("button", { name: /保存配置|Save configuration/i }));
    await waitFor(() => expect(savePolicy).toHaveBeenCalledTimes(2));
    expect(savePolicy.mock.calls[1][2]).toBe(4);
    unmount();
    client.clear();
  });

  it("disables managed identity until the card has a bound credential", async () => {
    const user = userEvent.setup();
    renderDialog([{ ...environment, auth_file_bound: false }]);
    await user.click(await screen.findByRole("combobox", { name: "Codex 指纹收敛模式" }));
    expect(screen.getByRole("option", { name: "托管安装 ID（推荐）" })).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByText(/请先完成这张卡片的 Codex 授权/)).toBeInTheDocument();
    expect(savePolicy).not.toHaveBeenCalled();
  });

  it("saves managed installation identity together with identity confusion", async () => {
    const user = userEvent.setup();
    renderDialog();
    const mode = await screen.findByRole("combobox", { name: "Codex 指纹收敛模式" });
    expect(mode).toHaveTextContent("off");
    const confuse = screen.getByRole("switch", { name: "启用 Codex 身份混淆" });
    expect(confuse).not.toBeChecked();
    await user.click(mode);
    expect(screen.getByRole("option", { name: "设备（遗留，仍改写安装标识）" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "会话（遗留，仍改写会话标识）" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "完整（遗留，仍改写更多请求标识）" })).toBeInTheDocument();
    await user.click(screen.getByRole("option", { name: "托管安装 ID（推荐）" }));
    await user.click(confuse);
    await user.click(screen.getByRole("button", { name: /保存配置|Save configuration/i }));
    await waitFor(() => expect(savePolicy).toHaveBeenCalledOnce());
    expect((savePolicy.mock.calls[0][3] as AccountPolicy).codex).toMatchObject({
      identity_fingerprint_mode: "managed",
      identity_confuse: true,
    });
  });

  it("keeps installation identity and identity confusion off by default", async () => {
    renderDialog();
    expect(await screen.findByRole("combobox", { name: "Codex 指纹收敛模式" })).toHaveTextContent("off");
    expect(screen.getByRole("switch", { name: "启用 Codex 身份混淆" })).not.toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: /保存配置|Save configuration/i }));
    await waitFor(() => expect(savePolicy).toHaveBeenCalledOnce());
    expect((savePolicy.mock.calls[0][3] as AccountPolicy).codex).toBeUndefined();
  });

  it("saves separate reserve windows and controlled passthrough without changing inherited protocols", async () => {
    renderDialog();
    fireEvent.change(await screen.findByRole("spinbutton", { name: "5 小时额度保留比例 (%)" }), {
      target: { value: "10" },
    });
    fireEvent.change(screen.getByRole("spinbutton", { name: "周额度保留比例 (%)" }), { target: { value: "25" } });
    fireEvent.click(screen.getByRole("switch", { name: "开启协议透传" }));
    fireEvent.click(screen.getByRole("button", { name: /保存配置|Save configuration/i }));
    await waitFor(() => expect(savePolicy).toHaveBeenCalledTimes(1));
    const saved = savePolicy.mock.calls[0][3] as AccountPolicy;
    expect(saved.routing).toMatchObject({ quota_reserve_5h_percent: 10, quota_reserve_weekly_percent: 25 });
    expect(saved.transport).toMatchObject({ supported_protocols: null, passthrough_enabled: true });
  });

  it("saves an explicit empty protocol set instead of silently restoring defaults", async () => {
    renderDialog();
    fireEvent.click(await screen.findByRole("switch", { name: "继承默认协议" }));
    fireEvent.click(screen.getByRole("button", { name: /清除全部|Clear all/i }));
    fireEvent.click(screen.getByRole("button", { name: /保存配置|Save configuration/i }));
    await waitFor(() => expect(savePolicy).toHaveBeenCalledTimes(1));
    expect((savePolicy.mock.calls[0][3] as AccountPolicy).transport?.supported_protocols).toEqual([]);
  });

  it("saves a separate read timeout without changing the total timeout or routing", async () => {
    renderDialog();
    const readTimeout = await screen.findByRole("spinbutton", { name: /读取空闲超时|Read idle timeout/i });
    fireEvent.change(readTimeout, { target: { value: "60" } });
    fireEvent.click(screen.getByRole("button", { name: /保存配置|Save configuration/i }));
    await waitFor(() => expect(savePolicy).toHaveBeenCalledTimes(1));
    const saved = savePolicy.mock.calls[0][3] as AccountPolicy;
    expect(saved.transport?.read_timeout_seconds).toBe(60);
    expect(saved.transport?.request_timeout_seconds).toBe(120);
    expect(saved.routing?.strategy).toBe("plan");
  });

  beforeEach(() => {
    void i18n.changeLanguage("zh-CN");
    vi.resetAllMocks();
    getPolicy.mockResolvedValue(policyView);
    savePolicy.mockResolvedValue(policyView);
    getSettings.mockResolvedValue({
      version: 1,
      values: {
        default_route: "auto",
        max_attempts: 3,
        request_timeout_seconds: 120,
        quota_reserve_percent: 0,
        quota_reserve_5h_percent: null,
        quota_reserve_weekly_percent: null,
        quota_snapshot_max_age: 300,
        quota_refresh_interval_minutes: 5,
        common_profiles: [],
        network_profiles: [],
      },
    });
  });

  it("preserves same-card attempts and preferred fallback cards independently of the fallback switch", async () => {
    const user = userEvent.setup();
    const backup = { ...environment, id: "00000000-0000-4000-8000-000000000002", name: "Backup" };
    getPolicy.mockResolvedValue({
      ...policyView,
      policy: {
        ...policyView.policy,
        routing: { strategy: "priority", max_attempts: 5, fallback_enabled: false, preferred_account_ids: [backup.id] },
      },
    });
    renderDialog([environment, backup]);
    await screen.findByText(/以下字段由号池网关的卡级策略执行/);
    expect(screen.getByRole("switch", { name: /故障切换|Failover/i })).not.toBeChecked();
    await user.click(screen.getByRole("button", { name: /保存配置|Save configuration/i }));
    await waitFor(() => expect(savePolicy).toHaveBeenCalledTimes(1));
    expect((savePolicy.mock.calls[0][3] as AccountPolicy).routing).toMatchObject({
      max_attempts: 5,
      fallback_enabled: false,
      preferred_account_ids: [backup.id],
    });
  });

  it("saves card failover when the switch is enabled", async () => {
    const user = userEvent.setup();
    getPolicy.mockResolvedValue({
      ...policyView,
      policy: {
        ...policyView.policy,
        routing: { ...policyView.policy!.routing!, fallback_enabled: false, max_attempts: 2 },
      },
    });
    renderDialog();
    const toggle = await screen.findByRole("switch", { name: /故障切换|Failover/i });
    expect(toggle).not.toBeChecked();
    await user.click(toggle);
    await user.click(screen.getByRole("button", { name: /保存配置|Save configuration/i }));
    await waitFor(() => expect(savePolicy).toHaveBeenCalledTimes(1));
    expect((savePolicy.mock.calls[0][3] as AccountPolicy).routing).toMatchObject({
      fallback_enabled: true,
      max_attempts: 2,
    });
  });

  it("shows runtime failures and preserves supported routing and transport settings", async () => {
    const user = userEvent.setup();
    renderDialog();

    expect(await screen.findByRole("alert")).toHaveTextContent("runtime sync failed");
    expect(screen.getByRole("switch", { name: /调试日志|Debug logging/i })).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: /^WebSocket$/i })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /保存配置|Save configuration/i }));
    await waitFor(() => expect(savePolicy).toHaveBeenCalledTimes(1));
    const saved = savePolicy.mock.calls[0][3] as AccountPolicy;

    expect(saved.routing?.strategy).toBe("plan");
    expect(saved.routing?.fallback_enabled).toBe(true);
    expect(saved.routing?.retryable_statuses).toEqual([408, 429, 500, 502, 503, 504, 529]);
    expect(saved.transport?.websocket).toBe("enabled");
    expect(saved.transport?.debug_log_enabled).toBe(true);
  });

  it("explains routing and transport settings in user-facing language", async () => {
    renderDialog();

    expect(await screen.findByText(/以下字段由号池网关的卡级策略执行/)).toBeInTheDocument();
    expect(screen.getByText(/LiteLLM Router Settings 负责模型级回退和重试/)).toBeInTheDocument();
    expect(screen.getByText(/剩余额度达到或低于|remaining quota reaches/i)).toBeInTheDocument();
    expect(screen.getByText(/认证信息与敏感内容仍会脱敏|credentials and sensitive data redacted/i)).toBeInTheDocument();
  });

  it("shows the same quota detail and route diagnostics as the dashboard card", async () => {
    renderDialog();

    expect(await screen.findByRole("meter", { name: /5 小时额度|5-hour allowance/i })).toHaveAttribute(
      "aria-valuenow",
      "31",
    );
    expect(screen.getByText(/CLIProxyAPI 缓存|CLIProxyAPI cache/i)).toBeInTheDocument();
    expect(screen.getByText(/Clash 端口 7891|Clash port 7891/i)).toBeInTheDocument();
    expect(screen.getByText(/provider quota endpoint rejected/i)).toBeInTheDocument();
  });

  it("toggles retryable HTTP status pills, restores defaults, and shows default compatible protection notice", async () => {
    const user = userEvent.setup();
    const compatCard = {
      ...environment,
      supplier: "openai_compatible" as const,
      channel: "openai_compatible" as const,
    };
    const compatView = {
      ...policyView,
      capabilities: [{ name: "identity", status: "gateway" }] satisfies PolicyView["capabilities"],
    };
    getPolicy.mockResolvedValue(compatView);
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <RuntimePolicyDialog
          accessToken="token"
          environment={compatCard}
          environments={[compatCard]}
          policies={[compatView]}
          onOpenRuntimeConfig={vi.fn()}
          onClose={vi.fn()}
        />
      </QueryClientProvider>,
    );

    expect(await screen.findByText(/默认保护已生效：所有兼容卡出站时都会自动剥离/)).toBeInTheDocument();
    const statusGroup = screen.getByRole("group", { name: "可重试 HTTP 状态码" });
    const pill529 = within(statusGroup).getByRole("button", { name: /529/ });
    expect(pill529).toHaveAttribute("aria-pressed", "true");
    await user.click(pill529);
    expect(pill529).toHaveAttribute("aria-pressed", "false");

    const restore = screen.getByRole("button", { name: "恢复推荐默认" });
    expect(restore).toBeEnabled();
    await user.click(restore);
    expect(pill529).toHaveAttribute("aria-pressed", "true");

    await user.click(pill529);
    await user.click(screen.getByRole("button", { name: "保存配置" }));
    await waitFor(() => expect(savePolicy).toHaveBeenCalledOnce());
    expect((savePolicy.mock.calls[0][3] as AccountPolicy).routing?.retryable_statuses).toEqual([
      408, 429, 500, 502, 503, 504,
    ]);
  });

  it("inherits global runtime settings when editing a virgin version-0 card policy", async () => {
    const user = userEvent.setup();
    getPolicy.mockResolvedValue({
      ...policyView,
      version: 0,
      policy: {
        group: "",
        tags: [],
        excluded_models: [],
        model_aliases: [],
        routing: { strategy: "auto", max_attempts: 1, quota_reserve_percent: 0, quota_snapshot_max_age: 300 },
        transport: { request_timeout_seconds: 120, debug_log_enabled: false },
      },
    });
    getSettings.mockResolvedValue({
      version: 5,
      values: {
        default_route: "quota",
        max_attempts: 3,
        request_timeout_seconds: 600,
        quota_reserve_percent: 10,
        quota_reserve_5h_percent: 5,
        quota_reserve_weekly_percent: 15,
        quota_snapshot_max_age: 900,
        quota_refresh_interval_minutes: 5,
        common_profiles: [],
        network_profiles: [],
      },
    });
    renderDialog();

    const timeoutInput = await screen.findByRole("spinbutton", { name: /请求超时|Request timeout/i });
    expect(timeoutInput).toHaveValue(600);
    expect(screen.getByRole("spinbutton", { name: /最多尝试次数|Maximum attempts/i })).toHaveValue(3);

    await user.click(screen.getByRole("button", { name: /保存配置|Save configuration/i }));
    await waitFor(() => expect(savePolicy).toHaveBeenCalledTimes(1));
    const saved = savePolicy.mock.calls[0][3] as AccountPolicy;
    expect(saved.transport?.request_timeout_seconds).toBe(600);
    expect(saved.routing).toMatchObject({
      strategy: "quota",
      max_attempts: 3,
      quota_reserve_percent: 10,
      quota_reserve_5h_percent: 5,
      quota_reserve_weekly_percent: 15,
      quota_snapshot_max_age: 900,
    });
  });

  it("prefers card-scoped non-inheriting network and common profiles for version-0 policies", async () => {
    const user = userEvent.setup();
    getPolicy.mockResolvedValue({
      ...policyView,
      version: 0,
      policy: {
        group: "",
        tags: [],
        excluded_models: [],
        model_aliases: [],
        routing: { strategy: "auto", max_attempts: 1 },
        transport: { request_timeout_seconds: 120 },
      },
    });
    getSettings.mockResolvedValue({
      version: 6,
      values: {
        default_route: "auto",
        max_attempts: 3,
        request_timeout_seconds: 600,
        quota_reserve_percent: 0,
        quota_reserve_5h_percent: null,
        quota_reserve_weekly_percent: null,
        quota_snapshot_max_age: 300,
        quota_refresh_interval_minutes: 5,
        common_profiles: [
          {
            id: "common-1",
            name: "Common",
            inherit_global: false,
            card_ids: [environment.id],
            values: { default_route: "priority", default_concurrency_limit: 2, default_model_discovery: true },
          },
        ],
        network_profiles: [
          {
            id: "net-1",
            name: "Long",
            inherit_global: false,
            card_ids: [environment.id],
            values: { default_proxy_profile_id: null, max_attempts: 4, request_timeout_seconds: 480, websocket_enabled: false },
          },
        ],
      },
    });
    renderDialog();

    expect(await screen.findByRole("spinbutton", { name: /请求超时|Request timeout/i })).toHaveValue(480);
    expect(screen.getByRole("spinbutton", { name: /最多尝试次数|Maximum attempts/i })).toHaveValue(4);

    await user.click(screen.getByRole("button", { name: /保存配置|Save configuration/i }));
    await waitFor(() => expect(savePolicy).toHaveBeenCalledTimes(1));
    const saved = savePolicy.mock.calls[0][3] as AccountPolicy;
    expect(saved.transport?.request_timeout_seconds).toBe(480);
    const expectedRouting = { strategy: "priority", max_attempts: 4 };
    expect(saved.routing).toMatchObject(expectedRouting);
  });

  it("falls back to form defaults when runtime settings lookup fails for a version-0 policy", async () => {
    getPolicy.mockResolvedValue({
      ...policyView,
      version: 0,
      policy: null,
    });
    getSettings.mockRejectedValue(new Error("settings unavailable"));
    renderDialog();

    expect(await screen.findByRole("spinbutton", { name: /请求超时|Request timeout/i })).toHaveValue(120);
    expect(screen.getByRole("spinbutton", { name: /最多尝试次数|Maximum attempts/i })).toHaveValue(1);
  });
});
