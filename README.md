# cpa-tax-platform

给小企业（承包商、蓝领小公司、自雇小公司）自己用的薪资、记账与报税平台，CPA 事务所也可以用它管多家客户。主线：

**公司自己注册 → 录入员工（类型、入职日、W-4 报税身份、工作州）→ 发薪算税 → 工资单 → 自动记账 → W-2/W-3、941、州季报、1099-NEC → 截止日提醒（用大白话解释每一项）。**

两种用法：
- **网页**：`/app`，中文界面，公司老板或会计直接用（注册、员工、发薪、承包商、税务、账本、设置）。
- **API**：`/docs`，CPA 事务所或其他系统对接。

首批支持 9 个没有州所得税的州：AK、FL、NH、NV、SD、TN、TX、WA、WY。加州是第二阶段，数据模型已经留好位置（见下文）。

## 快速开始

需要 Python 3.12+ 和 [uv](https://docs.astral.sh/uv/)。

```bash
uv sync                      # 安装依赖
uv run pytest                # 跑全部测试（默认用 SQLite，不需要数据库）

docker compose up -d db      # 本地 PostgreSQL
cp .env.example .env && export $(grep -v '^#' .env | xargs)
uv run uvicorn cpa_tax.api.app:app --reload --port 8000
# 打开 http://localhost:8000/app 注册一家公司开始用；http://localhost:8000/docs 是全部接口

uv run python scripts/demo_walkthrough.py   # 另开终端：建事务所、两家客户、三名员工，跑完 Q1 发薪并打印报表
```

## 目录结构

```
src/cpa_tax/
  tax_rules/            税规数据层
    data/federal/*.yaml   联邦：FIT（Pub 15-T）、FICA、FUTA
    data/states/*.yaml    9 个州：SUI、AK 员工 UI、NV MBT、WA PFML / WA Cares / L&I
    loader.py             按生效日期查规则，返回参数和出处
  payroll/              薪资计算引擎（纯函数，无数据库）
    engine.py             calculate_paycheck()
    federal.py            Pub 15-T Worksheet 1A、YTD 封顶、补充工资 22%
  ledger/service.py     复式账本：科目表、分录（借贷必须平衡）、发薪自动分录、试算平衡/损益/资产负债、银行 CSV 导入（去重）
  forms/service.py      W-2、W-3、941、州季度工资报告、NV MBT
  deadlines/            截止日日历（周末和联邦假日顺延）+ 提前 7 天 / 1 天提醒
  db/models.py          数据表（SQLAlchemy）
  services.py           业务层：所有读写都按事务所 / 客户做租户隔离，并写审计日志
  contractors.py        承包商：W-9、付款记账、24% 备用预扣、1099-NEC（2026 年起门槛 $2,000）、945
  owner_tax.py          老板自己的税：自雇税（Schedule SE）、1040-ES 季度预交（安全港）
  deadlines/help.py     每种截止日的中文大白话解释
  api/                  FastAPI 接口
  web/                  网页（Jinja2 服务端渲染，无前端构建）：routes.py + templates/ + static/
tests/
  tax_cases/*.yaml      计算用例：输入 → 期望金额，附手算过程。CPA 可以直接加用例，不用写代码
  test_api_e2e.py       端到端：一整年 26 次发薪、社保封顶、W-2 与 941 对账、租户隔离
  test_small_business.py 公司自助注册、邀请会计、承包商与 1099、待办
  test_owner_tax.py     自雇税和预交税
  test_web.py           网页走一遍：注册 → 员工 → 发薪 → 工资单 → W-2/941 → 1099 → 账本 → 设置，及租户隔离
```

## 角色

| 角色 | 谁 | 能做什么 |
|---|---|---|
| business_owner | 自己注册的公司老板 | 管自己公司的一切，邀请会计 |
| accountant | 老板邀请的会计 / 记账员 | 录入、发薪、记账，只看这一家 |
| client_contact | 只读 | 只看 |
| cpa_admin / cpa_staff | CPA 事务所 | 管事务所下的多家客户 |

## 设计要点

- **税规是数据，不是代码。** 每个税率、门槛、工资上限都在 YAML 里，按 `effective_from` 存多个版本，每个版本必须带出处链接（没有出处加载时直接报错）。每年 IRS 发布新 Pub 15-T 时只加一个新日期的版本。
- **每个数字可追溯。** 工资单每一行都记录所用规则版本（如 `WA/WA_PFML@2027-01-01`）和出处；W-2、941 的每一栏都是工资单行的汇总，账本分录也从同一批工资单生成，所以账表一致。
- **金额只用 Decimal**，逐张工资单四舍五入到分；941 第 7 行自动算出分位差。
- **YTD 封顶**：社保（2026 年 $184,500，2027 年 $192,300）、附加 Medicare（$200,000 起）、FUTA（$7,000）、各州 SUI 工资基数、WA PFML（跟随社保上限）都按员工当年累计自动截停。
- **W-4 按生效日期保留历史**，补算时用当时的版本；同时支持 2020 年后新版和旧版（allowances）W-4。
- **多租户**：事务所 → 客户公司 → 员工。角色有 `cpa_admin`、`cpa_staff`、`client_contact`（只能看自己公司）。SSN、EIN 字段级加密，接口只返回后四位。

## 首批州支持情况

| 州 | 处理的项目 |
|---|---|
| FL、NH、SD、TN、TX、WY | 雇主 SUI（客户自己的费率，没填则用新雇主默认费率并给出提醒） |
| AK | 雇主 SUI + 员工 UI 0.5%，同一工资基数 $54,200 |
| NV | 雇主 SUI；Modified Business Tax 按季度工资计算（1.17%，季度前 $50,000 免税，可扣雇主医保） |
| WA | 雇主 SUI；PFML 员工 / 雇主分摊（不足 50 人免雇主部分）；WA Cares 0.58%（可按员工豁免）；L&I 按工时，费率由客户的 L&I 账户提供 |

## 新增一个税年

1. 在对应 YAML 的 `versions` 下加一个 `effective_from: YYYY-01-01` 版本，填参数和出处。
2. 在 `tests/tax_cases/` 加至少一个该年的用例，写清手算过程。
3. `uv run pytest`。`test_rules.py` 会检查联邦税表每一行的 C 列是否与上一行自洽，并与 IRS 公布的最后一行核对。

没有新版本时，引擎沿用最近一个版本。例如 AK、FL、TN 的 2027 年工资基数在 2026-12 还没公布，目前沿用 2026 年数值；公布后要补上。

## 加州（第二阶段）已预留的位置

- `withholding_certificate` 表按辖区存预扣证书，联邦 W-4 用 `jurisdiction="US"`，加州 DE 4 将用 `jurisdiction="CA"`。
- 员工的工作州和居住州分开存。
- 规则 `method` 可扩展：加州 PIT（EDD Method B）、SDI（无上限百分比）、UI + ETT（$7,000 上限）各自作为新规则加入 `data/states/ca.yaml`；DE 9 / DE 9C 季报和 DE 34 新员工报告接到 `forms` 和 `deadlines`。

## MVP 暂不做

直连 IRS / 州电子申报（先导出数据由 CPA 提交）、ACH 打款和代缴税款、地方税、多州拆分、1099 电子申报（IRIS）、PDF 表单渲染、SSO 登录、邮件发送（邀请和提醒目前在页面上显示）、数据库迁移（目前 `create_all`，接真实客户前换成 Alembic）。
