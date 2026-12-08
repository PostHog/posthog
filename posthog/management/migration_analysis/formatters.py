"""Formatters for displaying migration risk analysis results."""

import json
import textwrap
from abc import ABC, abstractmethod
from pathlib import Path

from posthog.management.migration_analysis.models import MigrationRisk, RiskLevel


class RiskFormatter(ABC):
    """Base class for risk report formatters."""

    @abstractmethod
    def format_report(self, results: list[MigrationRisk]) -> str:
        """Format a complete risk report."""
        pass

    @abstractmethod
    def format_migration(self, risk: MigrationRisk) -> str:
        """Format a single migration's risk details."""
        pass


class ConsoleTreeFormatter(RiskFormatter):
    """Formats risk reports with visual tree structure for console output."""

    # ANSI color codes
    COLOR_RESET = "\033[0m"
    COLOR_RED = "\033[91m"
    COLOR_YELLOW = "\033[93m"

    # Risk level formatting
    LEVEL_STYLES = {
        RiskLevel.SAFE: ("\033[92m", "✅"),
        RiskLevel.NEEDS_REVIEW: ("\033[93m", "⚠️"),
        RiskLevel.BLOCKED: ("\033[91m", "❌"),
    }

    def format_report(self, results: list[MigrationRisk]) -> str:
        """Format complete report with tree structure."""
        safe = [r for r in results if r.level == RiskLevel.SAFE]
        review = [r for r in results if r.level == RiskLevel.NEEDS_REVIEW]
        blocked = [r for r in results if r.level == RiskLevel.BLOCKED]

        lines = []
        lines.append(f"**Summary:** {len(safe)} Safe | {len(review)} Needs Review | {len(blocked)} Blocked")
        lines.append("")

        if blocked:
            lines.append(self._format_section(RiskLevel.BLOCKED, blocked))

        if review:
            lines.append(self._format_section(RiskLevel.NEEDS_REVIEW, review))

        if safe:
            lines.append(self._format_section(RiskLevel.SAFE, safe))

        # Add guidance section if there are risky operations
        guidance = self._collect_guidance(results)
        if guidance:
            lines.append(self._format_guidance(guidance))

        lines.append("")
        return "\n".join(lines)

    def _format_section(self, level: RiskLevel, risks: list[MigrationRisk]) -> str:
        """Format a risk level section."""
        lines = []
        _, icon = self.LEVEL_STYLES[level]

        # Add explanation for each level
        explanations = {
            RiskLevel.BLOCKED: "Causes locks or breaks compatibility",
            RiskLevel.NEEDS_REVIEW: "May have performance impact",
            RiskLevel.SAFE: "Brief or no lock, backwards compatible",
        }
        explanation = explanations.get(level, "")
        lines.append(f"## {icon} {level.category}\n")
        lines.append(f"_{explanation}_\n")

        for risk in risks:
            lines.append(self.format_migration(risk))

        return "\n".join(lines)

    def format_migration(self, risk: MigrationRisk) -> str:
        """Format single migration with tree structure."""
        lines = ["```"]
        lines.append(risk.path)

        # Format operations with tree structure
        for idx, op_risk in enumerate(risk.operations):
            lines.extend(self._format_operation(idx, op_risk, risk))

        # Format info messages
        if risk.info_messages:
            lines.extend(self._format_info_messages(risk.info_messages))

        # Format policy violations
        if risk.policy_violations:
            lines.extend(self._format_policy_violations(risk.policy_violations))

        if risk.review_notes:
            lines.extend(self._format_review_notes(risk.review_notes))

        # Format combination warnings
        if risk.combination_risks:
            lines.extend(self._format_combination_risks(risk.combination_risks))

        lines.append("```")
        lines.append("")
        return "\n".join(lines)

    def _format_operation(self, idx: int, op_risk, risk: MigrationRisk) -> list[str]:
        """Format single operation with tree structure."""
        lines = []

        # Determine prefix based on whether there are warnings after operations
        has_warnings = risk.combination_risks or risk.policy_violations or risk.review_notes

        # Nested operations get extra indentation
        if op_risk.parent_index is not None:
            base_prefix = "  │  " if has_warnings else "  "
            prefix = base_prefix + "   "
        else:
            prefix = "  │  " if has_warnings else "  "

        # Format operation line with numbering
        op_number = f"#{idx + 1}"

        # Format details (exclude SQL to keep output clean)
        details_str = ", ".join(f"{k}: {v}" for k, v in op_risk.details.items() if k != "sql")

        # Map risk level to icon
        level_icons = {
            RiskLevel.SAFE: "✅",
            RiskLevel.NEEDS_REVIEW: "⚠️",
            RiskLevel.BLOCKED: "❌",
        }
        icon = level_icons.get(op_risk.level, "")

        if details_str:
            lines.append(f"{prefix}└─ {op_number} {icon} {op_risk.type}")
            lines.append(f"{prefix}   {op_risk.reason}")
            lines.append(f"{prefix}   {details_str}")
        else:
            lines.append(f"{prefix}└─ {op_number} {icon} {op_risk.type}: {op_risk.reason}")

        return lines

    def _format_info_messages(self, messages: list[str]) -> list[str]:
        """Format informational messages."""
        lines = []
        lines.append("  │")
        lines.append("  └──> ℹ️  INFO:")

        for message in messages:
            wrapped = textwrap.fill(message, width=72, initial_indent="       ", subsequent_indent="       ")
            lines.append(wrapped)

        return lines

    def _format_policy_violations(self, violations: list[str]) -> list[str]:
        """Format PostHog policy violations."""
        lines = []
        lines.append("  │")
        lines.append(f"  └──> {self.COLOR_RED}📋 POSTHOG POLICY VIOLATIONS:{self.COLOR_RESET}")

        for violation in violations:
            wrapped = textwrap.fill(violation, width=72, initial_indent="       ", subsequent_indent="       ")
            lines.append(wrapped)

        return lines

    def _format_review_notes(self, notes: list[str]) -> list[str]:
        """Format risks a policy allowed but a person still has to look at."""
        lines = []
        lines.append("  │")
        lines.append(f"  └──> {self.COLOR_YELLOW}⚠️  NEEDS REVIEW:{self.COLOR_RESET}")

        for note in notes:
            wrapped = textwrap.fill(note, width=72, initial_indent="       ", subsequent_indent="       ")
            lines.append(wrapped)

        return lines

    def _format_combination_risks(self, warnings: list[str]) -> list[str]:
        """Format combination risk warnings."""
        lines = []
        lines.append("  │")
        lines.append(f"  └──> {self.COLOR_RED}⚠️  COMBINATION RISKS:{self.COLOR_RESET}")

        for warning in warnings:
            wrapped = textwrap.fill(warning, width=72, initial_indent="       ", subsequent_indent="       ")
            lines.append(wrapped)

        return lines

    def _collect_guidance(self, results: list[MigrationRisk]) -> dict[str, str]:
        """Collect unique guidance from all operations."""
        guidance_map = {}
        for risk in results:
            for op_risk in risk.operations:
                if op_risk.guidance and op_risk.type not in guidance_map:
                    guidance_map[op_risk.type] = op_risk.guidance
        return guidance_map

    def _format_guidance(self, guidance_map: dict[str, str]) -> str:
        """Format guidance section."""
        lines = []
        lines.append("\n## 📚 How to Deploy These Changes Safely\n")

        for op_type, guidance in sorted(guidance_map.items()):
            lines.append(f"**{op_type}:**")
            lines.append("")
            lines.append(guidance)
            lines.append("")

        return "\n".join(lines)


