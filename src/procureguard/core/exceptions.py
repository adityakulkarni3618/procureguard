"""Custom exceptions for ProcureGuard domain rules and safety guardrails."""


class ProcureGuardError(Exception):
    """Base exception for all ProcureGuard runtime errors."""
    pass


class PolicyViolationError(ProcureGuardError):
    """Raised when an action or item violates hardcoded policy guardrails."""
    pass


class BudgetExceededError(PolicyViolationError):
    """Raised when an item price or total cart cost exceeds configured limits."""
    pass


class UnauthorizedVendorError(PolicyViolationError):
    """Raised when the agent attempts to navigate or purchase from an unapproved domain."""
    pass


class PromptInjectionDetectedError(PolicyViolationError):
    """Raised when hostile instructions or malicious prompt injections are detected in page content."""
    pass


class AuditIntegrityError(ProcureGuardError):
    """Raised when cryptographic hash-chain verification fails or log tampering is detected."""
    pass


class ApprovalRequiredError(PolicyViolationError):
    """Raised when automated checkout is attempted without human approval."""
    pass


class AgentKilledError(ProcureGuardError):
    """Raised when the emergency kill switch has been triggered, halting operations."""
    pass
