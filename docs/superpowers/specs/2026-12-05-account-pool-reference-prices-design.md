# 号池参考价来源设计：BaseLLM 价目表与 OpenCode 公布价

基点：分支 `CLIProxyAPI分支`，起始提交 `872a274ad7`，日期 2026-12-05

## 结论

号池的参考价改为按四个地方依次找，找到就停：卡片自带的价、号池核实过的价、BaseLLM 价目表、LiteLLM 自带价格表。四处都没有时继续显示「暂无匹配价格」

BaseLLM 价目表做成仓库里的文件，随前端一起打包。运行时不下载、不定时、不存文件，要更新就在发版前跑一条刷新命令

本次只改参考价的显示和「API 参考估算」，不改网关计价、日志费用、套餐扣费和路由

| 卡片 | 价格从哪来 | 做完后看到什么 |
| --- | --- | --- |
| GLM 国内卡与 GLM 套餐卡 | 核实过的价，BaseLLM 补充 | glm-5.3 输入 8 元、缓存命中 2 元、输出 28 元，比现在多 7 个型号 |
| OpenCode 与 OpenCode Go 卡 | OpenCode 接口自己报的价 | 按 OpenCode 公布的美元价显示，glm-5.3 为输入 0.56、输出 1.76 美元 |
| Kimi 国内、MiniMax 国内、火山卡（含火山套餐卡） | BaseLLM | 官方人民币价 |
| Z.AI、Kimi 国际、DeepSeek、OpenAI、Anthropic 等 | LiteLLM 价格表，缺的型号用 BaseLLM 补 | 和现在一致，新型号多一些 |
| 百炼（含编码套餐） | LiteLLM 价格表 | 和现在一致，仍是国际站美元价 |
| 腾讯、BytePlus、Kimi Code、认不出厂商的通用 OpenAI 兼容卡 | 无 | 暂无匹配价格 |

## 背景与现状

每张卡按接口地址在 `account-pool/account_pool/provider_families.py` 领一个目录代号，对账时把「目录代号/上游模型名」写进部署的 `account_pool_price_reference`。页面通过 `GET /public/litellm_model_cost_map` 取 LiteLLM 价格表，按这个键精确匹配，不做模糊匹配。价格行统一是 `PriceRow`，由 `modelPriceCatalog(map)` 生成，再由 `catalogPriceIndex` 建成索引。号池卡片、号池页的「API 参考估算」、「已启用模型价格」、「全部模型」和「价格数据」都查这个索引

现在有三个缺口：

- LiteLLM 价格表里没有国内厂商。`bigmodel.cn`、`opencode`、`opencode_go`、`kimi_code`、`byteplus` 都是 0 条。国内站的人民币价只存在于前端写死的 `glmReferences`，共 17 行
- OpenCode 的 `/models` 自带每个模型的美元价。号池取模型列表时读到了这份响应，但只留下模型名
- MiniMax、火山按量地址、Kimi 国内地址没有登记目录代号，价目表里有价也查不到

## 目标与反目标

目标：

- GLM 国内、Kimi 国内、MiniMax 国内、火山的卡片能看到官方人民币价
- OpenCode 卡片显示 OpenCode 自己公布的价格，并且「API 参考估算」按这个价计算
- 以后新增一家卡片供应商时，有一条固定的登记方式，见「对照表」和「OpenCode 公布价」两节
- 运行时不依赖任何第三方网站

反目标，做到下面任何一条都算失败：

- 把人民币折算成美元，或把美元折算成人民币
- 显示折算来的价、国际站冒充国内站的价、来源不明的价
- 因为价格数据有问题，导致模型发现失败、卡片降级或路由变化
- 改动 LiteLLM 自己的价格表、网关计价或日志费用

## 约束

- 编码约定、测试要求和验证方式以根目录 `CLAUDE.md`、`account-pool/AGENTS.md`、`ui/litellm-dashboard/CLAUDE.md` 为准
- `src/lib/http/schema.d.ts` 由代理的 OpenAPI 生成，改了响应模型要执行 `npm run gen:api`
- 卡片记录整块存 `payload jsonb`，本次不做数据库迁移
- 前端继续用现有的 `PriceRow`，查价继续按「目录代号/模型名」精确匹配
- 「未识别的兼容端点不会因为使用 OpenAI 接口格式而套用 OpenAI 价格」这条现有原则继续成立

## 方案比较

