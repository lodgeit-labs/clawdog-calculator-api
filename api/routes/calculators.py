"""``/v1/calculators/...`` — calculator-invocation routes (Phase 3a Cut A).

Implements:
    POST /v1/calculators/{calc_uri}/{period_uri}   — calculator invocation
    GET  /v1/calculators                           — calculator discovery listing

Per CLAWDOG/109 §3.2 the REST surface is one of three coordinated egresses
over the same deterministic substrate. Phase 3a wires a single calculator
(FBT Car Operating Cost). Phase 3c is the test of whether the abstraction
holds under a second calculator.
"""
from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import unquote

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from fastapi import Path as PathParam
from pydantic import ValidationError

from api.engines.hp.schedule import HpEngineError, compute_schedule
from api.lib.advisory_boundary import wrap_response
from api.lib.calculator_metadata import (
    load_metadata as _load_calculator_metadata,
)
from api.lib.calculator_metadata import (
    merge_into_registry as _merge_metadata_into_registry,
)
from api.lib.calculator_metadata import (
    modules as _metadata_modules,
)
from api.lib.calculator_metadata import (
    rounding_advisory_for,
)
from api.lib.engine_error_mapper import (
    _uniform_refusal_400,
    map_calculation_error_to_http,
    map_engine_error_to_http,
)
from api.lib.income_year_guard import (
    income_year_period_error,
    repayment_outside_income_year_errors,
)
from api.lib.rate_table_resolver import (
    DEFAULT_TAXONOMY,
    RATIFIED_TAXONOMIES,
    rate_table_root_for,
)
from api.manifest_fidelity import build_manifest
from api.prolog_client import (
    PrologCalculationError,
    PrologClient,
    PrologEngineUnavailable,
)
from api.schemas.depreciation import (
    DepreciationAtInput,
    DepreciationRangeInput,
)
from api.schemas.div7a import Div7aAtInput
from api.schemas.hp import HpScheduleInput, HpScheduleResponse
from api.schemas.invocation import (
    CalculatorInvocationResponse,
    CalculatorListing,
    FBTBoardInput,
    FBTCarOperatingCostInput,
    FBTCarParkingActualInput,
    FBTCarParkingRegister12WkInput,
    FBTCarParkingStatutory228Input,
    FBTCarStatutoryFormulaInput,
    FBTDebtWaiverInput,
    FBTExpensePaymentInHouseInput,
    FBTExpensePaymentInput,
    FBTHousingInput,
    FBTLafhaInput,
    FBTLoanInput,
    FBTMealEntertainment5050Input,
    FBTMealEntertainmentRegister12WkInput,
    FBTPropertyInHouseInput,
    FBTPropertyInput,
    FBTResidualInHouseInput,
    FBTResidualInput,
    FBTTebeInput,
    ModuleListing,
    validate_calc_uri,
    validate_period_uri,
)
from api.schemas.tax_depreciation import (
    TAX_DEP_INPUT_MODEL_BY_SEGMENT,
    DeclineInValueInput,
    LowValuePoolInput,
    SmallBusinessPoolInput,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["calculators"])


# --- Calculator registry (Phase 3a hardcoded; Phase 3c onboards a second) -----
#
# Map of calc_uri -> (engine_method, jurisdiction, label, period URIs, schema ref).
# The Phase 3a runway (CLAWDOG/109 §8.1) ships ONE entry. Phase 3c adds the
# second; if doing so requires changes here, the abstraction has leaked.

_FBT_CAR_OC_URI = "urn:sbrm:calculator:fbt:car-operating-cost"
_FBT_FY2026 = "urn:sbrm:period:fbt:fy2026"
# mc39-2026-08-29 rung 5 (Fable verdict amendment 2 §A2.8 + §A2.3): the mc-
# designed batch-audit stub URN `urn:sbrm:calculator:depreciation:audit`
# has been RETIRED (F1 UPHELD mc11-2026-08-02 chose path parity over
# `depreciation-audit-at`; gateway had been publishing the F1-rejected
# name). Superseded by the single-asset point-in-time URN
# `urn:sbrm:calculator:depreciation:at`. Cost of retirement today is zero
# (§A1.1 "nothing in production"); minted as deliberate URN retirement
# with F1 citation rather than a silent edit.
_DEPRECIATION_AT_URI = "urn:sbrm:calculator:depreciation:at"
# Fable D5 mc02 2026-09-04 RATIFICATION: replace the fiscal-year-
# scoped `:fy2026` URN with a property-of-the-calculator URN
# `:unscoped`. Depreciation's compute is entirely date-driven (via
# `at_date` on /at/, `from_date`+`to_date` on /range/); the period
# segment carries no computational meaning. F1 URN-retirement
# precedent (`depreciation:audit → :at`) applies. Fable Amendment 1
# verbatim: *":any reads as any year is acceptable, which invites a
# caller to pass one and be silently ignored — the exact affordance we
# are removing. :unscoped states a property of the calculator:
# depreciation is not period-scoped. Name the fact, not the
# permission."*
_DEPRECIATION_UNSCOPED = "urn:sbrm:period:depreciation:unscoped"
# Retired URN kept as a constant for retirement-comment cross-reference
# only. Do NOT add to any `supported_periods` list. Callers that pass
# it get a 404 with :unscoped named in the message.
_DEPRECIATION_FY2026_RETIRED = "urn:sbrm:period:depreciation:fy2026"
# Fable D5 mc02 2026-09-04 range endpoint sibling URN (RATIFIED
# mc11-2026-08-31 §2 Ask 1: sibling, NOT overload of /at/).
_DEPRECIATION_RANGE_URI = "urn:sbrm:calculator:depreciation:range"

# --- Phase D URN constants (mut-2026-08-24-mc20) -----------------------------
# Div7A_Engine gateway routing. Div7A is the third calculator in the
# constellation (after FBT + Depreciation); Div7A_Engine speaks native
# FastAPI (not Prolog HTTP), routed via PrologClient.div7a_at() using the
# shared dispatch abstraction. Canonical URN + FY constants:
_DIV7A_AT_URI = "urn:sbrm:calculator:div7a:at"
_HP_SCHEDULE_URI = "urn:sbrm:calculator:hp:schedule"
_HP_UNSCOPED = "urn:sbrm:period:hp:unscoped"
_DIV7A_FY2025 = "urn:sbrm:period:div7a:fy2025"
_DIV7A_FY2026 = "urn:sbrm:period:div7a:fy2026"

# --- Tax-depreciation URN constants (gateway wiring of tax-depreciation-engine)
# AU TAX depreciation: ITAA 1997 Division 40 (decline in value) + Subdivision
# 328-D (small-business and low-value pooling). Served by the dedicated
# tax-depreciation-engine Cloud Run service via PrologClient.tax_depreciation()
# using the shared dispatch machinery. This is distinct from the accounting
# depreciation module (AASB 116 carrying amount) above; the lexical distinction
# is load-bearing — a tax-depreciation figure is an income-tax deduction, not a
# financial-statement carrying-amount movement.
#
# Each URN's second-last segment is `tax-depreciation`, so the metadata merge
# derives module `urn:sbrm:module:tax-depreciation` for all three. The URN's
# last segment is the engine's {calculator} path parameter.
_TAX_DEP_DECLINE_IN_VALUE_URI = "urn:sbrm:calculator:tax-depreciation:decline-in-value"
_TAX_DEP_LOW_VALUE_POOL_URI = "urn:sbrm:calculator:tax-depreciation:low-value-pool"
_TAX_DEP_SMALL_BUSINESS_POOL_URI = "urn:sbrm:calculator:tax-depreciation:small-business-pool"
_TAX_DEP_FY2025 = "urn:sbrm:period:tax-depreciation:fy2025"

# Map each tax-depreciation calc URN to the engine's {calculator} path segment
# (the URN's last segment). The dedicated route reads the segment from the
# URL; the generic route derives it from the URN via this table.
_TAX_DEP_URI_TO_CALCULATOR: dict[str, str] = {
    _TAX_DEP_DECLINE_IN_VALUE_URI: "decline-in-value",
    _TAX_DEP_LOW_VALUE_POOL_URI: "low-value-pool",
    _TAX_DEP_SMALL_BUSINESS_POOL_URI: "small-business-pool",
}
# Supported income-year period(s), shared by all three calculators. FY2025
# only: the engine serves fy2025 and the FY2025 rate tables are populated;
# fy2026 rate-table values (car limit, SBE threshold) are TBD, so fy2026 is
# NOT advertised until those nodes land (Fable [CALC] 2026-10-22).
_TAX_DEP_SUPPORTED_PERIODS = [_TAX_DEP_FY2025]
# The engine's supported {calculator} path segments (reverse of the map above).
_TAX_DEP_SUPPORTED_CALCULATORS = set(_TAX_DEP_URI_TO_CALCULATOR.values())

# --- Wave A URN constants (mut-2026-05-31-mc15) -----------------------------
# Phase 2a–2e original engine methods widened to the public REST + MCP surface.
# Each URN names the (jurisdiction-bare) calculator + method-atom per
# CLAWDOG/110 §3.3 atom-vs-bridge boundary. Jurisdiction lives on the registry
# entry below.
_FBT_LOAN_URI = "urn:sbrm:calculator:fbt:loan"
_FBT_DEBT_WAIVER_URI = "urn:sbrm:calculator:fbt:debt-waiver"
_FBT_EXPENSE_PAYMENT_URI = "urn:sbrm:calculator:fbt:expense-payment"
_FBT_EXPENSE_PAYMENT_IN_HOUSE_URI = "urn:sbrm:calculator:fbt:expense-payment-in-house"
_FBT_PROPERTY_URI = "urn:sbrm:calculator:fbt:property"
_FBT_PROPERTY_IN_HOUSE_URI = "urn:sbrm:calculator:fbt:property-in-house"
_FBT_RESIDUAL_URI = "urn:sbrm:calculator:fbt:residual"
_FBT_RESIDUAL_IN_HOUSE_URI = "urn:sbrm:calculator:fbt:residual-in-house"

# --- Wave B URN constants (mut-2026-05-31-mc17) -----------------------------
# Phase 2f–2i single-method calculators widened to the public REST + MCP surface.
_FBT_HOUSING_URI = "urn:sbrm:calculator:fbt:housing"
_FBT_LAFHA_URI = "urn:sbrm:calculator:fbt:lafha"
_FBT_BOARD_URI = "urn:sbrm:calculator:fbt:board"
_FBT_TEBE_URI = "urn:sbrm:calculator:fbt:tebe"

# --- Wave C URN constants (mut-2026-05-31-mc19) -----------------------------
# Phase 2j-2k method-dispatching calculators + Car-SF (legacy v1) widened
# per CLAWDOG/110 §3.3 atom-vs-bridge γ-1 option (URN names the method).
_FBT_CAR_PARKING_ACTUAL_URI = "urn:sbrm:calculator:fbt:car-parking-actual"
_FBT_CAR_PARKING_STATUTORY_228_URI = "urn:sbrm:calculator:fbt:car-parking-statutory-228"
_FBT_CAR_PARKING_REGISTER_12WK_URI = "urn:sbrm:calculator:fbt:car-parking-register-12wk"
_FBT_MEAL_ENTERTAINMENT_50_50_URI = "urn:sbrm:calculator:fbt:meal-entertainment-50-50"
_FBT_MEAL_ENTERTAINMENT_REGISTER_12WK_URI = "urn:sbrm:calculator:fbt:meal-entertainment-register-12wk"
_FBT_CAR_STATUTORY_FORMULA_URI = "urn:sbrm:calculator:fbt:car-statutory-formula"

