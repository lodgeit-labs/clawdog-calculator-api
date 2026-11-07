#!/usr/bin/env bash
# scripts/smoke_prod.sh — Post-deploy production smoke gate.
#
# Lifts the mc18-2026-05-25 README's behavioural-recall post-deploy
# checklist to a Lesson #35 binary-failure gate per the mc02-ratified
# Option-C PR β sprint design (Andrew direct-voice 2026-05-28 03:14 UTC
# + 10:34 UTC + 12:59 UTC).
#
# Fires a series of wire-probes against the deployed Cloud Run service URL.
# Each check captures a load-bearing assertion about the production
# surface contract. The aggregate exit code follows the Standing Rule #8
# tri-state contract:
#
#   exit 0  🟢 GREEN          — every check passes
#   exit 1  🔴 LOGIC DRIFT    — one or more checks fail (deploy is broken;
#                                revert or roll forward)
#   exit 2  🟡 INFRA BROKEN   — curl unreachable, jq/python3 missing, DNS
#                                fail, or other tooling failure. HALT.
#
# Usage:
#   ./scripts/smoke_prod.sh                     — fires against the default URL
#   API_BASE_URL=https://... ./smoke_prod.sh    — override the URL
#
# Invoked via `make smoke-prod` per Makefile addition. Also runs in CI via
# .github/workflows/smoke-prod.yml on push to main (post-deploy gate).
#
# Lesson honours:
#   #40 — production-bundle-shape assertion against the deployed URL,
#         not hermetic
#   #38 — byte-content comparison via tests/sidecars/ JSON fixtures
#         (sidecar IS the byte-content reference; the script asserts the
#         live response keys + values match the captured sidecar)
#   #35 — binary-failure gate; the README checklist had n=3+ drift
#         opportunities (deploy stale, deploy-no-redeploy, etc.); this
#         gate fires every time main moves
#
# Required tools: curl, python3, jq is NOT required (we use python3 stdlib
# for JSON parsing; matches the calc-api repo's no-runtime-deps posture).

set -u
set -o pipefail

# Default to the production Cloud Run URL; overridable via env var.
API_BASE_URL="${API_BASE_URL:-https://fbt-calculator-api-8340695160.australia-southeast1.run.app}"

# Path resolution: script lives at scripts/smoke_prod.sh; sidecars at
# tests/sidecars/. Resolve relative to script location so the script
# works from any cwd.
SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
REPO_ROOT="$( cd "$SCRIPT_DIR/.." && pwd )"
SIDECARS_DIR="$REPO_ROOT/tests/sidecars"

# URL encoding for URN path params
FBT_CALC_URI="urn%3Asbrm%3Acalculator%3Afbt%3Acar-operating-cost"
FBT_PERIOD_URI="urn%3Asbrm%3Aperiod%3Afbt%3Afy2026"
# Fable D5 mc02 2026-09-04 ratified: retired `:fy2026`, replaced with
# `:unscoped` (F1 URN-retirement precedent). The engine ignores the
# segment (Fable D5: engine is a primitive; gateway owns URN
# vocabulary per F1).
DEP_PERIOD_URI="urn%3Asbrm%3Aperiod%3Adepreciation%3Aunscoped"

# Tri-state result tracking
PASS_COUNT=0
FAIL_COUNT=0
INFRA_FAIL=0

# Pre-flight: confirm curl + python3 exist
command -v curl >/dev/null 2>&1 || { echo "🟡 INFRA BROKEN: curl not installed" >&2; exit 2; }
command -v python3 >/dev/null 2>&1 || { echo "🟡 INFRA BROKEN: python3 not installed" >&2; exit 2; }

# Pre-flight: confirm sidecar fixtures exist
[ -f "$SIDECARS_DIR/ntaa_row_3_response.json" ] || { echo "🟡 INFRA BROKEN: sidecar tests/sidecars/ntaa_row_3_response.json missing" >&2; exit 2; }
# mc39-2026-08-29 rung 5.5: depreciation_engine_unavailable_response.json
# sidecar precondition removed; check 3 no longer asserts the 502
# engine_unreachable shape (that was the OT #83 #1 mc-designed defect
# closure). Post-mc39 check 3 asserts happy-path 200 + manifest+advisory
# + URN retirement 404.

