# cpa-tax-platform

Payroll, bookkeeping and payroll tax filing for small businesses (contractors, trades, self-employed owners) to run themselves. CPA firms can also use it to manage many clients.

**Sign up → add employees (type, hire date, W-4 filing status, work state) → run payroll and calculate taxes → pay stubs → automatic bookkeeping → W-2/W-3, 941, 940, state quarterly reports, 1099-NEC → deadline reminders with plain-language explanations, amounts, how to pay, and downloads.**

Two ways in:
- **Web app** at `/app`, for business owners and their accountants (sign up, employees, payroll, contractors, taxes, books, settings).
- **API** at `/docs`, for CPA firms and integrations.

Launch states are the nine with no state income tax: AK, FL, NH, NV, SD, TN, TX, WA, WY. California is phase 2; the data model already has room for it (see below).

## Download and run (no setup)

Small businesses can use the desktop app: download it from the [Releases](../../releases) page, double-click, and the app opens in your browser. It runs only on your computer, keeps its data in a private folder there (SQLite plus the key that encrypts SSNs and tax IDs), and has Backup, Restore and Quit in Settings. Install steps for Mac, Windows and Linux are in [packaging/RELEASE_NOTES.md](packaging/RELEASE_NOTES.md).

To run the same desktop mode from source: `uv run cpa-tax-desktop`.

### Building the desktop app

```
uv sync --group build
uv run python packaging/make_icons.py build/icons
uv run pyinstaller packaging/cpa_tax.spec --noconfirm
uv run python packaging/smoke_test.py dist/cpa-tax-platform/cpa-tax-platform   # Linux path; see release.yml for Mac/Windows
```

The `desktop-release` workflow builds macOS (Apple chip and Intel), Windows and Linux on every pull request and smoke-tests each build. Pushing a `v*` tag also attaches the files to a draft GitHub release for a maintainer to review and publish. The Mac and Windows builds are not code-signed yet, so the release notes explain the one-time "Open Anyway" / "Run anyway" step.

## Quick start (server, for developers)

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync                      # install dependencies
uv run pytest                # run all tests (SQLite by default, no database needed)

docker compose up -d db      # local PostgreSQL
cp .env.example .env && export $(grep -v '^#' .env | xargs)
uv run uvicorn cpa_tax.api.app:app --reload --port 8000
# open http://localhost:8000/app to sign up a business; http://localhost:8000/docs lists the API

