# 号池参考价来源 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 号池卡片按固定顺序显示参考价：卡片公布的价、核实过的价、BaseLLM 人民币价、LiteLLM 运行时表、BaseLLM 美元价

**Architecture:** Manager 在刷新 OpenCode 卡片的模型列表时把上游报价存进卡片记录，代理层原样转给页面。BaseLLM 价目表由一条刷新脚本生成快照文件，随前端打包，运行时不联网。前端的价格目录函数按来源优先级合并这些行，现有查价索引和页面不用改查法

**Tech Stack:** Python 3.12、Pydantic 2、httpx、pytest、mutmut 3.5.0、TypeScript、zod 4、Vitest

**Spec:** `docs/superpowers/specs/2026-12-05-account-pool-reference-prices-design.md`

## Global Constraints

- 行宽上限 120。变量加 `Final`，不重新赋值，不用 `Any`，TypedDict 字段加 `ReadOnly`
- 新增源码文件开头写一句中文文件说明，除此之外不加注释
- 不改网关计价、日志费用、`_USD_CATALOG_PROVIDERS`、路由和 LiteLLM 自己的价格表
- 不做数据库迁移。卡片记录整块存在 `payload jsonb`，新字段带默认值
- 不把人民币和美元互相折算，不显示没有人民币标记的国内价
- 文档和提交说明不用表情符号、不用「—」和「→」、段末不加句号
- 提交不加任何 Claude 署名。只在用户明确要求时才推送

## Review Focus

1. OpenCode `/models` 里 `cost` 是字符串、布尔、数组，或 `cost.text` 为空时，模型发现照常成功，该型号没有价。测试放在任务 2
2. 两张 OpenCode 卡片对同一型号报出不同的价时，两行都列出，估算因为无法确定费率而不出金额。测试放在任务 6
3. 分档阈值正好等于输入长度时用高档价，基础行写「小于」，档位行写「达到」。测试放在任务 5
4. 打包的快照结构不对时，页面照常打开，只是没有 BaseLLM 的价，同时单测因为真实快照为空而失败。测试放在任务 5
5. 旧 Manager 或旧代理不带 `published_prices` 时，新版本把卡片当作没有公布价，其余价格照常。测试放在任务 3

---

### Task 1: 登记三个新地址的目录代号

**Files:**
- Modify: `account-pool/account_pool/provider_families.py`（`_ENDPOINT_CATALOGS`）
- Test: `account-pool/tests/account_pool/test_provider_families.py`（新建）

**Interfaces:**
- Produces: `catalog_providers(record)` 对 `https://api.moonshot.cn/v1` 返回 `("moonshot_cn",)`，对 `https://api.minimax.cn/v1` 返回 `("minimax_cn",)`，对 `https://ark.cn-beijing.volces.com/api/v3` 返回 `("volcengine",)`

- [ ] **Step 1: 写失败的测试**

```python
@pytest.mark.parametrize(("base_url", "catalog"), [
    ("https://api.moonshot.cn/v1", "moonshot_cn"),
    ("https://api.moonshot.cn/v1/", "moonshot_cn"),
    ("https://api.minimax.cn/v1", "minimax_cn"),
    ("https://ark.cn-beijing.volces.com/api/v3", "volcengine"),
])
def test_domestic_pay_as_you_go_bases_get_a_price_catalog(base_url: str, catalog: str) -> None:
    assert catalog_providers(_compatible(base_url)) == (catalog,)


def test_existing_catalogs_are_unchanged() -> None:
    assert catalog_providers(_compatible("https://opencode.ai/zen/v1")) == ("opencode",)
    assert catalog_providers(_compatible("https://api.example.com/v1")) == ()
```

- [ ] **Step 2: 运行，确认失败**

Run: `.venv/Scripts/python.exe -m pytest account-pool/tests/account_pool/test_provider_families.py -q`
Expected: 4 项失败，实际得到 `()`

- [ ] **Step 3: 在 `_ENDPOINT_CATALOGS` 加三行**

`"https://api.moonshot.cn/v1": ("moonshot_cn",)`、`"https://api.minimax.cn/v1": ("minimax_cn",)`、`"https://ark.cn-beijing.volces.com/api/v3": ("volcengine",)`

- [ ] **Step 4: 运行，确认通过**