方案一，照搬 New API 对 BaseLLM 的用法。New API 的「官方倍率预设」按模型名全局合并，人民币按固定汇率 7.3 折成美元，同名模型取国际站的价。照搬会丢掉国内站的人民币价，不采用

方案二，服务器运行时每天下载 BaseLLM 的总表。用户不希望服务器定时下载和存文件，线上服务器能否访问 GitHub Pages 也还没有验证，不采用

方案三，本次选定。BaseLLM 快照随代码打包，OpenCode 的价记在卡片上，现有的核实价保留，LiteLLM 价格表继续兜底。代价是两次发版之间出的新型号和调价，要等下次发版才显示

## 设计

### 查价顺序

规则以「型号」为单位。同一个「目录代号/模型名」在靠前的来源出现过，后面的来源就不再提供它。唯一的例外是运行时价格表里的部署条目，也就是 `source` 为 `deployment` 的行，它们永远保留

四步按先后套用：

1. 号池核实过的价。即现有的 `glmReferences`，原样保留，始终最先
2. BaseLLM 的人民币价。只对国内站目录生效，即 `bigmodel.cn`、`moonshot_cn`、`minimax_cn`、`volcengine`，并且只用带 `currency: "CNY"` 标记的条目
3. LiteLLM 运行时价格表。行为和现在一致
4. BaseLLM 的美元价。只对国际站目录生效，即 `zai`、`moonshot`、`deepseek`，并且只补第 3 步没有的型号

这套顺序取代 `modelPriceCatalog` 里现有的去重逻辑，即 `referenceKey` 和 `present`

美元价排在 LiteLLM 之后的理由：LiteLLM 那份在代理启动或重新加载时会从上游更新，比打包进代码的快照更及时，所以美元价以它为准，BaseLLM 只补缺。人民币价只有 BaseLLM 有，所以它排在前面。之前口头沟通时说的是「先 BaseLLM 后 LiteLLM」，这里是对美元价的一处修正

只认带人民币标记的条目的理由：和厂商官网核对后，国内厂商里没有人民币标记的条目，是按 6.67 到 9.06 不等的汇率折算出来的美元数，或者是国际站的价、已经过期的价，都不可信

这一步在 `ui/litellm-dashboard/src/app/(dashboard)/models-and-endpoints/utils/modelPriceCatalog.ts` 里实现

### BaseLLM 快照

快照文件放在前端价格工具旁边：`ui/litellm-dashboard/src/app/(dashboard)/models-and-endpoints/utils/basellmReferencePrices.json`。它由脚本生成，不手改

生成脚本是 `scripts/sync_basellm_reference_prices.py`，做法参照现有的 `scripts/sync_together_ai_models.py`。数据来自 `https://basellm.github.io/llm-metadata/api/all.json` 和同目录的 `manifest.json`。规则如下：

- 只保留下文对照表里的 7 家厂商
- 只保留按 Token 计价的型号，也就是 `input` 和 `output` 都是有限非负数。按秒、按张计费的型号丢弃
- 每个型号保留 `input`、`output`、`cache_read`、`cache_write`、`currency`、`tiers` 的原值，其余字段丢弃
- 文件头记录来源地址、许可证 `Apache-2.0`、上游生成时间 `manifest.generatedAt`、源文件 `all.json` 的 SHA-256，以及对照表
- 对照表只在脚本里维护一份，脚本把它写进文件头。前端加载器从文件头读取，不在别处再抄一份，避免两边不一致
- 输出按键名稳定排序，同样的输入一定得到同样的字节

脚本成功时打印变更摘要，列出新增、删除、变价的型号，并列出因为不符合取价规则而丢弃的型号数。遇到下面任何一种情况就报错退出，并且不写文件：下载失败、返回的结构不对、某个保留型号的字段类型不对、`tiers` 里出现 `type` 不是 `context` 的档位、`currency` 出现 `CNY` 和 `USD` 以外的值、对照表里的厂商在上游数据里不存在、某个厂商最后一个型号都没保留下来。后面几条是为了让没见过的计价方式、改名或消失的厂商在刷新时就被人看到，而不是悄悄显示成错的价，或者让一整家厂商的价无声消失

脚本只在开发机上手动运行，不进 CI，不在运行时执行

刷新方式：发版前在仓库根目录执行 `.venv/Scripts/python.exe scripts/sync_basellm_reference_prices.py`，看一遍摘要和 `git diff`，然后和代码一起提交