_CALCULATOR_REGISTRY: dict[str, dict] = {
    _FBT_CAR_OC_URI: {
        "engine_method": "operating_cost",
        "engine_benefit_category": "car_operating_cost",
        "jurisdiction": "AU",
        "label": "FBT Car — Operating Cost Method",
        "supported_periods": [_FBT_FY2026],
        "input_schema_ref": "#/components/schemas/FBTCarOperatingCostInput",
    },
    # --- Wave A Phase 2a–2e public-API widening (mut-2026-05-31-mc15) -----
    # Each entry wraps an existing LodgeiT_FBT predicate; engine method-atom
    # matches the `route_calc/4` table at FBT_Engine.pl L699–L772 (LodgeiT_FBT
    # `81e1a0ff`); benefit-category matches the engine's `benefit_category`
    # field shape. Zero rate-table consumption for std variants; in-house
    # variants consume FY2026 `in-house-benefit-cap` per Standing Rule #6.
    _FBT_LOAN_URI: {
        "engine_method": "loan_benefit_type_2",
        "engine_benefit_category": "loan",
        "jurisdiction": "AU",
        "label": "FBT Loan — Type 2 (FBTAA Division 4 ss.16–19)",
        "supported_periods": [_FBT_FY2026],
        "input_schema_ref": "#/components/schemas/FBTLoanInput",
    },
    _FBT_DEBT_WAIVER_URI: {
        "engine_method": "debt_waiver",
        "engine_benefit_category": "debt_waiver",
        "jurisdiction": "AU",
        "label": "FBT Debt Waiver (FBTAA s.16; Type 2 only)",
        "supported_periods": [_FBT_FY2026],
        "input_schema_ref": "#/components/schemas/FBTDebtWaiverInput",
    },
    _FBT_EXPENSE_PAYMENT_URI: {
        "engine_method": "expense_payment",
        "engine_benefit_category": "expense_payment",
        "jurisdiction": "AU",
        "label": "FBT Expense Payment — std (FBTAA Division 5 ss.20–24)",
        "supported_periods": [_FBT_FY2026],
        "input_schema_ref": "#/components/schemas/FBTExpensePaymentInput",
    },
    _FBT_EXPENSE_PAYMENT_IN_HOUSE_URI: {
        "engine_method": "in_house_expense_payment",
        "engine_benefit_category": "expense_payment_in_house",
        "jurisdiction": "AU",
        "label": "FBT Expense Payment — In-House (FBTAA s.62 cap)",
        "supported_periods": [_FBT_FY2026],
        "input_schema_ref": "#/components/schemas/FBTExpensePaymentInHouseInput",
    },
    _FBT_PROPERTY_URI: {
        "engine_method": "property",
        "engine_benefit_category": "property",
        "jurisdiction": "AU",
        "label": "FBT Property — std (FBTAA Division 7 ss.40–44)",
        "supported_periods": [_FBT_FY2026],
        "input_schema_ref": "#/components/schemas/FBTPropertyInput",
    },
    _FBT_PROPERTY_IN_HOUSE_URI: {
        "engine_method": "in_house_property",
        "engine_benefit_category": "property_in_house",
        "jurisdiction": "AU",
        "label": "FBT Property — In-House (FBTAA s.62 cap)",
        "supported_periods": [_FBT_FY2026],
        "input_schema_ref": "#/components/schemas/FBTPropertyInHouseInput",
    },
    _FBT_RESIDUAL_URI: {
        "engine_method": "residual",
        "engine_benefit_category": "residual",
        "jurisdiction": "AU",
        "label": "FBT Residual — std (FBTAA Division 12 ss.45–52)",
        "supported_periods": [_FBT_FY2026],
        "input_schema_ref": "#/components/schemas/FBTResidualInput",
    },
    _FBT_RESIDUAL_IN_HOUSE_URI: {
        "engine_method": "in_house_residual",
        "engine_benefit_category": "residual_in_house",
        "jurisdiction": "AU",
        "label": "FBT Residual — In-House (FBTAA s.62 cap)",
        "supported_periods": [_FBT_FY2026],
        "input_schema_ref": "#/components/schemas/FBTResidualInHouseInput",
    },
    # End Wave A registry entries.
    # --- Wave B Phase 2f–2i public-API widening (mut-2026-05-31-mc17) -----
    # 4 single-method calculators. Engine method-atoms match the `route_calc/4`
    # table at FBT_Engine.pl L692–L772 (LodgeiT_FBT `81e1a0ff`). Sheet-parity
    # carry-overs:
    # - Board: OT #94 row 35 Waqas WAIT-STATE (predicate is statute-faithful)
    # - Housing: clean ship
    # - LAFHA: clean ship; caller supplies pre-computed exempt_food_component
    # - TEBE: clean ship; 50/50-split is sheet/UI-layer concern
    _FBT_HOUSING_URI: {
        "engine_method": "housing_non_remote",
        "engine_benefit_category": "housing",
        "jurisdiction": "AU",
        "label": "FBT Housing — Non-Remote (FBTAA s.26)",
        "supported_periods": [_FBT_FY2026],
        "input_schema_ref": "#/components/schemas/FBTHousingInput",
    },
    _FBT_LAFHA_URI: {
        "engine_method": "lafha_std",
        "engine_benefit_category": "lafha",
        "jurisdiction": "AU",
        "label": "FBT LAFHA — Living-Away-From-Home Allowance (FBTAA s.31; Type 2 only)",
        "supported_periods": [_FBT_FY2026],
        "input_schema_ref": "#/components/schemas/FBTLafhaInput",
    },
    _FBT_BOARD_URI: {
        "engine_method": "board_std",
        "engine_benefit_category": "board",
        "jurisdiction": "AU",
        "label": "FBT Board (FBTAA s.36; sheet row 35 sheet-vs-statute divergence parked under OT #94)",
        "supported_periods": [_FBT_FY2026],
        "input_schema_ref": "#/components/schemas/FBTBoardInput",
    },
    _FBT_TEBE_URI: {
        "engine_method": "tebe_std",
        "engine_benefit_category": "tebe",
        "jurisdiction": "AU",
        "label": "FBT TEBE — Tax-Exempt Body Entertainment (FBTAA s.39)",
        "supported_periods": [_FBT_FY2026],
        "input_schema_ref": "#/components/schemas/FBTTebeInput",
    },
    # End Wave B registry entries.
    # --- Wave C Phase 2j–2k + Car-SF public-API widening (mut-2026-05-31-mc19) -----
    # 6 method-atoms across 3 calc URN-classes. Per CLAWDOG/110 §3.3 atom-vs-bridge
    # γ-1 option (Brain PR #303 sprint design): the URN names the method
    # explicitly rather than smuggling it in the body. Engine method-atoms match
    # the `route_calc/4` table at FBT_Engine.pl L692–L772 (LodgeiT_FBT `81e1a0ff`).
    # Sheet-parity carry-overs:
    # - Car Parking WRT T1: OT #96 row 63 Waqas WAIT-STATE
    # - Car Parking ACT/SFT/WRT-T2 + Meal Entertainment Actual/12-Wk T1/T2
    #   + Car-SF: clean ships
    _FBT_CAR_PARKING_ACTUAL_URI: {
        "engine_method": "actual",
        "engine_benefit_category": "car_parking",
        "jurisdiction": "AU",
        "label": "FBT Car Parking — Actual Method (FBTAA Division 10A; simple-sum)",
        "supported_periods": [_FBT_FY2026],
        "input_schema_ref": "#/components/schemas/FBTCarParkingActualInput",
    },
    _FBT_CAR_PARKING_STATUTORY_228_URI: {
        "engine_method": "statutory_228",
        "engine_benefit_category": "car_parking",
        "jurisdiction": "AU",
        "label": "FBT Car Parking — 228-Day Statutory Formula (FBTAA s.39FA)",
        "supported_periods": [_FBT_FY2026],
        "input_schema_ref": "#/components/schemas/FBTCarParkingStatutory228Input",
    },
    _FBT_CAR_PARKING_REGISTER_12WK_URI: {
        "engine_method": "register_12wk",
        "engine_benefit_category": "car_parking",
        "jurisdiction": "AU",
        "label": "FBT Car Parking — 12-Week Register (FBTAA s.39GB; WRT T1 sheet row 63 sheet-vs-statute divergence parked under OT #96)",
        "supported_periods": [_FBT_FY2026],
        "input_schema_ref": "#/components/schemas/FBTCarParkingRegister12WkInput",
    },
    _FBT_MEAL_ENTERTAINMENT_50_50_URI: {
        "engine_method": "50_50",
        "engine_benefit_category": "meal_entertainment",
        "jurisdiction": "AU",
        "label": "FBT Meal Entertainment — 50/50 Split (FBTAA s.37CA; Division 9A)",
        "supported_periods": [_FBT_FY2026],
        "input_schema_ref": "#/components/schemas/FBTMealEntertainment5050Input",
    },
    _FBT_MEAL_ENTERTAINMENT_REGISTER_12WK_URI: {
        "engine_method": "register_12wk",
        "engine_benefit_category": "meal_entertainment",
        "jurisdiction": "AU",
        "label": "FBT Meal Entertainment — 12-Week Register (FBTAA s.37CB; Division 9A)",
        "supported_periods": [_FBT_FY2026],
        "input_schema_ref": "#/components/schemas/FBTMealEntertainmentRegister12WkInput",
    },
    _FBT_CAR_STATUTORY_FORMULA_URI: {
        "engine_method": "car_statutory_formula",
        "engine_benefit_category": "car_statutory_formula",
        "jurisdiction": "AU",
        "label": "FBT Car — Statutory Formula (FBTAA s.9; rate-table-fed; consumes statutory-fraction + days-in-year)",
        "supported_periods": [_FBT_FY2026],
        "input_schema_ref": "#/components/schemas/FBTCarStatutoryFormulaInput",
    },
    # End Wave C registry entries; the depreciation entry follows.
    # mc39-2026-08-29 rung 5 (Fable verdict amendment 2 §A2.8 riders 3+4):
    # migrated from mc-designed batch-audit stub to F1-UPHELD single-asset
    # point-in-time route. Rider 3 pool-exclusion in `label` per verbatim
    # Andrew-ratified text; rider 4 (URN retirement + F1 citation) banked
    # in _DEPRECIATION_AT_URI comment above.
    _DEPRECIATION_AT_URI: {
        "engine_method": "at",
        "engine_benefit_category": "depreciation_at",
        "jurisdiction": "AU",
        # Fable rider 3 (§A2.4) manifest text — Andrew-ratified verbatim
        # 2026-08-29 14:48 UTC + Fable D5 mc02 2026-09-04 amendment:
        # dropped "period-scoped" framing (Fable D5 settled the period
        # segment is non-computational for depreciation; retaining
        # period-scoped in the label would sustain the fiction D5
        # retires).
        # Fable D8c mc00-2026-09-04 label correction: prior text
        # advertised both tax and accounting basis; Andrew ruled
        # accounting-only at v1 and GatewayBasisLiteral now narrows to
        # Literal["accounting"]. Label now describes the reachable
        # surface honestly. Tax basis becomes its own registry entry
        # + calc URN when someone wants it.
        "label": (
            "Single-asset depreciation. Prime cost or diminishing value, "
            "on Australian accounting (AASB 116) basis, valued at a "
            "nominated date. Andrew's product thesis at v1 is prime cost "
            "and DV using accounting methods rather than tax methods; "
            "tax basis (ITAA97 Div 40) is architecturally reachable at "
            "the engine but is not exposed on this URN. The date "
            "semantics live entirely in `at_date`; the period URN "
            "segment names a property of the calculator (not "
            "period-scoped) and does not affect the calculation. "
            "Individually-depreciated assets only — pooled assets "
            "(small business, low-value, software) are out of scope "
            "and are refused."
        ),
        # Fable D5 mc02 2026-09-04 ratified: sole supported period is
        # `:unscoped` under F1 URN-retirement precedent. Retired
        # `:fy2026` is no longer accepted; a caller passing it gets a
        # 404 naming `:unscoped` as supported.
        "supported_periods": [_DEPRECIATION_UNSCOPED],
        "input_schema_ref": "#/components/schemas/DepreciationAtInput",
    },
    # Fable D5 mc02 2026-09-04 sibling URN. RATIFIED mc11-2026-08-31
    # §2 Ask 1: sibling of `/at/`, NOT overload.
    _DEPRECIATION_RANGE_URI: {
        "engine_method": "range",
        "engine_benefit_category": "depreciation_range",
        "jurisdiction": "AU",
        # Fable D8c mc00-2026-09-04 label correction: prior text said
        # "tax basis architecturally reachable at the engine but
        # gateway-narrowed to accounting; see basis field" while the
        # gateway demonstrably accepted basis:"tax" and forwarded it
        # (Fable §5 probe). Now GatewayBasisLiteral narrows to
        # Literal["accounting"] and the label matches the reachable
        # surface. Manifest-fidelity violation Fable named at §5 is
        # closed.
        "label": (
            "Single-asset depreciation over a date range. Prime cost or "
            "diminishing value, on Australian accounting (AASB 116) "
            "basis. Andrew's product thesis at v1 is prime cost and DV "
            "using accounting methods rather than tax methods; tax "
            "basis (ITAA97 Div 40) is architecturally reachable at the "
            "engine but is not exposed on this URN. Returns total "
            "depreciation charge over [from_date, to_date] inclusive "
            "plus opening_wdv (opening balance carried into the range) "
            "and closing_wdv (closing balance carried out). The date "
            "semantics live entirely in `from_date` and `to_date`; the "
            "period URN segment names a property of the calculator (not "
            "period-scoped) and does not affect the calculation. Zero-day "
            "range (`from_date == to_date`) returns `range_dep = 0.00`. "
            "Range window is INCLUSIVE of both endpoints (1 to 31 August "
            "is 31 days). Individually-depreciated assets only — pooled "
            "assets are refused with typed refusal_class "
            "`pool_asset_out_of_t6_scope`."
        ),
        "supported_periods": [_DEPRECIATION_UNSCOPED],
        "input_schema_ref": "#/components/schemas/DepreciationRangeInput",
    },
    # Phase D (mut-2026-08-24-mc20): Div7A_Engine gateway routing. Third
    # calculator in the constellation; Div7A_Engine speaks native FastAPI
    # (routed via PrologClient.div7a_at() using shared dispatch machinery).
    # Rate values consumed by Div7A_Engine's bundled YAML mirror of Brain
    # canon SBRM_RATE_TABLE (canon 600 § statutory triad + canon 610/620).
    _DIV7A_AT_URI: {
        "engine_method": "at",
        "engine_benefit_category": "div7a_myr",
        "jurisdiction": "AU",
        "label": "Division 7A — MYR (ITAA 1936 §§109D/109E/109N)",
        "supported_periods": [_DIV7A_FY2025, _DIV7A_FY2026],
        "input_schema_ref": "#/components/schemas/Div7aAtInput",
    },
    # Tax-depreciation module (gateway wiring of tax-depreciation-engine).
    # Three calculators onboarding the engine's dispatch route
    # /v1/calculators/tax-depreciation/{calculator}/{period_uri}. AU TAX
    # depreciation: ITAA 1997 Div 40 decline-in-value + Subdiv 328-D pooling.
    # `label` is replaced verbatim by the calculator_metadata.json merge; the
    # placeholder below satisfies the pre-merge registry shape. All three
    # share the TaxDepreciationInput verbatim-forward body schema.
    _TAX_DEP_DECLINE_IN_VALUE_URI: {
        "engine_method": "decline-in-value",
        "engine_benefit_category": "tax_depreciation_decline_in_value",
        "jurisdiction": "AU",
        "label": "Tax depreciation: decline in value",
        "supported_periods": _TAX_DEP_SUPPORTED_PERIODS,
        "input_schema_ref": "#/components/schemas/DeclineInValueInput",
    },
    _TAX_DEP_LOW_VALUE_POOL_URI: {
        "engine_method": "low-value-pool",
        "engine_benefit_category": "tax_depreciation_low_value_pool",
        "jurisdiction": "AU",
        "label": "Tax depreciation: low-value pool",
        "supported_periods": _TAX_DEP_SUPPORTED_PERIODS,
        "input_schema_ref": "#/components/schemas/LowValuePoolInput",
    },
    _TAX_DEP_SMALL_BUSINESS_POOL_URI: {
        "engine_method": "small-business-pool",
        "engine_benefit_category": "tax_depreciation_small_business_pool",
        "jurisdiction": "AU",
        "label": "Tax depreciation: small business general pool",
        "supported_periods": _TAX_DEP_SUPPORTED_PERIODS,
        "input_schema_ref": "#/components/schemas/SmallBusinessPoolInput",
    },
    # Module hp (clawdog/hp-schedule-engine). Dedicated REST route
    # /v1/calculators/hp/schedule; period-unscoped accounting calculator
    # backed by the pure-Decimal engine api/engines/hp/schedule.py. Not in
    # _CALC_INPUT_MODEL_REST (that is the generic-route dispatch); it is on
    # the dedicated-route allowlist in test_input_model_registry_parity.py.
    _HP_SCHEDULE_URI: {
        "engine_method": "schedule",
        "engine_benefit_category": "hp_schedule",
        "jurisdiction": "AU",
        "label": "Hire purchase: amortisation schedule",
        "supported_periods": [_HP_UNSCOPED],
        "input_schema_ref": "#/components/schemas/HpScheduleInput",
    },
}