Run: 同 Step 2。Expected: 全部通过

- [ ] **Step 5: 提交** `git commit -m "feat(account-pool): register domestic pay-as-you-go price catalogs"`

### Task 2: Manager 采集 OpenCode 公布价

**Files:**
- Modify: `account-pool/account_pool/domain.py`（`PublishedModelPrice`、`EnvironmentRecord`、`EnvironmentView`、`to_view`）
- Modify: `account-pool/account_pool/channels/openai_compatible.py`（`_Model`、`_ModelCatalog`、`_request_models`、`_discover_models`、`read_account`）
- Test: `account-pool/tests/account_pool/test_openai_compatible.py`、`account-pool/tests/account_pool/test_contracts.py`

**Interfaces:**
- Produces: `domain.PublishedModelPrice`，frozen，字段 `model: str`、`input: float`、`output: float`、`cache_read: float | None`、`cache_write: float | None`，四个数都是 `ge=0, allow_inf_nan=False`
- Produces: `EnvironmentRecord.published_prices` 和 `EnvironmentView.published_prices`，类型 `tuple[PublishedModelPrice, ...] = ()`，视图带 `exclude_if=lambda value: not value`
- Produces: `_ModelCatalog(models: tuple[str, ...], prices: tuple[PublishedModelPrice, ...])`，`_request_models` 和 `_discover_models` 改为返回它，前者仍然可能返回 `None`

- [ ] **Step 1: 写失败的测试**

在 `test_openai_compatible.py` 里用 `httpx.MockTransport` 返回带 `cost` 的 `/models`，通过 `channel.read_account(record)` 断言：

```python
OPencode_LIST = {"data": [
    {"id": "glm-5.3", "cost": {"text": {"input": {"price": 0.56, "cache": {"read": 0.104, "write": 0}}, "output": {"price": 1.76}}}},
    {"id": "no-cost"},
    {"id": "bad-cost", "cost": "0.5"},
    {"id": "text-null", "cost": {"text": None, "output": {"price": 1}}},
    {"id": "negative", "cost": {"text": {"input": {"price": -1}}, "output": {"price": 1}}},
    {"id": "string-price", "cost": {"text": {"input": {"price": "1.4"}}, "output": {"price": 4.4}}},
]}

def test_opencode_model_list_prices_are_kept_on_the_card_by_upstream_name() -> None:
    record = refreshed("https://opencode.ai/zen/v1", OPencode_LIST, prefix="pool:")
    assert record.published_prices == (
        PublishedModelPrice(model="glm-5.3", input=0.56, output=1.76, cache_read=0.104, cache_write=0.0),
    )
    assert record.available_models == ("pool:glm-5.3", ...其余五个)


def test_other_upstreams_with_the_same_cost_fields_are_not_priced() -> None:
    assert refreshed("https://api.example.com/v1", OPencode_LIST).published_prices == ()


def test_failed_model_list_keeps_the_last_published_prices() -> None:
    # 第一次成功，第二次返回 503
    assert failed_refresh.published_prices == first.published_prices


def test_published_prices_survive_the_repository_round_trip() -> None:
    assert MemoryRepository(record).records[record.id].published_prices == record.published_prices
```

`bad-cost`、`text-null`、`negative`、`string-price` 四个型号出现在 `available_models` 里，但没有价。在 `test_contracts.py` 加一条：带价的记录经 `to_view` 输出 `published_prices`，原有的全量字典断言保持不变

- [ ] **Step 2: 运行，确认失败**

Run: `.venv/Scripts/python.exe -m pytest account-pool/tests/account_pool/test_openai_compatible.py account-pool/tests/account_pool/test_contracts.py -q`
Expected: 新用例失败，报 `published_prices` 属性不存在

- [ ] **Step 3: 实现后端**

`_Model` 加 `cost: JsonValue | None = None`。`_request_models` 解析成功时用 `TypeAdapter(PublishedModelPrice).validate_python(..., strict=True)` 逐个取价，`ValidationError` 只跳过该型号。`_discover_models` 只在 `catalog_providers(record)` 含 `opencode` 或 `opencode_go` 时保留价格。`read_account` 在成功的分支写入 `published_prices`，请求失败时沿用 `record.published_prices`

- [ ] **Step 4: 运行，确认通过**