快照的结构如下，数值取自 2026-12-04 的上游数据：

```json
{
  "source": "https://basellm.github.io/llm-metadata/api/all.json",
  "license": "Apache-2.0",
  "source_generated_at": "2026-12-04T12:59:50.808Z",
  "source_sha256": "<all.json 的 SHA-256>",
  "catalogs": {
    "bigmodel.cn": { "provider": "zhipuai", "cny": true },
    "zai": { "provider": "zai", "cny": false }
  },
  "providers": {
    "zhipuai": {
      "models": {
        "glm-5": {
          "input": 4,
          "output": 18,
          "cache_read": 1,
          "cache_write": 0,
          "currency": "CNY",
          "tiers": [{ "input": 6, "output": 22, "cache_read": 1.5, "tier": { "size": 32000, "type": "context" }}]
        }
      }
    }
  }
}
```

`cny` 为真的目录是国内站，只取带人民币标记的条目。为假的是国际站，取没有标记的条目

按 2026-12-04 的上游数据，快照是 7 家厂商、一百多个型号，体积在几十 KB

前端新增加载器 `basellmPrices.ts`，和快照放在同一目录。它用仓库里已有的 zod 在模块加载时校验一次快照，并把 BaseLLM 的型号改写成价格行：

- `model` 写成「号池目录代号/上游模型名」，例如 `bigmodel.cn/glm-5.3`、`moonshot_cn/kimi-k3`
- 带人民币标记的行币种是 `CNY`，其余是 `USD`
- `region` 沿用现有约定，`zai` 写 `International`，其余留空
- 没有 `tiers` 的型号是一行，`tier` 留空。有 `tiers` 的型号拆成多行，基础价那行的 `tier` 写「输入低于阈值」，各档写「输入达到阈值」。阈值的写法和 `glmReferences` 现有标签一致，例如 32000 写成 `32K`
- `source` 用新增的 `basellm`，`names` 为空，`details` 留空
- `cache_write` 不展示，因为 `PriceRow` 没有这一列

### 对照表

| 号池目录代号 | 卡片接口地址 | BaseLLM 厂商 | 取哪类价 | 现状 |
| --- | --- | --- | --- | --- |
| `bigmodel.cn` | `https://open.bigmodel.cn/api/paas/v4` 和 `/api/coding/paas/v4` | `zhipuai` | 人民币价 | 已有 |
| `zai` | `https://api.z.ai/api/paas/v4` 和 `/api/coding/paas/v4` | `zai` | 美元价 | 已有 |
| `moonshot` | `https://api.moonshot.ai/v1`，以及 Kimi 设备授权卡 | `moonshotai` | 美元价 | 已有 |
| `moonshot_cn` | `https://api.moonshot.cn/v1` | `moonshotai-cn` | 人民币价 | 本次新增 |
| `minimax_cn` | `https://api.minimax.cn/v1` | `minimax-cn` | 人民币价 | 本次新增 |
| `volcengine` | `https://ark.cn-beijing.volces.com/api/v3` | `volcengine` | 人民币价 | 按量地址本次新增，Coding Plan 地址已有 |
| `deepseek` | `https://api.deepseek.com` 和 `/v1` | `deepseek` | 美元价 | 已有 |

「登记一个地址」指的是在 `account-pool/account_pool/provider_families.py` 的 `_ENDPOINT_CATALOGS` 里加一行。卡片的 `catalog_providers` 和部署的 `account_pool_price_reference` 都从这里派生，不需要再改别处。目录代号只用于查价，不影响路由、计费和卡片能力。这次不在新增卡片的表单里加预设选项

按 2026-12-04 的上游数据，新登记的三家和 Volcengine 能拿到的官方人民币价是：Kimi 国内 4 个型号，MiniMax 国内 18 个型号，火山 12 个型号。GLM 国内比现在多出的 7 个型号是 glm-4.5-air、glm-4.5-flash、glm-4.5v、glm-4.6v、glm-4.7-flash、glm-4.7-flashx、glm-5v-turbo

### OpenCode 公布价

后端采集，改动在 `account-pool/account_pool/channels/openai_compatible.py` 和 `account-pool/account_pool/domain.py`：