echo "============================================================"
echo "smoke_prod — Option-C PR β binary-failure gate"
echo "Target: $API_BASE_URL"
echo "Sidecars: $SIDECARS_DIR"
echo "============================================================"

# ----------------------------------------------------------------------
# Check 1: GET /livez returns 200 + expected body
# ----------------------------------------------------------------------
echo ""
echo "--- Check 1: GET /livez ---"
LIVEZ_TMP=$(mktemp)
HTTP_STATUS=$(curl -sS -o "$LIVEZ_TMP" -w "%{http_code}" "$API_BASE_URL/livez" 2>&1) || {
    echo "🟡 INFRA BROKEN: curl failed against $API_BASE_URL/livez"
    rm -f "$LIVEZ_TMP"
    exit 2
}
if [ "$HTTP_STATUS" != "200" ]; then
    echo "🔴 FAIL: expected HTTP 200, got $HTTP_STATUS"
    cat "$LIVEZ_TMP"
    FAIL_COUNT=$((FAIL_COUNT + 1))
else
    BODY_OK=$(python3 -c "
import json, sys
d = json.load(open('$LIVEZ_TMP'))
ok = d.get('status') == 'ok' and d.get('service') == 'clawdog-calculator-api'
print('OK' if ok else 'BAD')
")
    if [ "$BODY_OK" = "OK" ]; then
        echo "🟢 PASS: HTTP 200; body status=ok, service=clawdog-calculator-api"
        PASS_COUNT=$((PASS_COUNT + 1))
    else
        echo "🔴 FAIL: HTTP 200 but body unexpected:"
        cat "$LIVEZ_TMP"
        FAIL_COUNT=$((FAIL_COUNT + 1))
    fi
fi
rm -f "$LIVEZ_TMP"

# ----------------------------------------------------------------------
# Check 2: NTAA Row 3 byte-exact regression against sidecar
# ----------------------------------------------------------------------
echo ""
echo "--- Check 2: NTAA Row 3 byte-exact regression (FBT) ---"
NTAA_TMP=$(mktemp)
HTTP_STATUS=$(curl -sS -o "$NTAA_TMP" -w "%{http_code}" -X POST \
    "$API_BASE_URL/v1/calculators/$FBT_CALC_URI/$FBT_PERIOD_URI" \
    -H "Content-Type: application/json" \
    -d '{
      "businessUsePercentage": 75,
      "formOfFinance": "owned",
      "fuelRepairsServicing": 3000,
      "registrationInsurance": 1500,
      "employeeContribution": 200,
      "noPrivateUseReduction": 0,
      "acquisitionCost": 50000,
      "acquisitionDate": "2024-01-01"
    }' 2>&1) || {
    echo "🟡 INFRA BROKEN: curl failed against FBT calc route"
    rm -f "$NTAA_TMP"
    exit 2
}
if [ "$HTTP_STATUS" != "200" ]; then
    echo "🔴 FAIL: expected HTTP 200, got $HTTP_STATUS"
    head -c 500 "$NTAA_TMP"
    FAIL_COUNT=$((FAIL_COUNT + 1))