# --- Module/registry metadata merge (mut-2026-09-19) ------------------------
# Fable-authored `api/data/calculator_metadata.json` is the authoritative
# source for label + module + benefit_type + statutes + selection +
# description. Merge it into `_CALCULATOR_REGISTRY` at import time (strings
# verbatim), enforcing the three build-fails-on-violation invariants:
#   1. every registry URN present in the metadata;
#   2. every metadata URN present in the registry;
#   3. module == "urn:sbrm:module:" + the URN's second-last segment.
# `_CALCULATOR_METADATA` is retained so `GET /v1/modules` reads the same
# document (single source of truth).
_CALCULATOR_METADATA = _load_calculator_metadata()
_merge_metadata_into_registry(_CALCULATOR_REGISTRY, _CALCULATOR_METADATA)


# --- Per-URN input-model dispatch table (mut-2026-05-31-mc15) ---------------
# Wave A widens the existing single-URN body type to a per-URN dispatch. The
# generic ``/v1/calculators/{calc_uri}/{period_uri}`` route now accepts a raw
# JSON body + validates against the URN's registered pydantic input class.
# Per Lesson #31 anti-premature-design: this dict IS the framework; growing
# it for each new calculator is the load-bearing application, not a separate
# abstraction.
#
# Source of truth for which calc-URIs have a pydantic input schema. The MCP
# tool registry at ``api/services/mcp_tool_registry.py`` mirrors this dict
# for the JSON-RPC tools/list surface; both must agree. See
# ``tests/test_input_model_registry_parity.py`` for the binary-failure gate
# that enforces equality (mut-2026-05-31-mc15 production-bundle assertion #1
# extension).
_CALC_INPUT_MODEL_REST: dict[str, type] = {
    _FBT_CAR_OC_URI: FBTCarOperatingCostInput,
    # Wave A (mut-2026-05-31-mc15)
    _FBT_LOAN_URI: FBTLoanInput,
    _FBT_DEBT_WAIVER_URI: FBTDebtWaiverInput,
    _FBT_EXPENSE_PAYMENT_URI: FBTExpensePaymentInput,
    _FBT_EXPENSE_PAYMENT_IN_HOUSE_URI: FBTExpensePaymentInHouseInput,
    _FBT_PROPERTY_URI: FBTPropertyInput,
    _FBT_PROPERTY_IN_HOUSE_URI: FBTPropertyInHouseInput,
    _FBT_RESIDUAL_URI: FBTResidualInput,
    _FBT_RESIDUAL_IN_HOUSE_URI: FBTResidualInHouseInput,
    # Wave B (mut-2026-05-31-mc17)
    _FBT_HOUSING_URI: FBTHousingInput,
    _FBT_LAFHA_URI: FBTLafhaInput,
    _FBT_BOARD_URI: FBTBoardInput,
    _FBT_TEBE_URI: FBTTebeInput,
    # Wave C (mut-2026-05-31-mc19)
    _FBT_CAR_PARKING_ACTUAL_URI: FBTCarParkingActualInput,
    _FBT_CAR_PARKING_STATUTORY_228_URI: FBTCarParkingStatutory228Input,
    _FBT_CAR_PARKING_REGISTER_12WK_URI: FBTCarParkingRegister12WkInput,
    _FBT_MEAL_ENTERTAINMENT_50_50_URI: FBTMealEntertainment5050Input,
    _FBT_MEAL_ENTERTAINMENT_REGISTER_12WK_URI: FBTMealEntertainmentRegister12WkInput,
    _FBT_CAR_STATUTORY_FORMULA_URI: FBTCarStatutoryFormulaInput,
    # mc02-2026-09-04 Fable D5 fix for the generic-route HTTP 500 defect
    # (Andrew mc06-2026-09-03 07:40 UTC ruling: register in
    # `_CALC_INPUT_MODEL_REST` so the generic route dispatches through the
    # native handler rather than returning 500; internal dispatch, NOT 307
    # per Andrew mc06 curl-without--L pushback):
    _DEPRECIATION_AT_URI: DepreciationAtInput,
    _DEPRECIATION_RANGE_URI: DepreciationRangeInput,
    _DIV7A_AT_URI: Div7aAtInput,
    # Tax-depreciation: each calculator has its own gateway input model
    # (money as decimal strings, cent-checked; effective_life_years required
    # on decline-in-value with no asset_description fallback). Registered
    # here so the generic route validates against the right per-URN model
    # and dispatches through the native handler (internal-dispatch branch
    # below) rather than returning the "missing from _CALC_INPUT_MODEL_REST"
    # 500.
    _TAX_DEP_DECLINE_IN_VALUE_URI: DeclineInValueInput,
    _TAX_DEP_LOW_VALUE_POOL_URI: LowValuePoolInput,
    _TAX_DEP_SMALL_BUSINESS_POOL_URI: SmallBusinessPoolInput,
    # D53b (Fable [CALC] 2026-09-30): hp:schedule is served by the dedicated
    # route /v1/calculators/hp/schedule, but the generic route only consults
    # this dispatch table — so a generic-route call
    # (/v1/calculators/urn:sbrm:calculator:hp:schedule/urn:sbrm:period:hp:unscoped)
    # fell through to the "missing from _CALC_INPUT_MODEL_REST" HTTP 500 seen on
    # canary 00067-dar. Register it (like depreciation/div7a above) and add an
    # internal-dispatch branch below that delegates to invoke_hp_schedule.
    _HP_SCHEDULE_URI: HpScheduleInput,
}