- OpenCode 的 `/models` 每一项带 `cost.text.input.price`、`cost.text.input.cache.read`、`cost.text.input.cache.write`、`cost.text.output.price`，单位是美元每百万 Token。2026-12-05 实测，Zen 的 110 个型号和 Go 的 37 个型号都带这个结构
- 只在卡片的目录代号是 `opencode` 或 `opencode_go` 时采集。其他上游即使返回同名字段也不采
- `domain.py` 新增 `PublishedModelPrice`，字段是 `model`、`input`、`output`、`cache_read`、`cache_write`。`EnvironmentRecord` 和 `EnvironmentView` 各加一个 `published_prices`，默认是空元组，视图在为空时不输出这个字段
- `OpenAICompatibleChannel._request_models` 现在只返回模型名，改为同时返回价格。`read_account` 在模型列表请求成功时用新结果整体替换 `published_prices`，请求失败时保留上一次的
- 解析必须宽松。某个型号的 `cost` 缺失、类型不对、是负数或不是有限数时，只是这个型号没有价，模型发现照常成功
- 价格按上游模型名保存，不带卡片前缀。手动填的自定义模型没有价

持久化不用迁移。卡片记录整块存 `payload jsonb`，新字段有默认值，旧记录读出来就是空

代理层的 `litellm/proxy/management_endpoints/account_pool_endpoints.py` 里，`AccountPoolEnvironment` 是显式字段的模型，要加一个同名的可选字段，价格才会转给页面。改完执行 `npm run gen:api`

前端使用：

- 新增一个转换，把卡片的 `published_prices` 转成 `PriceRow`。键是「目录代号/上游模型名」，币种 `USD`，`source` 用新增的 `provider`
- 全局价格目录由 `modelPriceCatalog(map)` 加上所有卡片的公布价组成，已停用的卡片也算在内，否则卡片一停用「API 参考估算」就消失了。相同的行去重，卡片的价优先于全局目录里同键的行。「已启用模型价格」面板照旧只列启用卡片的型号
- 号池卡片、号池页的「API 参考估算」、「已启用模型价格」、「全部模型」的成本列、「价格数据」都查这个合并后的目录。所以 OpenCode 卡片的估算也会按它自己的价算出来

### 页面上的变化

| 位置 | 变化 |
| --- | --- |
| 号池卡片的「已启用模型价格」 | OpenCode 卡片列出公布价。BaseLLM 新覆盖的型号出现人民币价 |
| 号池卡片的「API 参考估算」 | 用上 BaseLLM 人民币价和 OpenCode 公布价的型号开始有估算。分档型号照旧不估算 |
| 模型和端点里的「已启用模型价格」 | 多出 Kimi 国内、MiniMax 国内、火山的人民币价，以及 OpenCode 的公布价 |
| 模型和端点里的「全部模型」 | 能管理号池的管理员看到 OpenCode 部署的成本列也显示「API 参考价」。其他用户看到的和改动前一样，因为卡片数据只有管理员能读，这里不新开数据通路 |
| 模型和端点里的「价格数据」 | 能搜到 BaseLLM 和 OpenCode 的价目 |

文案只加两条，放在 `en.json` 和 `zh-CN.json` 的 `models.catalog.provider` 和 `models.catalog.basellm`。中文分别是「OpenCode 公布价」和「BaseLLM 参考价」。现有的「暂无匹配价格」沿用

### 兼容与发布

- 没有数据库迁移，没有接口删除或改名。`published_prices` 只增不改
- 版本错开时，新前端遇到旧 Manager 或旧代理，会把卡片当作没有公布价，其余价格照常。旧前端忽略新字段
- 已有的 OpenCode 卡片在下一次成功刷新模型列表后带上价格。打开号池页面、保存卡片、额度刷新都会触发刷新，不需要重建卡片
- 回退前端就恢复旧的显示。卡片记录里多出的字段会被旧版本忽略

## 不在本次范围

- 日志费用和网关计价。`account_pool_accounting.py` 里的美元目录白名单不动，人民币站的日志费用仍是「暂无可信金额」
- 运行时下载或定时刷新 BaseLLM
- 给通用 OpenAI 兼容卡加「按哪家的价显示」的手动选项
- 百炼、腾讯、BytePlus、Kimi Code 的价。BaseLLM 补上百炼的人民币价之后，在对照表加一行并重新生成快照就能生效
- DeepSeek 的人民币价和分时价。BaseLLM 把它们放在 `currency_options` 和 `schedule` 里，本次只显示美元基础价
- MiniMax 国际站地址
- LiteLLM 自己的 `model_prices_and_context_window.json` 不加条目