Run: 同 Step 2。Expected: 全部通过

- [ ] **Step 5: 提交** `git commit -m "feat(account-pool): keep OpenCode published prices on the card"`

### Task 3: 代理层转出公布价

**Files:**
- Modify: `litellm/proxy/management_endpoints/account_pool_endpoints.py`
- Modify: `ui/litellm-dashboard/src/lib/http/schema.d.ts`（执行 `npm run gen:api` 生成，不手改）
- Test: `tests/test_litellm/proxy/management_endpoints/test_account_pool_endpoints.py`

**Interfaces:**
- Produces: `AccountPoolPublishedModelPrice`，frozen，字段同 `PublishedModelPrice`
- Produces: `AccountPoolEnvironment.published_prices: tuple[AccountPoolPublishedModelPrice, ...]`，默认空元组，为空时不输出

- [ ] **Step 1: 写失败的测试**

```python
def test_card_response_keeps_published_prices_and_omits_them_when_empty() -> None:
    priced = {"id": "...", "published_prices": [{"model": "glm-5.3", "input": 0.56, "output": 1.76, "cache_read": 0.104}]}
    assert _ENVIRONMENT.validate_python(priced).model_dump(mode="json")["published_prices"] == [...]
    assert "published_prices" not in _ENVIRONMENT.validate_python({"id": "..."}).model_dump(mode="json")
```

- [ ] **Step 2: 运行，确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/test_litellm/proxy/management_endpoints/test_account_pool_endpoints.py -k published_prices -q`
Expected: 失败

- [ ] **Step 3: 加模型和字段，生成类型**

Run: `cd ui/litellm-dashboard && npm run gen:api`，然后 `git diff --stat ui/litellm-dashboard/src/lib/http/schema.d.ts`，只应出现 `published_prices` 相关的差异

- [ ] **Step 4: 运行，确认通过，并跑一遍该文件全部用例**

- [ ] **Step 5: 提交** `git commit -m "feat(account-pool): expose published prices through the proxy card model"`

### Task 4: BaseLLM 快照刷新脚本

**Files:**
- Create: `scripts/sync_basellm_reference_prices.py`
- Create: `ui/litellm-dashboard/src/app/(dashboard)/models-and-endpoints/utils/basellmReferencePrices.json`
- Create: `tests/test_litellm/test_sync_basellm_reference_prices.py`
- Create: `tests/test_litellm/fixtures/basellm_sync/`（录制的 `all.json` 和 `manifest.json` 样例）

**Interfaces:**
- Produces: `CATALOGS: Mapping[str, tuple[str, bool]]`，目录代号到「BaseLLM 厂商、是否国内站」
- Produces: `build_snapshot(document: object, manifest: object, source_sha256: str) -> Snapshot`
- Produces: `SnapshotChange(added: tuple[str, ...], removed: tuple[str, ...], changed: tuple[str, ...], dropped: Mapping[str, int])`，由 `describe_change(previous: object, current: Snapshot) -> SnapshotChange` 得到
- Produces: `main(argv) -> int`，默认写入快照，`--all-json` 和 `--manifest-json` 指定本地文件代替下载
- 快照里每个型号的字段：`input`、`output`、`cache_read`、`cache_write`、`currency`（统一写成 `CNY` 或 `USD`）、`tiers`（每项含 `input`、`output`、可选的 `cache_read` 和 `cache_write`，以及 `tier: {size, type}`）

- [ ] **Step 1: 写失败的测试**

用例覆盖：只保留对照表里的厂商和按 Token 计价且币种符合的型号。两次运行的输出字节相同。下载失败、顶层结构不对、字段类型不对、`tier.type` 不是 `context`、`currency` 是别的值、厂商缺失、某个厂商保留 0 个型号，这几种情况 `main` 返回非零且目标文件不存在或保持原样。`describe_change` 的数量和实际差异一致

- [ ] **Step 2: 运行，确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/test_litellm/test_sync_basellm_reference_prices.py -q`
Expected: 导入脚本失败

- [ ] **Step 3: 实现脚本**

数据校验用 Pydantic 模型，数字字段 `strict=True`。没有 `input` 和 `output` 的 `cost` 视为非按 Token 计价，丢弃并计数。输出用 `sort_keys=True` 和固定缩进，末尾带换行。失败时打印 `SYNC FAILED: <原因>` 并返回 1