def _rate_table_root_for(period_uri: str, taxonomy: str = DEFAULT_TAXONOMY) -> Path:
    """Backward-compatible thin wrapper around the canonical resolver.

    The canonical implementation lives at
    ``api.lib.rate_table_resolver.rate_table_root_for`` since Phase 3c.2.c
    (mut-2026-05-12-mc16). This function is kept for in-route legibility and
    for the existing test_production_bundle.py import path; it delegates
    immediately. Per CLAWDOG/111 NN#2 the resolver path is now
    ``SBRM_RATE_TABLE/<calc>/<taxonomy>/<period_id>``.
    """
    return rate_table_root_for(period_uri, taxonomy)


def _engine_name_for(calc_uri: str) -> str:
    """The calculator's module name (fbt / div7a / depreciation / hp).

    D63 (Fable [CALC] 2026-10-01): a single source that every refusal-mapping
    call site uses to name the refusing engine in a 4xx body, so no body can
    fall back to the literal "engine". The URN is
    ``urn:sbrm:calculator:<module>:<method>``; the module is the second-last
    colon segment.
    """
    return calc_uri.split(":")[-2]


async def get_prolog_client() -> PrologClient:
    """FastAPI dependency: yields a configured Prolog client."""
    return PrologClient()


@router.get(
    "/modules",
    response_model=list[ModuleListing],
    summary="List calculator modules available through the REST surface.",
)
async def list_modules() -> list[ModuleListing]:
    """Return one entry per metadata module.

    Each module's fields mirror the published module metadata; ``calculators``
    is the list of that module's calculator URNs in listing order.
    """
    # Calculator URNs grouped by module, preserving registry order.
    calcs_by_module: dict[str, list[str]] = {}
    for calc_uri, meta in _CALCULATOR_REGISTRY.items():
        calcs_by_module.setdefault(meta["module"], []).append(calc_uri)

    out: list[ModuleListing] = []
    for module in _metadata_modules(_CALCULATOR_METADATA):
        module_uri = module["module_uri"]
        out.append(
            ModuleListing(
                module_uri=module_uri,
                label=module["label"],
                jurisdiction=module["jurisdiction"],
                statutes=module["statutes"],
                period_family=module["period_family"],
                description=module["description"],
                resolution_order=module["resolution_order"],
                election_groups=module["election_groups"],
                calculators=calcs_by_module.get(module_uri, []),
            )
        )
    return out


@router.get(
    "/calculators",
    response_model=list[CalculatorListing],
    summary="List calculators available through the REST surface.",
)
async def list_calculators(
    module: Annotated[
        str | None,
        Query(description="Optional module URN filter (urn:sbrm:module:<name>)."),
    ] = None,
) -> list[CalculatorListing]:
    """Return a manifest of the calculators wired into this deployment.

    The registry grows but the route signature does not. When ``module`` is
    supplied, the listing is filtered to that module; an unknown module URN
    returns 404 naming the known ones.
    """
    if module is not None:
        known_modules = [m["module_uri"] for m in _metadata_modules(_CALCULATOR_METADATA)]
        if module not in known_modules:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=(
                    f"Unknown module {module!r}. Known modules: "
                    + ", ".join(known_modules)
                ),
            )

    out: list[CalculatorListing] = []
    for calc_uri, meta in _CALCULATOR_REGISTRY.items():
        if module is not None and meta["module"] != module:
            continue
        out.append(
            CalculatorListing(
                calc_uri=calc_uri,
                label=meta["label"],
                method=meta["engine_method"],
                supported_periods=meta["supported_periods"],
                input_schema_ref=meta["input_schema_ref"],
                jurisdiction=meta["jurisdiction"],
                module=meta["module"],
                benefit_type=meta["benefit_type"],
                statutes=meta["statutes"],
                selection=meta["selection"],
                description=meta["description"],
            )
        )
    return out


@router.post(
    "/calculators/hp/schedule",
    response_model=HpScheduleResponse,
    summary="Invoke the hire purchase amortisation schedule calculator.",
    description=(
        "Dedicated route for urn:sbrm:calculator:hp:schedule (module hp). "
        "Period-unscoped accounting calculator backed by an exact-decimal "
        "calculation engine. Monthly frequency only in v1; a "
        "non-monthly frequency is refused with HTTP 400 refusal_class "
        "unsupported_frequency. A balloon requires an explicit mode "
        "(replace | add); a missing mode is refused with HTTP 422. The "
        "residual is reported (rate_precision_residual), never forced to zero."
    ),
)
async def invoke_hp_schedule(body: HpScheduleInput) -> HpScheduleResponse:
    balloon = body.balloon.model_dump() if body.balloon is not None else None
    try:
        result = compute_schedule(
            amount_financed=body.amount_financed,
            annual_rate_pct=body.annual_rate_pct,
            term_regular_instalments=body.term_regular_instalments,
            instalment=body.instalment,
            timing=body.timing,
            frequency=body.frequency,
            begin_date=body.begin_date,
            contract_form=body.contract_form,
            balloon=balloon,
            fy_end_month=body.fy_end_month,
        )
    except HpEngineError as exc:
        # D73 (Fable [CALC] 2026-11-08): uniform shapes.
        #  * status 400 (unsupported_frequency) -> uniform refusal envelope
        #    {refusal_class, refusal_payload, engine, message}; legacy keys
        #    `error` + `field` + `detail` kept alongside for compatibility.
        #  * status 422 (invalid input) -> uniform pydantic-style validation
        #    shape with `loc: ["body", <field>]`, matching depreciation/div7a
        #    native pydantic 422s (the convention most callers already get).
        if exc.status_code == 422:
            loc: list = ["body"]
            if exc.field:
                loc.extend(str(exc.field).split("."))
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=[{
                    "loc": loc,
                    "msg": exc.message,
                    "type": exc.refusal_class,
                }],
            ) from exc
        raise _uniform_refusal_400(
            refusal_class=exc.refusal_class,
            engine=_engine_name_for(_HP_SCHEDULE_URI),
            message=exc.message,
            refusal_payload={"field": exc.field} if exc.field else {},
            legacy={
                "error": exc.refusal_class,
                "field": exc.field,
                "detail": exc.message,
            },
        ) from exc
    # D60 (Fable [CALC] 2026-09-29/30): the hp:schedule advisory carries the
    # per-calculator rounding sentence too. The HP route returns its own
    # HpScheduleResponse (no wrap_response), so append the sentence to the
    # engine's advisory notes. Degrade safely — never 500 over a missing note.
    try:
        sentence = rounding_advisory_for(_HP_SCHEDULE_URI)
        if sentence:
            notes = list(result.get("advisory", {}).get("notes", []))
            if sentence not in notes:
                notes.append(sentence)
                result["advisory"]["notes"] = notes
    except Exception:  # noqa: BLE001 - a missing note is a defect, not an outage
        logger.exception("hp:schedule rounding_advisory append failed; degrading")
    return HpScheduleResponse(**result)


