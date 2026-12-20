from setuptools import setup, find_namespace_packages

setup(
    name="cli-anything-flow",
    version="1.0.0",
    description="CLI and MCP server for Google Flow (flow.google.com): image/video generation without screenshots",
    packages=find_namespace_packages(include=["cli_anything.*"]),
    package_data={"cli_anything.flow": ["skills/*.md", "README.md"]},
    python_requires=">=3.10",
    install_requires=["click>=8", "prompt_toolkit>=3", "playwright>=1.40", "mcp>=1.2", "websockets>=12"],
    extras_require={"test": ["pytest"]},
    entry_points={"console_scripts": [
        "cli-anything-flow=cli_anything.flow.flow_cli:main",
        "flow-mcp=cli_anything.flow.mcp_server:main",
    ]},
)