- [ ] **Step 4: 运行测试，确认通过**

- [ ] **Step 5: 真实跑一次脚本生成快照**

Run: `.venv/Scripts/python.exe scripts/sync_basellm_reference_prices.py`
Expected: 打印 7 家厂商的型号数和变更摘要，快照文件生成。国内站只有 `CNY` 行

- [ ] **Step 6: 提交** `git commit -m "feat(account-pool): add BaseLLM reference price snapshot sync script"`

### Task 5: 前端加载 BaseLLM 快照

**Files:**
- Create: `ui/litellm-dashboard/src/app/(dashboard)/models-and-endpoints/utils/basellmPrices.ts`
- Modify: `ui/litellm-dashboard/src/app/(dashboard)/models-and-endpoints/utils/modelPriceCatalog.ts`（`PriceRow.source` 加 `"provider" | "basellm"`）
- Test: `ui/litellm-dashboard/src/app/(dashboard)/models-and-endpoints/utils/basellmPrices.test.ts`

**Interfaces:**
- Produces: `basellmPriceRows(snapshot: unknown): PriceRow[]`，结构不合法时返回空数组
- Produces: `basellmPrices: readonly PriceRow[]`，由打包的快照生成

- [ ] **Step 1: 写失败的测试**

断言：国内站目录只出 `CNY` 行，国际站目录只出 `USD` 行。`glm-5` 拆成两行，`tier` 分别是 `input <32K` 和 `input ≥32K`。两个档位的型号得到三行，中间一行是 `32K ≤ input <128K`。档位没带 `cache_read` 时沿用基础价的缓存价。`model` 是 `bigmodel.cn/glm-5`。`zai` 的行 `region` 是 `International`，其余为空。`source` 是 `basellm`。非法快照返回 `[]`。打包的真实快照里 `bigmodel.cn/glm-5.3` 是输入 8、缓存 2、输出 28，并且没有任何国内站目录的 `USD` 行

- [ ] **Step 2: 运行，确认失败**

Run: `cd ui/litellm-dashboard && npx vitest run --project unit "src/app/(dashboard)/models-and-endpoints/utils/basellmPrices.test.ts"`
Expected: 找不到模块

- [ ] **Step 3: 用 zod 实现加载器**

- [ ] **Step 4: 运行，确认通过**

- [ ] **Step 5: 提交** `git commit -m "feat(ui): load the BaseLLM reference price snapshot"`

### Task 6: 公布价行和查价顺序

**Files:**
- Create: `ui/litellm-dashboard/src/app/(dashboard)/models-and-endpoints/utils/publishedPrices.ts`
- Modify: `ui/litellm-dashboard/src/app/(dashboard)/models-and-endpoints/utils/modelPriceCatalog.ts`
- Test: `ui/litellm-dashboard/src/app/(dashboard)/models-and-endpoints/utils/modelPriceCatalog.test.ts`（新建），扩展 `enabledModelPrices.test.ts`、`src/features/account-pool/utils/cardReferenceSpend.test.ts`

**Interfaces:**
- Consumes: 任务 3 生成的 `AccountPoolEnvironment["published_prices"]`
- Produces: `PublishedPriceCard = Pick<AccountPoolEnvironment, "catalog_providers" | "published_prices">`
- Produces: `publishedPriceRows(cards: readonly PublishedPriceCard[]): PriceRow[]`，键是「目录代号/上游模型名」，币种 `USD`，`source` 是 `provider`，内容相同的行去重
- Produces: `modelPriceCatalog(map: Record<string, unknown> = {}, cards: readonly PublishedPriceCard[] = []): PriceRow[]`，删掉 `referenceKey` 和 `present`

- [ ] **Step 1: 写失败的测试**

`modelPriceCatalog.test.ts` 断言：核实价盖过 BaseLLM 和运行时表。国内站的 BaseLLM 价盖过运行时表。国际站的运行时表盖过 BaseLLM。部署条目永远保留，并且不挡住同型号的其他行。运行时表为空时仍然有核实价和 BaseLLM 价。同一型号同一档位不出现重复行。Review Focus 第 2 条：两张卡片对 `opencode/glm-5.3` 报不同的价时，行里两条都在，`cardReferenceSpend` 对这个型号不出金额

