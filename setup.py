from setuptools import setup, find_packages

setup(
    name="agent-chat-search",
    version="1.3.0",
    author="Tony Acero",
    description="Unified search across Hermes, Google Antigravity, OpenClaw, Codex, Claude Code, and OpenCode fleet chats",
    packages=find_packages(),
    entry_points={
        "console_scripts": [
            "agent-search=agent_search.cli:main",
        ],
    },
    python_requires=">=3.8",
)
