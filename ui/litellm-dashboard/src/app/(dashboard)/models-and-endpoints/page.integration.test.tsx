/* @vitest-environment jsdom */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import i18next from "@/i18n";
import ModelsAndEndpointsPage from "./page";

vi.mock("./panels/AllModelsPanel", () => ({ default: () => <div data-testid="panel-all-models" /> }));
vi.mock("./panels/AddModelPanel", () => ({ default: () => <div data-testid="panel-add" /> }));
vi.mock("./panels/AutoRoutersTabPanel", () => ({ default: () => <div data-testid="panel-auto-routers" /> }));
vi.mock("./panels/LlmCredentialsPanel", () => ({ default: () => <div data-testid="panel-credentials" /> }));
vi.mock("./panels/PassThroughPanel", () => ({ default: () => <div data-testid="panel-pass-through" /> }));
vi.mock("./panels/HealthStatusPanel", () => ({ default: () => <div data-testid="panel-health" /> }));
vi.mock("./panels/PriceDataPanel", () => ({ default: () => <div data-testid="panel-price" /> }));

const searchState = { value: "" };
vi.mock("next/navigation", () => ({ useSearchParams: () => new URLSearchParams(searchState.value) }));

const detailState = { modelId: null as string | null, teamId: null as string | null };
vi.mock("./detailNavigation", () => ({
  useModelDetailRouting: () => ({ ...detailState, close: vi.fn(), openModel: vi.fn(), openTeam: vi.fn() }),
}));

vi.mock("@/components/molecules/cost_optimization_feedback_banner", () => ({ default: () => null }));
vi.mock("@/components/model_info_view", () => ({
  default: ({ modelId }: { modelId: string }) => <div data-testid="model-info">model:{modelId}</div>,
}));
vi.mock("@/components/team/TeamInfo", () => ({
  default: ({ teamId }: { teamId: string }) => <div data-testid="team-info">team:{teamId}</div>,
}));

const mockUseAuthorized = vi.fn();
vi.mock("@/app/(dashboard)/hooks/useAuthorized", () => ({ default: () => mockUseAuthorized() }));
vi.mock("@/app/(dashboard)/hooks/teams/useTeams", () => ({ useTeams: () => ({ data: [] }) }));
vi.mock("@/app/(dashboard)/hooks/uiSettings/useUISettings", () => ({
  useUISettings: () => ({ data: { values: {} } }),
}));
vi.mock("./useModelDashboardData", () => ({
  useModelDashboardData: () => ({ availableModelAccessGroups: [], allModelsOnProxy: [], availableModelGroups: [] }),
}));

const ADMIN = { accessToken: "at", token: "t", userRole: "Admin", userId: "u1", premiumUser: false };
const NON_ADMIN = { accessToken: "at", token: "t", userRole: "Internal User", userId: "u1", premiumUser: false };

const renderPage = () => {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <ModelsAndEndpointsPage />
    </QueryClientProvider>,
  );
};