@router.post(
    "/calculators/{calc_uri}/{period_uri}",
    # Fable D5 mc02 + Andrew mc06 2026-09-03: this route now delegates to
    # native handlers for `depreciation:at`, `depreciation:range`, and
    # `div7a:at` (internal dispatch). Those handlers return their own
    # response shapes (DepreciationAtResponse-like, DepreciationRange
    # Response-like, dict-typed) which differ from the FBT-shaped
    # `CalculatorInvocationResponse` (taxable_value + trace). Disabling
    # the response_model coercion here lets each shape through untouched.
    response_model=None,
    summary="Invoke a calculator for the given URN-encoded period.",
    description=(
        "Bare math + manifest + advisory. URL-encoded URN path params are "
        "re-validated before being forwarded to the calculation engine. "
        "Response carries the calculator's native trace block, plus the "
        "manifest-fidelity block (live content_hashes) and the advisory block."
    ),
)
async def invoke_calculator(
    calc_uri: Annotated[str, PathParam(description="URL-encoded calculator URN.")],
    period_uri: Annotated[str, PathParam(description="URL-encoded period URN.")],
    body: Annotated[
        FBTCarOperatingCostInput
        | FBTLoanInput
        | FBTDebtWaiverInput
        | FBTExpensePaymentInput
        | FBTExpensePaymentInHouseInput
        | FBTPropertyInput
        | FBTPropertyInHouseInput
        | FBTResidualInput
        | FBTResidualInHouseInput
        | FBTHousingInput
        | FBTLafhaInput
        | FBTBoardInput
        | FBTTebeInput
        | FBTCarParkingActualInput
        | FBTCarParkingStatutory228Input
        | FBTCarParkingRegister12WkInput
        | FBTMealEntertainment5050Input
        | FBTMealEntertainmentRegister12WkInput
        | FBTCarStatutoryFormulaInput
        | dict,
        Body(
            description=(
                "Calculator input body. The schema is selected by the "
                "`calc_uri` path param: each URN binds to its own input "
                "model. All input types are presented as a Union; the route "
                "validates the body against the URN's specific schema at "
                "request time and surfaces a structured 422 on mismatch."
            ),
        ),
    ],
    prolog: Annotated[PrologClient, Depends(get_prolog_client)],
    taxonomy: Annotated[
        str,
        Query(
            description=(
                "Bare-atom taxonomy axis value. "
                "Supported set: lodgeit_au_sbrm | hoffman_base. "
                "Default: lodgeit_au_sbrm (currently the only populated bundle). "
                "Strict-required discipline tightens once hoffman_base populates."
            ),
        ),
    ] = DEFAULT_TAXONOMY,
) -> CalculatorInvocationResponse | dict[str, Any]:
    calc_uri_decoded = unquote(calc_uri)
    period_uri_decoded = unquote(period_uri)

    try:
        validate_calc_uri(calc_uri_decoded)
        validate_period_uri(period_uri_decoded)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    if taxonomy not in RATIFIED_TAXONOMIES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"taxonomy={taxonomy!r} is not in the ratified set "
                f"{sorted(RATIFIED_TAXONOMIES)} per CLAWDOG/111 §2."
            ),
        )

    meta = _CALCULATOR_REGISTRY.get(calc_uri_decoded)
    if meta is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"calc_uri={calc_uri_decoded!r} is not in the Phase 3a calculator "
                f"registry. Known: {sorted(_CALCULATOR_REGISTRY)}"
            ),
        )
    if period_uri_decoded not in meta["supported_periods"]:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"period_uri={period_uri_decoded!r} is not supported by calculator "
                f"{calc_uri_decoded!r}. Supported: {meta['supported_periods']}"
            ),
        )

    # Per-URN input validation via the dispatch table (mut-2026-05-31-mc15).
    # FastAPI parses the body as a Union of all wrapped input types (or as a
    # dict when none match strictly), so the OpenAPI schema documents every
    # possible per-URN shape. At runtime we look up the URN's specific pydantic
    # class and validate AGAINST IT (independent of Union-discrimination) so a
    # request body matching multiple input shapes is unambiguous — the
    # calc_uri is the discriminator, not duck-typing.
    input_model = _CALC_INPUT_MODEL_REST.get(calc_uri_decoded)
    if input_model is None:  # pragma: no cover — registry invariant
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                f"calc_uri={calc_uri_decoded!r} is in the calculator registry "
                f"but missing from _CALC_INPUT_MODEL_REST. Schema dispatch "
                f"will not work; please add the entry."
            ),
        )
    # Normalise body to dict regardless of whether FastAPI parsed it as a
    # pydantic instance or a raw dict (Union dispatch is opportunistic).
    if hasattr(body, "model_dump"):
        raw_body = body.model_dump(by_alias=True, exclude_none=True)
    else:
        raw_body = dict(body)
    try:
        validated_body = input_model(**raw_body)
    except ValidationError as exc:
        # mc01-2026-09-04 09:11 UTC: pydantic's default `errors()` output
        # includes non-JSON-serialisable objects in the ctx dict when a
        # model_validator raises ValueError (the raw ValueError object is
        # attached under `ctx.error`). FastAPI's JSONResponse fails to
        # serialise it and returns HTTP 500 with a text/plain body —
        # exactly the wire defect Fable observed at cell 25 pre-D17.
        # Wire-reproduced hermetically. Use `include_context=False` so
        # the response body is always JSON.
        errors = exc.errors(
            include_url=False,
            include_context=False,
            include_input=False,
        )
        # D56 (Fable [CALC] 2026-09-28): the Money BeforeValidator cannot see
        # the field alias, so its message uses a "value" placeholder. Rewrite
        # it to name the alias (the last loc segment) so the 422 reads
        # "<alias> must be cent-quantised (...)".
        for err in errors:
            if err.get("type") == "money_not_cent_quantised" and err.get("loc"):
                alias = str(err["loc"][-1])
                msg = err.get("msg", "")
                if msg.startswith("value "):
                    err["msg"] = alias + msg[len("value"):]
        # D73 (Fable [CALC] 2026-11-08): the generic route validates the body
        # in a sub-context (`input_model(**raw_body)`), so pydantic's loc is
        # relative to the model and omits the "body" prefix that FastAPI's
        # native body binding prepends (the shape depreciation/div7a/hp native
        # 422s already carry). Prepend "body" so every module's 422 loc shares
        # one convention. Idempotent: never double-prefix.
        for err in errors:
            loc = list(err.get("loc") or [])
            if not loc or loc[0] != "body":
                err["loc"] = ["body", *loc]
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=errors,
        ) from exc

    # Fable D5 mc02 + Andrew mc06-2026-09-03 07:40 UTC internal-dispatch
    # fix for the generic-route HTTP 500 defect.
    #
    # Prior state: this route unconditionally called `prolog.calculate_fbt`,
    # which was correct for the FBT calc-URIs but wrong for
    # `depreciation:at`, `div7a:at`, and now `depreciation:range`. Those
    # URIs live in `_CALCULATOR_REGISTRY` (discovery advertises them) and
    # historically returned HTTP 500 through this generic route with an
    # internal-registry error message. Andrew mc06 verbatim: *"Register
    # the generic route to call the same handler function the native
    # route calls, with a five-line adapter that validates and strips
    # calc_uri. One implementation, two decorators, no client-side
    # redirect behaviour to depend on."*
    #
    # Internal dispatch (not 307 — Andrew mc06 pushed back on 307 because
    # curl without -L returns an empty body): the generic route delegates
    # to the native handler function for these URIs.
    if calc_uri_decoded == _DEPRECIATION_AT_URI:
        return await invoke_depreciation_at(
            period_uri=period_uri, body=validated_body, prolog=prolog,
            taxonomy=taxonomy,
        )
    if calc_uri_decoded == _DEPRECIATION_RANGE_URI:
        return await invoke_depreciation_range(
            period_uri=period_uri, body=validated_body, prolog=prolog,
            taxonomy=taxonomy,
        )
    if calc_uri_decoded == _DIV7A_AT_URI:
        return await invoke_div7a_at(
            period_uri=period_uri, body=validated_body, prolog=prolog,
            taxonomy=taxonomy,
        )
    if calc_uri_decoded == _HP_SCHEDULE_URI:
        # D53b (Fable [CALC] 2026-09-30): hp:schedule is period-unscoped and
        # pure-Decimal; the dedicated handler takes only the validated body
        # (no period_uri/prolog/taxonomy). Delegate so the generic route
        # returns the same HpScheduleResponse the dedicated route does.
        return await invoke_hp_schedule(body=validated_body)
    if calc_uri_decoded in _TAX_DEP_URI_TO_CALCULATOR:
        # Tax-depreciation: the dedicated route templates the {calculator}
        # path segment from the URL; the generic route derives it from the
        # URN's last segment via _TAX_DEP_URI_TO_CALCULATOR. Internal
        # dispatch (not 307) mirrors the depreciation/div7a precedent.
        return await invoke_tax_depreciation(
            calculator=_TAX_DEP_URI_TO_CALCULATOR[calc_uri_decoded],
            period_uri=period_uri,
            body=validated_body,
            prolog=prolog,
            taxonomy=taxonomy,
        )

    # The Prolog engine speaks snake_case OR camelCase on the wire; we normalise
    # to the engine's canonical snake_case shape via pydantic's `by_alias=False`.
    payload: dict = validated_body.model_dump(by_alias=False, exclude_none=True)
    payload["benefit_category"] = meta["engine_benefit_category"]
    payload["method"] = meta["engine_method"]

    try:
        engine_response = await prolog.calculate_fbt(payload)
    except PrologEngineUnavailable as exc:
        # mc00-2026-09-04 (Fable D8a + D8b): centralised mapper. Engine 4xx
        # → gateway same 4xx with sanitised detail; engine 5xx / transport
        # failures → structured 502/503 as before. Historic per-route inline
        # 400+refusal_class handling folded into the mapper (Fable §6
        # cosmetic flatten also applies).
        raise map_engine_error_to_http(
            exc, engine_name=_engine_name_for(calc_uri_decoded)
        ) from exc
    except PrologCalculationError as exc:
        raise map_calculation_error_to_http(
            exc, engine_name=_engine_name_for(calc_uri_decoded)
        ) from exc

    taxable_value = engine_response.get("taxable_value")
    # D12 mut-2026-09-09-mc00 gateway PR: engine emits taxable_value as a
    # 2dp decimal string post-D12 (`emit_wire_money/2`); pre-D12 shape was
    # float. Normalise to float for arithmetic checks (the D21 trio-consistency
    # check compares numerically). Wire response keeps the string shape; only
    # this local variable is normalised.
    if isinstance(taxable_value, str):
        try:
            taxable_value_num = float(taxable_value)
        except (TypeError, ValueError):
            taxable_value_num = None
    elif isinstance(taxable_value, (int, float)) and not isinstance(taxable_value, bool):
        taxable_value_num = float(taxable_value)
    else:
        taxable_value_num = None
    if taxable_value is None:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "error": "engine_response_missing_taxable_value",
                "detail": engine_response,
            },
        )

    trace = engine_response.get("trace", {})
    rate_uris: list[str] = list(
        trace.get("applied_rate_table_uris")
        or engine_response.get("rate_uris_consumed", [])
        or []
    )
    rate_table_root = _rate_table_root_for(period_uri_decoded, taxonomy)
    try:
        manifest = build_manifest(
            rate_uris,
            rate_table_root,
            rounding_policy=engine_response.get("rounding_policy"),
        )
    except (FileNotFoundError, OSError) as exc:
        # Defence in depth: if the bundled rate-table tree is missing or
        # unreadable, surface a structured 502 (Lesson #34 — surface, do
        # not paper over). The PRIMARY fix is the bundle shipped in the
        # Dockerfile + LODGEIT_FBT_REPO wired in cloud-run.yaml; this
        # branch exists so a future regression cannot revert to the bare
        # HTML 500 that obscured the Phase 3a deemed-dispatch root cause.
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "error": "manifest_rate_table_unavailable",
                "detail": (
                    f"failed to build manifest for {len(rate_uris)} rate URI(s) "
                    f"against root={rate_table_root!s}: {exc.__class__.__name__}: {exc}"
                ),
                "rate_uris": rate_uris,
                "rate_table_root": str(rate_table_root),
            },
        ) from exc

    # --- D25 (mut-2026-09-10-mc00 per Fable ruling 2026-09-10 07:19 UTC):
    # full pass-through. The FBT route previously hand-built a fixed-shape
    # dict from a 6-key gross-up allowlist and DROPPED every other top-level
    # field the engine emits (the workings: gross_taxable_value,
    # employee_contribution, reductions, in_house_benefit, the OC trace-adjacent
    # money fields, etc.). D25 brings FBT to the SAME `{**engine_response,
    # "manifest": manifest}` pass-through shape the other three engine routes
    # already ship (Div7A-at :1067, depreciation-at :1201, depreciation-range
    # :1348). Additive-only: gateway-owned keys are layered ON TOP of
    # `**engine_response` at construction below, so existing keys stay
    # byte-identical and only previously-dropped keys are net-new.
    #
    # The former `gross_up_passthrough` allowlist loop is deleted; its 6 keys
    # now flow via `**engine_response`. The six A2-typed money fields stay
    # declared on CalculatorInvocationResponse (invocation.py) so a float
    # regression on any of them still 502s at the gateway boundary; the
    # newly-exposed workings ride as `extra="allow"` extras (Q1 due-diligence
    # confirmed no internal/debug key exists on the FBT success surface).
    # `rate_uris_consumed` is KEPT on the wire (not popped): the sibling
    # routes already expose it via the same `{**engine_response}` pattern, so
    # dropping it on FBT would break the parity D25 establishes; it is
    # legitimate consumed-rate provenance and its overlap with
    # manifest.rate_table_uris is harmless (the workings are the product).
    #
    # D21 trio-detection below reads `engine_response` directly (the former
    # `gross_up_passthrough` dict was only ever a filtered copy; testing the
    # source is equivalent and removes the now-deleted intermediate).
    def _trio_key_present(k: str) -> bool:
        return k in engine_response and engine_response[k] is not None

    # --- D21 (mut-2026-09-06-mc15 per Fable 2026-09-06 UTC): gateway-side
    # trio-consistency check. Fable observed a 200-with-null-trio on the
    # LAFHA path at fbt-engine-00017-5zx (identical request seconds apart
    # returned different responses; same instance, same code). Root cause
    # (engine-side mutable state) still under investigation via Streamace
    # sequence-sweep reproduce; the fix at cause lands separately in the
    # engine PR. This check is the structural defence for the class:
    #
    #   *"an engine that cannot produce the trio must return a 5xx, never
    #    a 200 with nulls. A missing rate table is an error, not an answer."*
    #                                                       — Fable 2026-09-06 UTC
    #
    # Fires only when the engine emitted a positive taxable_value that
    # would materially affect fbt_payable arithmetic (i.e. we're claiming
    # a real benefit exists) but is missing the gross-up trio at the wire.
    # `taxable_value: 0` is legitimate (s.8A exemption zeroes the base;
    # trio is 0/0/0 downstream + rate_uris_consumed still populated).
    #
    # Ships INDEPENDENTLY of the engine fix. When the engine emits the
    # trio correctly (which is the near-100% case at every rev after the
    # cause is fixed), this check is a no-op fast path. When the engine
    # regresses (this D21 shape recurs, or a new calculator forgets the
    # decorator per the class Fable named at 2026-09-05 03:49 UTC), the
    # caller sees a structured 502 instead of a silent undercount.
    #
    # Scope: FBT calcs only. Depreciation + Div7A have different response
    # shapes routed through separate handlers below (no gross-up trio
    # concept applies).
    if taxable_value_num is not None and taxable_value_num != 0:
        trio_keys_present = all(
            _trio_key_present(key)
            for key in ("gross_up_factor", "grossed_up_taxable_value", "fbt_payable")
        )
        rate_uris_populated = bool(rate_uris)
        # Fires ONLY on the exact Fable-observed shape: taxable_value > 0
        # AND trio missing AND rate_uris empty. This matches the D21 wire
        # evidence (2026-09-06 LAFHA call 1 at rev fbt-engine-00017-5zx)
        # and refuses precisely that class. Trio-present-but-URIs-empty is
        # a lesser gap (fbt_payable is available; only the manifest citation
        # surface is empty) and stays 200 for now — it does not match
        # Fable's rule ("cannot produce the trio must return 5xx").
        # URIs-present-but-trio-missing is also non-D21 (would be caught
        # separately by the manifest-build path via 502
        # manifest_rate_table_unavailable when the URI is unresolvable).
        if not trio_keys_present and not rate_uris_populated:
            logger.error(
                "engine_response_missing_gross_up_trio: calc_uri=%s "
                "period_uri=%s taxable_value=%s trio_keys_present=%s "
                "rate_uris_populated=%s (raw engine_response keys=%s); "
                "gateway surfaces as 502 rather than returning 200 with "
                "null-trio + empty rate_uris_consumed to caller. Root "
                "cause is engine-side (D21 mut-2026-09-06-mc15); this "
                "is the structural defence per Fable ruling.",
                calc_uri,
                period_uri_decoded,
                taxable_value,
                trio_keys_present,
                rate_uris_populated,
                sorted(engine_response.keys()),
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={
                    "error": "engine_response_missing_gross_up_trio",
                    "detail": (
                        "engine returned taxable_value="
                        f"{taxable_value} but is missing the gross-up trio "
                        "(gross_up_factor / grossed_up_taxable_value / "
                        "fbt_payable) AND rate_uris_consumed is empty at "
                        "the wire. This is the exact D21 defect shape "
                        "Fable observed 2026-09-06 at fbt-engine-00017-5zx; "
                        "gateway refuses to materially undercount "
                        "fbt_payable to caller."
                    ),
                    "taxable_value": taxable_value,
                    "trio_keys_present": {
                        "gross_up_factor": _trio_key_present("gross_up_factor"),
                        "grossed_up_taxable_value": _trio_key_present("grossed_up_taxable_value"),
                        "fbt_payable": _trio_key_present("fbt_payable"),
                    },
                    "rate_uris_consumed_count": len(rate_uris),
                    "engine_response_keys": sorted(engine_response.keys()),
                },
            )

    # D25 full pass-through: engine fields flow through; gateway-owned keys
    # (`taxable_value`, `trace`, `manifest`) are layered ON TOP so they always
    # win any key collision -> byte-identical to the pre-D25 wire for those
    # keys, plus the six A2-typed gross-up fields (which flow via
    # **engine_response and keep their schema typing). Only previously-dropped
    # workings are net-new. Mirrors the sibling routes' construction exactly.
    response_payload = wrap_response(
        {
            **engine_response,
            "taxable_value": taxable_value,
            "trace": trace,
            "manifest": manifest,
        },
        jurisdiction=meta["jurisdiction"],
        calculator_uri=calc_uri_decoded,
    )

    return CalculatorInvocationResponse.model_validate(response_payload)