## 风险与应对

| 风险 | 应对 |
| --- | --- |
| BaseLLM 是社区项目，没有准确性承诺，也没有版本号 | 快照进仓库，刷新时看摘要和差异。只认带人民币标记的条目。核实过的价排在最前，发现不对可以改一行盖掉 |
| 快照比厂商官网滞后 | 这是不下载换来的代价。发版前刷新一次，遇到紧急调价可以单独刷新并发版 |
| BaseLLM 保留已经下线的型号 | 只影响显示。号池按卡片实际返回的模型列表查价，用不到的型号不显示 |
| OpenCode 调整 `/models` 的字段 | 解析宽松，取不到就不显示，不影响模型发现 |
| 刷新时遇到没见过的计价方式 | 脚本报错不写文件，由人决定是扩展加载器还是丢弃这个型号 |

## 验证

### 通过标准

下面每一条都要在本机的真实环境里看到，才算可以正常使用：

1. GLM 国内卡。glm-5.3 显示输入 8、缓存命中 2、输出 28 元，和现在一致。glm-4.7-flash 等新型号也出现人民币价
2. OpenCode 卡。卡片上 glm-5.3 的价格，和直接请求 `https://opencode.ai/zen/v1/models` 返回的 `cost` 一致
3. 三个新地址的卡片，至少验证其中一个。模型旁显示人民币官方价
4. 百炼、OpenAI、Anthropic 卡片。显示和改动前逐项一致
5. 号池卡片的「日志费用」在改动前后数值一致
6. 断网后打开页面，GLM、Kimi 国内、MiniMax、火山的价仍然在，因为它们随代码打包
7. 运行时价格表加载失败时，页面提示照旧，核实过的价和 BaseLLM 的价仍然显示
8. 「全部模型」页。管理员账号下 OpenCode 部署有参考价，普通账号下看到的和改动前一致

### 自动测试

每个测试都要在功能拿掉时失败。写完后逐个确认，把对应的实现改坏一处，测试必须变红

后端，Manager 的渠道测试，文件是 `account-pool/tests/account_pool/test_openai_compatible.py`：

- OpenCode 的 `/models` 带 `cost` 时，`read_account` 之后记录里有对应的 `published_prices`，数值和单位正确
- 上游不带 `cost`、`cost` 类型错误、是负数时，模型发现照常成功，这个型号没有价
- 模型列表请求失败时保留上一次的价，成功时整体替换
- 不是 OpenCode 的地址，即使返回同样的 `cost` 字段也不采集
- 记录经过仓储保存再读回，`published_prices` 不丢
- 卡片带模型前缀时，价格仍然按上游模型名保存

后端，Manager 的契约测试，文件是 `account-pool/tests/account_pool/test_contracts.py`：

- 没有新字段的旧记录读出来 `published_prices` 是空的
- `to_view` 输出价格，为空时不输出这个字段

后端，目录登记，新建 `account-pool/tests/account_pool/test_provider_families.py`：

- 三个新地址各自得到正确的目录代号，带不带末尾斜杠结果一样
- 百炼、OpenCode、通用地址的目录代号不变

后端，网关，文件是 `tests/test_litellm/proxy/management_endpoints/test_account_pool_reconciler.py` 和覆盖卡片响应模型的那个网关测试文件：

- 新目录代号和 OpenCode 卡片的部署，得到正确的 `account_pool_price_reference`
- 代理层的卡片模型接受并保留 `published_prices`

后端，刷新脚本，新建 `tests/test_litellm/test_sync_basellm_reference_prices.py`：

- 正常响应只保留对照表里的厂商和按 Token 计价的型号，人民币标记原样保留
- 两次运行的输出字节相同
- 下载失败、结构不对、出现未知档位类型或未知币种、厂商缺失、某个厂商保留型号为 0 时，退出码非零并且不写文件
- 变更摘要里的数量和实际差异一致

前端，Vitest 单元测试：