else
    # Assert the 4 byte-exact values from sidecar against live response
    CHECK_RESULT=$(python3 -c "
import json
live = json.load(open('$NTAA_TMP'))
sidecar = json.load(open('$SIDECARS_DIR/ntaa_row_3_response.json'))
# Compare the 4 load-bearing values; ignore manifest content_hash which
# legitimately varies if Brain canon updates between sidecar capture and
# live deploy.
def trace(d): return d.get('trace', {})
mismatches = []
for k in ['taxable_value']:
    if live.get(k) != sidecar.get(k):
        mismatches.append(f'{k}: live={live.get(k)} sidecar={sidecar.get(k)}')
for k in ['deemed_depreciation', 'deemed_interest', 'deemed_total']:
    lv = trace(live).get(k)
    sv = trace(sidecar).get(k)
    if lv != sv:
        mismatches.append(f'trace.{k}: live={lv} sidecar={sv}')
if mismatches:
    print('FAIL:' + '|'.join(mismatches))
else:
    print('OK')
")
    if [ "$CHECK_RESULT" = "OK" ]; then
        echo "🟢 PASS: NTAA Row 3 byte-exact match (taxable_value, deemed_depreciation, deemed_interest, deemed_total)"
        PASS_COUNT=$((PASS_COUNT + 1))
    else
        echo "🔴 FAIL: byte-exact mismatch:"
        echo "  $CHECK_RESULT"
        FAIL_COUNT=$((FAIL_COUNT + 1))
    fi
fi
rm -f "$NTAA_TMP"

# ----------------------------------------------------------------------
# Check 3: Depreciation route returns HTTP 200 with manifest+advisory
# (mc39-2026-08-29 rung 5.5 assertion per Fable verdict amendment 2 §A2.8).
#
# Prior state (mc06-2026-05-28 through mc38-2026-08-29): this check
# asserted the depreciation route returned structured 502 with
# error_code=engine_unreachable, because production had no
# DEPRECIATION_PROLOG_URL env-var set (OT #83 #1). rung 5.5 fixes that at
# deploy time (declarative env-vars in .github/workflows/deploy.yml).
#
# Post-mc39 the depreciation route SHOULD reach the T6 engine and return
# HTTP 200 with the F1-UPHELD DepreciationAtResponse shape wrapped in the
# gateway's manifest+advisory envelope. Also asserts URN retirement: the
# legacy /v1/calculators/depreciation/audit/ path MUST return HTTP 404
# (Fable rider 4 explicit retirement of the F1-rejected URN).
# ----------------------------------------------------------------------
echo ""
echo "--- Check 3a: Legacy depreciation /audit URN retired (Fable rider 4) ---"
DEP_LEGACY_TMP=$(mktemp)
HTTP_STATUS=$(curl -sS -o "$DEP_LEGACY_TMP" -w "%{http_code}" -X POST \
    "$API_BASE_URL/v1/calculators/depreciation/audit/$DEP_PERIOD_URI" \
    -H "Content-Type: application/json" \
    -d '{}' 2>&1) || {
    echo "🟡 INFRA BROKEN: curl failed against legacy depreciation audit route"
    rm -f "$DEP_LEGACY_TMP"
    exit 2
}
if [ "$HTTP_STATUS" != "404" ]; then
    echo "🔴 FAIL: legacy depreciation:audit URN MUST return HTTP 404 (retired at mc39); got $HTTP_STATUS"
    head -c 500 "$DEP_LEGACY_TMP"
    FAIL_COUNT=$((FAIL_COUNT + 1))
else
    echo "🟢 PASS: legacy /v1/calculators/depreciation/audit/{period_uri} returns HTTP 404 (URN retired per Fable rider 4)"
    PASS_COUNT=$((PASS_COUNT + 1))
fi
rm -f "$DEP_LEGACY_TMP"

echo ""
echo "--- Check 3b: Depreciation :at happy-path returns 200 with manifest+advisory ---"
DEP_TMP=$(mktemp)
DEP_HEADERS_TMP=$(mktemp)
HTTP_STATUS=$(curl -sS -D "$DEP_HEADERS_TMP" -o "$DEP_TMP" -w "%{http_code}" -X POST \
    "$API_BASE_URL/v1/calculators/depreciation/at/$DEP_PERIOD_URI" \
    -H "Content-Type: application/json" \
    -d '{
      "basis": "accounting",
      "asset": {
        "cost": "5000.00",
        "acquisition_date": "2022-07-01",
        "accounting_useful_life_years": 10,
        "accounting_method": "prime_cost"
      },
      "at_date": "2025-06-30",
      "events": []
    }' 2>&1) || {
    echo "🟡 INFRA BROKEN: curl failed against depreciation :at route"
    rm -f "$DEP_TMP" "$DEP_HEADERS_TMP"
    exit 2
}
if [ "$HTTP_STATUS" != "200" ]; then
    echo "🔴 FAIL: expected HTTP 200 (rung 5 happy-path), got $HTTP_STATUS"
    head -c 500 "$DEP_TMP"
    FAIL_COUNT=$((FAIL_COUNT + 1))