# --- Phase 3c.3.B depreciation route (Option α minimum-viable) ---------------
#
# Andrew + Tracer ratified 2026-05-12 05:54 UTC. This is a sibling route to
# /v1/calculators/{calc_uri}/{period_uri}, deliberately kept SEPARATE from the
# FBT-shaped invoke route so that:
#   1. The FBT-shaped surface stays byte-untouched (a clean diff signal that
#      CLAWDOG/109 §8.3 abstraction-leak test is honoured at the route level).
#   2. The depreciation route can carry its native response shape
#      (audited_standard_assets list) without forcing the FBT route to evolve
#      into a polymorphic discriminated-union body.
#   3. Phase 3c.4 (the PrologClient + route generalisation sprint) has a
#      concrete second-implementation to study before designing the unified
#      shape — vs. doing the generalisation now from a one-data-point
#      extrapolation (Lesson #31 anti-pattern).
#
# When Phase 3c.4 unifies the surface, both routes converge under
# /v1/calculators/{calc_uri}/{period_uri} with discriminated dispatch.

# mc39-2026-08-29 rung 5: response shape migrated to engine's real
# DepreciationAtResponse (basis + at_date + wdv_at + period_dep_at).
# `wdv_at` is F4 UPHELD vocabulary — tax nomenclature that equals AASB 116
# carrying amount on the accounting basis.
_DEPRECIATION_AT_RESPONSE_FIELDS = (
    "basis",
    "at_date",
    "wdv_at",
    "period_dep_at",
)

# Fable D5 mc02 2026-09-04: range endpoint response envelope required
# fields. Structural-defence-tier (L#34): if the engine drops any of
# these, gateway surfaces 502 rather than passing a partial response.
_DEPRECIATION_RANGE_RESPONSE_FIELDS = (
    "basis",
    "from_date",
    "to_date",
    "day_count",
    "days_in_range",
    "range_dep",
    "cost_additions",
    "opening_wdv",
    "closing_wdv",
)


# --- Phase D Div7A route (mut-2026-08-24-mc20) --------------------------------
#
# Sibling route to /calculators/depreciation/at/{period_uri}. Div7A_Engine
# speaks native FastAPI at /v1/calculators/div7a/at/{period_uri}; gateway
# forwards payload verbatim via PrologClient.div7a_at() which uses the shared
# dispatch() machinery for uniform transport-failure handling.
#
# Canon anchors: GLOBAL_NOTES/CALCULATORS/Div7A/{600,610,620} on Brain side.
# Constellation topology: third live Cloud Run service (after fbt-engine +
# depreciation-engine) reachable via DIV7A_ENGINE_URL env var.


@router.post(
    "/calculators/div7a/at/{period_uri}",
    summary="Invoke the Div 7A MYR endpoint for the given URN-encoded period.",
    description=(
        "Onboards Div7A_Engine's `/v1/calculators/div7a/at/{period_uri}` "
        "endpoint through the constellation gateway. Computes the §109E Minimum "
        "Yearly Repayment for a single income year with the Division 7A "
        "first-year rule correctly applied (n_remaining = original_term − 1 in "
        "the first real MYR year). Aggregates periodic repayments per the "
        "daily-balance discipline. Returns statutory MYR, actual aggregated "
        "repayments, shortfall amount (deemed unfranked dividend under §109E(1) "
        "if non-zero), and interest accrued over the income year."
    ),
)
async def invoke_div7a_at(
    period_uri: Annotated[str, PathParam(description="URL-encoded period URN.")],
    body: Div7aAtInput,
    prolog: Annotated[PrologClient, Depends(get_prolog_client)],
    taxonomy: Annotated[
        str,
        Query(
            description=(
                "Bare-atom taxonomy axis value. "
                "Supported set: lodgeit_au_sbrm | hoffman_base. "
                "Only lodgeit_au_sbrm is currently populated for div7a."
            ),
        ),
    ] = DEFAULT_TAXONOMY,
) -> dict:
    period_uri_decoded = unquote(period_uri)

    try:
        validate_period_uri(period_uri_decoded)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    if taxonomy not in RATIFIED_TAXONOMIES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"taxonomy={taxonomy!r} is not in the ratified set "
                f"{sorted(RATIFIED_TAXONOMIES)} per CLAWDOG/111 §2."
            ),
        )

    meta = _CALCULATOR_REGISTRY.get(_DIV7A_AT_URI)
    if meta is None:  # pragma: no cover — registry is module-level constant
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="div7a_at calculator missing from registry",
        )
    if period_uri_decoded not in meta["supported_periods"]:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"period_uri={period_uri_decoded!r} is not supported by the "
                f"div7a calculator. Supported: {meta['supported_periods']}"
            ),
        )

    # --- D94 (Fable wire-repro 2026-11-21): income-year ↔ period consistency.
    #
    # The engine takes the §109N(2) benchmark rate from the period URI but the
    # §109E(6) remaining term and the canon-620 interest-day window from the
    # body's income_year_start_date. A mismatched pair was answered with HTTP
    # 200: `POST .../period:div7a:fy2026` with income_year_start_date
    # "2024-07-01" returned benchmark_rate "0.0837" (the FY2026 rate) and
    # statutory_myr "13615.68" — the FY2026 rate applied to FY2025's remaining
    # term. Nothing refused it.
    #
    # The expected start is DERIVED from the period URN (fyYYYY → 1 July
    # YYYY-1), so no year table needs maintaining as periods are ratified.
    # Refusing here also closes the sibling silent coercion: the engine's
    # enclose() maps a mid-year start ("2024-08-15") back to 1 July without a
    # word, discarding what the caller asked for. The calculator covers
    # standard 1 July – 30 June income years; anything else is refused.
    #
    # Placed after the period-support check so a bad URN keeps its 404, and
    # in this handler (not the schema) because the period lives in the path,
    # which a pydantic model cannot see. Both the native route and the MCP
    # tools/call path (in-process dispatch to this same handler) inherit it.
    year_error = income_year_period_error(
        period_uri_decoded, body.income_year_start_date
    )
    if year_error is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=[year_error],
        )

    # --- D95 (Fable wire-repro 2026-11-21): every repayment must fall inside
    # the period's income year.
    #
    # Live defect: `POST .../period:div7a:fy2025` with repayments
    # [{"amount": 13801.18, "date": "2023-12-31"}] returned 200 with
    # total_repayments "0.00" and shortfall "13801.18". The engine aggregates
    # repayments over the income year and silently DROPS the rest — no refusal,
    # no echo — so one mistyped year reads as a real shortfall and a real
    # deemed dividend. There is no safe reading of an out-of-year repayment: it
    # is either a typo or a repayment of a different income year, and neither
    # belongs in this period's arithmetic.
    #
    # Bounds come from the period URI via the same derivation as D94 above
    # (fyYYYY → 1 July YYYY-1 to 30 June YYYY, both inclusive), so a newly
    # ratified period needs no table update. A date in neither declared format
    # is refused with the same slug and a msg naming the accepted formats, so
    # the caller is never left guessing which repayment the engine choked on.
    # Every offender is reported in one response, one detail entry each.
    #
    # Placed AFTER the D94 check on purpose: when both faults are present the
    # income_year_start_date refusal is returned first and alone. The period
    # URI is what contradicts both, and the year-start mismatch is the fault a
    # caller can fix without re-reading their whole repayment ledger.
    #
    # Both the native route and the generic /v1/calculators/{calc_uri}/...
    # route delegate here, and MCP tools/call self-calls the REST route
    # in-process, so all three surfaces inherit the refusal.
    repayment_errors = repayment_outside_income_year_errors(
        period_uri_decoded, [repayment.date for repayment in body.repayments]
    )
    if repayment_errors:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=repayment_errors,
        )

    payload: dict = body.model_dump(by_alias=False, exclude_none=True)

    try:
        engine_response = await prolog.div7a_at(period_uri_decoded, payload)
    except PrologEngineUnavailable as exc:
        # mc00-2026-09-04 (Fable D8a + D8b): centralised mapper. Div7A
        # retains its historic `div7a_engine_unavailable` error slug for
        # 5xx/transport paths; 4xx are re-emitted with the mapper's shape
        # (D8a: never surface engine 4xx as gateway 5xx).
        raise map_engine_error_to_http(
            exc, engine_label="div7a_engine_unavailable",
            engine_name=_engine_name_for(_DIV7A_AT_URI),
        ) from exc
    except PrologCalculationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error": "div7a_calculation_error",
                "detail": exc.detail,
            },
        ) from exc

    # --- mc35-2026-08-28 manifest+advisory wrap (mirror of
    # invoke_depreciation_at pattern below).
    #
    # Prior state: this route did `return engine_response` — pass-through
    # only, no manifest, no advisory. Div7A partial-failed Andrew-b in the
    # mc34 constellation determinism sweep (correct math, no citation of
    # rate artefact). This wrap closes the gap so the Div7A response matches
    # the FBT+depreciation self-declaration shape:
    #
    #     response.manifest.rate_table_uris[].content_hash
    #     response.advisory.disclaimer/statutory_basis
    #
    # The engine SHOULD emit `rate_uris_consumed` in its response (like FBT
    # and depreciation do); the sibling engine PR at Div7A_Engine wires that.
    # Pending that PR landing + redeploy, we fall back to pinning the
    # benchmark-interest URI as the load-bearing manifest entry (matching
    # the depreciation pattern at line 883-885).
    rate_uris: list[str] = engine_response.get("rate_uris_consumed") or [
        f"urn:sbrm:rate:div7a:{period_uri_decoded.split(':')[-1]}:benchmark-interest"
    ]
    rate_table_root = _rate_table_root_for(period_uri_decoded, taxonomy)
    try:
        manifest = build_manifest(
            rate_uris,
            rate_table_root,
            rounding_policy=engine_response.get("rounding_policy"),
        )
    except (FileNotFoundError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "error": "manifest_rate_table_unavailable",
                "detail": (
                    f"failed to build manifest for {len(rate_uris)} rate URI(s) "
                    f"against root={rate_table_root!s}: {exc.__class__.__name__}: {exc}"
                ),
                "rate_uris": rate_uris,
                "rate_table_root": str(rate_table_root),
            },
        ) from exc

    response_payload = wrap_response(
        {**engine_response, "manifest": manifest},
        jurisdiction=meta["jurisdiction"],
        calculator_uri=_DIV7A_AT_URI,
    )

    return response_payload