- 新建 `basellmPrices.test.ts`。国内站只出人民币价，国际站只出美元价，分档型号拆成带标签的多行，型号改写成「目录代号/模型名」，结构不合法的快照被拒绝
- 新建 `modelPriceCatalog.test.ts`。核实过的价盖过 BaseLLM 和运行时表，国内站的 BaseLLM 价盖过运行时表，国际站的运行时表盖过 BaseLLM，部署条目永远保留，运行时表为空时仍然有核实价和 BaseLLM 价，同一型号同一档位不出现重复行
- 扩展 `enabledModelPrices.test.ts`。OpenCode 卡片的模型从公布价取到行，前缀处理正确，卡片的价优先于全局同键的行，多张卡片合并后不重复，停用的卡片也进入合并后的目录
- 扩展 `cardReferenceSpend.test.ts`。OpenCode 卡片的用量按公布价估出美元金额

前端，集成测试：

- 扩展 `account-pool/page.integration.test.tsx`。卡片上出现公布价和人民币价
- 扩展 `models-and-endpoints/page.integration.test.tsx`。「已启用模型价格」出现 BaseLLM 的行和公布价的行

### 变异测试与静态检查

后端改动的 Python 文件用 mutmut 3.5.0 跑一次，杀死率的目标是不低于 90%。仓库的 mutmut 配置目前只覆盖 `litellm/proxy/management_endpoints/`，所以这次要对 `account-pool/account_pool/channels/openai_compatible.py`、`account-pool/account_pool/domain.py` 和刷新脚本单独指定范围。跑不起来或者范围设不上时如实记录，不写成已通过

前端没有变异测试工具。对加载器和查价顺序里最容易写错的地方手工改坏，例如币种判断、档位边界、来源的优先级，确认测试变红，并记录改了哪几处

静态检查按改动范围分别执行，结果分开报告：

- 后端：`.venv/Scripts/python.exe -m ruff check` 加上改动的 Python 文件，`make lint-type-discipline`，`make lint-basedpyright`
- 迁移扫描：`.venv/Scripts/python.exe tests/code_coverage_tests/check_migrations_no_data_rewrites.py`。这次没有迁移，预期通过
- 前端：`npx tsc --noEmit --incremental false`、`npm run test:types`、`npx eslint` 加上改动的目录、`npx knip --reporter json`、`npm run build`
- 执行 `npm run gen:api` 之后，`git diff` 里只应有 `published_prices` 相关的生成差异

预算类门禁不应该因为这次改动新增违规。如果顺手降低了预算上限，执行 `make lint-budget-update` 并一起提交

### 本机真实跑通

全部使用真实上游，不用 mock。代理和前端这样启动：

```
python litellm/proxy/proxy_cli.py --config litellm/proxy/dev_config.yaml --detailed_debug --reload --use_v2_migration_resolver 2>&1 | tee litellm.log
cd ui/litellm-dashboard && npm run dev
```

需要四类真实卡片：GLM 国内、OpenCode、Kimi 国内或 MiniMax 国内（三个新地址至少验证一个）、一张国外厂商的卡。如果 `.env` 里有 OpenCode Go 的 Key，再加一张 Go 卡片。Key 从 `.env` 取，不出现在对话、日志摘要和提交里。`.env` 里没有对应 Key 的那一项，在报告里标为「未验证」并写明原因

下面 `$PROXY` 是 `http://localhost:4000`，`$ADMIN` 是管理员 Key，`$VIRTUAL_KEY` 是号池签发的调用 Key，尖括号里的内容换成实际的卡片和模型名：

```
# 1. 上游公布的价
curl -s https://opencode.ai/zen/v1/models | jq '.data[] | select(.id=="glm-5.3") | .cost'
# 期望 text.input.price 0.56、cache.read 0.104、output.price 1.76

# 1b. Go 端点的结构相同
curl -s https://opencode.ai/inference/go/v1/models | jq '.data[] | select(.id=="glm-5.3") | .cost'
# 期望 text.input.price 1.4、cache.read 0.26、output.price 4.4

# 2. 刷新 OpenCode 卡片，卡片记录里带上同样的价
curl -s -X POST "$PROXY/account_pool/environments/<OPENCODE_CARD>/refresh" -H "Authorization: Bearer $ADMIN" \
  | jq '.published_prices[] | select(.model=="glm-5.3")'
# 期望 input 0.56、cache_read 0.104、output 1.76

# 3. 各卡片的目录代号
curl -s "$PROXY/account_pool/environments" -H "Authorization: Bearer $ADMIN" | jq '.[] | {name, catalog_providers}'

# 4. 号池部署的参考价键
curl -s "$PROXY/model/info" -H "Authorization: Bearer $ADMIN" \
  | jq '.data[].model_info | select(.managed_by=="account_pool") | .account_pool_price_reference'

# 5. 通过 OpenCode 卡片发一次真实请求，产生用量
curl -s "$PROXY/v1/chat/completions" -H "Authorization: Bearer $VIRTUAL_KEY" \
  -d '{"model":"<OPENCODE 卡片里 glm-5.3 的模型名>","messages":[{"role":"user","content":"hi"}],"max_tokens":16}'

# 6. 这条请求进入卡片用量
curl -s "$PROXY/account_pool/dashboard?days=1" -H "Authorization: Bearer $ADMIN" \
  | jq '.reference_usage[] | select(.card_id=="<OPENCODE_CARD>")'

# 7. 刷新脚本真实跑一次
.venv/Scripts/python.exe scripts/sync_basellm_reference_prices.py
git diff --stat
```

