"""Tree-sitter structural extraction across all supported languages."""

from __future__ import annotations

import pytest

from morning_star_review.diff import treesitter as ts


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/app.py", "python"),
        ("src/types.pyi", "python"),
        ("web/index.js", "javascript"),
        ("web/App.jsx", "javascript"),
        ("web/api.ts", "typescript"),
        ("web/View.tsx", "tsx"),
        ("cmd/server.go", "go"),
        ("crates/core/lib.rs", "rust"),
        ("src/Main.java", "java"),
        ("native/parser.c", "c"),
        ("native/parser.h", "c"),
        ("native/engine.cpp", "cpp"),
        ("native/engine.hpp", "cpp"),
        ("README.md", None),
    ],
)
def test_language_for_path(path: str, expected: str | None) -> None:
    assert ts.language_for_path(path) == expected


def test_parse_source_caps_large_files_and_skips_unknown() -> None:
    assert ts.parse_source("README.md", b"# hi\n") is None
    big = b"x = 1\n" * (ts.MAX_PARSE_BYTES // 5)
    assert ts.parse_source("big.py", big) is None


def test_python_symbols_calls_types_and_callers() -> None:
    src = b"""
class BillingEngine:
    def charge(self, plan: BillingPlan, days: int) -> InvoiceResult:
        # compute_discount(plan) should be ignored in comments
        note = "compute_discount(fake)"
        return compute_discount(plan.price, days)
"""
    syms = ts.extract_symbols("billing.py", src)
    assert [(s.name, s.kind, s.enclosing) for s in syms] == [
        ("BillingEngine", "class", None),
        ("charge", "method", "BillingEngine"),
    ]
    mod = ts.modified_symbols("billing.py", src, [6])
    assert [s.name for s in mod] == ["BillingEngine", "charge"]

    calls, types = ts.extract_calls_and_types("billing.py", src, [3, 4, 5, 6])
    assert calls == ["compute_discount"]
    assert set(types) >= {"BillingPlan", "InvoiceResult"}

    sites = ts.find_call_sites("billing.py", src, {"compute_discount"})
    assert len(sites) == 1
    assert sites[0].line == 6
    assert sites[0].enclosing == "BillingEngine.charge"


def test_typescript_and_tsx_symbols_calls_and_types() -> None:
    ts_src = b"""
export interface UserQuota {
  limit: number;
}

export class QuotaChecker {
  check(q: UserQuota): boolean {
    // consumeQuota(q) in comment
    return consumeQuota(q.limit);
  }
}

export const resetQuota = (id: string) => clearStore(id);
"""
    syms = ts.extract_symbols("quota.ts", ts_src)
    names = {(s.name, s.kind) for s in syms}
    assert ("UserQuota", "type") in names
    assert ("QuotaChecker", "class") in names
    assert ("check", "method") in names
    assert ("resetQuota", "function") in names

    calls, types = ts.extract_calls_and_types("quota.ts", ts_src, [7, 8, 9, 13])
    assert "consumeQuota" in calls
    assert "clearStore" in calls
    assert "UserQuota" in types

    sites = ts.find_call_sites("quota.ts", ts_src, {"consumeQuota"})
    assert len(sites) == 1 and sites[0].line == 9

    tsx_src = (
        b"export function Badge(props: BadgeProps) { return <span>{formatTag(props)}</span>; }\n"
    )
    tsx_calls, tsx_types = ts.extract_calls_and_types("Badge.tsx", tsx_src, [1])
    assert tsx_calls == ["formatTag"]
    assert "BadgeProps" in tsx_types


def test_javascript_symbols_and_call_sites() -> None:
    js_src = b"""
function processOrder(order) {
  return submitPayment(order.id);
}
const cancelOrder = (id) => revokePayment(id);
"""
    syms = ts.extract_symbols("order.js", js_src)
    assert {(s.name, s.kind) for s in syms} == {
        ("processOrder", "function"),
        ("cancelOrder", "function"),
    }
    sites = ts.find_call_sites("order.js", js_src, {"submitPayment", "revokePayment"})
    assert [(s.name, s.enclosing) for s in sites] == [
        ("submitPayment", "processOrder"),
        ("revokePayment", "cancelOrder"),
    ]


def test_go_symbols_calls_and_types() -> None:
    go_src = b"""package ledger

type Invoice struct {
	Amount int
}

func (s *Store) Apply(inv Invoice) error {
	return persistInvoice(inv)
}
"""
    syms = ts.extract_symbols("store.go", go_src)
    assert {(s.name, s.kind) for s in syms} == {("Invoice", "type"), ("Apply", "method")}
    calls, types = ts.extract_calls_and_types("store.go", go_src, [7, 8])
    assert calls == ["persistInvoice"]
    assert "Invoice" in types
    sites = ts.find_call_sites("store.go", go_src, {"persistInvoice"})
    assert len(sites) == 1 and sites[0].line == 8


def test_rust_symbols_calls_and_types() -> None:
    rs_src = b"""
pub struct SessionToken {
    pub raw: String,
}

impl SessionToken {
    pub fn verify(&self, cfg: AuthConfig) -> bool {
        check_signature(&self.raw, cfg)
    }
}
"""
    syms = ts.extract_symbols("auth.rs", rs_src)
    assert ("SessionToken", "type") in {(s.name, s.kind) for s in syms}
    assert any(
        s.name == "verify" and s.kind == "method" and s.enclosing == "SessionToken" for s in syms
    )
    calls, types = ts.extract_calls_and_types("auth.rs", rs_src, [7, 8])
    assert calls == ["check_signature"]
    assert "AuthConfig" in types


def test_java_symbols_calls_and_types() -> None:
    java_src = b"""
public class PaymentService {
    public Receipt charge(AccountInfo acct) {
        return gateway.executeCharge(acct);
    }
}
"""
    syms = ts.extract_symbols("PaymentService.java", java_src)
    assert {(s.name, s.kind) for s in syms} == {
        ("PaymentService", "class"),
        ("charge", "method"),
    }
    calls, types = ts.extract_calls_and_types("PaymentService.java", java_src, [3, 4])
    assert "executeCharge" in calls
    assert set(types) >= {"Receipt", "AccountInfo"}


def test_c_and_cpp_symbols_and_call_sites() -> None:
    c_src = b"""
struct PacketHeader {
    int len;
};

int parse_packet(struct PacketHeader *hdr) {
    return validate_checksum(hdr);
}
"""
    c_syms = ts.extract_symbols("net.c", c_src)
    assert ("PacketHeader", "type") in {(s.name, s.kind) for s in c_syms}
    assert ("parse_packet", "function") in {(s.name, s.kind) for s in c_syms}
    c_sites = ts.find_call_sites("net.c", c_src, {"validate_checksum"})
    assert len(c_sites) == 1 and c_sites[0].enclosing == "parse_packet"

    cpp_src = b"""
class Router {
public:
    int dispatch(RequestCtx ctx) {
        return forward_request(ctx);
    }
};
"""
    cpp_syms = ts.extract_symbols("router.cpp", cpp_src)
    assert ("Router", "class") in {(s.name, s.kind) for s in cpp_syms}
    assert ("dispatch", "method") in {(s.name, s.kind) for s in cpp_syms}
    cpp_sites = ts.find_call_sites("router.cpp", cpp_src, {"forward_request"})
    assert len(cpp_sites) == 1 and cpp_sites[0].enclosing == "Router.dispatch"