else
    CONTENT_TYPE=$(grep -i "^content-type:" "$DEP_HEADERS_TMP" | head -1 | tr -d '\r')
    case "$CONTENT_TYPE" in
        *application/json*)
            CHECK_RESULT=$(python3 -c "
import json
live = json.load(open('$DEP_TMP'))
fails = []
# Engine's own fields byte-faithful.
for k in ['basis', 'at_date', 'wdv_at', 'period_dep_at']:
    if k not in live:
        fails.append(f'missing engine field {k!r}')
if live.get('basis') != 'accounting':
    fails.append(f'basis echoed wrong: {live.get(\"basis\")!r}')
# Gateway envelope.
if 'manifest' not in live:
    fails.append('missing manifest block (Andrew-b gateway wrap)')
elif 'rate_table_uris' not in live.get('manifest', {}):
    fails.append('manifest missing rate_table_uris key')
if 'advisory' not in live:
    fails.append('missing advisory block')
elif live.get('advisory', {}).get('jurisdiction') != 'AU':
    fails.append(f'advisory jurisdiction wrong: {live.get(\"advisory\",{}).get(\"jurisdiction\")!r}')
print('OK' if not fails else 'FAIL:' + '|'.join(fails))
")
            if [ "$CHECK_RESULT" = "OK" ]; then
                echo "🟢 PASS: HTTP 200 with engine fields + manifest + advisory (Andrew-a + Andrew-b clear)"
                PASS_COUNT=$((PASS_COUNT + 1))
            else
                echo "🔴 FAIL: body shape mismatch:"
                echo "  $CHECK_RESULT"
                FAIL_COUNT=$((FAIL_COUNT + 1))
            fi
            ;;
        *)
            echo "🔴 FAIL: content-type not application/json: $CONTENT_TYPE"
            head -c 200 "$DEP_TMP"
            FAIL_COUNT=$((FAIL_COUNT + 1))
            ;;
    esac
fi
rm -f "$DEP_TMP" "$DEP_HEADERS_TMP"

# ----------------------------------------------------------------------
# Check 3c: Depreciation /range/ D82 canary — acquisition inside the range.
# Asserts the three-term identity surface: cost_additions 10000.00 recognised
# inside the window, opening_wdv 0.00, range_dep 338.80, closing_wdv 9661.20
# (= 0.00 + 10000.00 - 338.80). Pins the live three-term shape (D82).
# ----------------------------------------------------------------------
echo ""
echo "--- Check 3c: Depreciation /range/ three-term identity (D82 canary) ---"
RANGE_TMP=$(mktemp)
RANGE_HEADERS_TMP=$(mktemp)
HTTP_STATUS=$(curl -sS -D "$RANGE_HEADERS_TMP" -o "$RANGE_TMP" -w "%{http_code}" -X POST \
    "$API_BASE_URL/v1/calculators/depreciation/range/$DEP_PERIOD_URI" \
    -H "Content-Type: application/json" \
    -d '{
      "basis": "accounting",
      "asset": {
        "cost": "10000.00",
        "acquisition_date": "2023-07-01",
        "accounting_useful_life_years": 5,
        "accounting_method": "prime_cost"
      },
      "day_count": "actual/actual",
      "from_date": "2023-05-01",
      "to_date": "2023-08-31"
    }' 2>&1) || {
    echo "🟡 INFRA BROKEN: curl failed against depreciation /range/ route"
    rm -f "$RANGE_TMP" "$RANGE_HEADERS_TMP"
    exit 2
}
if [ "$HTTP_STATUS" != "200" ]; then
    echo "🔴 FAIL: expected HTTP 200 (D82 /range/ canary), got $HTTP_STATUS"
    head -c 500 "$RANGE_TMP"
    FAIL_COUNT=$((FAIL_COUNT + 1))