第 1 步和第 2 步的数值要逐项相同。第 3 步里三个新地址卡片的 `catalog_providers` 分别是 `moonshot_cn`、`minimax_cn`、`volcengine`。第 4 步里 OpenCode 部署的键形如 `opencode/glm-5.3`

页面检查由你来做。我完成实现后会把命令整理好，你按下面的顺序走一遍并截图：

1. 打开 `http://localhost:4000/ui/?page=account-pool`。展开 OpenCode 卡片的「已启用模型价格」，确认 glm-5.3 是美元价，数字和第 1 步一致。做完第 5 步之后，同一张卡的「API 参考估算」出现美元金额
2. 在同一页展开 GLM 国内卡片。确认 glm-5.3 是输入 8、缓存命中 2、输出 28 元，并且比改动前多出型号
3. 打开 `http://localhost:4000/ui/?page=models-and-endpoints&tab=enabled-prices`。确认人民币行的币种列是 `CNY / 1M`，OpenCode 行的来源是「OpenCode 公布价」，BaseLLM 行的来源是「BaseLLM 参考价」
4. 用管理员账号打开 `http://localhost:4000/ui/?page=models-and-endpoints`。找到号池管理的 OpenCode 部署，确认成本列有「API 参考价」
5. 打开 `http://localhost:4000/ui/?page=models-and-endpoints&tab=price-data`。分别搜索 `bigmodel.cn`、`moonshot_cn`、`opencode`，确认都有结果
6. 把一张 OpenAI 或 Anthropic 卡片的「日志费用」和改动前的截图对比，确认一致

报告按「提交、命令、范围、结果」逐项写，并且分清这几类：源码类型检查、测试类型检查、生产构建、用模拟上游的集成测试、真实服务检查。没跑的项和没通过的项单独列出来

### 文档同步

- `docs/handbook/modules/dashboard-api.md`：「已启用模型价格」一节补充四个来源的顺序、BaseLLM 快照的刷新方式和 OpenCode 公布价
- `docs/handbook/troubleshooting.md`：「日志费用与参考估算不一致」那一行补充一句，人民币价和公布价只进入参考估算
- `account-pool/MAINTENANCE.md`：追加一节带日期的记录，写明改动范围、验证命令和结果
- 模块 README 只放导航，不重复流程

## 审稿后的决定

下面四条是审稿之后补充的决定，过目时可以一并核对：

1. 「全部模型」页的 OpenCode 参考价只对能管理号池的管理员显示。卡片数据本来只有管理员能读，不为显示价格新开数据通路。其他用户看到的和改动前一致
2. 已停用的 OpenCode 卡片也参与价格合并。否则卡片一停用，「API 参考估算」就会消失，比现在退步
3. 刷新脚本的报错范围扩大。未知币种、厂商在上游数据里消失、某个厂商最后一个型号都没保留，这三种情况也报错并且不写文件。理由和未知档位类型一样，不让异常数据悄悄进入快照
4. OpenCode Go 端点的价格结构已经实测确认，和 Zen 相同。2026-12-05 取到 37 个型号，全部带 `cost`，glm-5.3 是输入 1.4、缓存命中 0.26、输出 4.4 美元

## 留给实现者决定

- `PublishedModelPrice` 和快照里各个类型的字段命名细节，以及加载器内部怎么拆函数
- mutmut 指定范围的具体命令行写法
- 覆盖代理层卡片模型的那个网关测试，应该落在哪个现有文件里
- 分档阈值的具体格式化函数，只要和 `glmReferences` 现有的写法一致
