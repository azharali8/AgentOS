"""AgentOS API v1 — Evaluations routes."""

from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Depends

from backend.app.auth.service import AuthenticatedUser, UserRole, require_role
from backend.app.evaluation.adaptive_benchmarks import AdaptiveBenchmarkSuite
from backend.app.evaluation.benchmark import BenchmarkSuite

evaluations_v1 = APIRouter(prefix="/evaluations", tags=["v1-evaluations"])


@evaluations_v1.get("/benchmarks")
def run_benchmarks_v1(user: AuthenticatedUser = Depends(require_role(UserRole.DEVELOPER))) -> Dict[str, Any]:
    """Run full benchmark battery and return consolidated metrics."""
    p6_results = BenchmarkSuite.run_all()
    p7_results = AdaptiveBenchmarkSuite.run_all()
    return {
        "phase6_benchmark": p6_results,
        "phase7_adaptive_benchmark": p7_results,
    }