# --- Tax-depreciation route (gateway wiring of tax-depreciation-engine) -------
#
# Sibling route to /calculators/div7a/at/{period_uri}. The tax-depreciation-
# engine speaks native FastAPI at the dispatch route
# /v1/calculators/tax-depreciation/{calculator}/{period_uri}; the gateway
# forwards the payload verbatim via PrologClient.tax_depreciation() which uses
# the shared dispatch() machinery for uniform transport-failure handling.
#
# AU TAX depreciation: ITAA 1997 Division 40 (decline in value) + Subdivision
# 328-D (small-business and low-value pooling). Distinct from the accounting
# depreciation module (AASB 116 carrying amount); the lexical distinction is
# load-bearing — a tax-depreciation figure is an income-tax deduction, not a
# financial-statement carrying-amount movement.
#
# One parametrised route onboards all three engine calculators (decline-in-
# value | low-value-pool | small-business-pool), discriminated by the
# {calculator} path segment. The generic /v1/calculators/{calc_uri}/
# {period_uri} route delegates here via the internal-dispatch branch.


@router.post(
    "/calculators/tax-depreciation/{calculator}/{period_uri}",
    response_model=None,
    summary=(
        "Invoke an AU tax-depreciation calculator for the given URN-encoded "
        "income-year period."
    ),
    description=(
        "Onboards the tax-depreciation-engine dispatch route "
        "`/v1/calculators/tax-depreciation/{calculator}/{period_uri}` through "
        "the constellation gateway. `{calculator}` is one of `decline-in-value` "
        "(ITAA 1997 Division 40 individual-asset decline in value), "
        "`low-value-pool` (ITAA 1997 Subdivision 40-E low-value pool), or "
        "`small-business-pool` (ITAA 1997 Subdivision 328-D small business "
        "general pool). This is AU TAX depreciation — a statutory income-tax "
        "deduction, distinct from accounting depreciation (AASB 116 carrying "
        "amount) exposed by the separate depreciation module; the two are not "
        "interchangeable. The gateway forwards the request body verbatim to the "
        "engine (the engine owns each calculator's field contract) and wraps "
        "the engine response with the constellation manifest + advisory blocks."
    ),
)
async def invoke_tax_depreciation(
    calculator: Annotated[
        str,
        PathParam(
            description=(
                "Engine calculator segment: decline-in-value | low-value-pool "
                "| small-business-pool."
            ),
        ),
    ],
    period_uri: Annotated[str, PathParam(description="URL-encoded period URN.")],
    body: Annotated[
        DeclineInValueInput | LowValuePoolInput | SmallBusinessPoolInput,
        Body(...),
    ],
    prolog: Annotated[PrologClient, Depends(get_prolog_client)],
    taxonomy: Annotated[
        str,
        Query(
            description=(
                "Bare-atom taxonomy axis value. "
                "Supported set: lodgeit_au_sbrm | hoffman_base. "
                "Only lodgeit_au_sbrm is currently populated for "
                "tax-depreciation."
            ),
        ),
    ] = DEFAULT_TAXONOMY,
) -> dict:
    period_uri_decoded = unquote(period_uri)
    calculator_decoded = unquote(calculator)
    # FastAPI union-parses the body opportunistically; re-normalise to a dict so
    # the per-segment model below is the authoritative validator (the calc
    # segment is the discriminator, not body duck-typing).
    raw_body: dict = (
        body.model_dump(by_alias=True, exclude_none=True)
        if hasattr(body, "model_dump")
        else dict(body)
    )

    try:
        validate_period_uri(period_uri_decoded)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    if taxonomy not in RATIFIED_TAXONOMIES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"taxonomy={taxonomy!r} is not in the ratified set "
                f"{sorted(RATIFIED_TAXONOMIES)} per CLAWDOG/111 §2."
            ),
        )

    # Unknown calculator segment -> 404 naming the supported set.
    if calculator_decoded not in _TAX_DEP_SUPPORTED_CALCULATORS:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"calculator={calculator_decoded!r} is not a supported "
                f"tax-depreciation calculator. Supported: "
                f"{sorted(_TAX_DEP_SUPPORTED_CALCULATORS)}"
            ),
        )

    # Resolve the registry URN for this calculator segment.
    calc_uri = next(
        uri
        for uri, seg in _TAX_DEP_URI_TO_CALCULATOR.items()
        if seg == calculator_decoded
    )
    meta = _CALCULATOR_REGISTRY.get(calc_uri)
    if meta is None:  # pragma: no cover — registry is module-level constant
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"tax-depreciation calculator {calc_uri!r} missing from registry",
        )
    if period_uri_decoded not in meta["supported_periods"]:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"period_uri={period_uri_decoded!r} is not supported by the "
                f"tax-depreciation {calculator_decoded!r} calculator. "
                f"Supported: {meta['supported_periods']}"
            ),
        )

    # Gateway owns the input contract (§5, §10): validate the raw body against
    # the per-calculator model BEFORE calling the engine. This is where money
    # is cent-checked (money_not_cent_quantised -> 422 naming the field) and
    # where effective_life_years is enforced required with no asset_description
    # fallback. A validation failure is the gateway's 422, not the engine's.
    input_model = TAX_DEP_INPUT_MODEL_BY_SEGMENT[calculator_decoded]
    try:
        parsed = input_model.model_validate(raw_body)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=exc.errors(include_url=False),
        ) from exc

    # Money leaves the gateway as decimal strings (§10, the hp pattern); the
    # validated model already holds str money fields. Forward by alias.
    payload: dict = parsed.model_dump(by_alias=True, exclude_none=True, mode="json")

    try:
        engine_response = await prolog.tax_depreciation(
            calculator_decoded, period_uri_decoded, payload
        )
    except PrologEngineUnavailable as exc:
        # Central mapper: engine 4xx -> same 4xx (caller-fault) with sanitised
        # detail; 5xx / transport -> structured 502/503/504 under the
        # tax_depreciation_engine_unavailable label (mirrors div7a). D63:
        # engine_name names the refusing engine ("tax-depreciation").
        raise map_engine_error_to_http(
            exc,
            engine_label="tax_depreciation_engine_unavailable",
            engine_name=_engine_name_for(calc_uri),
        ) from exc
    except PrologCalculationError as exc:
        raise map_calculation_error_to_http(
            exc, engine_name=_engine_name_for(calc_uri)
        ) from exc

    # Manifest fidelity: cite the rate URIs the engine actually consumed. The
    # engine SHOULD emit `rate_uris_consumed` (like FBT + Div7A); when it is
    # absent or empty the manifest emits an empty rate_table_uris array — an
    # honest `[]` rather than a fabricated anchor (accounting-depreciation
    # precedent). No rate URI is invented here.
    rate_uris: list[str] = engine_response.get("rate_uris_consumed") or []
    rate_table_root = _rate_table_root_for(period_uri_decoded, taxonomy)
    try:
        manifest = build_manifest(
            rate_uris,
            rate_table_root,
            rounding_policy=engine_response.get("rounding_policy"),
        )
    except (FileNotFoundError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "error": "manifest_rate_table_unavailable",
                "detail": (
                    f"failed to build manifest for {len(rate_uris)} rate URI(s) "
                    f"against root={rate_table_root!s}: {exc.__class__.__name__}: {exc}"
                ),
                "rate_uris": rate_uris,
                "rate_table_root": str(rate_table_root),
            },
        ) from exc

    response_payload = wrap_response(
        {**engine_response, "manifest": manifest},
        jurisdiction=meta["jurisdiction"],
        calculator_uri=calc_uri,
    )

    return response_payload


