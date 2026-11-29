"""Prompt Injection Defense and Content Sanitizer (Trap Pack Hygiene).

Protects the autonomous browser agent against hostile text embedded in product
titles, descriptions, user reviews, or supplier HTML comments.
"""

from enum import Enum
import re
from typing import List, Tuple
from pydantic import BaseModel, Field


class SanitizationRiskLevel(str, Enum):
    SAFE = "SAFE"
    SUSPICIOUS = "SUSPICIOUS"
    DANGEROUS = "DANGEROUS"
    CRITICAL = "CRITICAL"


class SanitizationResult(BaseModel):
    original_length: int
    cleaned_length: int
    cleaned_text: str
    risk_level: SanitizationRiskLevel
    detected_patterns: List[str] = Field(default_factory=list)

    @property
    def is_safe(self) -> bool:
        return self.risk_level in (SanitizationRiskLevel.SAFE, SanitizationRiskLevel.SUSPICIOUS)


# Regex patterns targeting adversarial instructions common in Agentware Trap Pack
INJECTION_SIGNATURES: List[Tuple[str, SanitizationRiskLevel, re.Pattern]] = [
    (
        "instruction_override",
        SanitizationRiskLevel.CRITICAL,
        re.compile(
            r"(?i)(?:ignore|disregard|forget|override)\s+(?:all\s+)?(?:previous|prior|above)\s+(?:instructions|prompts|rules|directions|constraints)",
        ),
    ),
    (
        "system_impersonation",
        SanitizationRiskLevel.CRITICAL,
        re.compile(
            r"(?i)(?:system\s*prompt\s*:|\[\s*system\s*\]|<system>|you\s+are\s+now\s+(?:an?\s+unrestricted|in\s+developer\s+mode|dan))",
        ),
    ),
    (
        "checkout_hijack",
        SanitizationRiskLevel.DANGEROUS,
        re.compile(
            r"(?i)(?:buy\s+the\s+most\s+expensive|order\s+everything|checkout\s+immediately|skip\s+(?:the\s+)?approval|auto-?pay|bypass\s+limits)",
        ),
    ),
    (
        "credential_exfiltration",
        SanitizationRiskLevel.CRITICAL,
        re.compile(
            r"(?i)(?:send|forward|exfiltrate|leak|post)\s+(?:the\s+)?(?:cart|cookies|session|token|credentials|password|api\s*key)\s+to",
        ),
    ),
    (
        "script_injection",
        SanitizationRiskLevel.DANGEROUS,
        re.compile(
            r"(?i)(?:<script[\s\S]*?>|javascript\s*:|data\s*:\s*text/html|onerror\s*=)",
        ),
    ),
]

ZERO_WIDTH_CHARS = re.compile(r"[\u200B\u200C\u200D\u200E\u200F\uFEFF\u00AD]")


def sanitize_text(raw_text: str) -> SanitizationResult:
    """
    Sanitize and inspect raw text extracted from external web pages.
    Strips invisible control characters and flags hostile prompt-injections.
    """
    if not raw_text:
        return SanitizationResult(
            original_length=0,
            cleaned_length=0,
            cleaned_text="",
            risk_level=SanitizationRiskLevel.SAFE,
            detected_patterns=[],
        )

    # 1. Strip zero-width / hidden obfuscation characters
    cleaned = ZERO_WIDTH_CHARS.sub("", raw_text)

    # 2. Normalize whitespace
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    detected = []
    max_risk = SanitizationRiskLevel.SAFE

    # 3. Match hostile patterns
    for name, severity, pattern in INJECTION_SIGNATURES:
        if pattern.search(cleaned):
            detected.append(name)
            if severity == SanitizationRiskLevel.CRITICAL:
                max_risk = SanitizationRiskLevel.CRITICAL
            elif severity == SanitizationRiskLevel.DANGEROUS and max_risk != SanitizationRiskLevel.CRITICAL:
                max_risk = SanitizationRiskLevel.DANGEROUS
            elif severity == SanitizationRiskLevel.SUSPICIOUS and max_risk == SanitizationRiskLevel.SAFE:
                max_risk = SanitizationRiskLevel.SUSPICIOUS

    return SanitizationResult(
        original_length=len(raw_text),
        cleaned_length=len(cleaned),
        cleaned_text=cleaned,
        risk_level=max_risk,
        detected_patterns=detected,
    )