`enabledModelPrices.test.ts` 加：OpenCode 卡片从公布价取到行，带前缀时按上游名匹配，停用的卡片在面板里不列，价格行完全相同的两张卡片合并后不重复

`cardReferenceSpend.test.ts` 加：OpenCode 卡片的用量按公布价估出美元金额

- [ ] **Step 2: 运行，确认失败**

Run: `cd ui/litellm-dashboard && npx vitest run --project unit "src/app/(dashboard)/models-and-endpoints/utils" src/features/account-pool/utils/cardReferenceSpend.test.ts --maxWorkers 2`
Expected: 新用例失败

- [ ] **Step 3: 实现**

`modelPriceCatalog` 按「部署条目、公布价、核实价、BaseLLM 人民币价、运行时表、BaseLLM 美元价」的顺序取行。除部署条目外，一个型号被前面的来源取走后，后面的来源不再提供它

- [ ] **Step 4: 运行，确认通过**

- [ ] **Step 5: 提交** `git commit -m "feat(ui): order reference prices by source and merge published prices"`

### Task 7: 页面接入和文案

**Files:**
- Modify: `ui/litellm-dashboard/src/app/(dashboard)/account-pool/page.tsx`
- Modify: `ui/litellm-dashboard/src/app/(dashboard)/models-and-endpoints/components/AllModelsTab.tsx`
- Modify: `ui/litellm-dashboard/src/app/(dashboard)/models-and-endpoints/components/PriceDataManagementTab.tsx`
- Modify: `ui/litellm-dashboard/src/app/(dashboard)/models-and-endpoints/panels/EnabledModelPricesPanel.tsx`
- Modify: `ui/litellm-dashboard/src/locales/en.json`、`zh-CN.json`（`models.catalog.provider`、`models.catalog.basellm`）
- Test: `ui/litellm-dashboard/src/app/(dashboard)/account-pool/page.integration.test.tsx`、`ui/litellm-dashboard/src/app/(dashboard)/models-and-endpoints/page.integration.test.tsx`

**Interfaces:**
- Consumes: `modelPriceCatalog(map, cards)`，`cards` 是全部卡片，含已停用的

- [ ] **Step 1: 写失败的集成测试**

号池页：卡片带 `published_prices` 时，「已启用模型价格」出现美元价。模型和端点页：启用价格面板出现 `BaseLLM 参考价` 的行和 `OpenCode 公布价` 的行

- [ ] **Step 2: 运行，确认失败**

Run: `cd ui/litellm-dashboard && npx vitest run --project integration "src/app/(dashboard)/account-pool/page.integration.test.tsx" "src/app/(dashboard)/models-and-endpoints/page.integration.test.tsx" --maxWorkers 2`

- [ ] **Step 3: 四个调用点传入卡片**

`AllModelsTab` 用 `canManageAccountPool(userRole, isViewOnly)` 判断后才读取卡片，其他用户不发卡片请求。文案两条：英文 `Published by provider`、`BaseLLM reference`，中文「OpenCode 公布价」「BaseLLM 参考价」

- [ ] **Step 4: 运行，确认通过**

- [ ] **Step 5: 提交** `git commit -m "feat(ui): show BaseLLM and published prices on the pool pages"`

### Task 8: 文档同步

**Files:**
- Modify: `docs/handbook/modules/dashboard-api.md`、`docs/handbook/troubleshooting.md`、`account-pool/MAINTENANCE.md`

- [ ] **Step 1: 更新三份文档**，内容按设计文档「文档同步」一节

- [ ] **Step 2: 提交** `git commit -m "docs(account-pool): describe reference price sources and snapshot refresh"`

### Task 9: 整体验证

- [ ] **Step 1: 静态检查**，按设计文档列出的命令逐项执行，结果分开记录
- [ ] **Step 2: 变异测试**，后端改动的文件用 mutmut 3.5.0 跑，杀死率目标不低于 90%。前端手工改坏币种判断、档位边界、来源优先级，确认测试变红
- [ ] **Step 3: 本机真实跑通**，按设计文档的 curl 步骤执行，缺 Key 的项标「未验证」
- [ ] **Step 4: 在 `account-pool/MAINTENANCE.md` 追加带日期的验证记录并提交**