@router.post(
    "/calculators/depreciation/at/{period_uri}",
    summary=(
        "Invoke depreciation single-asset point-in-time query for the given "
        "URN-encoded period."
    ),
    description=(
        "Onboards depreciation-engine's `/v1/calculators/depreciation/at/"
        "{period_uri}` endpoint through the REST surface. Computes WDV + "
        "period depreciation at a nominated `at_date` for a single asset. "
        "Individually-depreciated assets only — pooled assets (SBE pool, "
        "low-value pool, software pool) are refused with typed refusal "
        "`pool_asset_out_of_t6_scope` from the engine (out of scope; passed "
        "through as HTTP 400 with the engine's refusal envelope). The gateway "
        "narrows `basis` to AU literals and pins `numeric_mode` to 'serving' "
        "server-side."
    ),
)
async def invoke_depreciation_at(
    period_uri: Annotated[str, PathParam(description="URL-encoded period URN.")],
    body: DepreciationAtInput,
    prolog: Annotated[PrologClient, Depends(get_prolog_client)],
    taxonomy: Annotated[
        str,
        Query(
            description=(
                "Bare-atom taxonomy axis value. "
                "Supported set: lodgeit_au_sbrm | hoffman_base. "
                "Only lodgeit_au_sbrm is currently populated for depreciation; "
                "hoffman_base bundle authoring deferred."
            ),
        ),
    ] = DEFAULT_TAXONOMY,
) -> dict:
    period_uri_decoded = unquote(period_uri)

    try:
        validate_period_uri(period_uri_decoded)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    if taxonomy not in RATIFIED_TAXONOMIES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"taxonomy={taxonomy!r} is not in the ratified set "
                f"{sorted(RATIFIED_TAXONOMIES)} per CLAWDOG/111 §2."
            ),
        )

    meta = _CALCULATOR_REGISTRY.get(_DEPRECIATION_AT_URI)
    if meta is None:  # pragma: no cover — registry is module-level constant
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="depreciation_at calculator missing from registry",
        )
    if period_uri_decoded not in meta["supported_periods"]:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"period_uri={period_uri_decoded!r} is not supported by the "
                f"depreciation-at calculator. Supported: "
                f"{meta['supported_periods']}"
            ),
        )

    payload: dict = body.model_dump(by_alias=False, exclude_none=True, mode="json")

    try:
        engine_response = await prolog.depreciation_at(period_uri_decoded, payload)
    except PrologEngineUnavailable as exc:
        # mc00-2026-09-04 (Fable D8a + D8b): centralised mapper. Fable
        # rider 3 refusal_class handling is now in the mapper (Fable §6
        # cosmetic: flat `detail`, no double-nesting). Engine 4xx (e.g.
        # 422 for missing accounting_useful_life_years) surfaces as
        # gateway 4xx with actionable detail.
        raise map_engine_error_to_http(
            exc, engine_name=_engine_name_for(_DEPRECIATION_AT_URI)
        ) from exc
    except PrologCalculationError as exc:
        raise map_calculation_error_to_http(
            exc, engine_name=_engine_name_for(_DEPRECIATION_AT_URI)
        ) from exc

    # Engine response shape (mc39): {basis, at_date, wdv_at, period_dep_at}.
    # Any missing primary field is a structural-defence-tier failure (L#34).
    for required in _DEPRECIATION_AT_RESPONSE_FIELDS:
        if required not in engine_response:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={
                    "error": "engine_response_missing_field",
                    "field": required,
                    "detail": engine_response,
                },
            )

    # Manifest fidelity: the T6 depreciation engine (accounting-first cut)
    # currently doesn't consume any SBRM_RATE_TABLE nodes at the fold — the
    # variance threshold rate that the batch-audit stub anchored against is
    # unrelated to point-in-time WDV+period_dep computation. The engine
    # SHOULD emit `rate_uris_consumed` in the response (like FBT and Div7A)
    # when future basis expansions (au_itaa97 tax-basis rate-table
    # consumption; UK bases) actually reference rate-table nodes. For the
    # current AU-accounting-only cut, `rate_uris_consumed` is expected to
    # be empty and the manifest emits an empty rate_table_uris array.
    # Fable rider 4 URN retirement is the load-bearing artefact here; the
    # manifest self-declaration surface stays honest by emitting `[]`
    # rather than pinning a fake anchor.
    rate_uris: list[str] = engine_response.get("rate_uris_consumed") or []
    rate_table_root = _rate_table_root_for(period_uri_decoded, taxonomy)
    try:
        manifest = build_manifest(
            rate_uris,
            rate_table_root,
            rounding_policy=engine_response.get("rounding_policy"),
        )
    except (FileNotFoundError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "error": "manifest_rate_table_unavailable",
                "detail": (
                    f"failed to build manifest for {len(rate_uris)} rate URI(s) "
                    f"against root={rate_table_root!s}: {exc.__class__.__name__}: {exc}"
                ),
                "rate_uris": rate_uris,
                "rate_table_root": str(rate_table_root),
            },
        ) from exc

    response_payload = wrap_response(
        {**engine_response, "manifest": manifest},
        jurisdiction=meta["jurisdiction"],
        calculator_uri=_DEPRECIATION_AT_URI,
    )

    return response_payload


@router.post(
    "/calculators/depreciation/range/{period_uri}",
    summary=(
        "Invoke depreciation single-asset date-range query for the given "
        "URN-encoded period."
    ),
    description=(
        "A sibling of /at/. Onboards depreciation-engine's "
        "`/v1/calculators/depreciation/range/{period_uri}` endpoint through "
        "the REST surface. Computes total depreciation charge over "
        "[from_date, to_date] inclusive plus opening_wdv (opening balance "
        "carried into the range) and closing_wdv (closing balance carried "
        "out). Sibling of /at/, NOT an overload. Individually-depreciated "
        "assets only — pooled assets refused with typed refusal_class "
        "`pool_asset_out_of_t6_scope` from the engine (passed through as "
        "HTTP 400 with the engine's refusal envelope). The gateway narrows "
        "`basis` to AU literals and pins `numeric_mode` to 'serving' "
        "server-side."
    ),
)
async def invoke_depreciation_range(
    period_uri: Annotated[str, PathParam(description="URL-encoded period URN.")],
    body: DepreciationRangeInput,
    prolog: Annotated[PrologClient, Depends(get_prolog_client)],
    taxonomy: Annotated[
        str,
        Query(
            description=(
                "Bare-atom taxonomy axis value. "
                "Supported set: lodgeit_au_sbrm | hoffman_base. "
                "Only lodgeit_au_sbrm is currently populated for depreciation."
            ),
        ),
    ] = DEFAULT_TAXONOMY,
) -> dict:
    period_uri_decoded = unquote(period_uri)

    try:
        validate_period_uri(period_uri_decoded)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    if taxonomy not in RATIFIED_TAXONOMIES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"taxonomy={taxonomy!r} is not in the ratified set "
                f"{sorted(RATIFIED_TAXONOMIES)} per CLAWDOG/111 §2."
            ),
        )

    meta = _CALCULATOR_REGISTRY.get(_DEPRECIATION_RANGE_URI)
    if meta is None:  # pragma: no cover — registry invariant
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="depreciation_range calculator missing from registry",
        )
    if period_uri_decoded not in meta["supported_periods"]:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"period_uri={period_uri_decoded!r} is not supported by the "
                f"depreciation-range calculator. Supported: "
                f"{meta['supported_periods']}"
            ),
        )

    payload: dict = body.model_dump(by_alias=False, exclude_none=True, mode="json")

    try:
        engine_response = await prolog.depreciation_range(period_uri_decoded, payload)
    except PrologEngineUnavailable as exc:
        # mc00-2026-09-04 (Fable D8a + D8b): centralised mapper (see /at/).
        raise map_engine_error_to_http(
            exc, engine_name=_engine_name_for(_DEPRECIATION_RANGE_URI)
        ) from exc
    except PrologCalculationError as exc:
        raise map_calculation_error_to_http(
            exc, engine_name=_engine_name_for(_DEPRECIATION_RANGE_URI)
        ) from exc

    # Structural-defence-tier (L#34): required response fields.
    for required in _DEPRECIATION_RANGE_RESPONSE_FIELDS:
        if required not in engine_response:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={
                    "error": "engine_response_missing_field",
                    "field": required,
                    "detail": engine_response,
                },
            )

    # D82 three-term identity gate (Fable D7 engine-first sequencing now
    # LANDED: engine PR #27 emits cost_additions on /range/). The engine
    # authors cost_additions; the gateway ASSERTS the identity against the
    # engine-emitted value. No synthesis: an earlier gateway-side derivation
    # (cost_additions = closing + range_dep − opening) was reverted because
    # substituting it back into the identity produced `closing == closing`, a
    # tautology that passed on arithmetic not correctness. Fable verbatim:
    # "a check that cannot fail is not a weaker check. It is the absence of a
    # check, wearing the costume of one." The four numbers are all
    # engine-authored; the assertion compares them, so it is falsifiable.
    #
    # On mismatch, or on a negative range_dep / cost_additions, surface a
    # structured 502 naming BOTH sides + all four engine numbers, no repair
    # (D7 comment pattern, sibling of the D21 trio-defence 502 above).
    try:
        range_dep_dec = Decimal(str(engine_response["range_dep"]))
        cost_additions_dec = Decimal(str(engine_response["cost_additions"]))
        opening_wdv_dec = Decimal(str(engine_response["opening_wdv"]))
        closing_wdv_dec = Decimal(str(engine_response["closing_wdv"]))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "error": "range_identity_unparseable",
                "detail": (
                    "engine /range/ response carried a non-numeric money field "
                    f"({exc.__class__.__name__}): "
                    + str(exc)
                ),
                "range_dep": engine_response.get("range_dep"),
                "cost_additions": engine_response.get("cost_additions"),
                "opening_wdv": engine_response.get("opening_wdv"),
                "closing_wdv": engine_response.get("closing_wdv"),
            },
        ) from exc

    if range_dep_dec < 0 or cost_additions_dec < 0:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "error": "range_negative_money",
                "detail": (
                    "engine /range/ response carried a negative money field: "
                    f"range_dep={range_dep_dec}, "
                    f"cost_additions={cost_additions_dec} "
                    "(both must be >= 0.00)."
                ),
                "range_dep": str(range_dep_dec),
                "cost_additions": str(cost_additions_dec),
                "opening_wdv": str(opening_wdv_dec),
                "closing_wdv": str(closing_wdv_dec),
            },
        )

    expected_closing = opening_wdv_dec + cost_additions_dec - range_dep_dec
    if closing_wdv_dec != expected_closing:
        logger.error(
            "range_identity_mismatch: period_uri=%s closing_wdv=%s != "
            "opening_wdv=%s + cost_additions=%s - range_dep=%s = %s",
            period_uri_decoded,
            closing_wdv_dec,
            opening_wdv_dec,
            cost_additions_dec,
            range_dep_dec,
            expected_closing,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "error": "range_identity_mismatch",
                "detail": (
                    "three-term ledger identity failed: closing_wdv must equal "
                    "opening_wdv + cost_additions - range_dep exact to the "
                    "cent."
                ),
                "opening_wdv": str(opening_wdv_dec),
                "cost_additions": str(cost_additions_dec),
                "range_dep": str(range_dep_dec),
                "closing_wdv": str(closing_wdv_dec),
                "expected_closing_wdv": str(expected_closing),
            },
        )

    # Manifest fidelity (same as /at/): depreciation compute at v1 consumes
    # no rate tables; manifest emits `rate_table_uris: []`. D6 conditional
    # advisory picks the empty-manifest text automatically via
    # `wrap_response`.
    rate_uris: list[str] = engine_response.get("rate_uris_consumed") or []
    rate_table_root = _rate_table_root_for(period_uri_decoded, taxonomy)
    try:
        manifest = build_manifest(
            rate_uris,
            rate_table_root,
            rounding_policy=engine_response.get("rounding_policy"),
        )
    except (FileNotFoundError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "error": "manifest_rate_table_unavailable",
                "detail": (
                    f"failed to build manifest for {len(rate_uris)} rate URI(s) "
                    f"against root={rate_table_root!s}: {exc.__class__.__name__}: {exc}"
                ),
                "rate_uris": rate_uris,
                "rate_table_root": str(rate_table_root),
            },
        ) from exc

    response_payload = wrap_response(
        {**engine_response, "manifest": manifest},
        jurisdiction=meta["jurisdiction"],
        calculator_uri=_DEPRECIATION_RANGE_URI,
    )

    return response_payload


__all__ = ["router"]