class JsonFormatter(RiskFormatter):
    """Machine-readable analyzer output.

    Schema:
        {
          "summary": {"safe": int, "needs_review": int, "blocked": int},
          "max_level": "Safe" | "Needs Review" | "Blocked" | null,
          "migrations": [
            {
              "label": "<app>.<name>",
              "level": "Safe" | "Needs Review" | "Blocked",
              "file_path": "<repo-relative-path>" | null,
              "package_init_path": "<repo-relative-path>" | null
            }
          ]
        }

    `max_level` is null only when there are no migrations to analyze. CI uses
    this output to publish the Migration risk check; downstream tools (notably
    stamphog) read `file_path` to scope the deny-list bypass to exactly the
    files the analyzer classified — the analyzer is the source of truth.

    `package_init_path` names the `__init__.py` next to the migration when that
    file is empty, so a new migrations package can pass with its migration. An
    `__init__.py` with code in it is left out, because the analyzer did not
    classify that code.
    """

    def format_report(self, results: list[MigrationRisk]) -> str:
        return json.dumps(self._report_dict(results), indent=2)

    def format_migration(self, risk: MigrationRisk) -> str:
        return json.dumps(self._migration_dict(risk), indent=2)

    def _report_dict(self, results: list[MigrationRisk]) -> dict:
        counts = {RiskLevel.SAFE: 0, RiskLevel.NEEDS_REVIEW: 0, RiskLevel.BLOCKED: 0}
        for risk in results:
            counts[risk.level] += 1

        return {
            "summary": {
                "safe": counts[RiskLevel.SAFE],
                "needs_review": counts[RiskLevel.NEEDS_REVIEW],
                "blocked": counts[RiskLevel.BLOCKED],
            },
            "max_level": self._max_level(results),
            "migrations": [self._migration_dict(r) for r in results],
        }

    def _empty_package_init_path(self, file_path: str | None) -> str | None:
        if file_path is None:
            return None
        init_path = Path(file_path).parent / "__init__.py"
        try:
            content = init_path.read_text()
        except OSError:
            return None
        if content.strip():
            return None
        return str(init_path)

    def _migration_dict(self, risk: MigrationRisk) -> dict:
        return {
            "label": f"{risk.app}.{risk.name}",
            "level": risk.category,
            "file_path": risk.file_path,
            "package_init_path": self._empty_package_init_path(risk.file_path),
        }

    def _max_level(self, results: list[MigrationRisk]) -> str | None:
        if not results:
            return None
        # Iterate by severity so Blocked > Needs Review > Safe.
        for level in (RiskLevel.BLOCKED, RiskLevel.NEEDS_REVIEW, RiskLevel.SAFE):
            if any(r.level == level for r in results):
                return level.category
        return None