describe("ModelsAndEndpointsPage", () => {
  beforeEach(async () => {
    await i18next.changeLanguage("en");
    searchState.value = "";
    detailState.modelId = null;
    detailState.teamId = null;
    mockUseAuthorized.mockReturnValue(ADMIN);
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    (global as any).ResizeObserver = class {
      observe() {}
      unobserve() {}
      disconnect() {}
    };
  });
  afterEach(() => vi.unstubAllGlobals());

  it("renders the admin tab bar and the All Models panel by default", () => {
    const { getByRole, getByTestId } = renderPage();
    expect(getByRole("tab", { name: "All Models" })).toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: "LLM Credentials" })).not.toBeInTheDocument();
    expect(getByRole("tab", { name: "Health Status" })).toBeInTheDocument();
    expect(getByTestId("panel-all-models")).toBeInTheDocument();
  });

  it("opens advanced connections on demand and retains advanced deep links", async () => {
    searchState.value = "tab=llm-credentials";
    const user = userEvent.setup();
    renderPage();
    expect(screen.getByRole("button", { name: "Advanced connections and routing" })).toHaveAttribute("aria-expanded", "true");
    expect(await screen.findByTestId("panel-credentials")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Advanced connections and routing" }));
    expect(screen.getByRole("tab", { name: "All Models" })).toHaveAttribute("aria-selected", "true");
    expect(screen.queryByRole("tab", { name: "LLM Credentials" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Advanced connections and routing" }));
    await user.click(screen.getByRole("tab", { name: "LLM Credentials" }));
    expect(await screen.findByTestId("panel-credentials")).toBeVisible();
  });

  it("keeps each panel named by its tab across advanced navigation", async () => {
    const user = userEvent.setup();
    renderPage();
    expect(screen.getByRole("tabpanel", { name: "All Models" })).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Advanced connections and routing" }));
    await user.click(screen.getByRole("tab", { name: "LLM Credentials" }));
    expect(screen.getByRole("tabpanel", { name: "LLM Credentials" })).toBeVisible();
    await user.click(screen.getByRole("tab", { name: "All Models" }));
    expect(screen.getByRole("tabpanel", { name: "All Models" })).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Advanced connections and routing" }));
    expect(screen.getByRole("tabpanel", { name: "All Models" })).toBeVisible();
  });

  it("falls back to All Models for retired tabs and ignores legacy modal parameters", async () => {
    searchState.value = "tab=retry-settings&account_policy=true";
    renderPage();
    expect(await screen.findByTestId("panel-all-models")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("switches tabs in-memory, mounting only the active panel", async () => {
    const user = userEvent.setup();
    const { getByRole, findByTestId, queryByTestId } = renderPage();
    await user.click(getByRole("tab", { name: "Health Status" }));
    expect(await findByTestId("panel-health")).toBeInTheDocument();
    expect(queryByTestId("panel-all-models")).not.toBeInTheDocument();
  });

  it("looks up model prices for the enabled cards and displays a single model with its card count", async () => {
    await import("./panels/EnabledModelPricesPanel");
    const card = { enabled: true, supplier: "anthropic_claude", enabled_models: ["claude-example", "unpriced"] };
    let secondEnabled = true;
    const fetchMock = vi.fn(async (input: string) => {
      if (input.endsWith("/account_pool/environments")) {
        return Response.json([
          { ...card, id: "one" },
          { ...card, id: "two", enabled: secondEnabled, enabled_models: ["claude-example"] },
        ]);
      }
      if (input.endsWith("/public/litellm_model_cost_map")) {
        return Response.json({
          "claude-example": { litellm_provider: "anthropic", input_cost_per_token: 0.000003 },
        });
      }
      return new Response(null, { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    renderPage();
    expect(fetchMock).not.toHaveBeenCalled();

    await user.click(screen.getByRole("tab", { name: "Enabled Model Prices" }));

    const panel = within(screen.getByRole("tabpanel", { name: "Enabled Model Prices" }));
    const priced = within(await panel.findByRole("row", { name: /anthropic\/claude-example/ }));
    expect(priced.getByRole("cell", { name: "2" })).toBeVisible();
    expect(priced.getByRole("cell", { name: "3" })).toBeVisible();
    expect(panel.getByRole("cell", { name: "No matching price" })).toBeVisible();

    secondEnabled = false;
    await user.click(screen.getByRole("button", { name: "Refresh models" }));
    expect(await priced.findByRole("cell", { name: "1" })).toBeVisible();
  });

  it("shows BaseLLM reference and OpenCode published prices on the Enabled Model Prices panel", async () => {
    await import("./panels/EnabledModelPricesPanel");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        if (input.endsWith("/account_pool/environments")) {
          return Response.json([
            {
              id: "glm-cn",
              enabled: true,
              supplier: "openai_compatible",
              provider_family: "glm",
              catalog_providers: ["bigmodel.cn"],
              enabled_models: ["glm-4.5-air"],
            },
            {
              id: "zen",
              enabled: true,
              supplier: "openai_compatible",
              catalog_providers: ["opencode"],
              enabled_models: ["glm-5.3"],
              published_prices: [{ model: "glm-5.3", input: 0.56, output: 1.76, cache_read: 0.104, cache_write: null }],
            },
          ]);
        }
        if (input.endsWith("/public/litellm_model_cost_map")) {
          return Response.json({});
        }
        return new Response(null, { status: 404 });
      }),
    );
    const user = userEvent.setup();
    renderPage();

    await user.click(screen.getByRole("tab", { name: "Enabled Model Prices" }));
    const panel = within(screen.getByRole("tabpanel", { name: "Enabled Model Prices" }));

    const basellmRow = within(await panel.findByRole("row", { name: /glm\/glm-4\.5-air/ }));
    expect(basellmRow.getByRole("cell", { name: "CNY / 1M" })).toBeVisible();
    expect(basellmRow.getByRole("cell", { name: "BaseLLM reference" })).toBeVisible();

    const opencodeRow = within(await panel.findByRole("row", { name: /opencode\/glm-5\.3/ }));
    expect(opencodeRow.getByRole("cell", { name: "USD / 1M" })).toBeVisible();
    expect(opencodeRow.getByRole("cell", { name: "Published by provider" })).toBeVisible();
  });

  it("renders the model detail overlay from the ?model drill-in and hides the tabs", async () => {
    detailState.modelId = "abc-123";
    const { findByTestId, queryByRole } = renderPage();
    expect(await findByTestId("model-info")).toHaveTextContent("model:abc-123");
    expect(queryByRole("tab", { name: "All Models" })).not.toBeInTheDocument();
  });

  it("renders the team detail overlay from the ?team drill-in", async () => {
    detailState.teamId = "team-9";
    const { findByTestId } = renderPage();
    expect(await findByTestId("team-info")).toHaveTextContent("team:team-9");
  });

  it("hides admin-only tabs for a non-admin user", () => {
    mockUseAuthorized.mockReturnValue(NON_ADMIN);
    searchState.value = "tab=enabled-prices";
    const { queryByRole } = renderPage();
    expect(queryByRole("tab", { name: "LLM Credentials" })).not.toBeInTheDocument();
    expect(queryByRole("tab", { name: "Health Status" })).not.toBeInTheDocument();
    expect(queryByRole("tab", { name: "Enabled Model Prices" })).not.toBeInTheDocument();
    expect(screen.getByRole("tabpanel", { name: "Your Models" })).toBeVisible();
  });

  it("renders Chinese model management labels when Chinese is selected", async () => {
    await i18next.changeLanguage("zh-CN");

    const { getByRole } = renderPage();

    expect(getByRole("heading", { name: "模型管理" })).toBeInTheDocument();
    expect(getByRole("tab", { name: "添加模型" })).toBeInTheDocument();
  });

  // Auto-routers are excluded from the All Models table, so this tab is their home: the only
  // place in the product to list, create, edit or delete one.
  describe("Auto-Routers tab", () => {
    it("sits third, after All Models and Add Model", () => {
      const { getAllByRole } = renderPage();

      const tabs = getAllByRole("tab").map((tab) => tab.textContent);
      expect(tabs[0]).toContain("All Models");
      expect(tabs[1]).toBe("Add Model");
      expect(tabs[2]).toContain("Auto-Routers");
      // Badged Beta while the tab settles; BetaBadge renders the label text.
      expect(tabs[2]).toContain("Beta");
    });

    it("renders its panel when selected", async () => {
      const user = userEvent.setup();
      const { getByRole, findByTestId } = renderPage();

      await user.click(getByRole("tab", { name: /Auto-Routers/ }));
      expect(await findByTestId("panel-auto-routers")).toBeInTheDocument();
    });

    it("is hidden from non-admins, who cannot write models", () => {
      mockUseAuthorized.mockReturnValue(NON_ADMIN);
      const { queryByRole } = renderPage();

      expect(queryByRole("tab", { name: /Auto-Routers/ })).not.toBeInTheDocument();
    });
  });

  it("blocks EnabledModelPricesPanel requests and output for view-only admins", async () => {
    const { default: EnabledModelPricesPanel } = await import("./panels/EnabledModelPricesPanel");
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    mockUseAuthorized.mockReturnValue({ ...ADMIN, isViewOnly: true });
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    const { container } = render(
      <QueryClientProvider client={queryClient}>
        <EnabledModelPricesPanel />
      </QueryClientProvider>,
    );
    expect(container).toBeEmptyDOMElement();
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