else
    CHECK_RESULT=$(python3 -c "
import json
live = json.load(open('$RANGE_TMP'))
expected = {
    'opening_wdv': '0.00',
    'cost_additions': '10000.00',
    'range_dep': '338.80',
    'closing_wdv': '9661.20',
}
fails = []
for k, v in expected.items():
    if k not in live:
        fails.append(f'missing field {k!r}')
    elif str(live[k]) != v:
        fails.append(f'{k}={live[k]!r} expected {v!r}')
print('OK' if not fails else 'FAIL:' + '|'.join(fails))
")
    if [ "$CHECK_RESULT" = "OK" ]; then
        echo "🟢 PASS: /range/ 200 with opening_wdv 0.00, cost_additions 10000.00, range_dep 338.80, closing_wdv 9661.20 (three-term identity)"
        PASS_COUNT=$((PASS_COUNT + 1))
    else
        echo "🔴 FAIL: /range/ D82 shape mismatch:"
        echo "  $CHECK_RESULT"
        FAIL_COUNT=$((FAIL_COUNT + 1))
    fi
fi
rm -f "$RANGE_TMP" "$RANGE_HEADERS_TMP"

# ----------------------------------------------------------------------
# Check 4: FBT intentional-error returns 422 JSON (input validation regression)
# ----------------------------------------------------------------------
echo ""
echo "--- Check 4: FBT intentional-error returns 422 JSON ---"
ERR_TMP=$(mktemp)
ERR_HEADERS_TMP=$(mktemp)
HTTP_STATUS=$(curl -sS -D "$ERR_HEADERS_TMP" -o "$ERR_TMP" -w "%{http_code}" -X POST \
    "$API_BASE_URL/v1/calculators/$FBT_CALC_URI/$FBT_PERIOD_URI" \
    -H "Content-Type: application/json" \
    -d '{"businessUsePercentage": 75}' 2>&1) || {
    echo "🟡 INFRA BROKEN: curl failed"
    rm -f "$ERR_TMP" "$ERR_HEADERS_TMP"
    exit 2
}
if [ "$HTTP_STATUS" != "422" ]; then
    echo "🔴 FAIL: expected HTTP 422, got $HTTP_STATUS"
    head -c 500 "$ERR_TMP"
    FAIL_COUNT=$((FAIL_COUNT + 1))
else
    CONTENT_TYPE=$(grep -i "^content-type:" "$ERR_HEADERS_TMP" | head -1 | tr -d '\r')
    case "$CONTENT_TYPE" in
        *application/json*)
            DETAIL_OK=$(python3 -c "
import json
d = json.load(open('$ERR_TMP'))
detail = d.get('detail', [])
ok = isinstance(detail, list) and len(detail) > 0 and 'missing' in (detail[0].get('type', '') if isinstance(detail[0], dict) else '')
print('OK' if ok else 'BAD')
")
            if [ "$DETAIL_OK" = "OK" ]; then
                echo "🟢 PASS: HTTP 422 application/json with missing-field detail array"
                PASS_COUNT=$((PASS_COUNT + 1))
            else
                echo "🔴 FAIL: 422 body shape unexpected:"
                head -c 300 "$ERR_TMP"
                FAIL_COUNT=$((FAIL_COUNT + 1))
            fi
            ;;
        *)
            echo "🔴 FAIL: content-type not application/json: $CONTENT_TYPE"
            FAIL_COUNT=$((FAIL_COUNT + 1))
            ;;
    esac
fi
rm -f "$ERR_TMP" "$ERR_HEADERS_TMP"

# ----------------------------------------------------------------------
# Check 5: OpenAPI surface has expected paths (regression on route registration)
# ----------------------------------------------------------------------
echo ""
echo "--- Check 5: openapi.json registers expected paths ---"
OPENAPI_TMP=$(mktemp)
HTTP_STATUS=$(curl -sS -o "$OPENAPI_TMP" -w "%{http_code}" "$API_BASE_URL/openapi.json" 2>&1) || {
    echo "🟡 INFRA BROKEN: curl failed against openapi.json"
    rm -f "$OPENAPI_TMP"
    exit 2
}
if [ "$HTTP_STATUS" != "200" ]; then
    echo "🔴 FAIL: expected HTTP 200, got $HTTP_STATUS"
    FAIL_COUNT=$((FAIL_COUNT + 1))
