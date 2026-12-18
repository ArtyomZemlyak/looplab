"""Optional trust pack for evidence checks, calibration, and protected inference."""

from .alpha_spending import AlphaSpendingLedger, holm_bonferroni
from .stats import BootstrapResult, paired_bootstrap, paired_scoring
from .verifier_routing import VerificationStatus, route_after_verification

PACK_VERSION = "2.1.0"
AGENT_GUIDE = (
    "Universal statistical trust pack: use `paired_scoring` / `paired_bootstrap` for paired CIs "
    "and `AlphaSpendingLedger` for sequential family-wise error control."
)

__all__ = [
    "AGENT_GUIDE",
    "PACK_VERSION",
    "AlphaSpendingLedger",
    "BootstrapResult",
    "VerificationStatus",
    "holm_bonferroni",
    "paired_bootstrap",
    "paired_scoring",
    "route_after_verification",
]