uv run python scripts/demo_walkthrough.py   # in another terminal: a CPA firm, two clients, three employees, Q1 payroll and reports
```

## Layout

```
src/cpa_tax/
  tax_rules/            tax rule data
    data/federal/*.yaml   federal: FIT (Pub 15-T), FICA, FUTA, self-employment tax, 1099-NEC
    data/states/*.yaml    9 states: SUI, AK employee UI, NV MBT, WA PFML / WA Cares / L&I
    loader.py             look up a rule by effective date, with parameters and citations
  payroll/              paycheck engine (pure functions, no database)
    engine.py             calculate_paycheck()
    federal.py            Pub 15-T Worksheet 1A, YTD wage caps, 22% supplemental
  ledger/service.py     double-entry books: chart of accounts, balanced entries, payroll entries,
                        trial balance / P&L / balance sheet, bank CSV import (de-duplicated) with category guesses
  forms/service.py      W-2, W-3, 941, 940, federal deposits, state quarterly wage reports, NV MBT
  filings.py            one package per deadline: calculated figures, how to pay / file, CSV and PDF downloads, year ZIP
  contractors.py        contractors: W-9, payments, 24% backup withholding, 1099-NEC ($2,000 threshold from 2026), 945
  owner_tax.py          the owner's own taxes: self-employment tax (Schedule SE), 1040-ES safe-harbor plan
  deadlines/            deadline calendar (weekend and federal holiday rollover), 7-day / 1-day reminders,
                        plain-language explanations (help.py)
  db/models.py          tables (SQLAlchemy)
  services.py           business logic: every read and write is scoped to the firm / client, with an audit log
  api/                  FastAPI endpoints
  web/                  web app (server-rendered Jinja2, no front-end build): routes.py + templates/ + static/
tests/
  tax_cases/*.yaml      paycheck cases: inputs -> expected amounts, with the hand calculation. Add cases without code
  test_api_e2e.py       end to end: a year of 26 payrolls, Social Security cap, W-2 vs 941, tenant isolation
  test_small_business.py self-signup, inviting an accountant, contractors and 1099s, to-do list
  test_owner_tax.py     self-employment tax and estimated tax
  test_web.py           the web app end to end, and tenant isolation
  test_filings_accuracy.py  a full year entered through the web app; every form checked against hand-computed
                        figures and against each other (deposits = 941s = W-3, 940, SUI, 1099/945, Schedule C)
```

## Roles

| Role | Who | Can do |
|---|---|---|
| business_owner | the owner who signed the business up | everything for their business, invite an accountant |
| accountant | invited by the owner | enter data, run payroll, keep the books, for that business only |
| client_contact | view only | view |
| cpa_admin / cpa_staff | a CPA firm | manage all of the firm's clients |

## Design notes

- **Tax rules are data, not code.** Every rate, threshold and wage base lives in YAML with versions keyed by `effective_from`, and every version must cite its source (loading fails otherwise). When the IRS publishes a new Pub 15-T, add one dated version.
- **Every number is traceable.** Each pay stub line records the rule version used (e.g. `WA/WA_PFML@2027-01-01`) and its source. W-2, 941 and 940 boxes are sums of pay stub lines, and the ledger entries come from the same stubs, so the books and forms agree.
- **Money is Decimal only**, rounded half-up per paycheck. 941 line 7 picks up fractions of cents; 940 line 17 always equals line 12.
- **YTD caps**: Social Security ($184,500 in 2026, $192,300 in 2027), Additional Medicare (from $200,000), FUTA ($7,000), each state's SUI wage base, and WA PFML (follows the Social Security cap) stop automatically per employee per year.
- **W-4 history** is kept by effective date and used for recalculations; both 2020+ and pre-2020 (allowances) W-4s are supported.
- **Multi-tenant**: firm → client business → employees. SSNs, EINs and contractor TINs are encrypted at the field level; only the last 4 digits are shown.
- **Paying and filing**: deposits can be paid by IRS Direct Pay (business), EFTPS, the IRS Business Tax Account or same-day wire. W-2s go to the SSA through Business Services Online, 1099s to the IRS through IRIS (both free). The IRS has no free portal for businesses to upload 941/940/945; they go through IRS-approved e-file software or by mail. Each filing page in the app says which applies.

## Launch state coverage

| State | What is handled |
|---|---|
| FL, NH, SD, TN, TX, WY | Employer SUI (the business's own rate; the new-employer default with a warning if not set) |
| AK | Employer SUI + 0.5% employee UI, same $54,200 wage base |
| NV | Employer SUI; Modified Business Tax on quarterly wages (1.17%, first $50,000 a quarter exempt, employer health benefits deductible) |
| WA | Employer SUI; PFML employee / employer split (no employer share under 50 employees); WA Cares 0.58% (per-employee exemption); L&I per hour at the business's L&I rates |

## Adding a tax year

1. Add an `effective_from: YYYY-01-01` version under `versions` in the relevant YAML, with parameters and citations.
2. Add at least one case for that year to `tests/tax_cases/`, with the hand calculation.
3. `uv run pytest`. `test_rules.py` checks that every column C value in the federal tables is consistent with the row above and matches the last row the IRS published.

Without a new version the engine keeps using the latest one. For example, AK, FL and TN 2027 wage bases were not published as of December 2026, so the 2026 values carry forward until they are added.

## California (phase 2): where it plugs in

- `withholding_certificate` stores withholding certificates per jurisdiction: the federal W-4 uses `jurisdiction="US"`, California's DE 4 will use `jurisdiction="CA"`.
- Work state and resident state are stored separately.
- Rule `method`s are extensible: CA PIT (EDD Method B), SDI (uncapped percentage) and UI + ETT ($7,000 base) each become rules in `data/states/ca.yaml`; DE 9 / DE 9C quarterly reports and the DE 34 new hire report hook into `forms` and `deadlines`.

## Not in the MVP

Direct e-filing to the IRS or states (data is exported for the business or CPA to submit), ACH payroll and tax payments, local taxes, multi-state allocation, 1099 e-filing through IRIS, filled-in official IRS PDF forms, SSO, sending email (invites and reminders are shown in the app for now), database migrations (`create_all` for now; switch to Alembic before real customers).