else
    # D70 (PR #71): /healthz and /_internal/probe/engine-auth are now hidden
    # from openapi.json (include_in_schema=False) while the routes keep working.
    # So /healthz is DROPPED from the required-paths list (6 paths remain), and
    # both hidden paths are asserted ABSENT — their reappearance is the D70
    # regression and must FAIL. The required list below is the machine-readable
    # surface the hermetic CI guard (tests/test_smoke_prod_required_paths.py)
    # extracts; keep each entry on its own single-quoted line.
    # /healthz is deliberately NOT probed by this smoke: on Cloud Run Google's
    # edge intercepts /healthz on public URLs and returns its own HTML 404 (see
    # api/main.py healthz/livez docstrings — the reason /livez exists), so a
    # public /healthz probe would always fail and hold the canary. Public
    # liveness is covered by Check 1 (/livez); the hidden /healthz route is
    # covered hermetically by
    # tests/test_hygiene_d70_d72_d78.py::test_d70_healthz_route_still_works.
    PATHS_OK=$(python3 -c "
import json
d = json.load(open('$OPENAPI_TMP'))
paths = d.get('paths', {})
required = [
    '/livez',
    '/v1/calculators',
    '/v1/calculators/{calc_uri}/{period_uri}',
    '/v1/calculators/depreciation/at/{period_uri}',
    '/v1/rates/{period_uri}',
    '/v1/rates/{period_uri}/{rate_id}',
]
forbidden = [
    '/healthz',
    '/_internal/probe/engine-auth',
]
missing = [p for p in required if p not in paths]
present_forbidden = [p for p in forbidden if p in paths]
if missing and present_forbidden:
    print('MISSING:' + ','.join(missing) + ' FORBIDDEN_PRESENT:' + ','.join(present_forbidden))
elif missing:
    print('MISSING:' + ','.join(missing))
elif present_forbidden:
    print('FORBIDDEN_PRESENT:' + ','.join(present_forbidden))
else:
    print('OK')
")
    if [ "$PATHS_OK" = "OK" ]; then
        echo "🟢 PASS: all 6 expected paths registered; /healthz + /_internal/probe/engine-auth absent (D70)"
        PASS_COUNT=$((PASS_COUNT + 1))
    else
        echo "🔴 FAIL: $PATHS_OK"
        FAIL_COUNT=$((FAIL_COUNT + 1))
    fi
fi
rm -f "$OPENAPI_TMP"

# ----------------------------------------------------------------------
# Check 6: GET /v1/calculators lists Wave A FBT methods
# (mut-2026-05-31-mc15 — production-resolver-shape assertion at the
# calculator-discovery boundary; per-URN POST byte-content assertions
# deferred until canonical engine-response sidecars land.)
# ----------------------------------------------------------------------
echo ""
echo "--- Check 6: GET /v1/calculators lists Wave A FBT methods ---"
CALCS_TMP=$(mktemp)
HTTP_STATUS=$(curl -sS -o "$CALCS_TMP" -w "%{http_code}" "$API_BASE_URL/v1/calculators" 2>&1) || {
    echo "🟡 INFRA BROKEN: curl failed against /v1/calculators"
    rm -f "$CALCS_TMP"
    exit 2
}
if [ "$HTTP_STATUS" != "200" ]; then
    echo "🔴 FAIL: expected HTTP 200, got $HTTP_STATUS"
    head -c 300 "$CALCS_TMP"
    FAIL_COUNT=$((FAIL_COUNT + 1))
else
    CALCS_OK=$(python3 -c "
import json
d = json.load(open('$CALCS_TMP'))
uris = {c.get('calc_uri') for c in d}
required = {
    'urn:sbrm:calculator:fbt:car-operating-cost',
    'urn:sbrm:calculator:fbt:loan',
    'urn:sbrm:calculator:fbt:debt-waiver',
    'urn:sbrm:calculator:fbt:expense-payment',
    'urn:sbrm:calculator:fbt:expense-payment-in-house',
    'urn:sbrm:calculator:fbt:property',
    'urn:sbrm:calculator:fbt:property-in-house',
    'urn:sbrm:calculator:fbt:residual',
    'urn:sbrm:calculator:fbt:residual-in-house',
    'urn:sbrm:calculator:fbt:housing',
    'urn:sbrm:calculator:fbt:lafha',
    'urn:sbrm:calculator:fbt:board',
    'urn:sbrm:calculator:fbt:tebe',
    'urn:sbrm:calculator:fbt:car-parking-actual',
    'urn:sbrm:calculator:fbt:car-parking-statutory-228',
    'urn:sbrm:calculator:fbt:car-parking-register-12wk',
    'urn:sbrm:calculator:fbt:meal-entertainment-50-50',
    'urn:sbrm:calculator:fbt:meal-entertainment-register-12wk',
    'urn:sbrm:calculator:fbt:car-statutory-formula',
    'urn:sbrm:calculator:depreciation:at',
    'urn:sbrm:calculator:div7a:at',
    # Fable mc16 option 3 (2026-09-03 07:40 UTC): floor raise for a new
    # calc URN ships in the SAME commit as the route registration —
    # structural, not procedural. This URN is added in the same PR
    # (2b-gateway) that registers the /range/ native route +
    # _CALCULATOR_REGISTRY entry + _CALC_INPUT_MODEL_REST entry + MCP
    # tool registry entry + smoke floor.
    'urn:sbrm:calculator:depreciation:range',
    # 2026-09-21 (clawdog/smoke-prod-hp-floor): module hp shipped in PR #48
    # (merge 798fe93) but its smoke floor was missed, so the post-deploy
    # smoke-prod on the #48 merge failed with UNEXPECTED:hp:schedule. This
    # line is that missed floor raise (URN floor 22 -> 23).
    'urn:sbrm:calculator:hp:schedule',
    # 2026-11-07 (clawdog/reland-64-after-engine-live): the three tax-depreciation
    # URNs ship in the SAME PR that registers the routes (the re-land of #64),
    # raising the Check-6 required floor 23 -> 26. This is the floor raise that
    # #64 originally missed, which failed the post-deploy smoke with
    # UNEXPECTED:tax-depreciation:* (same class as the hp:schedule PR #48 miss).
    'urn:sbrm:calculator:tax-depreciation:decline-in-value',
    'urn:sbrm:calculator:tax-depreciation:low-value-pool',
    'urn:sbrm:calculator:tax-depreciation:small-business-pool',
}
# OT #131 fold (RATIFIED mc11-2026-08-31): bidirectional declared-vs-live
# check. missing = required - uris catches under-registration (a URN
# canon lists but the wire does not serve); unexpected = uris - required
# catches over-registration (a URN the wire serves but canon does not
# list). Same discipline as OT #130 contract-parity corpus and mc40 env-var
# check. Required-floor rises 20 to 21 to include div7a:at (native FastAPI
# route registered since mc35 but never in the smoke required-set).
#
# Fable D8 cosmetics mc00-2026-09-04 quoting fix: prior comments wrapped
# the two set-difference expressions in shell-backtick prose formatting.
# Those backticks lived INSIDE the outer python3 -c double-quoted
# heredoc, and bash interprets backticks inside double-quotes as
# command substitution. Result: bash executed the interior expressions
# as shell commands BEFORE the python interpreter even ran, emitting
# missing: command not found / unexpected: command not found on every
# check-6 fire. Silently muted by the PASS branch of the check itself,
# but visible in every smoke log. mc24-close anchor. Fix: all backticks
# removed from comment prose within this heredoc; python code below
# unchanged; the whole heredoc is now free of backticks except as
# legitimate Python tokens (there are none in this block). Any future
# comment added inside this heredoc must avoid backticks entirely.
missing = required - uris
unexpected = uris - required
if missing and unexpected:
    print('MISSING:' + ','.join(sorted(missing)) + ' UNEXPECTED:' + ','.join(sorted(unexpected)))
elif missing:
    print('MISSING:' + ','.join(sorted(missing)))
elif unexpected:
    print('UNEXPECTED:' + ','.join(sorted(unexpected)))
else:
    print('OK')
")
    if [ "$CALCS_OK" = "OK" ]; then
        echo "🟢 PASS: all 26 expected calculator URNs registered (2 existing + 8 Wave A + 4 Wave B + 6 Wave C + 1 Div7A + 1 depreciation:range + 1 hp:schedule + 3 tax-depreciation) and no unexpected URNs"
        PASS_COUNT=$((PASS_COUNT + 1))
    else
        echo "🔴 FAIL: $CALCS_OK"
        FAIL_COUNT=$((FAIL_COUNT + 1))
    fi
fi
rm -f "$CALCS_TMP"

# ----------------------------------------------------------------------
# Check 7: MCP tools/list returns at least 10 tools post Wave A
# (mut-2026-05-31-mc15)
# ----------------------------------------------------------------------
echo ""
echo "--- Check 7: MCP tools/list returns at least 10 tools post Wave A ---"
MCP_TMP=$(mktemp)
HTTP_STATUS=$(curl -sS -o "$MCP_TMP" -w "%{http_code}" -X POST \
    "$API_BASE_URL/mcp" \
    -H "Content-Type: application/json" \
    -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' 2>&1) || {
    echo "🟡 INFRA BROKEN: curl failed against /mcp"
    rm -f "$MCP_TMP"
    exit 2
}
if [ "$HTTP_STATUS" != "200" ]; then
    echo "🔴 FAIL: expected HTTP 200, got $HTTP_STATUS"
    head -c 300 "$MCP_TMP"
    FAIL_COUNT=$((FAIL_COUNT + 1))
else
    MCP_OK=$(python3 -c "
import json
d = json.load(open('$MCP_TMP'))
tools = d.get('result', {}).get('tools', [])
names = {t.get('name') for t in tools}
required = {
    'fbt-car-operating-cost',
    'fbt-loan',
    'fbt-debt-waiver',
    'fbt-expense-payment',
    'fbt-expense-payment-in-house',
    'fbt-property',
    'fbt-property-in-house',
    'fbt-residual',
    'fbt-residual-in-house',
    'fbt-housing',
    'fbt-lafha',
    'fbt-board',
    'fbt-tebe',
    'fbt-car-parking-actual',
    'fbt-car-parking-statutory-228',
    'fbt-car-parking-register-12wk',
    'fbt-meal-entertainment-50-50',
    'fbt-meal-entertainment-register-12wk',
    'fbt-car-statutory-formula',
    'depreciation-at',
    # 2026-09-21 (clawdog/smoke-prod-hp-floor): the MCP tool floor had drifted
    # behind the URN floor — div7a-at and depreciation-range were live tools
    # never added to this required-set, and module hp adds hp-schedule. Bring
    # the tool floor to the full live set so it matches tools/list (23) and
    # the URN floor (23). Tool count == URN count: every registered
    # calculator surfaces exactly one MCP tool, so there is no discrepancy to
    # reconcile.
    'div7a-at',
    'depreciation-range',
    'hp-schedule',
}
missing = required - names
if missing:
    print('MISSING:' + ','.join(sorted(missing)))
else:
    print('OK')
")
    if [ "$MCP_OK" = "OK" ]; then
        echo "🟢 PASS: MCP tools/list advertises all 23 expected tools"
        PASS_COUNT=$((PASS_COUNT + 1))
    else
        echo "🔴 FAIL: $MCP_OK"
        FAIL_COUNT=$((FAIL_COUNT + 1))
    fi
fi
rm -f "$MCP_TMP"

# ----------------------------------------------------------------------
# Aggregate verdict
# ----------------------------------------------------------------------
# Total is computed as PASS + FAIL so adding/removing a check never leaves a
# stale hard-coded count in the result/verdict lines.
TOTAL_COUNT=$((PASS_COUNT + FAIL_COUNT))
echo ""
echo "============================================================"
echo "Result: PASS=$PASS_COUNT FAIL=$FAIL_COUNT (of $TOTAL_COUNT)"
echo "============================================================"

if [ "$FAIL_COUNT" -eq 0 ]; then
    echo "🟢 GREEN — production-bundle gate clean"
    exit 0
else
    echo "🔴 LOGIC DRIFT — $FAIL_COUNT of $TOTAL_COUNT checks failed; deploy is broken or production drifted"
    exit 1
fi
