# app/services/mcp_skill.py - MCP resource skill text (single source: ontology_platform_skill.md)
from pathlib import Path

SKILL_FILE = Path(__file__).with_name("ontology_platform_skill.md")
MCP_SKILL_MD = SKILL_FILE.read_text(encoding="utf-8")
